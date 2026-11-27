1
2
3
4
5
6
7
8
9
10
11
12
13
14
15
16
17
18
19
20
21
22
23
24
25
26
27
28
29
30
31
32
33
34
35
36
37
38
39
40
41
42
43
44
45
46
47
48
49
50
51
52
53
54
55
56
57
58
59
60
61
62
63
64
65
66
67
68
69
70
71
72
73
74
75
76
77
78
79
80
81
82
83
84
85
86
87
88
89
90
91
92
93
94
95
96
97
98
99
100
101
102
103
104
105
106
107
108
-- Krezzcut partner reporting and dashboard schema
-- Additive and idempotent. Customer identity, shipping and STL data remain outside PostgreSQL.
CREATE TABLE IF NOT EXISTS salons (
 id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
 salon_code TEXT NOT NULL UNIQUE,
 name TEXT NOT NULL,
 location_label TEXT NOT NULL DEFAULT '',
 salon_share_cents INTEGER NOT NULL DEFAULT 0 CHECK (salon_share_cents >= 0),
 active BOOLEAN NOT NULL DEFAULT TRUE,
 created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
 updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
 CHECK (salon_code ~ '^[a-z0-9][a-z0-9_-]*$')
);
ALTER TABLE salons ADD COLUMN IF NOT EXISTS location_label TEXT NOT NULL DEFAULT '';
CREATE TABLE IF NOT EXISTS stylists (
 id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
 salon_id BIGINT NOT NULL REFERENCES salons(id) ON DELETE RESTRICT,
 stylist_code TEXT NOT NULL,
 display_name TEXT NOT NULL,
 stylist_credit_cents INTEGER NOT NULL DEFAULT 0 CHECK (stylist_credit_cents >= 0),
 active BOOLEAN NOT NULL DEFAULT TRUE,
 created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
 updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
 UNIQUE (salon_id, stylist_code), UNIQUE (id, salon_id),
 CHECK (stylist_code ~ '^[a-z0-9][a-z0-9_-]*$')
);
CREATE TABLE IF NOT EXISTS partner_orders (
 order_id TEXT PRIMARY KEY,
 stripe_checkout_session_id TEXT NOT NULL UNIQUE,
 stripe_event_id TEXT NOT NULL UNIQUE,
 salon_id BIGINT NOT NULL REFERENCES salons(id) ON DELETE RESTRICT,
 stylist_id BIGINT NOT NULL,
 amount_subtotal_cents INTEGER NOT NULL CHECK (amount_subtotal_cents >= 0),
 discount_cents INTEGER NOT NULL DEFAULT 0 CHECK (discount_cents >= 0),
 tax_cents INTEGER NOT NULL DEFAULT 0 CHECK (tax_cents >= 0),
 amount_total_cents INTEGER NOT NULL CHECK (amount_total_cents >= 0),
 partner_revenue_cents INTEGER NOT NULL CHECK (partner_revenue_cents >= 0),
 stylist_credit_cents INTEGER NOT NULL CHECK (stylist_credit_cents >= 0),
 salon_share_cents INTEGER NOT NULL CHECK (salon_share_cents >= 0),
 krezzcut_share_cents INTEGER NOT NULL,
 currency TEXT NOT NULL DEFAULT 'usd' CHECK (currency ~ '^[a-z]{3}$'),
 payment_status TEXT NOT NULL,
 livemode BOOLEAN NOT NULL,
 paid_at TIMESTAMPTZ NOT NULL,
 created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
 updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
 CONSTRAINT partner_orders_stylist_belongs_to_salon FOREIGN KEY (stylist_id, salon_id) REFERENCES stylists(id, salon_id) ON DELETE RESTRICT
);
CREATE TABLE IF NOT EXISTS salon_users (
 id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
 salon_id BIGINT NOT NULL REFERENCES salons(id) ON DELETE RESTRICT,
 email TEXT NOT NULL,
 password_hash TEXT NOT NULL,
 active BOOLEAN NOT NULL DEFAULT TRUE,
 failed_login_count INTEGER NOT NULL DEFAULT 0 CHECK (failed_login_count >= 0),
 locked_until TIMESTAMPTZ,
 last_login_at TIMESTAMPTZ,
 created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
 updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
ALTER TABLE salon_users ADD COLUMN IF NOT EXISTS can_manage_payouts BOOLEAN NOT NULL DEFAULT FALSE;
CREATE TABLE IF NOT EXISTS partner_payouts (
 id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
 payout_type TEXT NOT NULL CHECK (payout_type IN ('stylist_credit', 'salon_share')),
 salon_id BIGINT NOT NULL REFERENCES salons(id) ON DELETE RESTRICT,
 stylist_id BIGINT,
 amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
 currency TEXT NOT NULL DEFAULT 'usd' CHECK (currency ~ '^[a-z]{3}$'),
 paid_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
 created_by_user_id BIGINT NOT NULL REFERENCES salon_users(id) ON DELETE RESTRICT,
 created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
 UNIQUE (id, payout_type),
 CONSTRAINT partner_payouts_stylist_belongs_to_salon FOREIGN KEY (stylist_id, salon_id) REFERENCES stylists(id, salon_id) ON DELETE RESTRICT,
 CONSTRAINT partner_payouts_payee_matches_type CHECK ((payout_type = 'stylist_credit' AND stylist_id IS NOT NULL) OR (payout_type = 'salon_share' AND stylist_id IS NULL))
);
CREATE TABLE IF NOT EXISTS partner_payout_items (
 payout_id BIGINT NOT NULL,
 payout_type TEXT NOT NULL CHECK (payout_type IN ('stylist_credit', 'salon_share')),
 order_id TEXT NOT NULL REFERENCES partner_orders(order_id) ON DELETE RESTRICT,
 amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
 created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
 PRIMARY KEY (payout_id, order_id), UNIQUE (order_id, payout_type),
 CONSTRAINT partner_payout_items_matches_payout_type FOREIGN KEY (payout_id, payout_type) REFERENCES partner_payouts(id, payout_type) ON DELETE RESTRICT
);
CREATE INDEX IF NOT EXISTS partner_orders_salon_paid_at_idx ON partner_orders (salon_id, paid_at DESC);
CREATE INDEX IF NOT EXISTS partner_orders_stylist_paid_at_idx ON partner_orders (stylist_id, paid_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS salon_users_email_lower_uidx ON salon_users (LOWER(email));
CREATE INDEX IF NOT EXISTS salon_users_salon_id_idx ON salon_users (salon_id);
CREATE INDEX IF NOT EXISTS partner_payouts_stylist_paid_at_idx ON partner_payouts (stylist_id, paid_at DESC) WHERE payout_type = 'stylist_credit';
CREATE INDEX IF NOT EXISTS partner_payouts_salon_paid_at_idx ON partner_payouts (salon_id, paid_at DESC);
CREATE INDEX IF NOT EXISTS partner_payout_items_payout_id_idx ON partner_payout_items (payout_id);
CREATE TABLE IF NOT EXISTS salon_user_access (
 user_id BIGINT NOT NULL REFERENCES salon_users(id) ON DELETE CASCADE,
 salon_id BIGINT NOT NULL REFERENCES salons(id) ON DELETE RESTRICT,
 active BOOLEAN NOT NULL DEFAULT TRUE,
 created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
 updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
 PRIMARY KEY (user_id, salon_id)
);
CREATE INDEX IF NOT EXISTS salon_user_access_salon_id_idx ON salon_user_access (salon_id);
-- Preserve existing access and do not reactivate revoked access.
INSERT INTO salon_user_access (user_id, salon_id) SELECT id, salon_id FROM salon_users ON CONFLICT (user_id, salon_id) DO NOTHING;
INSERT INTO salons (salon_code, name, location_label, salon_share_cents) VALUES ('supercuts_orange_ct', 'Supercuts', 'Orange, CT', 500) ON CONFLICT (salon_code) DO NOTHING;
UPDATE salons SET location_label = 'Orange, CT', updated_at = NOW() WHERE salon_code = 'supercuts_orange_ct' AND COALESCE(location_label, '') = '';
INSERT INTO stylists (salon_id, stylist_code, display_name, stylist_credit_cents) SELECT id, 'rachel', 'Rachel', 2000 FROM salons WHERE salon_code = 'supercuts_orange_ct' ON CONFLICT (salon_id, stylist_code) DO NOTHING;
-- Krezzcut administrators only. Existing accounts remain denied by default.
ALTER TABLE salon_users ADD COLUMN IF NOT EXISTS can_manage_orders BOOLEAN NOT NULL DEFAULT FALSE;
