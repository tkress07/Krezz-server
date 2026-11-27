from __future__ import annotations

import os
import io
import uuid
import json
import time
import html
import re
import tempfile
import threading
import traceback
import hmac
import hashlib
import shutil
import secrets
from functools import lru_cache
from urllib.parse import urlencode
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
except Exception:
    ZoneInfo = None  # fallback to UTC day boundaries
from typing import Any, Dict, List, Optional, Tuple

import fcntl
import click
import qrcode
import requests
import stripe
from PIL import Image, ImageDraw, ImageFont
from reportlab.graphics import renderPDF
from reportlab.graphics.barcode import qr as reportlab_qr
from reportlab.graphics.shapes import Drawing
from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.lib.units import inch
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfgen import canvas as reportlab_canvas
from flask import (
    Flask,
    request,
    jsonify,
    send_file,
    abort,
    make_response,
    render_template,
    redirect,
    url_for,
    session,
)
from werkzeug.security import check_password_hash, generate_password_hash

try:
    import psycopg
except Exception:
    # Partner reporting is optional. The fulfillment server must still boot if
    # the PostgreSQL driver is unavailable for any reason.
    psycopg = None

APP_VERSION = "KrezzServer/2.6.2-stl-integrity"

app = Flask(__name__)

# ----------------------------
# Utils
# ----------------------------
def utc_iso() -> str:
    return datetime.utcnow().isoformat() + "Z"


def env_str(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


def env_bool(name: str, default: bool = False) -> bool:
    v = (os.getenv(name) or "").strip().lower()
    if not v:
        return default
    return v in ("1", "true", "yes", "y", "on")


def safe_int(x: Any, default: int = 0) -> int:
    try:
        return int(x)
    except Exception:
        return default


def mask_secret(s: str, keep: int = 4) -> str:
    if not s:
        return ""
    s = str(s)
    if len(s) <= keep * 2:
        return "*" * len(s)
    return f"{s[:keep]}…{s[-keep:]}"


def normalize_country_iso2(country_val: str) -> str:
    if not country_val:
        return "US"
    c = country_val.strip().lower()
    if c in ("us", "usa", "united states", "united states of america"):
        return "US"
    if len(country_val.strip()) == 2:
        return country_val.strip().upper()
    return "US"


def req_id() -> str:
    rid = request.headers.get("X-Request-Id") or request.headers.get("X-Request-ID")
    return (rid or str(uuid.uuid4()))[:64]

def stripe_to_dict(obj: Any) -> Any:
    """
    Convert StripeObject / ListObject into plain Python dict/list so .get() is safe.
    """
    try:
        if hasattr(obj, "to_dict_recursive"):
            return obj.to_dict_recursive()
    except Exception:
        pass
    return obj

def stripe_field(obj: Any, key: str, default=None):
    if obj is None:
        return default

    if isinstance(obj, dict):
        return obj.get(key, default)

    try:
        return obj[key]
    except Exception:
        pass

    try:
        return getattr(obj, key)
    except Exception:
        return default


# ----------------------------
# Config
# ----------------------------
@dataclass(frozen=True)
class Config:
    stripe_secret_key: str
    stripe_endpoint_secret: str

    public_base_url: str
    upload_dir: str
    order_data_path: str
    database_url: str
    partner_session_secret: str

    stripe_success_url_tmpl: str
    stripe_cancel_url_tmpl: str

    slant_enabled: bool
    slant_debug: bool
    slant_auto_submit: bool
    slant_require_live_stripe: bool

    slant_api_key: str
    slant_platform_id: str
    slant_base_url: str
    slant_files_endpoint: str
    slant_filaments_endpoint: str
    slant_orders_endpoint: str
    slant_timeout_sec: int

    slant_file_url_field: str
    slant_stl_route: str
    slant_send_bearer: bool

    # ✅ NEW: Slant webhook secret (for order.shipped verification)
    slant_webhook_secret: str

    require_stl_before_checkout: bool
    auto_submit_on_upload_if_paid: bool

    # ✅ NEW: Daily order cap + quota storage
    daily_order_cap: int
    quota_data_path: str
    quota_tz: str
    quota_reservation_ttl_sec: int
    quota_prune_days: int

    # Read-only monitoring endpoint
    monitor_api_key: str
    monitor_stuck_minutes: int
    monitor_lookback_hours: int

    # Protects all /debug/* administrative routes.
    admin_api_key: str


    @staticmethod
    def load() -> "Config":
        stripe_secret_key = env_str("STRIPE_SECRET_KEY")
        stripe_endpoint_secret = env_str("STRIPE_ENDPOINT_SECRET")
        if not stripe_secret_key or not stripe_endpoint_secret:
            raise ValueError("Missing STRIPE_SECRET_KEY and/or STRIPE_ENDPOINT_SECRET")

        public_base_url = env_str("PUBLIC_BASE_URL", "").rstrip("/")
        if not public_base_url:
            raise ValueError("Missing PUBLIC_BASE_URL (example: https://krezz-server.onrender.com)")

        upload_dir = env_str("UPLOAD_DIR", "/data/uploads")
        os.makedirs(upload_dir, exist_ok=True)

        order_data_path = env_str("ORDER_DATA_PATH", "/data/order_data.json")
        os.makedirs(os.path.dirname(order_data_path), exist_ok=True)

        # Optional, reporting-only PostgreSQL database. Checkout, JSON order
        # storage, and Slant fulfillment continue even when this is unset or
        # unavailable.
        database_url = env_str("DATABASE_URL")
        partner_session_secret = env_str("PARTNER_SESSION_SECRET")

        # ✅ NEW: Daily quota config (cap orders/day)
        daily_order_cap = safe_int(env_str("SLANT_DAILY_ORDER_CAP", "100"), 100)

        quota_data_path = env_str("DAILY_QUOTA_PATH", "/data/daily_quota.json")
        os.makedirs(os.path.dirname(quota_data_path), exist_ok=True)

        quota_tz = env_str("DAILY_QUOTA_TZ", "America/New_York")
        quota_reservation_ttl_sec = safe_int(env_str("DAILY_QUOTA_RESERVE_TTL_SEC", "86400"), 86400)  # 24h
        quota_prune_days = safe_int(env_str("DAILY_QUOTA_PRUNE_DAYS", "14"), 14)


        success_tmpl = env_str(
            "STRIPE_SUCCESS_URL",
            f"{public_base_url}/success?order_id={{ORDER_ID}}&session_id={{CHECKOUT_SESSION_ID}}",
        )
        cancel_tmpl = env_str(
            "STRIPE_CANCEL_URL",
            f"{public_base_url}/cancel?order_id={{ORDER_ID}}",
        )

        # Slant
        slant_api_key = env_str("SLANT_API_KEY")
        slant_platform_id = env_str("SLANT_PLATFORM_ID")

        slant_base_url = env_str("SLANT_BASE_URL", "https://slant3dapi.com/v2/api").rstrip("/")
        slant_files_endpoint = env_str("SLANT_FILES_ENDPOINT", f"{slant_base_url}/files")
        slant_filaments_endpoint = env_str("SLANT_FILAMENTS_ENDPOINT", f"{slant_base_url}/filaments")
        slant_orders_endpoint = env_str("SLANT_ORDERS_ENDPOINT", f"{slant_base_url}/orders")
        slant_timeout_sec = safe_int(env_str("SLANT_TIMEOUT_SEC", "240"), 240)

        slant_enabled = bool(slant_api_key)
        slant_debug = env_bool("SLANT_DEBUG", False)
        slant_auto_submit = env_bool("SLANT_AUTO_SUBMIT", False)
        slant_require_live_stripe = env_bool("SLANT_REQUIRE_LIVE_STRIPE", True)

        # ✅ Now actually honored everywhere we build file payloads
        slant_file_url_field = env_str("SLANT_FILE_URL_FIELD", "URL")

        # ✅ Recommendation: set SLANT_STL_ROUTE=full
        slant_stl_route = env_str("SLANT_STL_ROUTE", "full").lower()

        slant_send_bearer = env_bool("SLANT_SEND_BEARER", True)

        # ✅ NEW: Slant webhook secret for signature verification
        slant_webhook_secret = env_str("SLANT_WEBHOOK_SECRET")

        require_stl_before_checkout = env_bool("REQUIRE_STL_BEFORE_CHECKOUT", True)
        auto_submit_on_upload_if_paid = env_bool("AUTO_SUBMIT_ON_UPLOAD_IF_PAID", True)

        # Read-only monitoring. The endpoint stays disabled until MONITOR_API_KEY is set.
        monitor_api_key = env_str("MONITOR_API_KEY")
        monitor_stuck_minutes = safe_int(env_str("MONITOR_STUCK_MINUTES", "15"), 15)
        monitor_lookback_hours = safe_int(env_str("MONITOR_LOOKBACK_HOURS", "48"), 48)

        # Administrative routes are disabled unless this secret is configured.
        admin_api_key = env_str("ADMIN_API_KEY")

        cfg = Config(
            stripe_secret_key=stripe_secret_key,
            stripe_endpoint_secret=stripe_endpoint_secret,
            public_base_url=public_base_url,
            upload_dir=upload_dir,
            order_data_path=order_data_path,
            database_url=database_url,
            partner_session_secret=partner_session_secret,
            stripe_success_url_tmpl=success_tmpl,
            stripe_cancel_url_tmpl=cancel_tmpl,
            slant_enabled=slant_enabled,
            slant_debug=slant_debug,
            slant_auto_submit=slant_auto_submit,
            slant_require_live_stripe=slant_require_live_stripe,
            slant_api_key=slant_api_key,
            slant_platform_id=slant_platform_id,
            slant_base_url=slant_base_url,
            slant_files_endpoint=slant_files_endpoint,
            slant_filaments_endpoint=slant_filaments_endpoint,
            slant_orders_endpoint=slant_orders_endpoint,
            slant_timeout_sec=slant_timeout_sec,
            slant_file_url_field=slant_file_url_field,
            slant_stl_route=slant_stl_route,
            slant_send_bearer=slant_send_bearer,
            slant_webhook_secret=slant_webhook_secret,
            require_stl_before_checkout=require_stl_before_checkout,
            auto_submit_on_upload_if_paid=auto_submit_on_upload_if_paid,
            daily_order_cap=daily_order_cap,
            quota_data_path=quota_data_path,
            quota_tz=quota_tz,
            quota_reservation_ttl_sec=quota_reservation_ttl_sec,
            quota_prune_days=quota_prune_days,
            monitor_api_key=monitor_api_key,
            monitor_stuck_minutes=monitor_stuck_minutes,
            monitor_lookback_hours=monitor_lookback_hours,
            admin_api_key=admin_api_key,

        )

        print("✅ Boot config:")
        print("   PUBLIC_BASE_URL:", cfg.public_base_url)
        print("   UPLOAD_DIR:", cfg.upload_dir)
        print("   ORDER_DATA_PATH:", cfg.order_data_path)
        print("   PARTNER_DATABASE_CONFIGURED:", bool(cfg.database_url))
        print("   PARTNER_DASHBOARD_CONFIGURED:", bool(cfg.partner_session_secret))
        print("   STRIPE_SUCCESS_URL:", cfg.stripe_success_url_tmpl)
        print("   STRIPE_CANCEL_URL:", cfg.stripe_cancel_url_tmpl)
        print("   SLANT_ENABLED:", cfg.slant_enabled)
        print("   SLANT_AUTO_SUBMIT:", cfg.slant_auto_submit)
        print("   SLANT_REQUIRE_LIVE_STRIPE:", cfg.slant_require_live_stripe)
        print("   SLANT_BASE_URL:", cfg.slant_base_url)
        print("   SLANT_FILES_ENDPOINT:", cfg.slant_files_endpoint)
        print("   SLANT_FILAMENTS_ENDPOINT:", cfg.slant_filaments_endpoint)
        print("   SLANT_ORDERS_ENDPOINT:", cfg.slant_orders_endpoint)
        print("   SLANT_TIMEOUT_SEC:", cfg.slant_timeout_sec)
        print("   SLANT_FILE_URL_FIELD:", cfg.slant_file_url_field)
        print("   SLANT_STL_ROUTE:", cfg.slant_stl_route)
        print("   SLANT_SEND_BEARER:", cfg.slant_send_bearer)
        print("   REQUIRE_STL_BEFORE_CHECKOUT:", cfg.require_stl_before_checkout)
        print("   AUTO_SUBMIT_ON_UPLOAD_IF_PAID:", cfg.auto_submit_on_upload_if_paid)
        print("   SLANT_API_KEY:", mask_secret(cfg.slant_api_key))
        print("   SLANT_PLATFORM_ID:", mask_secret(cfg.slant_platform_id))
        print("   SLANT_WEBHOOK_SECRET:", mask_secret(cfg.slant_webhook_secret))
        print("   SLANT_DAILY_ORDER_CAP:", cfg.daily_order_cap)
        print("   DAILY_QUOTA_PATH:", cfg.quota_data_path)
        print("   DAILY_QUOTA_TZ:", cfg.quota_tz)
        print("   MONITOR_CONFIGURED:", bool(cfg.monitor_api_key))
        print("   MONITOR_STUCK_MINUTES:", cfg.monitor_stuck_minutes)
        print("   MONITOR_LOOKBACK_HOURS:", cfg.monitor_lookback_hours)
        print("   ADMIN_CONFIGURED:", bool(cfg.admin_api_key))

        return cfg


CFG = Config.load()
stripe.api_key = CFG.stripe_secret_key

# The random fallback keeps Flask's session machinery safe if the dashboard
# secret has not been configured, but dashboard routes remain disabled until
# PARTNER_SESSION_SECRET is explicitly set.
app.config.update(
    SECRET_KEY=CFG.partner_session_secret or secrets.token_hex(32),
    SESSION_COOKIE_NAME="krezz_partner_session",
    SESSION_COOKIE_SECURE=True,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
)

HTTP = requests.Session()
HTTP.headers.update({"User-Agent": APP_VERSION})


def build_success_url(order_id: str) -> str:
    return CFG.stripe_success_url_tmpl.replace("{ORDER_ID}", order_id)


def build_cancel_url(order_id: str) -> str:
    return CFG.stripe_cancel_url_tmpl.replace("{ORDER_ID}", order_id)


def stl_path_for(job_id: str) -> str:
    return os.path.join(CFG.upload_dir, f"{job_id}.stl")


class STLValidationError(ValueError):
    """The file is not a structurally complete binary STL."""


def _valid_stl_job_id(job_id: str) -> bool:
    # UUIDs and existing short job IDs are supported; never accept paths.
    return bool(re.fullmatch(r"[A-Za-z0-9_-]{1,200}", job_id or ""))


def _validate_binary_stl(stream, *, repair_extra_cr: bool = False) -> Dict[str, Any]:
    """Validate binary framing; not a manifold/printability test.

    Only a newly staged upload may be repaired. Never strip bytes from a
    complete STL, and never guess at missing or otherwise malformed data.
    """
    stream.seek(0)
    header = stream.read(84)
    if len(header) != 84:
        raise STLValidationError("Incomplete binary STL header")
    triangles = int.from_bytes(header[80:84], "little")
    if triangles == 0:
        raise STLValidationError("Binary STL contains zero triangles")
    expected = 84 + 50 * triangles
    stream.seek(0, os.SEEK_END)
    size = stream.tell()
    repaired = False
    if repair_extra_cr and size == expected + 1:
        stream.seek(expected)
        if stream.read(1) == b"\r":
            stream.truncate(expected)
            stream.flush()
            stream.seek(0, os.SEEK_END)
            size = stream.tell()
            repaired = True
    if size != expected:
        raise STLValidationError(
            f"Binary STL size mismatch: expected={expected} actual={size}"
        )
    stream.seek(0)
    return {"size_bytes": size, "triangles": triangles, "repaired_extra_cr": repaired}


def _save_validated_stl(file, job_id: str) -> Dict[str, Any]:
    """Stage, validate, and atomically publish a complete upload."""
    if not _valid_stl_job_id(job_id):
        raise STLValidationError("Invalid STL job_id")
    fd, tmp_path = tempfile.mkstemp(prefix=".stl-upload-", suffix=".tmp", dir=CFG.upload_dir)
    try:
        with os.fdopen(fd, "w+b") as tmp:
            file.save(tmp)
            tmp.flush()
            info = _validate_binary_stl(tmp, repair_extra_cr=True)
            os.fsync(tmp.fileno())
        os.replace(tmp_path, stl_path_for(job_id))
        return info
    finally:
        # A rejected upload must not overwrite an existing valid file.
        try:
            os.unlink(tmp_path)
        except FileNotFoundError:
            pass


def stl_exists(job_id: str) -> bool:
    """True only for an existing, structurally valid binary STL."""
    if not _valid_stl_job_id(job_id):
        return False
    try:
        with open(stl_path_for(job_id), "rb") as stream:
            _validate_binary_stl(stream)
        return True
    except (OSError, STLValidationError):
        return False


# ----------------------------
# Partner reporting (PostgreSQL, best effort only)
# ----------------------------
class PartnerReportingStore:
    """
    Reporting-only PostgreSQL writer.

    This class never owns fulfillment state. The JSON OrderStore below remains
    the source of truth for checkout, uploads, Slant, shipping, and recovery.
    """

    def __init__(self, database_url: str, schema_path: str):
        self.database_url = (database_url or "").strip()
        self.schema_path = schema_path
        self._schema_ready = False
        self._schema_lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return bool(self.database_url and psycopg is not None)

    def _connect(self):
        if not self.enabled:
            raise RuntimeError("Partner PostgreSQL reporting is not configured")
        return psycopg.connect(
            self.database_url,
            connect_timeout=3,
            options="-c statement_timeout=5000",
        )

    def ensure_schema(self) -> bool:
        if self._schema_ready:
            return True
        if not self.enabled:
            return False

        with self._schema_lock:
            if self._schema_ready:
                return True

            with open(self.schema_path, "r", encoding="utf-8") as schema_file:
                schema_sql = schema_file.read()

            statements = [
                statement.strip()
                for statement in schema_sql.split(";")
                if statement.strip()
            ]

            with self._connect() as conn:
                with conn.cursor() as cur:
                    for statement in statements:
                        cur.execute(statement)

            self._schema_ready = True
            print("✅ Partner PostgreSQL schema ready")
            return True

    def initialize_best_effort(self) -> None:
        if not self.database_url:
            print("🟡 Partner PostgreSQL reporting disabled: DATABASE_URL is not set")
            return
        if psycopg is None:
            print("🟡 Partner PostgreSQL reporting disabled: psycopg is unavailable")
            return

        try:
            self.ensure_schema()
        except Exception as exc:
            # A database problem must never prevent the fulfillment app from
            # starting. A later paid order will try initialization again.
            print(f"🟠 Partner PostgreSQL initialization skipped: {exc}")

    def upsert_paid_order(
        self,
        *,
        order_id: str,
        stripe_session_id: str,
        stripe_event_id: str,
        salon_code: str,
        stylist_code: str,
        amount_subtotal_cents: int,
        discount_cents: int,
        tax_cents: int,
        amount_total_cents: int,
        currency: str,
        payment_status: str,
        livemode: bool,
        paid_at: str,
    ) -> None:
        if not self.ensure_schema():
            raise RuntimeError("Partner PostgreSQL reporting is unavailable")

        order_id = (order_id or "").strip()
        stripe_session_id = (stripe_session_id or "").strip()
        stripe_event_id = (stripe_event_id or "").strip()
        salon_code = (salon_code or "").strip()
        stylist_code = (stylist_code or "").strip()

        if not all(
            (
                order_id,
                stripe_session_id,
                stripe_event_id,
                salon_code,
                stylist_code,
            )
        ):
            raise ValueError("Incomplete partner attribution data")

        amount_subtotal_cents = max(0, int(amount_subtotal_cents or 0))
        discount_cents = max(0, int(discount_cents or 0))
        tax_cents = max(0, int(tax_cents or 0))
        amount_total_cents = max(0, int(amount_total_cents or 0))
        partner_revenue_cents = max(
            0,
            amount_subtotal_cents - discount_cents,
        )

        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT
                        s.id,
                        st.id,
                        s.salon_share_cents,
                        st.stylist_credit_cents
                    FROM salons AS s
                    JOIN stylists AS st
                      ON st.salon_id = s.id
                    WHERE s.salon_code = %s
                      AND st.stylist_code = %s
                      AND s.active = TRUE
                      AND st.active = TRUE
                    """,
                    (salon_code, stylist_code),
                )
                partner = cur.fetchone()

                if partner is None:
                    raise LookupError(
                        "No active salon/stylist record matches "
                        f"{salon_code}/{stylist_code}"
                    )

                salon_db_id = int(partner[0])
                stylist_db_id = int(partner[1])
                salon_share_cents = int(partner[2] or 0)
                stylist_credit_cents = int(partner[3] or 0)
                krezzcut_share_cents = (
                    partner_revenue_cents
                    - salon_share_cents
                    - stylist_credit_cents
                )

                cur.execute(
                    """
                    INSERT INTO partner_orders (
                        order_id,
                        stripe_checkout_session_id,
                        stripe_event_id,
                        salon_id,
                        stylist_id,
                        amount_subtotal_cents,
                        discount_cents,
                        tax_cents,
                        amount_total_cents,
                        partner_revenue_cents,
                        stylist_credit_cents,
                        salon_share_cents,
                        krezzcut_share_cents,
                        currency,
                        payment_status,
                        livemode,
                        paid_at
                    )
                    VALUES (
                        %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s,
                        %s, %s
                    )
                    ON CONFLICT (order_id) DO UPDATE SET
                        stripe_event_id = EXCLUDED.stripe_event_id,
                        amount_subtotal_cents = EXCLUDED.amount_subtotal_cents,
                        discount_cents = EXCLUDED.discount_cents,
                        tax_cents = EXCLUDED.tax_cents,
                        amount_total_cents = EXCLUDED.amount_total_cents,
                        partner_revenue_cents = EXCLUDED.partner_revenue_cents,
                        currency = EXCLUDED.currency,
                        payment_status = EXCLUDED.payment_status,
                        livemode = EXCLUDED.livemode,
                        updated_at = NOW()
                    """,
                    (
                        order_id,
                        stripe_session_id,
                        stripe_event_id,
                        salon_db_id,
                        stylist_db_id,
                        amount_subtotal_cents,
                        discount_cents,
                        tax_cents,
                        amount_total_cents,
                        partner_revenue_cents,
                        stylist_credit_cents,
                        salon_share_cents,
                        krezzcut_share_cents,
                        (currency or "usd").strip().lower(),
                        (payment_status or "unknown").strip(),
                        bool(livemode),
                        paid_at,
                    ),
                )

        print(
            f"✅ Partner reporting saved: order_id={order_id} "
            f"salon={salon_code} stylist={stylist_code}"
        )


# ----------------------------
# Order storage (file + lock)
# ----------------------------
class OrderStore:
    def __init__(self, path: str):
        self.path = path
        self.lock_path = path + ".lock"
        os.makedirs(os.path.dirname(path), exist_ok=True)

    def _lock(self):
        lf = open(self.lock_path, "w")
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        return lf

    def _read_unlocked(self) -> Dict[str, Any]:
        if not os.path.exists(self.path):
            return {}
        with open(self.path, "r") as f:
            raw = f.read().strip()
            return json.loads(raw) if raw else {}

    def _write_unlocked(self, data: Dict[str, Any]) -> None:
        dirpath = os.path.dirname(self.path)
        os.makedirs(dirpath, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(prefix="order_data_", suffix=".json", dir=dirpath)
        try:
            with os.fdopen(fd, "w") as tmp:
                json.dump(data, tmp)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp_path, self.path)
        finally:
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except Exception:
                pass

    def count(self) -> int:
        lf = self._lock()
        try:
            data = self._read_unlocked()
            return len(data)
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
            lf.close()

    def all_orders(self) -> Dict[str, Dict[str, Any]]:
        """Return a snapshot of all saved orders for recovery checks."""
        lf = self._lock()
        try:
            data = self._read_unlocked() or {}
            return {
                str(order_id): dict(order)
                for order_id, order in data.items()
                if isinstance(order, dict)
            }
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
            lf.close()

    def get(self, order_id: str) -> Optional[Dict[str, Any]]:
        lf = self._lock()
        try:
            data = self._read_unlocked()
            obj = data.get(order_id)
            return dict(obj) if isinstance(obj, dict) else None
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
            lf.close()

    def upsert(self, order_id: str, order_obj: Dict[str, Any]) -> None:
        lf = self._lock()
        try:
            data = self._read_unlocked()
            data[order_id] = order_obj
            self._write_unlocked(data)
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
            lf.close()

    def update(self, order_id: str, fn) -> Tuple[Dict[str, Any], bool]:
        lf = self._lock()
        try:
            data = self._read_unlocked()
            order = data.get(order_id)
            if not isinstance(order, dict):
                order = {"items": [], "shipping": {}, "status": "created", "created_at": utc_iso()}

            new_order, changed = fn(dict(order))
            data[order_id] = new_order
            if changed:
                self._write_unlocked(data)
            return new_order, changed
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
            lf.close()

    # ✅ NEW: Find internal order_id by Slant public order id (SLANT_...).
    def find_by_slant_public_order_id(self, public_id: str) -> Optional[str]:
        public_id = (public_id or "").strip()
        if not public_id:
            return None

        lf = self._lock()
        try:
            data = self._read_unlocked() or {}
            for oid, obj in data.items():
                if not isinstance(obj, dict):
                    continue

                sl = obj.get("slant") or {}
                if str(sl.get("publicOrderId") or "").strip() == public_id:
                    return oid

                ful = obj.get("fulfillment") or {}
                if str(ful.get("slant_public_id") or "").strip() == public_id:
                    return oid

            return None
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
            lf.close()

class DailyQuotaStore:
    """Atomic per-day limit on physical molds, across Gunicorn workers.

    Keep the existing JSON format. Old paid/reserved entries without a units
    field count as one mold, so deploys do not reset or erase quota history.

    Safety: an existing Stripe Checkout Session can still be payable even
    after the customer visits /cancel. Reservations are released only after
    Stripe confirms session expiration, or checkout creation fails. We never
    silently free a session just because the local TTL elapsed; delayed Stripe
    webhooks must not cause a charged order to exceed the daily cap.
    """

    def __init__(self, path: str, daily_cap: int, tz_name: str, reservation_ttl_sec: int, prune_days: int):
        self.path = path
        self.lock_path = path + ".lock"
        self.daily_cap = int(daily_cap or 0) if daily_cap else 0
        self.tz_name = (tz_name or "").strip() or "UTC"
        self.reservation_ttl_sec = int(reservation_ttl_sec or 86400)
        self.prune_days = int(prune_days or 14)
        os.makedirs(os.path.dirname(path), exist_ok=True)

    def _lock(self):
        lf = open(self.lock_path, "w")
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        return lf

    def _read_unlocked(self) -> Dict[str, Any]:
        if not os.path.exists(self.path):
            return {}
        with open(self.path, "r") as f:
            raw = f.read().strip()
            return json.loads(raw) if raw else {}

    def _write_unlocked(self, data: Dict[str, Any]) -> None:
        dirpath = os.path.dirname(self.path)
        os.makedirs(dirpath, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(prefix="quota_", suffix=".json", dir=dirpath)
        try:
            with os.fdopen(fd, "w") as tmp:
                json.dump(data, tmp)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp_path, self.path)
        finally:
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except Exception:
                pass

    @staticmethod
    def _entry_units(entry: Any) -> int:
        # Legacy entries have no units field; they represented one checkout.
        if not isinstance(entry, dict):
            return 1
        return max(0, safe_int(entry.get("units", 1), 1))

    @classmethod
    def _count_units(cls, records: Dict[str, Any]) -> int:
        return sum(cls._entry_units(entry) for entry in records.values())

    def _now_local(self) -> datetime:
        if ZoneInfo is None:
            return datetime.utcnow()
        try:
            return datetime.now(ZoneInfo(self.tz_name))
        except Exception:
            return datetime.utcnow()

    def day_key(self) -> str:
        return self._now_local().strftime("%Y-%m-%d")

    def next_reset_iso(self) -> str:
        now = self._now_local()
        nxt = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
        return nxt.isoformat()

    def _ensure_day_obj(self, data: Dict[str, Any], day: str) -> Dict[str, Any]:
        obj = data.get(day)
        if not isinstance(obj, dict):
            obj = {}
        obj.setdefault("cap", int(self.daily_cap))
        obj.setdefault("paid_orders", {})
        obj.setdefault("reservations", {})
        obj["cap"] = int(self.daily_cap)
        data[day] = obj
        return obj

    def _cleanup_unlocked(self, data: Dict[str, Any], today_key: str) -> None:
        # Prune old day buckets only. Do NOT expire active Stripe reservations
        # based on time alone: a Stripe completion webhook can be delayed.
        # checkout.session.expired explicitly releases a reservation instead.
        try:
            today = datetime.strptime(today_key, "%Y-%m-%d").date()
        except Exception:
            return
        keep_after = today - timedelta(days=max(self.prune_days, 1))
        for day in list(data.keys()):
            try:
                d = datetime.strptime(day, "%Y-%m-%d").date()
            except Exception:
                continue
            if d < keep_after:
                data.pop(day, None)

    def _info(self, day: str, cap: int, paid: dict, resv: dict) -> Dict[str, Any]:
        paid_units = self._count_units(paid)
        reserved_units = self._count_units(resv)
        return {
            "day": day,
            "cap": cap,
            "paid_count": paid_units,
            "reserved_count": reserved_units,
            "paid_order_count": len(paid),
            "reserved_order_count": len(resv),
            "remaining_effective": max(0, cap - paid_units - reserved_units) if cap > 0 else None,
            "next_reset": self.next_reset_iso(),
        }

    def stats(self, day: Optional[str] = None) -> Dict[str, Any]:
        day = (day or "").strip() or self.day_key()
        lf = self._lock()
        try:
            data = self._read_unlocked() or {}
            self._cleanup_unlocked(data, day)
            obj = self._ensure_day_obj(data, day)
            paid = obj.get("paid_orders") if isinstance(obj.get("paid_orders"), dict) else {}
            resv = obj.get("reservations") if isinstance(obj.get("reservations"), dict) else {}
            return self._info(day, int(obj.get("cap") or self.daily_cap), paid, resv)
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
            lf.close()

    def reserve(self, order_id: str, day: Optional[str] = None, units: int = 1) -> Tuple[bool, Dict[str, Any]]:
        """Reserve *units* physical molds, atomically; retry is idempotent."""
        order_id = (order_id or "").strip()
        if not order_id:
            return False, {"status": "missing_order_id"}
        units = safe_int(units, -1)
        if units < 0:
            return False, {"status": "invalid_units"}
        day = (day or "").strip() or self.day_key()
        lf = self._lock()
        try:
            data = self._read_unlocked() or {}
            self._cleanup_unlocked(data, day)
            obj = self._ensure_day_obj(data, day)
            cap = int(obj.get("cap") or self.daily_cap)
            paid = obj.get("paid_orders") if isinstance(obj.get("paid_orders"), dict) else {}
            resv = obj.get("reservations") if isinstance(obj.get("reservations"), dict) else {}

            if order_id in paid:
                return False, {**self._info(day, cap, paid, resv), "status": "already_paid"}
            if order_id in resv:
                if self._entry_units(resv[order_id]) != units:
                    return False, {**self._info(day, cap, paid, resv), "status": "order_quantity_changed"}
                return True, {"day": day, "cap": cap, "units": units, "created": False, "status": "already_reserved"}

            info = self._info(day, cap, paid, resv)
            if cap > 0 and info["paid_count"] + info["reserved_count"] + units > cap:
                return False, {**info, "requested_units": units, "status": "cap_reached"}

            exp = int(time.time()) + int(self.reservation_ttl_sec or 86400)
            resv[order_id] = {"units": units, "reserved_at": utc_iso(), "expires_at": exp}
            obj["reservations"] = resv
            obj["paid_orders"] = paid
            data[day] = obj
            self._write_unlocked(data)
            return True, {"day": day, "cap": cap, "units": units, "created": True, "status": "reserved", "expires_at": exp}
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
            lf.close()

    def attach_session(self, order_id: str, session_id: str, expires_at: Optional[int] = None, day: Optional[str] = None) -> None:
        """Attach Stripe session ID to the existing reservation."""
        order_id = (order_id or "").strip()
        if not order_id:
            return
        day = (day or "").strip() or self.day_key()
        lf = self._lock()
        try:
            data = self._read_unlocked() or {}
            self._cleanup_unlocked(data, day)
            obj = self._ensure_day_obj(data, day)
            resv = obj.get("reservations") if isinstance(obj.get("reservations"), dict) else {}
            r = resv.get(order_id)
            if not isinstance(r, dict):
                return
            if session_id:
                r["stripe_session_id"] = session_id
            if expires_at is not None:
                try:
                    r["expires_at"] = int(expires_at)
                except Exception:
                    pass
            resv[order_id] = r
            obj["reservations"] = resv
            data[day] = obj
            self._write_unlocked(data)
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
            lf.close()

    def release_reservation(self, order_id: str, session_id: str = "") -> bool:
        """Release only a matching session reservation after Stripe expiry."""
        order_id = (order_id or "").strip()
        session_id = (session_id or "").strip()
        if not order_id:
            return False
        lf = self._lock()
        try:
            data = self._read_unlocked() or {}
            changed = False
            for day, obj in list(data.items()):
                if not isinstance(obj, dict):
                    continue
                resv = obj.get("reservations")
                if not isinstance(resv, dict):
                    continue
                reservation = resv.get(order_id)
                if reservation is None:
                    continue
                associated = str(reservation.get("stripe_session_id") or "").strip() if isinstance(reservation, dict) else ""
                if session_id and associated and session_id != associated:
                    continue
                resv.pop(order_id, None)
                obj["reservations"] = resv
                data[day] = obj
                changed = True
            if changed:
                self._write_unlocked(data)
            return changed
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
            lf.close()

    def mark_paid(self, order_id: str, session_id: str = "", day: Optional[str] = None, units: int = 1) -> Tuple[bool, Dict[str, Any]]:
        """Convert a reservation to paid without stealing another order's slots."""
        order_id = (order_id or "").strip()
        if not order_id:
            return False, {"status": "missing_order_id"}
        units = safe_int(units, -1)
        if units < 0:
            return False, {"status": "invalid_units"}
        day = (day or "").strip() or self.day_key()
        lf = self._lock()
        try:
            data = self._read_unlocked() or {}
            self._cleanup_unlocked(data, day)
            obj = self._ensure_day_obj(data, day)
            cap = int(obj.get("cap") or self.daily_cap)
            paid = obj.get("paid_orders") if isinstance(obj.get("paid_orders"), dict) else {}
            resv = obj.get("reservations") if isinstance(obj.get("reservations"), dict) else {}

            if order_id in paid:
                return True, {"day": day, "cap": cap, "status": "already_paid"}

            previous = self._entry_units(resv[order_id]) if order_id in resv else 0
            other_units = self._count_units(paid) + self._count_units(resv) - previous
            if cap > 0 and other_units + units > cap:
                return False, {**self._info(day, cap, paid, resv), "requested_units": units, "status": "paid_cap_reached"}

            resv.pop(order_id, None)
            paid[order_id] = {"units": units, "paid_at": utc_iso(), "stripe_session_id": (session_id or "").strip()}
            obj["paid_orders"] = paid
            obj["reservations"] = resv
            data[day] = obj
            self._write_unlocked(data)
            return True, {**self._info(day, cap, paid, resv), "status": "paid_recorded"}
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
            lf.close()


STORE = OrderStore(CFG.order_data_path)

QUOTA = DailyQuotaStore(
    path=CFG.quota_data_path,
    daily_cap=CFG.daily_order_cap,
    tz_name=CFG.quota_tz,
    reservation_ttl_sec=CFG.quota_reservation_ttl_sec,
    prune_days=CFG.quota_prune_days,
)

PARTNER_REPORTING = PartnerReportingStore(
    database_url=CFG.database_url,
    schema_path=os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "schema.sql",
    ),
)
PARTNER_REPORTING.initialize_best_effort()


# ----------------------------
# Slant client
# ----------------------------
class SlantError(RuntimeError):
    def __init__(self, status: int, body: str, where: str, headers: Optional[Dict[str, str]] = None):
        mini = {}
        if headers:
            for k in ("content-type", "x-request-id", "cf-ray", "date"):
                for hk, hv in headers.items():
                    if hk.lower() == k:
                        mini[hk] = hv
        super().__init__(f"{where}: status={status} headers={mini} body={(body or '')[:1600]}")
        self.status = status
        self.body = body
        self.where = where


def slant_headers(extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """Build Slant API headers using the documented Bearer token."""
    h: Dict[str, str] = {"Accept": "application/json"}

    api_key = (CFG.slant_api_key or "").strip()
    if api_key and CFG.slant_send_bearer:
        h["Authorization"] = f"Bearer {api_key}"

    if extra:
        h.update(extra)
    return h


def slant_timeout() -> Tuple[int, int]:
    return (10, CFG.slant_timeout_sec)


def _safe_json(r: requests.Response) -> Dict[str, Any]:
    try:
        return r.json() if (r.text or "").strip() else {}
    except Exception:
        return {"_raw": (r.text or "")[:4000]}


def _slant_log(where: str, obj: Dict[str, Any]) -> None:
    if CFG.slant_debug:
        print(f"🧪 {where} {json.dumps(obj, ensure_ascii=False, default=str)[:4000]}")


def parse_slant_file_public_id(payload: dict) -> str:
    data_obj = payload.get("data") if isinstance(payload, dict) else None
    candidates = []
    if isinstance(data_obj, dict):
        candidates += [data_obj.get("publicFileServiceId"), data_obj.get("publicId"), data_obj.get("id")]
    if isinstance(payload, dict):
        candidates += [payload.get("publicFileServiceId"), payload.get("publicId"), payload.get("id")]
    for c in candidates:
        if c:
            return str(c)
    raise RuntimeError(f"Slant response missing file id: {str(payload)[:1200]}")


def stl_probe_head(url: str) -> Dict[str, Any]:
    out: Dict[str, Any] = {"url": url}
    try:
        hr = HTTP.head(url, timeout=(10, 45), allow_redirects=True)
        out.update(
            {
                "head_status": hr.status_code,
                "head_len": hr.headers.get("Content-Length"),
                "head_type": hr.headers.get("Content-Type"),
                "head_ranges": hr.headers.get("Accept-Ranges"),
            }
        )
    except Exception as e:
        out["head_error"] = str(e)
    return out


# ----------------------------
# Slant filaments (cache + robust parsing)
# ----------------------------
_FILAMENT_CACHE: Dict[str, Any] = {"ts": 0.0, "data": None}
_FILAMENT_CACHE_TTL_SEC: int = safe_int(env_str("SLANT_FILAMENTS_CACHE_TTL_SEC", "600"), 600)


def _extract_list_from_slant_payload(payload: Any) -> List[Dict[str, Any]]:
    if isinstance(payload, dict):
        data = payload.get("data", payload)
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            for key in ("filaments", "items", "results", "data"):
                v = data.get(key)
                if isinstance(v, list):
                    return v
    if isinstance(payload, list):
        return payload
    return []


def _extract_filament_id(f: Dict[str, Any]) -> Optional[str]:
    for k in ("filamentId", "id", "publicId", "publicFilamentId", "uuid"):
        v = f.get(k)
        if v:
            return str(v)
    return None


def _filament_available(f: Dict[str, Any]) -> bool:
    v = f.get("available", None)
    if v is None:
        v = f.get("isAvailable", None)
    if v is None:
        return True
    return bool(v)


def _filament_name(f: Dict[str, Any]) -> str:
    for k in ("name", "displayName", "title"):
        v = f.get(k)
        if v:
            return str(v)
    prof = f.get("profile")
    if isinstance(prof, dict) and prof.get("name"):
        return str(prof.get("name"))
    return ""


def _filament_profile(f: Dict[str, Any]) -> str:
    p = f.get("profile") or f.get("material") or f.get("type") or f.get("materialProfile")
    if isinstance(p, dict):
        return str(p.get("name") or p.get("profile") or p.get("type") or "")
    return str(p or "")


def _filament_color(f: Dict[str, Any]) -> str:
    return str(f.get("color") or f.get("colour") or "")


def slant_get_filaments() -> List[Dict[str, Any]]:
    endpoint = (CFG.slant_filaments_endpoint or "").strip()
    if not endpoint:
        endpoint = f"{CFG.slant_base_url.rstrip('/')}/filaments"

    r = HTTP.get(
        endpoint,
        headers=slant_headers({"Content-Type": "application/json"}),
        timeout=slant_timeout(),
    )

    _slant_log(
        "SLANT_HTTP GET /filaments",
        {
            "endpoint": endpoint,
            "status": r.status_code,
            "headers": {k: v for k, v in r.headers.items()},
            "body_snippet": (r.text or "")[:1400],
        },
    )

    if r.status_code >= 400:
        raise SlantError(r.status_code, r.text, "Slant GET /filaments", headers=dict(r.headers))

    payload = _safe_json(r)
    items = _extract_list_from_slant_payload(payload)
    if not items:
        raise RuntimeError(f"Slant filaments response not a list: {str(payload)[:1200]}")
    return items


def slant_get_filaments_cached(force: bool = False) -> List[Dict[str, Any]]:
    now = time.time()
    if (
        not force
        and _FILAMENT_CACHE["data"] is not None
        and (now - float(_FILAMENT_CACHE["ts"] or 0.0)) < _FILAMENT_CACHE_TTL_SEC
    ):
        return _FILAMENT_CACHE["data"]

    data = slant_get_filaments()
    _FILAMENT_CACHE["ts"] = now
    _FILAMENT_CACHE["data"] = data
    return data


# ----------------------------
# Slant files upload (presigned direct upload)
# ----------------------------
def _slant_file_endpoint(suffix: str = "") -> str:
    base = (CFG.slant_files_endpoint or f"{CFG.slant_base_url.rstrip('/')}/files").rstrip("/")
    return f"{base}/{suffix.lstrip('/')}" if suffix else base


def _slant_get_file_record(public_file_service_id: str) -> Optional[Dict[str, Any]]:
    """
    Best-effort lookup used to recover from a confirmation timeout/500 when
    Slant may actually have finished processing the file.
    """
    public_file_service_id = (public_file_service_id or "").strip()
    if not public_file_service_id:
        return None

    endpoint = _slant_file_endpoint(public_file_service_id)
    try:
        r = HTTP.get(
            endpoint,
            headers=slant_headers({"Content-Type": "application/json"}),
            timeout=slant_timeout(),
        )
    except Exception as exc:
        print(
            f"⚠️ Slant file verification request failed: "
            f"publicFileServiceId={public_file_service_id} error={exc}"
        )
        return None

    print(
        "🧪 SLANT_HTTP",
        json.dumps(
            {
                "where": "GET /files/{publicFileServiceId}",
                "status": r.status_code,
                "publicFileServiceId": public_file_service_id,
                "body_snippet": (r.text or "")[:800] if r.status_code >= 400 else "",
            },
            ensure_ascii=False,
        ),
    )

    if r.status_code >= 400:
        return None

    payload = _safe_json(r)
    try:
        found_id = parse_slant_file_public_id(payload)
    except Exception:
        return None

    if found_id != public_file_service_id:
        return None
    return payload


def slant_upload_stl(job_id: str, owner_id: str = "") -> str:
    """
    Upload an STL using Slant's documented presigned direct-upload flow:
      1) POST /files/direct-upload
      2) PUT raw STL bytes to the returned presigned S3 URL
      3) POST /files/confirm-upload with the full filePlaceholder object

    This replaces the failing URL-import POST /files flow.
    """
    pid = (CFG.slant_platform_id or "").strip()
    if not pid:
        raise RuntimeError("SLANT_PLATFORM_ID is missing/blank at runtime.")

    if not _valid_stl_job_id(job_id):
        raise STLValidationError("Invalid STL job_id")
    local_path = stl_path_for(job_id)
    # Check before creating any Slant upload placeholder.
    with open(local_path, "rb") as stl_file:
        size_bytes = _validate_binary_stl(stl_file)["size_bytes"]

    owner_value = (owner_id or job_id).strip()
    request_payload = {
        "name": f"{job_id}.stl",
        "platformId": pid,
        "ownerId": owner_value,
    }

    direct_endpoint = _slant_file_endpoint("direct-upload")
    confirm_endpoint = _slant_file_endpoint("confirm-upload")

    print(
        "➡️ Slant direct upload slot request",
        json.dumps(
            {
                "job_id": job_id,
                "ownerId": owner_value,
                "size_bytes": size_bytes,
                "endpoint": direct_endpoint,
            },
            ensure_ascii=False,
        ),
    )

    r = HTTP.post(
        direct_endpoint,
        headers=slant_headers({"Content-Type": "application/json"}),
        json=request_payload,
        timeout=slant_timeout(),
    )

    if r.status_code >= 400:
        raise SlantError(
            r.status_code,
            r.text,
            "Slant POST /files/direct-upload",
            headers=dict(r.headers),
        )

    direct_resp = _safe_json(r)
    data_obj = direct_resp.get("data") if isinstance(direct_resp, dict) else None
    if not isinstance(data_obj, dict):
        raise RuntimeError(
            f"Slant direct-upload response missing data object: {str(direct_resp)[:1200]}"
        )

    presigned_url = str(data_obj.get("presignedUrl") or "").strip()
    placeholder = data_obj.get("filePlaceholder")
    if not presigned_url or not isinstance(placeholder, dict):
        raise RuntimeError(
            "Slant direct-upload response missing presignedUrl or filePlaceholder"
        )

    placeholder_file_id = str(
        placeholder.get("publicFileServiceId") or ""
    ).strip()
    if not placeholder_file_id:
        raise RuntimeError(
            f"Slant filePlaceholder missing publicFileServiceId: {str(placeholder)[:1200]}"
        )

    print(
        f"✅ Slant upload slot created: job_id={job_id} "
        f"publicFileServiceId={placeholder_file_id}"
    )

    # Never send Slant auth headers to the presigned S3 URL.
    with open(local_path, "rb") as stl_file:
        # Check the actual opened stream immediately before sending its bytes.
        _validate_binary_stl(stl_file)
        put_resp = requests.put(
            presigned_url,
            data=stl_file,
            headers={"Content-Type": "application/octet-stream"},
            timeout=(15, max(CFG.slant_timeout_sec, 600)),
        )

    print(
        "🧪 SLANT_S3_HTTP",
        json.dumps(
            {
                "where": "PUT presigned STL",
                "status": put_resp.status_code,
                "job_id": job_id,
                "publicFileServiceId": placeholder_file_id,
                "body_snippet": (put_resp.text or "")[:800],
            },
            ensure_ascii=False,
        ),
    )

    if put_resp.status_code < 200 or put_resp.status_code >= 300:
        raise SlantError(
            put_resp.status_code,
            put_resp.text,
            "Slant presigned S3 PUT",
            headers=dict(put_resp.headers),
        )

    confirm_payload = {"filePlaceholder": placeholder}

    try:
        confirm_resp = HTTP.post(
            confirm_endpoint,
            headers=slant_headers({"Content-Type": "application/json"}),
            json=confirm_payload,
            timeout=(10, max(CFG.slant_timeout_sec, 300)),
        )
    except (requests.Timeout, requests.ConnectionError) as exc:
        recovered = _slant_get_file_record(placeholder_file_id)
        if recovered is not None:
            print(
                f"✅ Slant confirmation recovered after network error: "
                f"job_id={job_id} publicFileServiceId={placeholder_file_id}"
            )
            return placeholder_file_id
        raise exc

    print(
        "🧪 SLANT_HTTP",
        json.dumps(
            {
                "where": "POST /files/confirm-upload",
                "status": confirm_resp.status_code,
                "job_id": job_id,
                "publicFileServiceId": placeholder_file_id,
                "body_snippet": (confirm_resp.text or "")[:1200]
                if confirm_resp.status_code >= 400
                else "",
            },
            ensure_ascii=False,
        ),
    )

    if confirm_resp.status_code >= 400:
        # Slant returned 500 when the same placeholder was confirmed twice.
        # Verify the file record before declaring failure so a completed upload
        # is not retried and duplicated.
        recovered = _slant_get_file_record(placeholder_file_id)
        if recovered is not None:
            print(
                f"✅ Slant confirmation already completed: "
                f"job_id={job_id} publicFileServiceId={placeholder_file_id}"
            )
            return placeholder_file_id

        raise SlantError(
            confirm_resp.status_code,
            confirm_resp.text,
            "Slant POST /files/confirm-upload",
            headers=dict(confirm_resp.headers),
        )

    confirm_json = _safe_json(confirm_resp)
    confirmed_file_id = parse_slant_file_public_id(confirm_json)
    if confirmed_file_id != placeholder_file_id:
        raise RuntimeError(
            "Slant confirmed a different publicFileServiceId: "
            f"placeholder={placeholder_file_id} confirmed={confirmed_file_id}"
        )

    print(
        f"✅ Slant direct upload confirmed: job_id={job_id} "
        f"publicFileServiceId={confirmed_file_id}"
    )
    return confirmed_file_id


# ----------------------------
# Filament resolution
# ----------------------------
def resolve_filament_id(shipping_info: dict) -> str:
    """
    Picks a Slant filament id (publicId / filamentId) based on shipping info.

    Priority:
      1) explicit filament id in shippingInfo
      2) env default SLANT_DEFAULT_FILAMENT_ID
      3) match by profile + color (flex match: "black" matches "matte black")
      4) match by profile only
      5) match by color only
      6) fallback: first available
    """
    shipping_info = shipping_info or {}

    # 1) Explicit filament id wins (accept multiple key names)
    explicit = (
        shipping_info.get("filamentId")
        or shipping_info.get("filament_id")
        or shipping_info.get("filament_public_id")
        or shipping_info.get("filamentPublicId")
    )
    if explicit and str(explicit).strip():
        return str(explicit).strip()

    # 2) Env default
    env_default = env_str("SLANT_DEFAULT_FILAMENT_ID", "")
    if env_default:
        return env_default

    # 3) Read normalized fields if present (or fallback to your current keys)
    material_val = shipping_info.get("material_profile") or shipping_info.get("material") or ""
    color_val = shipping_info.get("color_key") or shipping_info.get("color") or ""

    material_raw = str(material_val).strip().upper()
    color_raw = str(color_val).strip().lower()

    # Normalize common synonyms -> consistent matching
    aliases = {
        "grey": "gray",
        "dark grey": "dark gray",
        "light grey": "light gray",
        "matte black": "black",   # treat as "black" for flexible matching
        "glossy black": "black",
    }
    color_raw = aliases.get(color_raw, color_raw)

    # Detect profile
    want_profile = ""
    if "PETG" in material_raw:
        want_profile = "PETG"
    elif "PLA" in material_raw:
        want_profile = "PLA"

    filaments = slant_get_filaments_cached()
    if not filaments:
        raise RuntimeError("Slant /filaments returned empty list.")

    def norm(s: Any) -> str:
        return str(s or "").strip().lower()

    def color_matches(wanted: str, actual: str) -> bool:
        """
        Flexible match:
          - "black" matches "matte black"
          - "red" matches "bright red"
        """
        if not wanted:
            return True
        if wanted == actual:
            return True
        if wanted in actual:
            return True
        return False

    # Prefer profile + color
    if want_profile and color_raw:
        for f in filaments:
            if not _filament_available(f):
                continue
            prof = norm(_filament_profile(f))
            col = norm(_filament_color(f))
            if want_profile.lower() in prof and color_matches(color_raw, col):
                fid = _extract_filament_id(f)
                if fid:
                    return fid

    # Profile only
    if want_profile:
        for f in filaments:
            if not _filament_available(f):
                continue
            prof = norm(_filament_profile(f))
            if want_profile.lower() in prof:
                fid = _extract_filament_id(f)
                if fid:
                    return fid

    # Color only
    if color_raw:
        for f in filaments:
            if not _filament_available(f):
                continue
            col = norm(_filament_color(f))
            if color_matches(color_raw, col):
                fid = _extract_filament_id(f)
                if fid:
                    return fid

    # Final fallback: any available filament
    for f in filaments:
        if not _filament_available(f):
            continue
        fid = _extract_filament_id(f)
        if fid:
            return fid

    raise RuntimeError("No filament available (could not extract filamentId from Slant filaments).")

# ----------------------------
# Slant orders
# ----------------------------
def slant_draft_order(order_id: str, shipping: dict, items: list) -> str:
    pid = (CFG.slant_platform_id or "").strip()
    if not pid:
        raise RuntimeError("SLANT_PLATFORM_ID is missing/blank at runtime.")

    email = shipping.get("email") or "unknown@test.com"
    full_name = shipping.get("fullName") or shipping.get("name") or "Customer"
    line1 = shipping.get("addressLine") or shipping.get("line1") or ""
    line2 = shipping.get("addressLine2") or shipping.get("line2") or ""
    city = shipping.get("city") or ""
    state = shipping.get("state") or ""
    zip_code = shipping.get("zipCode") or shipping.get("zip") or ""
    country = normalize_country_iso2(shipping.get("country") or "US")

    missing = [
        k
        for k, v in {
            "line1": line1,
            "city": city,
            "state": state,
            "zip": zip_code,
            "country": country,
            "email": email,
        }.items()
        if not str(v).strip()
    ]
    if missing:
        raise RuntimeError(f"Shipping info missing required fields: {missing}")

    filament_id = resolve_filament_id(shipping)

    slant_items = []
    for it in items or []:
        pfsid = it.get("publicFileServiceId")
        if not pfsid:
            continue
        slant_items.append(
            {
                "type": "PRINT",
                "publicFileServiceId": pfsid,
                "filamentId": filament_id,
                "quantity": int(it.get("quantity", 1)),
                "name": it.get("name", "Krezz Mold"),
                "sku": it.get("SKU") or it.get("sku") or it.get("job_id", ""),
            }
        )

    if not slant_items:
        raise RuntimeError("Order has no valid Slant items (publicFileServiceId missing).")

    customer_details = {
        "details": {
            "email": email,
            "address": {
                "name": full_name,
                "line1": line1,
                "line2": line2,
                "city": city,
                "state": state,
                "zip": zip_code,
                "country": country,
            },
        }
    }

    payload_root = {
        "platformId": pid,
        "customer": customer_details,
        "items": slant_items,
        "metadata": {"internalOrderId": order_id},
    }

    payload_customer = {
        "customer": {**customer_details, "platformId": pid},
        "items": slant_items,
        "metadata": {"internalOrderId": order_id},
    }

    last_err: Optional[Exception] = None

    for label, payload in (("root_platformId", payload_root), ("customer_platformId", payload_customer)):
        r = HTTP.post(
            CFG.slant_orders_endpoint,
            headers=slant_headers({"Content-Type": "application/json"}),
            json=payload,
            timeout=slant_timeout(),
        )

        print(
            "🧪 SLANT_HTTP",
            json.dumps(
                {
                    "where": f"POST /orders (draft) [{label}]",
                    "status": r.status_code,
                    "body_snippet": (r.text or "")[:1400],
                },
                ensure_ascii=False,
            ),
        )

        if r.status_code >= 400:
            last_err = SlantError(
                r.status_code,
                r.text,
                f"Slant POST /orders (draft) [{label}]",
                headers=dict(r.headers),
            )
            continue

        resp = _safe_json(r)

        public_order_id = None
        if isinstance(resp, dict):
            data_obj = resp.get("data")
            if isinstance(data_obj, dict):
                order_obj = data_obj.get("order")
                if isinstance(order_obj, dict):
                    public_order_id = (
                        order_obj.get("publicId")
                        or order_obj.get("publicOrderId")
                        or order_obj.get("id")
                    )

                if not public_order_id:
                    public_order_id = (
                        data_obj.get("publicId")
                        or data_obj.get("publicOrderId")
                        or data_obj.get("id")
                    )

            if not public_order_id:
                public_order_id = (
                    resp.get("publicId")
                    or resp.get("publicOrderId")
                    or resp.get("id")
                )

        if not public_order_id:
            raise RuntimeError(f"Draft succeeded but no public order id returned: {str(resp)[:1600]}")

        print(f"✅ Slant order drafted: publicOrderId={public_order_id} via {label}")
        return str(public_order_id)

    raise last_err or RuntimeError("Slant draft failed for unknown reason.")


def slant_process_order(public_order_id: str) -> dict:
    url1 = f"{CFG.slant_orders_endpoint}/{public_order_id}/process"
    url2 = f"{CFG.slant_orders_endpoint}/{public_order_id}"

    r = HTTP.post(url1, headers=slant_headers(), timeout=slant_timeout())
    if r.status_code == 404:
        r = HTTP.post(url2, headers=slant_headers(), timeout=slant_timeout())

    print(
        "🧪 SLANT_HTTP",
        json.dumps(
            {
                "where": "POST /orders process",
                "status": r.status_code,
                "body_snippet": (r.text or "")[:1400],
            },
            ensure_ascii=False,
        ),
    )

    if r.status_code >= 400:
        raise SlantError(r.status_code, r.text, "Slant process_order", headers=dict(r.headers))

    return _safe_json(r) if (r.text or "").strip() else {"success": True}


# ----------------------------
# Slant submission (async)
# ----------------------------
def _set_order_status(order_id: str, status: str, extra: Optional[Dict[str, Any]] = None) -> None:
    def _fn(order: Dict[str, Any]):
        order["status"] = status
        order["status_at"] = utc_iso()
        if extra:
            order.update(extra)
        return order, True

    STORE.update(order_id, _fn)


def _set_slant_step(order_id: str, step: str, extra: Optional[Dict[str, Any]] = None) -> None:
    def _fn(order: Dict[str, Any]):
        sl = order.get("slant") or {}
        sl["step"] = step
        sl["step_at"] = utc_iso()
        if extra:
            sl.update(extra)
        order["slant"] = sl
        return order, True

    STORE.update(order_id, _fn)


def _set_slant_failed(
    order_id: str,
    err: str,
    tb: str = "",
    attempts: int = 0,
) -> None:
    def _fn(order: Dict[str, Any]):
        order["slant_error"] = err
        order["slant_error_trace"] = (tb or "")[:8000]
        order["status"] = "slant_failed"

        sl = order.get("slant") or {}
        sl["step"] = "failed"
        sl["step_at"] = utc_iso()
        sl["retry_count"] = attempts
        sl["retry_exhausted"] = True
        sl["last_error"] = err
        sl.pop("next_retry_at", None)
        order["slant"] = sl
        return order, True

    STORE.update(order_id, _fn)


def missing_stls_for_items(items: List[dict]) -> List[str]:
    missing: List[str] = []
    for it in items or []:
        jid = (it.get("job_id") or "").strip()
        if not jid:
            continue
        if not stl_exists(jid):
            missing.append(jid)
    return missing


def submit_paid_order_to_slant(order_id: str) -> None:
    order = STORE.get(order_id) or {}
    status = order.get("status")

    if status == "submitted_to_slant":
        print(
            f"🟡 Slant already done for order_id={order_id} "
            f"status={status}, skipping."
        )
        return

    if not CFG.slant_enabled:
        raise RuntimeError("Slant disabled: SLANT_API_KEY missing")

    items = order.get("items", []) or []
    shipping = order.get("shipping", {}) or {}
    if not items:
        raise RuntimeError(
            "ORDER_DATA has no items for this order_id (cannot submit)."
        )

    missing = missing_stls_for_items(items)
    if missing:
        raise RuntimeError(
            f"Missing or invalid STL(s) on server for job_id(s): {missing}"
        )

    _set_slant_step(order_id, "uploading_files")
    _set_order_status(order_id, "slant_submitting")

    # Save each successful file ID immediately so retries resume safely.
    for it in items:
        job_id = (it.get("job_id") or "").strip()
        if not job_id:
            raise RuntimeError("Item missing job_id")

        if not it.get("publicFileServiceId"):
            it["publicFileServiceId"] = slant_upload_stl(job_id, owner_id=order_id)

            def _persist_one_file(
                order_obj: Dict[str, Any],
                saved_items=items,
                saved_job_id=job_id,
                saved_file_id=it["publicFileServiceId"],
            ):
                order_obj["items"] = saved_items
                sl = order_obj.get("slant") or {}
                sl["step"] = "file_uploaded"
                sl["step_at"] = utc_iso()
                sl["last_job_id"] = saved_job_id
                sl["last_publicFileServiceId"] = saved_file_id
                order_obj["slant"] = sl
                return order_obj, True

            STORE.update(order_id, _persist_one_file)
            print(
                f"💾 Saved Slant file progress: order_id={order_id} "
                f"job_id={job_id}"
            )

    # Resume an already-drafted order when only the process step failed.
    latest = STORE.get(order_id) or {}
    latest_slant = latest.get("slant") or {}
    public_order_id = str(
        latest_slant.get("publicOrderId") or ""
    ).strip()

    if public_order_id:
        print(
            f"↩️ Resuming existing Slant order: "
            f"order_id={order_id} publicOrderId={public_order_id}"
        )
    else:
        _set_slant_step(order_id, "drafting_order")
        public_order_id = slant_draft_order(order_id, shipping, items)

        # Save before processing to reduce duplicate-order risk on retry.
        _set_slant_step(
            order_id,
            "order_drafted",
            {"publicOrderId": public_order_id},
        )

    _set_slant_step(
        order_id,
        "processing_order",
        {"publicOrderId": public_order_id},
    )
    process_resp = slant_process_order(public_order_id)

    def _persist_done(order_obj: Dict[str, Any]):
        sl = order_obj.get("slant") or {}
        sl["publicOrderId"] = public_order_id
        sl["processResponse"] = process_resp
        sl["step"] = "submitted"
        sl["step_at"] = utc_iso()
        sl["retry_exhausted"] = False
        sl.pop("next_retry_at", None)
        sl.pop("last_error", None)

        order_obj["slant"] = sl
        order_obj["status"] = "submitted_to_slant"
        order_obj["items"] = items
        order_obj.pop("slant_error", None)
        order_obj.pop("slant_error_trace", None)
        return order_obj, True

    STORE.update(order_id, _persist_done)

    print(
        f"✅ Slant submission complete: order_id={order_id} "
        f"publicOrderId={public_order_id}"
    )


# Attempt 1 is immediate. Later attempts wait 30 sec, 2 min, 5 min, 15 min.
SLANT_RETRY_DELAYS_SEC = (0, 30, 120, 300, 900)
SLANT_RETRYABLE_HTTP_STATUSES = {
    408, 425, 429, 500, 502, 503, 504
}

_SLANT_ACTIVE_LOCK = threading.Lock()
_SLANT_ACTIVE_ORDERS: set[str] = set()


def _is_retryable_slant_error(exc: Exception) -> bool:
    if isinstance(exc, SlantError):
        return exc.status in SLANT_RETRYABLE_HTTP_STATUSES

    if isinstance(
        exc,
        (
            requests.Timeout,
            requests.ConnectionError,
            requests.exceptions.ChunkedEncodingError,
        ),
    ):
        return True

    message = str(exc).lower()
    temporary_markers = (
        "timed out",
        "timeout",
        "temporarily unavailable",
        "connection reset",
        "connection aborted",
        "remote end closed",
    )
    return any(marker in message for marker in temporary_markers)


def _record_retry_wait(
    order_id: str,
    attempt_number: int,
    next_delay_sec: int,
    err: str,
) -> None:
    next_retry_at = (
        datetime.utcnow() + timedelta(seconds=next_delay_sec)
    ).isoformat() + "Z"

    def _fn(order: Dict[str, Any]):
        order["status"] = "paid_pending_fulfillment"
        order["status_at"] = utc_iso()
        order["slant_error"] = err

        sl = order.get("slant") or {}
        sl["step"] = "retry_wait"
        sl["step_at"] = utc_iso()
        sl["retry_count"] = attempt_number
        sl["max_attempts"] = len(SLANT_RETRY_DELAYS_SEC)
        sl["next_retry_at"] = next_retry_at
        sl["last_error"] = err
        sl["retry_exhausted"] = False
        order["slant"] = sl
        return order, True

    STORE.update(order_id, _fn)


def _sleep_before_retry(order_id: str, delay_sec: int) -> bool:
    """Return False if another request already completed the order."""
    deadline = time.time() + max(0, delay_sec)

    while time.time() < deadline:
        order = STORE.get(order_id) or {}
        if order.get("status") == "submitted_to_slant":
            return False
        time.sleep(min(5, max(0.1, deadline - time.time())))

    return True


def submit_to_slant_async(order_id: str) -> None:
    order_id = (order_id or "").strip()
    if not order_id:
        return

    with _SLANT_ACTIVE_LOCK:
        if order_id in _SLANT_ACTIVE_ORDERS:
            print(
                f"🟡 Slant retry worker already active: order_id={order_id}"
            )
            return
        _SLANT_ACTIVE_ORDERS.add(order_id)

    def _run():
        print(f"🧵 Slant retry worker started: order_id={order_id}")

        try:
            for attempt_number, delay_before_attempt in enumerate(
                SLANT_RETRY_DELAYS_SEC,
                start=1,
            ):
                if delay_before_attempt > 0:
                    if not _sleep_before_retry(
                        order_id,
                        delay_before_attempt,
                    ):
                        print(
                            f"🟡 Retry canceled because order is already "
                            f"submitted: order_id={order_id}"
                        )
                        return

                current = STORE.get(order_id) or {}
                if current.get("status") == "submitted_to_slant":
                    return

                print(
                    f"➡️ Slant attempt {attempt_number}/"
                    f"{len(SLANT_RETRY_DELAYS_SEC)} "
                    f"order_id={order_id}"
                )

                try:
                    submit_paid_order_to_slant(order_id)
                    print(
                        f"🧵 Slant retry worker finished: "
                        f"order_id={order_id}"
                    )
                    return

                except Exception as exc:
                    last_error = str(exc)
                    last_trace = traceback.format_exc()
                    retryable = _is_retryable_slant_error(exc)
                    is_last_attempt = (
                        attempt_number == len(SLANT_RETRY_DELAYS_SEC)
                    )

                    print(
                        f"❌ Slant attempt {attempt_number} failed: "
                        f"order_id={order_id} retryable={retryable} "
                        f"error={exc}\n{last_trace}"
                    )

                    if not retryable or is_last_attempt:
                        _set_slant_failed(
                            order_id,
                            last_error,
                            last_trace,
                            attempts=attempt_number,
                        )
                        return

                    next_delay = SLANT_RETRY_DELAYS_SEC[attempt_number]
                    _record_retry_wait(
                        order_id,
                        attempt_number,
                        next_delay,
                        last_error,
                    )
                    print(
                        f"⏳ Slant retry scheduled: order_id={order_id} "
                        f"in={next_delay}s"
                    )

        finally:
            with _SLANT_ACTIVE_LOCK:
                _SLANT_ACTIVE_ORDERS.discard(order_id)

    threading.Thread(
        target=_run,
        daemon=True,
        name=f"slant-retry-{order_id[:8]}",
    ).start()


def _recover_pending_slant_orders() -> None:
    """
    Recover paid orders if Render restarted while a retry was waiting or while
    a Slant request was in progress.
    """
    if not (
        CFG.slant_enabled
        and CFG.slant_auto_submit
        and env_bool("SLANT_RECOVER_PENDING", False)
    ):
        return

    recoverable_statuses = {
        "paid",
        "paid_pending_fulfillment",
        "slant_submitting",
        "slant_failed",
    }

    for order_id, order in STORE.all_orders().items():
        status = str(order.get("status") or "")
        if status not in recoverable_statuses:
            continue

        slant = order.get("slant") or {}
        if slant.get("step") == "submitted":
            continue
        if status == "slant_failed" and slant.get("retry_exhausted") is True:
            continue

        missing = missing_stls_for_items(order.get("items") or [])
        if missing:
            continue

        print(
            f"♻️ Recovering pending Slant order: "
            f"order_id={order_id} status={status}"
        )
        submit_to_slant_async(order_id)


def _start_slant_recovery_worker() -> None:
    def _worker():
        # Let Gunicorn finish starting before the first scan.
        time.sleep(20)
        while True:
            try:
                _recover_pending_slant_orders()
            except Exception as exc:
                print(
                    f"⚠️ Slant recovery scan failed: {exc}\n"
                    f"{traceback.format_exc()}"
                )
            time.sleep(300)

    threading.Thread(
        target=_worker,
        daemon=True,
        name="slant-recovery",
    ).start()


# ----------------------------
# Read-only production monitoring
# ----------------------------
def _parse_utcish(value: Any) -> Optional[datetime]:
    """Parse the ISO timestamps stored in order_data.json."""
    if not value:
        return None
    s = str(value).strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is not None:
            return dt.astimezone(timezone.utc).replace(tzinfo=None)
        return dt
    except Exception:
        return None


def _order_reference_time(order: Dict[str, Any]) -> Optional[datetime]:
    payment = order.get("payment") or {}
    slant = order.get("slant") or {}
    for value in (
        payment.get("created"),
        slant.get("step_at"),
        order.get("status_at"),
        order.get("created_at"),
    ):
        parsed = _parse_utcish(value)
        if parsed is not None:
            return parsed
    return None


def _monitor_order_summary(order_id: str, order: Dict[str, Any], now: datetime) -> Dict[str, Any]:
    slant = order.get("slant") or {}
    payment = order.get("payment") or {}
    ref_time = _order_reference_time(order)
    age_minutes = None
    if ref_time is not None:
        age_minutes = max(0, int((now - ref_time).total_seconds() // 60))

    error_text = str(order.get("slant_error") or slant.get("last_error") or "")
    return {
        "order_id": order_id,
        "status": str(order.get("status") or ""),
        "slant_step": str(slant.get("step") or ""),
        "publicOrderId": str(slant.get("publicOrderId") or ""),
        "payment_status": str(payment.get("status") or ""),
        "amount_total": payment.get("amount_total"),
        "age_minutes": age_minutes,
        "error": error_text[:500],
    }


def _monitor_authorized() -> bool:
    expected = (CFG.monitor_api_key or "").strip()
    if not expected:
        return False
    supplied = (
        request.headers.get("X-Monitor-Key")
        or request.args.get("key")
        or ""
    ).strip()
    return bool(supplied) and hmac.compare_digest(supplied, expected)


def _admin_authorized() -> bool:
    """Validate the production admin secret using a constant-time comparison."""
    expected = (CFG.admin_api_key or "").strip()
    if not expected:
        return False
    supplied = (request.headers.get("X-Admin-Key") or "").strip()
    return bool(supplied) and hmac.compare_digest(supplied, expected)


def _require_admin():
    """Return a Flask error response when an administrative route is unavailable."""
    if not (CFG.admin_api_key or "").strip():
        return jsonify({"error": "admin_api_key_not_configured"}), 503
    if not _admin_authorized():
        return jsonify({"error": "unauthorized"}), 401
    return None


def _build_monitor_status() -> Dict[str, Any]:
    now = datetime.utcnow()
    lookback_hours = max(1, int(CFG.monitor_lookback_hours or 48))
    stuck_minutes = max(1, int(CFG.monitor_stuck_minutes or 15))
    cutoff = now - timedelta(hours=lookback_hours)

    failed: List[Dict[str, Any]] = []
    stuck: List[Dict[str, Any]] = []
    waiting_for_stl: List[Dict[str, Any]] = []
    retrying: List[Dict[str, Any]] = []
    submitted_recent = 0
    newest_success_at: Optional[str] = None

    orders = STORE.all_orders()
    for order_id, order in orders.items():
        ref_time = _order_reference_time(order)
        if ref_time is None or ref_time < cutoff:
            continue

        status = str(order.get("status") or "")
        slant = order.get("slant") or {}
        step = str(slant.get("step") or "")
        payment = order.get("payment") or {}
        payment_status = str(payment.get("status") or "").lower()
        paid = bool(payment.get("fulfillment_allowed")) or payment_status in {
            "paid",
            "no_payment_required",
        }
        public_order_id = str(slant.get("publicOrderId") or "").strip()
        submitted = status == "submitted_to_slant" or step == "submitted" or bool(public_order_id)
        summary = _monitor_order_summary(order_id, order, now)

        if submitted:
            submitted_recent += 1
            step_at = str(slant.get("step_at") or "")
            if step_at and (newest_success_at is None or step_at > newest_success_at):
                newest_success_at = step_at
            continue

        is_failed = (
            status == "slant_failed"
            or step == "failed"
            or slant.get("retry_exhausted") is True
        )
        if is_failed:
            failed.append(summary)
            continue

        if status == "paid_waiting_for_stl" or step == "waiting_for_stl":
            waiting_for_stl.append(summary)

        if step in {
            "uploading_files",
            "file_uploaded",
            "drafting_order",
            "order_drafted",
            "processing_order",
            "retry_wait",
        } or status == "slant_submitting":
            retrying.append(summary)

        age_minutes = summary.get("age_minutes")
        if paid and not submitted and age_minutes is not None and age_minutes >= stuck_minutes:
            stuck.append(summary)

    failed.sort(key=lambda x: x.get("age_minutes") or 0, reverse=True)
    stuck.sort(key=lambda x: x.get("age_minutes") or 0, reverse=True)
    waiting_for_stl.sort(key=lambda x: x.get("age_minutes") or 0, reverse=True)
    retrying.sort(key=lambda x: x.get("age_minutes") or 0, reverse=True)

    try:
        disk = shutil.disk_usage(CFG.upload_dir)
        disk_percent = round((disk.used / disk.total) * 100, 1) if disk.total else 0.0
        disk_info = {
            "total_mb": round(disk.total / (1024 * 1024), 1),
            "used_mb": round(disk.used / (1024 * 1024), 1),
            "free_mb": round(disk.free / (1024 * 1024), 1),
            "percent_used": disk_percent,
            "warning": disk_percent >= 70,
            "urgent": disk_percent >= 85,
        }
    except Exception as exc:
        disk_info = {"error": str(exc), "warning": True, "urgent": False}

    alerts_present = bool(failed or stuck or disk_info.get("urgent"))
    return {
        "ok": not alerts_present,
        "time": utc_iso(),
        "version": APP_VERSION,
        "build_marker": "presigned-direct-upload-public-monitor-admin-2026-07-17",
        "configuration": {
            "slant_enabled": CFG.slant_enabled,
            "slant_auto_submit": CFG.slant_auto_submit,
            "slant_upload_method": "direct_presigned",
            "slant_recover_pending": env_bool("SLANT_RECOVER_PENDING", False),
            "monitor_stuck_minutes": stuck_minutes,
            "monitor_lookback_hours": lookback_hours,
        },
        "orders": {
            "total_saved": len(orders),
            "submitted_in_lookback": submitted_recent,
            "failed_count": len(failed),
            "stuck_count": len(stuck),
            "waiting_for_stl_count": len(waiting_for_stl),
            "retrying_count": len(retrying),
            "failed": failed[:25],
            "stuck": stuck[:25],
            "waiting_for_stl": waiting_for_stl[:25],
            "retrying": retrying[:25],
            "last_successful_slant_order_at": newest_success_at,
        },
        "disk": disk_info,
    }


# ----------------------------
# Partner dashboard
# ----------------------------
PARTNER_LOGIN_MAX_FAILURES = 5
PARTNER_LOGIN_LOCK_MINUTES = 15
PARTNER_PAID_STATUSES = ("paid", "no_payment_required")
PARTNER_LINK_BASE_URL = "https://krezzcut.com/p"
PARTNER_CARD_WIDTH_PX = 1500
PARTNER_CARD_HEIGHT_PX = 2100
PARTNER_CARD_DPI = 300
PARTNER_AVERY_CARD_WIDTH_PT = 3.5 * inch
PARTNER_AVERY_CARD_HEIGHT_PT = 2.0 * inch
PARTNER_AVERY_LEFT_MARGIN_PT = 0.75 * inch
PARTNER_AVERY_TOP_MARGIN_PT = 0.5 * inch
_PARTNER_AVERY_PDF_LOCK = threading.BoundedSemaphore(1)
_PARTNER_DUMMY_PASSWORD_HASH = generate_password_hash(
    secrets.token_urlsafe(32)
)


def _partner_dashboard_ready() -> bool:
    return bool(
        (CFG.partner_session_secret or "").strip()
        and PARTNER_REPORTING.enabled
    )


def _partner_connection():
    if not _partner_dashboard_ready():
        raise RuntimeError("Partner dashboard is not configured")
    if not PARTNER_REPORTING.ensure_schema():
        raise RuntimeError("Partner reporting database is unavailable")
    return PARTNER_REPORTING._connect()


def _partner_csrf_token() -> str:
    token = str(session.get("partner_csrf_token") or "").strip()
    if not token:
        token = secrets.token_urlsafe(32)
        session["partner_csrf_token"] = token
    return token


def _partner_valid_csrf() -> bool:
    expected = str(session.get("partner_csrf_token") or "")
    supplied = str(request.form.get("csrf_token") or "")
    return bool(expected and supplied) and hmac.compare_digest(
        expected,
        supplied,
    )


def _partner_current_user() -> Optional[Dict[str, Any]]:
    user_id = safe_int(session.get("partner_user_id"), 0)
    if user_id <= 0:
        return None

    with _partner_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    u.id,
                    u.email,
                    u.can_manage_payouts,
                    u.can_manage_orders
                FROM salon_users AS u
                WHERE u.id = %s
                  AND u.active = TRUE
                """,
                (user_id,),
            )
            user_row = cur.fetchone()

            if user_row is None:
                return None

            cur.execute(
                """
                SELECT
                    s.id,
                    s.salon_code,
                    s.name,
                    s.location_label
                FROM salon_user_access AS access
                JOIN salons AS s
                  ON s.id = access.salon_id
                WHERE access.user_id = %s
                  AND access.active = TRUE
                  AND s.active = TRUE
                ORDER BY s.name ASC, s.location_label ASC, s.id ASC
                """,
                (user_id,),
            )
            salon_rows = cur.fetchall()

    if not salon_rows:
        return None

    salons = [
        {
            "salon_id": int(row[0]),
            "salon_code": str(row[1]),
            "salon_name": str(row[2]),
            "location_label": str(row[3] or ""),
        }
        for row in salon_rows
    ]

    return {
        "user_id": int(user_row[0]),
        "email": str(user_row[1]),
        "can_manage_payouts": bool(user_row[2]),
        "can_manage_orders": bool(user_row[3]),
        "salons": salons,
        "salon_count": len(salons),
    }


def _money(cents: Any) -> str:
    value = safe_int(cents, 0)
    sign = "-" if value < 0 else ""
    return f"{sign}${abs(value) / 100:,.2f}"


def _partner_link(salon_code: str, stylist_code: str) -> str:
    query = urlencode(
        {
            "salon_id": salon_code,
            "stylist_id": stylist_code,
        }
    )
    return f"{PARTNER_LINK_BASE_URL}?{query}"


@lru_cache(maxsize=2048)
def _partner_qr_png_bytes(partner_link: str) -> bytes:
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=12,
        border=4,
    )
    qr.add_data(partner_link)
    qr.make(fit=True)

    image = qr.make_image(fill_color="black", back_color="white")
    try:
        with io.BytesIO() as output:
            image.save(output, format="PNG")
            return output.getvalue()
    finally:
        image.close()


@lru_cache(maxsize=128)
def _partner_card_font(size: int, bold: bool = False):
    filename = "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"
    candidates = (
        filename,
        f"/usr/share/fonts/truetype/dejavu/{filename}",
        f"/usr/local/share/fonts/{filename}",
        (
            "/System/Library/Fonts/Supplemental/Arial Bold.ttf"
            if bold
            else "/System/Library/Fonts/Supplemental/Arial.ttf"
        ),
    )

    for candidate in candidates:
        try:
            return ImageFont.truetype(candidate, size=size)
        except (OSError, ValueError):
            continue

    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _partner_fitted_font(
    draw,
    text: str,
    *,
    maximum_width: int,
    starting_size: int,
    minimum_size: int,
    bold: bool,
):
    for size in range(starting_size, minimum_size - 1, -2):
        font = _partner_card_font(size, bold)
        bounds = draw.textbbox((0, 0), text, font=font)
        if bounds[2] - bounds[0] <= maximum_width:
            return font
    return _partner_card_font(minimum_size, bold)


def _partner_draw_centered_text(
    draw,
    text: str,
    *,
    y: int,
    font,
    fill: str,
) -> None:
    bounds = draw.textbbox((0, 0), text, font=font)
    text_width = bounds[2] - bounds[0]
    x = (PARTNER_CARD_WIDTH_PX - text_width) / 2 - bounds[0]
    draw.text((x, y - bounds[1]), text, font=font, fill=fill)


@lru_cache(maxsize=2048)
def _partner_qr_card_png_bytes(
    partner_link: str,
    stylist_name: str,
    salon_name: str,
) -> bytes:
    card = Image.new(
        "RGB",
        (PARTNER_CARD_WIDTH_PX, PARTNER_CARD_HEIGHT_PX),
        "white",
    )
    qr_image = None
    try:
        draw = ImageDraw.Draw(card)
        draw.rounded_rectangle(
            (55, 55, PARTNER_CARD_WIDTH_PX - 55, PARTNER_CARD_HEIGHT_PX - 55),
            radius=42,
            outline="#E0BA6C",
            width=8,
        )

        safe_text_width = PARTNER_CARD_WIDTH_PX - 300
        stylist_font = _partner_fitted_font(
            draw,
            stylist_name,
            maximum_width=safe_text_width,
            starting_size=108,
            minimum_size=58,
            bold=True,
        )
        salon_font = _partner_fitted_font(
            draw,
            salon_name,
            maximum_width=safe_text_width,
            starting_size=66,
            minimum_size=42,
            bold=False,
        )
        instruction = "Scan to start your Krezzcut mold"
        instruction_font = _partner_fitted_font(
            draw,
            instruction,
            maximum_width=safe_text_width,
            starting_size=58,
            minimum_size=42,
            bold=True,
        )

        _partner_draw_centered_text(
            draw,
            stylist_name,
            y=145,
            font=stylist_font,
            fill="#111111",
        )
        _partner_draw_centered_text(
            draw,
            salon_name,
            y=300,
            font=salon_font,
            fill="#333333",
        )

        with io.BytesIO(_partner_qr_png_bytes(partner_link)) as qr_source:
            with Image.open(qr_source) as opened_qr:
                qr_image = opened_qr.convert("RGB")

        maximum_qr_width = 1200
        integer_scale = max(1, maximum_qr_width // qr_image.width)
        if integer_scale > 1:
            resized_qr = qr_image.resize(
                (
                    qr_image.width * integer_scale,
                    qr_image.height * integer_scale,
                ),
                resample=Image.Resampling.NEAREST,
            )
            qr_image.close()
            qr_image = resized_qr

        qr_x = (PARTNER_CARD_WIDTH_PX - qr_image.width) // 2
        qr_y = 500
        card.paste(qr_image, (qr_x, qr_y))

        instruction_y = qr_y + qr_image.height + 95
        _partner_draw_centered_text(
            draw,
            instruction,
            y=instruction_y,
            font=instruction_font,
            fill="#111111",
        )

        with io.BytesIO() as output:
            card.save(
                output,
                format="PNG",
                dpi=(PARTNER_CARD_DPI, PARTNER_CARD_DPI),
                optimize=True,
            )
            return output.getvalue()
    finally:
        if qr_image is not None:
            qr_image.close()
        card.close()


def _partner_pdf_fitted_font_size(
    text: str,
    *,
    font_name: str,
    maximum_width: float,
    starting_size: float,
    minimum_size: float,
) -> float:
    size = float(starting_size)
    while size > minimum_size:
        if pdfmetrics.stringWidth(text, font_name, size) <= maximum_width:
            return size
        size -= 0.5
    return float(minimum_size)


def _partner_pdf_draw_centered(
    pdf,
    text: str,
    *,
    left: float,
    right: float,
    y: float,
    font_name: str,
    font_size: float,
    color,
) -> None:
    pdf.setFillColor(color)
    pdf.setFont(font_name, font_size)
    pdf.drawCentredString((left + right) / 2.0, y, text)


def _partner_pdf_draw_qr(
    pdf,
    partner_link: str,
    *,
    x: float,
    y: float,
    size: float,
) -> None:
    qr_widget = reportlab_qr.QrCodeWidget(
        partner_link,
        barLevel="M",
        barBorder=4,
        barWidth=size,
        barHeight=size,
        barFillColor=colors.black,
    )
    drawing = Drawing(size, size)
    drawing.add(qr_widget)
    renderPDF.draw(drawing, pdf, x, y)


def _partner_pdf_draw_front_card(
    pdf,
    partner_link: str,
    stylist_name: str,
    salon_name: str,
) -> None:
    card_width = PARTNER_AVERY_CARD_WIDTH_PT
    card_height = PARTNER_AVERY_CARD_HEIGHT_PT
    inset = 6.0

    pdf.setFillColor(colors.white)
    pdf.rect(0, 0, card_width, card_height, stroke=0, fill=1)
    pdf.setStrokeColor(colors.HexColor("#E0BA6C"))
    pdf.setLineWidth(1.5)
    pdf.roundRect(
        inset,
        inset,
        card_width - (2 * inset),
        card_height - (2 * inset),
        7.0,
        stroke=1,
        fill=0,
    )

    text_left = 14.0
    text_right = 120.0
    text_width = text_right - text_left
    app_font_size = _partner_pdf_fitted_font_size(
        "KREZZCUT",
        font_name="Helvetica-Bold",
        maximum_width=text_width,
        starting_size=9.6,
        minimum_size=7.7,
    )
    stylist_font_size = _partner_pdf_fitted_font_size(
        stylist_name,
        font_name="Helvetica-Bold",
        maximum_width=text_width,
        starting_size=16.3,
        minimum_size=8.2,
    )
    salon_font_size = _partner_pdf_fitted_font_size(
        salon_name,
        font_name="Helvetica",
        maximum_width=text_width,
        starting_size=10.1,
        minimum_size=6.7,
    )
    download_font_size = _partner_pdf_fitted_font_size(
        "Download on iPhone",
        font_name="Helvetica-Bold",
        maximum_width=text_width,
        starting_size=7.7,
        minimum_size=6.2,
    )

    _partner_pdf_draw_centered(
        pdf,
        "KREZZCUT",
        left=text_left,
        right=text_right,
        y=118.0,
        font_name="Helvetica-Bold",
        font_size=app_font_size,
        color=colors.HexColor("#9F7934"),
    )
    _partner_pdf_draw_centered(
        pdf,
        stylist_name,
        left=text_left,
        right=text_right,
        y=86.0,
        font_name="Helvetica-Bold",
        font_size=stylist_font_size,
        color=colors.HexColor("#111111"),
    )
    _partner_pdf_draw_centered(
        pdf,
        salon_name,
        left=text_left,
        right=text_right,
        y=57.0,
        font_name="Helvetica",
        font_size=salon_font_size,
        color=colors.HexColor("#333333"),
    )
    _partner_pdf_draw_centered(
        pdf,
        "Download on iPhone",
        left=text_left,
        right=text_right,
        y=27.0,
        font_name="Helvetica-Bold",
        font_size=download_font_size,
        color=colors.HexColor("#111111"),
    )

    qr_size = 115.2
    _partner_pdf_draw_qr(
        pdf,
        partner_link,
        x=card_width - qr_size - 9.6,
        y=(card_height - qr_size) / 2.0,
        size=qr_size,
    )


def _partner_pdf_draw_back_card(pdf) -> None:
    card_width = PARTNER_AVERY_CARD_WIDTH_PT
    card_height = PARTNER_AVERY_CARD_HEIGHT_PT
    inset = 6.0

    pdf.setFillColor(colors.white)
    pdf.rect(0, 0, card_width, card_height, stroke=0, fill=1)
    pdf.setStrokeColor(colors.HexColor("#E0BA6C"))
    pdf.setLineWidth(1.5)
    pdf.roundRect(
        inset,
        inset,
        card_width - (2 * inset),
        card_height - (2 * inset),
        7.0,
        stroke=1,
        fill=0,
    )

    _partner_pdf_draw_centered(
        pdf,
        "How to Order",
        left=13.0,
        right=card_width - 13.0,
        y=121.0,
        font_name="Helvetica-Bold",
        font_size=14.0,
        color=colors.HexColor("#111111"),
    )

    pdf.setFillColor(colors.HexColor("#222222"))
    pdf.setFont("Helvetica", 8.2)
    steps = (
        "1. Scan your stylist's QR",
        "2. Open Krezzcut",
        "3. Create and order your custom mold",
    )
    for index, step in enumerate(steps):
        pdf.drawString(23.0, 99.0 - (index * 15.4), step)

    pdf.setStrokeColor(colors.HexColor("#E0BA6C"))
    pdf.setLineWidth(1.0)
    pdf.line(23.0, 60.0, card_width - 23.0, 60.0)

    note_lines = (
        "Need to download Krezzcut? Install the app, then scan your",
        "stylist's QR again before ordering so they receive credit.",
    )
    for index, line in enumerate(note_lines):
        _partner_pdf_draw_centered(
            pdf,
            line,
            left=18.0,
            right=card_width - 18.0,
            y=43.0 - (index * 9.0),
            font_name="Helvetica-Bold",
            font_size=6.5,
            color=colors.HexColor("#333333"),
        )


def _partner_pdf_draw_avery_sheet(
    pdf,
    *,
    form_name: str,
) -> None:
    page_width, page_height = letter
    first_y = (
        page_height
        - PARTNER_AVERY_TOP_MARGIN_PT
        - PARTNER_AVERY_CARD_HEIGHT_PT
    )
    for row_index in range(5):
        y = first_y - (row_index * PARTNER_AVERY_CARD_HEIGHT_PT)
        for column_index in range(2):
            x = (
                PARTNER_AVERY_LEFT_MARGIN_PT
                + (column_index * PARTNER_AVERY_CARD_WIDTH_PT)
            )
            pdf.saveState()
            pdf.translate(x, y)
            pdf.doForm(form_name)
            pdf.restoreState()


def _partner_avery_8471_pdf_buffer(
    partner_link: str,
    stylist_name: str,
    salon_name: str,
) -> io.BytesIO:
    output = io.BytesIO()
    pdf = None
    try:
        pdf = reportlab_canvas.Canvas(
            output,
            pagesize=letter,
            pageCompression=1,
        )
        pdf.setTitle(f"Krezzcut Avery 8471 - {stylist_name}")
        pdf.setAuthor("Krezzcut")

        front_form_name = "krezzcut_avery_front"
        pdf.beginForm(
            front_form_name,
            0,
            0,
            PARTNER_AVERY_CARD_WIDTH_PT,
            PARTNER_AVERY_CARD_HEIGHT_PT,
        )
        _partner_pdf_draw_front_card(
            pdf,
            partner_link,
            stylist_name,
            salon_name,
        )
        pdf.endForm()
        _partner_pdf_draw_avery_sheet(
            pdf,
            form_name=front_form_name,
        )
        pdf.showPage()

        back_form_name = "krezzcut_avery_back"
        pdf.beginForm(
            back_form_name,
            0,
            0,
            PARTNER_AVERY_CARD_WIDTH_PT,
            PARTNER_AVERY_CARD_HEIGHT_PT,
        )
        _partner_pdf_draw_back_card(pdf)
        pdf.endForm()
        _partner_pdf_draw_avery_sheet(
            pdf,
            form_name=back_form_name,
        )
        pdf.showPage()

        pdf.save()
        output.seek(0)
        return output
    except Exception:
        output.close()
        raise
    finally:
        pdf = None


app.jinja_env.filters["money"] = _money


@app.after_request
def _partner_security_headers(response):
    if request.path == "/partner" or request.path.startswith("/partner/"):
        response.headers["Cache-Control"] = "no-store, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Permissions-Policy"] = (
            "camera=(), microphone=(), geolocation=()"
        )
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self'; "
            "style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; "
            "form-action 'self'; "
            "frame-ancestors 'none'; "
            "base-uri 'self'"
        )
    return response


@app.cli.command("set-partner-login")
@click.option("--salon-code", required=True, help="Salon code from salons.salon_code")
@click.option("--email", prompt=True, help="Partner login email")
@click.password_option(confirmation_prompt=True)
def set_partner_login_command(
    salon_code: str,
    email: str,
    password: str,
) -> None:
    """Create or reset a dashboard login and grant salon access."""
    salon_code = (salon_code or "").strip()
    email = (email or "").strip().lower()

    if not salon_code:
        raise click.ClickException("Salon code is required")
    if len(email) > 254 or "@" not in email:
        raise click.ClickException("Enter a valid email address")
    if len(password or "") < 12:
        raise click.ClickException("Password must contain at least 12 characters")

    if not PARTNER_REPORTING.enabled:
        raise click.ClickException("DATABASE_URL is not configured")

    try:
        PARTNER_REPORTING.ensure_schema()
        password_hash = generate_password_hash(password)

        with PARTNER_REPORTING._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT id
                    FROM salons
                    WHERE salon_code = %s
                      AND active = TRUE
                    """,
                    (salon_code,),
                )
                salon_row = cur.fetchone()
                if salon_row is None:
                    raise click.ClickException(
                        f"No active salon found for code: {salon_code}"
                    )

                salon_id = int(salon_row[0])
                cur.execute(
                    """
                    SELECT id
                    FROM salon_users
                    WHERE LOWER(email) = LOWER(%s)
                    """,
                    (email,),
                )
                user_row = cur.fetchone()

                if user_row is None:
                    cur.execute(
                        """
                        INSERT INTO salon_users (
                            salon_id,
                            email,
                            password_hash
                        )
                        VALUES (%s, %s, %s)
                        RETURNING id
                        """,
                        (salon_id, email, password_hash),
                    )
                    created_user_row = cur.fetchone()
                    if created_user_row is None:
                        raise RuntimeError("Partner login was not created")
                    user_id = int(created_user_row[0])
                else:
                    user_id = int(user_row[0])
                    cur.execute(
                        """
                        UPDATE salon_users
                        SET
                            email = %s,
                            password_hash = %s,
                            active = TRUE,
                            failed_login_count = 0,
                            locked_until = NULL,
                            updated_at = NOW()
                        WHERE id = %s
                        """,
                        (
                            email,
                            password_hash,
                            user_id,
                        ),
                    )

                cur.execute(
                    """
                    INSERT INTO salon_user_access (
                        user_id,
                        salon_id,
                        active
                    )
                    VALUES (%s, %s, TRUE)
                    ON CONFLICT (user_id, salon_id) DO UPDATE
                    SET
                        active = TRUE,
                        updated_at = NOW()
                    """,
                    (user_id, salon_id),
                )
    except click.ClickException:
        raise
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc

    click.echo(f"Partner login and access ready for {salon_code}: {email}")


@app.cli.command("grant-partner-salon")
@click.option("--salon-code", required=True, help="Salon code from salons.salon_code")
@click.option("--email", required=True, help="Existing partner login email")
def grant_partner_salon_command(
    salon_code: str,
    email: str,
) -> None:
    """Grant an existing dashboard login access to another salon."""
    salon_code = (salon_code or "").strip()
    email = (email or "").strip().lower()

    if not salon_code:
        raise click.ClickException("Salon code is required")
    if len(email) > 254 or "@" not in email:
        raise click.ClickException("Enter a valid email address")
    if not PARTNER_REPORTING.enabled:
        raise click.ClickException("DATABASE_URL is not configured")

    try:
        PARTNER_REPORTING.ensure_schema()

        with PARTNER_REPORTING._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT id
                    FROM salon_users
                    WHERE LOWER(email) = LOWER(%s)
                      AND active = TRUE
                    """,
                    (email,),
                )
                user_row = cur.fetchone()
                if user_row is None:
                    raise click.ClickException(
                        f"No active partner login found for: {email}"
                    )

                cur.execute(
                    """
                    SELECT id
                    FROM salons
                    WHERE salon_code = %s
                      AND active = TRUE
                    """,
                    (salon_code,),
                )
                salon_row = cur.fetchone()
                if salon_row is None:
                    raise click.ClickException(
                        f"No active salon found for code: {salon_code}"
                    )

                cur.execute(
                    """
                    INSERT INTO salon_user_access (
                        user_id,
                        salon_id,
                        active
                    )
                    VALUES (%s, %s, TRUE)
                    ON CONFLICT (user_id, salon_id) DO UPDATE
                    SET
                        active = TRUE,
                        updated_at = NOW()
                    """,
                    (int(user_row[0]), int(salon_row[0])),
                )
    except click.ClickException:
        raise
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc

    click.echo(f"Partner access granted for {salon_code}: {email}")


@app.route("/partner/login", methods=["GET", "POST"])
def partner_login():
    if not _partner_dashboard_ready():
        return (
            render_template(
                "partner.html",
                mode="unavailable",
                error=(
                    "Partner dashboard setup is incomplete. "
                    "Please contact Krezzcut."
                ),
            ),
            503,
        )

    try:
        current_user = _partner_current_user()
    except Exception as exc:
        print(f"🟠 Partner login database check failed: {exc}")
        current_user = None

    if request.method == "GET" and current_user is not None:
        return redirect(url_for("partner_dashboard"))

    error = ""
    email = ""

    if request.method == "POST":
        if not _partner_valid_csrf():
            return (
                render_template(
                    "partner.html",
                    mode="login",
                    error="Your session expired. Please try again.",
                    email="",
                    csrf_token=_partner_csrf_token(),
                ),
                400,
            )

        email = (request.form.get("email") or "").strip().lower()
        password = request.form.get("password") or ""

        if len(email) > 254 or len(password) > 1024:
            error = "Email or password is incorrect."
        else:
            try:
                with _partner_connection() as conn:
                    with conn.cursor() as cur:
                        cur.execute(
                            """
                            SELECT
                                u.id,
                                u.password_hash,
                                u.active,
                                EXISTS (
                                    SELECT 1
                                    FROM salon_user_access AS access
                                    JOIN salons AS s
                                      ON s.id = access.salon_id
                                    WHERE access.user_id = u.id
                                      AND access.active = TRUE
                                      AND s.active = TRUE
                                ) AS has_active_salon,
                                (
                                    u.locked_until IS NOT NULL
                                    AND u.locked_until > NOW()
                                ) AS is_locked
                            FROM salon_users AS u
                            WHERE LOWER(u.email) = LOWER(%s)
                            LIMIT 1
                            """,
                            (email,),
                        )
                        user_row = cur.fetchone()

                        if user_row is None:
                            check_password_hash(
                                _PARTNER_DUMMY_PASSWORD_HASH,
                                password,
                            )
                            error = "Email or password is incorrect."
                        else:
                            user_id = int(user_row[0])
                            password_ok = check_password_hash(
                                str(user_row[1]),
                                password,
                            )
                            account_active = bool(user_row[2]) and bool(user_row[3])
                            is_locked = bool(user_row[4])

                            if not password_ok or not account_active or is_locked:
                                if not password_ok and not is_locked:
                                    cur.execute(
                                        """
                                        UPDATE salon_users
                                        SET
                                            failed_login_count = failed_login_count + 1,
                                            locked_until = CASE
                                                WHEN failed_login_count + 1 >= %s
                                                THEN NOW() + (%s * INTERVAL '1 minute')
                                                ELSE locked_until
                                            END,
                                            updated_at = NOW()
                                        WHERE id = %s
                                        """,
                                        (
                                            PARTNER_LOGIN_MAX_FAILURES,
                                            PARTNER_LOGIN_LOCK_MINUTES,
                                            user_id,
                                        ),
                                    )
                                error = "Email or password is incorrect."
                            else:
                                cur.execute(
                                    """
                                    UPDATE salon_users
                                    SET
                                        failed_login_count = 0,
                                        locked_until = NULL,
                                        last_login_at = NOW(),
                                        updated_at = NOW()
                                    WHERE id = %s
                                    """,
                                    (user_id,),
                                )

                                session.clear()
                                session["partner_user_id"] = user_id
                                session["partner_csrf_token"] = (
                                    secrets.token_urlsafe(32)
                                )
                                session.permanent = True
                                return redirect(url_for("partner_dashboard"))
            except Exception as exc:
                print(f"🟠 Partner login failed safely: {exc}")
                error = "The dashboard is temporarily unavailable."

    return render_template(
        "partner.html",
        mode="login",
        error=error,
        email=email,
        csrf_token=_partner_csrf_token(),
    )


@app.route("/partner/logout", methods=["POST"])
def partner_logout():
    if not _partner_valid_csrf():
        abort(400)
    session.clear()
    return redirect(url_for("partner_login"))


@app.route("/partner/qr-library.js", methods=["GET"])
def partner_qr_library_script():
    response = make_response(
        r"""
(() => {
  "use strict";

  const copyText = async (value) => {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(value);
      return;
    }

    const input = document.createElement("textarea");
    input.value = value;
    input.setAttribute("readonly", "");
    input.style.position = "fixed";
    input.style.opacity = "0";
    document.body.appendChild(input);
    input.select();
    const copied = document.execCommand("copy");
    input.remove();
    if (!copied) {
      throw new Error("Copy failed");
    }
  };

  document.addEventListener("click", async (event) => {
    const copyButton = event.target.closest("[data-copy-link]");
    if (copyButton) {
      const originalLabel = copyButton.textContent;
      try {
        await copyText(copyButton.dataset.copyLink || "");
        copyButton.textContent = "Copied!";
      } catch (_error) {
        copyButton.textContent = "Select link to copy";
        const field = copyButton
          .closest(".qr-link-row")
          ?.querySelector(".qr-link-field");
        if (field) {
          field.focus();
          field.select();
        }
      }
      window.setTimeout(() => {
        copyButton.textContent = originalLabel;
      }, 1800);
      return;
    }

    const printButton = event.target.closest("[data-print-card]");
    if (printButton) {
      const source = document.getElementById(printButton.dataset.printCard || "");
      const printArea = document.getElementById("qr-print-area");
      if (!source || !printArea) {
        return;
      }

      printArea.replaceChildren(source.cloneNode(true));
      document.body.classList.add("qr-printing");
      const preview = printArea.querySelector("img");
      const openPrintDialog = () => window.setTimeout(() => window.print(), 80);
      if (preview && !preview.complete) {
        preview.addEventListener("load", openPrintDialog, { once: true });
        preview.addEventListener("error", openPrintDialog, { once: true });
      } else {
        openPrintDialog();
      }
    }
  });

  window.addEventListener("afterprint", () => {
    document.body.classList.remove("qr-printing");
    document.getElementById("qr-print-area")?.replaceChildren();
  });

})();
""".strip()
    )
    response.headers["Content-Type"] = "application/javascript; charset=utf-8"
    return response


@app.route(
    "/partner/qr/<salon_code>/<stylist_code>.png",
    methods=["GET"],
)
def partner_qr_png(salon_code: str, stylist_code: str):
    if not _partner_dashboard_ready():
        abort(503)

    try:
        current_user = _partner_current_user()
        if current_user is None:
            session.clear()
            return redirect(url_for("partner_login"))

        with _partner_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT
                        s.name,
                        st.display_name
                    FROM salon_user_access AS access
                    JOIN salons AS s
                      ON s.id = access.salon_id
                     AND s.active = TRUE
                    JOIN stylists AS st
                      ON st.salon_id = s.id
                     AND st.active = TRUE
                    WHERE access.user_id = %s
                      AND access.active = TRUE
                      AND s.salon_code = %s
                      AND st.stylist_code = %s
                    LIMIT 1
                    """,
                    (
                        int(current_user["user_id"]),
                        salon_code,
                        stylist_code,
                    ),
                )
                stylist_row = cur.fetchone()
                if stylist_row is None:
                    abort(404)

        partner_link = _partner_link(salon_code, stylist_code)
        if (request.args.get("asset") or "").strip():
            abort(404)

        download = request.args.get("download") == "1"
        if download:
            png_bytes = _partner_qr_card_png_bytes(
                partner_link,
                str(stylist_row[1]),
                str(stylist_row[0]),
            )
            filename = (
                f"{salon_code}-{stylist_code}-krezzcut-card-5x7.png"
            )
        else:
            png_bytes = _partner_qr_png_bytes(partner_link)
            filename = f"{salon_code}-{stylist_code}-krezzcut-qr.png"

        return send_file(
            io.BytesIO(png_bytes),
            mimetype="image/png",
            as_attachment=download,
            download_name=filename,
            max_age=0,
        )
    except Exception as exc:
        if getattr(exc, "code", None) in (404, 503):
            raise
        print(f"🟠 Partner QR generation failed safely: {exc}")
        abort(503)


@app.route(
    "/partner/qr/<salon_code>/<stylist_code>/avery-8471.pdf",
    methods=["GET"],
)
def partner_avery_8471_pdf(salon_code: str, stylist_code: str):
    if not _partner_dashboard_ready():
        abort(503)

    pdf_buffer = None
    try:
        current_user = _partner_current_user()
        if current_user is None:
            session.clear()
            return redirect(url_for("partner_login"))

        with _partner_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT
                        s.name,
                        st.display_name
                    FROM salon_user_access AS access
                    JOIN salons AS s
                      ON s.id = access.salon_id
                     AND s.active = TRUE
                    JOIN stylists AS st
                      ON st.salon_id = s.id
                     AND st.active = TRUE
                    WHERE access.user_id = %s
                      AND access.active = TRUE
                      AND s.salon_code = %s
                      AND st.stylist_code = %s
                    LIMIT 1
                    """,
                    (
                        int(current_user["user_id"]),
                        salon_code,
                        stylist_code,
                    ),
                )
                stylist_row = cur.fetchone()
                if stylist_row is None:
                    abort(404)

        if not _PARTNER_AVERY_PDF_LOCK.acquire(blocking=False):
            response = jsonify(
                {
                    "error": (
                        "Another Avery PDF is being generated. "
                        "Please try again in a few seconds."
                    )
                }
            )
            response.status_code = 429
            response.headers["Retry-After"] = "5"
            return response

        try:
            pdf_buffer = _partner_avery_8471_pdf_buffer(
                _partner_link(salon_code, stylist_code),
                str(stylist_row[1]),
                str(stylist_row[0]),
            )
        finally:
            _PARTNER_AVERY_PDF_LOCK.release()

        response = send_file(
            pdf_buffer,
            mimetype="application/pdf",
            as_attachment=True,
            download_name=(
                f"{salon_code}-{stylist_code}-avery-8471.pdf"
            ),
            max_age=0,
        )
        response.call_on_close(pdf_buffer.close)
        return response
    except Exception as exc:
        if pdf_buffer is not None and not pdf_buffer.closed:
            pdf_buffer.close()
        if getattr(exc, "code", None) in (404, 503):
            raise
        print(f"🟠 Partner Avery 8471 PDF failed safely: {exc}")
        abort(503)


@app.route(
    "/partner/payouts/stylist/<salon_code>/<stylist_code>/mark-paid",
    methods=["POST"],
)
def partner_mark_stylist_paid(
    salon_code: str,
    stylist_code: str,
):
    if not _partner_dashboard_ready():
        abort(503)

    current_user = _partner_current_user()
    if current_user is None:
        session.clear()
        return redirect(url_for("partner_login"))
    if not bool(current_user.get("can_manage_payouts")):
        abort(403)
    if not _partner_valid_csrf():
        abort(400)

    user_id = int(current_user["user_id"])
    redirect_url = url_for(
        "partner_dashboard",
        salon=salon_code,
    ) + "#stylist-payouts"

    try:
        with _partner_connection() as conn:
            with conn.cursor() as cur:
                # Locking the stylist serializes simultaneous Mark Paid clicks
                # for the same payee. The item uniqueness constraint provides
                # a second database-level defense against double payment.
                cur.execute(
                    """
                    SELECT
                        s.id,
                        s.name,
                        st.id,
                        st.display_name
                    FROM salon_user_access AS access
                    JOIN salons AS s
                      ON s.id = access.salon_id
                     AND s.active = TRUE
                    JOIN stylists AS st
                      ON st.salon_id = s.id
                    WHERE access.user_id = %s
                      AND access.active = TRUE
                      AND s.salon_code = %s
                      AND st.stylist_code = %s
                    LIMIT 1
                    FOR UPDATE OF st
                    """,
                    (user_id, salon_code, stylist_code),
                )
                payee_row = cur.fetchone()
                if payee_row is None:
                    abort(404)

                salon_id = int(payee_row[0])
                stylist_id = int(payee_row[2])
                stylist_name = str(payee_row[3])

                cur.execute(
                    """
                    SELECT
                        po.order_id,
                        po.stylist_credit_cents,
                        po.currency
                    FROM partner_orders AS po
                    WHERE po.salon_id = %s
                      AND po.stylist_id = %s
                      AND po.livemode = TRUE
                      AND po.payment_status IN (
                          'paid',
                          'no_payment_required'
                      )
                      AND po.stylist_credit_cents > 0
                      AND NOT EXISTS (
                          SELECT 1
                          FROM partner_payout_items AS item
                          WHERE item.order_id = po.order_id
                            AND item.payout_type = 'stylist_credit'
                      )
                    ORDER BY po.paid_at ASC, po.order_id ASC
                    FOR UPDATE OF po
                    """,
                    (salon_id, stylist_id),
                )
                unpaid_rows = cur.fetchall()

                if not unpaid_rows:
                    session["partner_notice"] = {
                        "kind": "success",
                        "message": (
                            f"{stylist_name} has no unpaid stylist credits."
                        ),
                    }
                    return redirect(redirect_url)

                currencies = {
                    str(row[2] or "usd").strip().lower()
                    for row in unpaid_rows
                }
                if len(currencies) != 1:
                    raise RuntimeError(
                        "Cannot combine multiple currencies in one payout"
                    )

                currency = next(iter(currencies))
                payout_amount_cents = sum(
                    int(row[1] or 0)
                    for row in unpaid_rows
                )
                if payout_amount_cents <= 0:
                    raise RuntimeError("Payout amount must be positive")

                cur.execute(
                    """
                    INSERT INTO partner_payouts (
                        payout_type,
                        salon_id,
                        stylist_id,
                        amount_cents,
                        currency,
                        paid_at,
                        created_by_user_id
                    )
                    VALUES (
                        'stylist_credit',
                        %s,
                        %s,
                        %s,
                        %s,
                        NOW(),
                        %s
                    )
                    RETURNING id
                    """,
                    (
                        salon_id,
                        stylist_id,
                        payout_amount_cents,
                        currency,
                        user_id,
                    ),
                )
                payout_id = int(cur.fetchone()[0])

                cur.executemany(
                    """
                    INSERT INTO partner_payout_items (
                        payout_id,
                        payout_type,
                        order_id,
                        amount_cents
                    )
                    VALUES (%s, 'stylist_credit', %s, %s)
                    """,
                    [
                        (
                            payout_id,
                            str(row[0]),
                            int(row[1]),
                        )
                        for row in unpaid_rows
                    ],
                )

        session["partner_notice"] = {
            "kind": "success",
            "message": (
                f"Marked {_money(payout_amount_cents)} paid to "
                f"{stylist_name} for {len(unpaid_rows)} "
                f"sale{'s' if len(unpaid_rows) != 1 else ''}."
            ),
        }
        return redirect(redirect_url)
    except Exception as exc:
        if getattr(exc, "code", None) in (400, 403, 404, 503):
            raise
        print(f"🟠 Manual stylist payout failed safely: {exc}")
        session["partner_notice"] = {
            "kind": "error",
            "message": (
                "The payout was not recorded. No sales were changed. "
                "Please try again."
            ),
        }
        return redirect(redirect_url)


# ----------------------------
# Read-only Krezzcut order management
# ----------------------------
def _order_tracking_values(value):
    """Recognize tracking fields without assuming an undocumented payload shape."""
    found = []
    if isinstance(value, dict):
        for key, item in value.items():
            normalized = re.sub(r'[^a-z]', '', str(key).lower())
            if normalized in ('trackingnumber', 'trackingnumbers', 'trackingcode'):
                candidates = item if isinstance(item, list) else [item]
                for candidate in candidates:
                    if isinstance(candidate, (str, int)) and str(candidate).strip():
                        found.append(str(candidate).strip())
            elif isinstance(item, (dict, list)):
                found.extend(_order_tracking_values(item))
    elif isinstance(value, list):
        for item in value:
            found.extend(_order_tracking_values(item))
    return list(dict.fromkeys(found))


def _admin_order_summary(order_id, order):
    payment = order.get('payment') or {}
    shipping = order.get('shipping') or {}
    slant = order.get('slant') or {}
    fulfillment = order.get('fulfillment') or {}
    created = _parse_utcish(payment.get('created') or order.get('created_at'))
    age_hours = max(0, (datetime.utcnow() - created).total_seconds() / 3600) if created else None
    return dict(
        id=order_id, name=str(shipping.get('fullName') or shipping.get('name') or 'Unknown'),
        email=str(shipping.get('email') or payment.get('email') or ''),
        date=created.strftime('%b %d, %Y · %H:%M UTC') if created else 'Unknown',
        age=int(age_hours // 24) if age_hours is not None else None,
        age_hours=age_hours, payment=payment.get('status'),
        amount=safe_int(payment.get('amount_total'), 0),
        stripe_session=str(payment.get('stripe_session_id') or ''),
        status=str(order.get('status') or 'unknown'),
        slant_id=str(slant.get('publicOrderId') or fulfillment.get('slant_public_id') or ''),
        slant_step=str(slant.get('step') or ''), shipping=shipping,
        items=order.get('items') or [],
        tracking=list(dict.fromkeys(_order_tracking_values(fulfillment) + _order_tracking_values(shipping))),
        local_shipment=str(fulfillment.get('shipment_status') or fulfillment.get('status') or ''),
        error=bool(order.get('slant_error') or slant.get('last_error')),
        remote_status='Not checked', remote_fulfillment=None, remote_address={},
        arrive_by='', updated='', attention=[], checked=False,
    )


def _admin_slant_lookup(row):
    if not row['slant_id']:
        row['remote_status'] = 'Not submitted'
        return row
    try:
        # Only a single order GET; never create, process or retry an order.
        from urllib.parse import quote
        response = requests.get(
            f"{CFG.slant_orders_endpoint.rstrip('/')}/{quote(row['slant_id'], safe='')}",
            headers=slant_headers(), timeout=(3, 5), allow_redirects=False,
        )
        if response.status_code != 200:
            raise RuntimeError('Lookup failed')
        remote = (response.json().get('data') or {}).get('order') or {}
        if remote.get('publicId') != row['slant_id']:
            raise RuntimeError('Order ID mismatch')
        row['remote_status'] = str(remote.get('status') or 'UNKNOWN').upper()
        row['arrive_by'] = remote.get('arriveByDate') or ''
        row['updated'] = remote.get('updatedAt') or ''
        row['remote_fulfillment'] = remote.get('fulfillment')
        row['remote_address'] = ((remote.get('customer') or {}).get('details') or {}).get('address') or {}
        row['tracking'] = list(dict.fromkeys(row['tracking'] + _order_tracking_values(row['remote_fulfillment'])))
        row['checked'] = True
    except Exception:
        row['remote_status'] = 'Lookup unavailable'
        row['attention'].append('Unable to verify Slant status')
    return row


def _admin_order_alerts(row):
    age = row['age_hours']
    status = row['remote_status']
    shipped = status in ('SHIPPED', 'DELIVERED', 'IN_TRANSIT')
    if not row['slant_id'] and (age is None or age >= .25):
        row['attention'].append('Not submitted to Slant — review')
    if row['status'] == 'slant_failed' or row['error']:
        row['attention'].append('Submission error recorded')
    if row['checked']:
        if status in ('FAILED', 'CANCELED', 'CANCELLED'):
            row['attention'].append('Manufacturing exception')
        if status == 'PRINTING' and age is not None and age >= 72:
            row['attention'].append('Printing review needed (3+ days)')
        if age is not None and age >= 168 and not shipped and not row['tracking']:
            row['attention'].append('Shipping overdue — review (7+ days)')
        if shipped and not row['tracking']:
            row['attention'].append('Missing tracking number')
        if status == 'UNKNOWN':
            row['attention'].append('Unknown Slant status')
        if row['local_shipment'].upper() in ('SHIPPED', 'DELIVERED', 'IN_TRANSIT') and not shipped:
            row['attention'].append('Local shipment and Slant status disagree')
    return row


@app.route('/partner/orders', methods=['GET', 'POST'])
def partner_order_management():
    from concurrent.futures import ThreadPoolExecutor
    current_user = _partner_current_user()
    if current_user is None or not current_user.get('can_manage_orders'):
        abort(403)
    if request.method == 'POST' and not _partner_valid_csrf():
        abort(400)
    # POST keeps customer search terms out of URLs/access logs.
    query = (request.form.get('q') or '').strip()[:200]
    page = max(1, safe_int(request.form.get('page'), 1))
    page_size = 10
    rows = []
    for order_id, order in STORE.all_orders().items():
        payment = order.get('payment') or {}
        if payment.get('livemode') is not True:
            continue
        if payment.get('status') not in ('paid', 'no_payment_required'):
            continue
        rows.append(_admin_order_summary(order_id, order))
    rows.sort(key=lambda r: r['age_hours'] if r['age_hours'] is not None else float('inf'))
    total = len(rows)
    if query:
        rows = [r for r in rows if query.casefold() in ' '.join(
            r[k] for k in ('name', 'email', 'id', 'slant_id', 'stripe_session')
        ).casefold()]
    matched = len(rows)
    pages = max(1, (matched + page_size - 1) // page_size)
    page = min(page, pages)
    rows = rows[(page - 1) * page_size:page * page_size]
    with ThreadPoolExecutor(max_workers=5) as pool:
        rows = list(pool.map(_admin_slant_lookup, rows))
    rows = [_admin_order_alerts(r) for r in rows]
    return render_template('orders.html', current_user=current_user, rows=rows,
        query=query, total=total, matched=matched, page=page, pages=pages,
        needs_attention=sum(bool(r['attention']) for r in rows),
        printing=sum(r['remote_status'] == 'PRINTING' for r in rows),
        shipped=sum(r['remote_status'] in ('SHIPPED', 'DELIVERED', 'IN_TRANSIT') for r in rows),
        checked_at=datetime.now(timezone.utc).strftime('%b %d, %Y · %H:%M UTC'),
        csrf_token=_partner_csrf_token())


@app.route("/partner", methods=["GET"])
def partner_dashboard():
    if not _partner_dashboard_ready():
        return redirect(url_for("partner_login"))

    try:
        current_user = _partner_current_user()
        if current_user is None:
            session.clear()
            return redirect(url_for("partner_login"))

        user_id = int(current_user["user_id"])
        requested_salon_code = (request.args.get("salon") or "").strip()
        selected_salon = None

        if requested_salon_code:
            selected_salon = next(
                (
                    salon
                    for salon in current_user["salons"]
                    if salon["salon_code"] == requested_salon_code
                ),
                None,
            )
            if selected_salon is None:
                return (
                    render_template(
                        "partner.html",
                        mode="unavailable",
                        error="You do not have access to that salon.",
                    ),
                    403,
                )
        selected_salon_id = (
            int(selected_salon["salon_id"])
            if selected_salon is not None
            else None
        )

        with _partner_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT
                        COUNT(*)::BIGINT,
                        COALESCE(SUM(po.amount_total_cents), 0)::BIGINT,
                        COALESCE(SUM(po.stylist_credit_cents), 0)::BIGINT,
                        COALESCE(SUM(po.salon_share_cents), 0)::BIGINT
                    FROM partner_orders AS po
                    JOIN salon_user_access AS access
                      ON access.salon_id = po.salon_id
                     AND access.user_id = %s
                     AND access.active = TRUE
                    JOIN salons AS s
                      ON s.id = po.salon_id
                     AND s.active = TRUE
                    WHERE po.livemode = TRUE
                      AND po.payment_status IN ('paid', 'no_payment_required')
                    """,
                    (user_id,),
                )
                totals_row = cur.fetchone() or (0, 0, 0, 0)

                cur.execute(
                    """
                    SELECT
                        COALESCE(SUM(pp.amount_cents), 0)::BIGINT,
                        MAX(pp.paid_at)
                    FROM partner_payouts AS pp
                    JOIN salon_user_access AS access
                      ON access.salon_id = pp.salon_id
                     AND access.user_id = %s
                     AND access.active = TRUE
                    JOIN salons AS s
                      ON s.id = pp.salon_id
                     AND s.active = TRUE
                    WHERE pp.payout_type = 'stylist_credit'
                    """,
                    (user_id,),
                )
                payout_totals_row = cur.fetchone() or (0, None)

                cur.execute(
                    """
                    SELECT
                        s.id,
                        s.salon_code,
                        s.name,
                        s.location_label,
                        COALESCE(sc.active_stylist_count, 0)::BIGINT,
                        COUNT(po.order_id)::BIGINT,
                        COALESCE(SUM(po.amount_total_cents), 0)::BIGINT,
                        COALESCE(SUM(po.stylist_credit_cents), 0)::BIGINT,
                        COALESCE(SUM(po.salon_share_cents), 0)::BIGINT,
                        COALESCE(pt.stylist_paid_cents, 0)::BIGINT,
                        pt.last_stylist_payout_at
                    FROM salon_user_access AS access
                    JOIN salons AS s
                      ON s.id = access.salon_id
                     AND s.active = TRUE
                    LEFT JOIN partner_orders AS po
                      ON po.salon_id = s.id
                     AND po.livemode = TRUE
                     AND po.payment_status IN ('paid', 'no_payment_required')
                    LEFT JOIN (
                        SELECT
                            salon_id,
                            COUNT(*)::BIGINT AS active_stylist_count
                        FROM stylists
                        WHERE active = TRUE
                        GROUP BY salon_id
                    ) AS sc
                      ON sc.salon_id = s.id
                    LEFT JOIN (
                        SELECT
                            salon_id,
                            SUM(amount_cents)::BIGINT AS stylist_paid_cents,
                            MAX(paid_at) AS last_stylist_payout_at
                        FROM partner_payouts
                        WHERE payout_type = 'stylist_credit'
                        GROUP BY salon_id
                    ) AS pt
                      ON pt.salon_id = s.id
                    WHERE access.user_id = %s
                      AND access.active = TRUE
                    GROUP BY
                        s.id,
                        s.salon_code,
                        s.name,
                        s.location_label,
                        sc.active_stylist_count,
                        pt.stylist_paid_cents,
                        pt.last_stylist_payout_at
                    ORDER BY
                        COUNT(po.order_id) DESC,
                        s.name ASC,
                        s.location_label ASC
                    """,
                    (user_id,),
                )
                salon_rows = cur.fetchall()

                qr_rows = []
                stylist_rows = []
                order_rows = []
                payout_history_rows = []
                if selected_salon_id is not None:
                    cur.execute(
                        """
                        SELECT
                            s.salon_code,
                            s.name,
                            s.location_label,
                            st.stylist_code,
                            st.display_name
                        FROM salon_user_access AS access
                        JOIN salons AS s
                          ON s.id = access.salon_id
                         AND s.active = TRUE
                        JOIN stylists AS st
                          ON st.salon_id = s.id
                         AND st.active = TRUE
                        WHERE access.user_id = %s
                          AND access.salon_id = %s
                          AND access.active = TRUE
                        ORDER BY
                            st.display_name ASC,
                            st.id ASC
                        """,
                        (user_id, selected_salon_id),
                    )
                    qr_rows = cur.fetchall()

                    cur.execute(
                        """
                        WITH order_totals AS (
                            SELECT
                                po.stylist_id,
                                COUNT(po.order_id)::BIGINT AS sales,
                                COALESCE(
                                    SUM(po.amount_total_cents),
                                    0
                                )::BIGINT AS customer_revenue_cents,
                                COALESCE(
                                    SUM(po.stylist_credit_cents),
                                    0
                                )::BIGINT AS earned_cents,
                                COALESCE(
                                    SUM(po.salon_share_cents),
                                    0
                                )::BIGINT AS salon_share_cents
                            FROM partner_orders AS po
                            WHERE po.salon_id = %s
                              AND po.livemode = TRUE
                              AND po.payment_status IN (
                                  'paid',
                                  'no_payment_required'
                              )
                            GROUP BY po.stylist_id
                        ),
                        payout_totals AS (
                            SELECT
                                pp.stylist_id,
                                COALESCE(
                                    SUM(pp.amount_cents),
                                    0
                                )::BIGINT AS paid_cents,
                                MAX(pp.paid_at) AS last_payout_at
                            FROM partner_payouts AS pp
                            WHERE pp.salon_id = %s
                              AND pp.payout_type = 'stylist_credit'
                            GROUP BY pp.stylist_id
                        )
                        SELECT
                            st.id,
                            st.display_name,
                            st.stylist_code,
                            COALESCE(ot.sales, 0)::BIGINT,
                            COALESCE(
                                ot.customer_revenue_cents,
                                0
                            )::BIGINT,
                            COALESCE(ot.earned_cents, 0)::BIGINT,
                            COALESCE(ot.salon_share_cents, 0)::BIGINT,
                            COALESCE(pt.paid_cents, 0)::BIGINT,
                            GREATEST(
                                COALESCE(ot.earned_cents, 0)
                                - COALESCE(pt.paid_cents, 0),
                                0
                            )::BIGINT AS owed_cents,
                            pt.last_payout_at
                        FROM salon_user_access AS access
                        JOIN salons AS s
                          ON s.id = access.salon_id
                         AND s.active = TRUE
                        JOIN stylists AS st
                          ON st.salon_id = s.id
                        LEFT JOIN order_totals AS ot
                          ON ot.stylist_id = st.id
                        LEFT JOIN payout_totals AS pt
                          ON pt.stylist_id = st.id
                        WHERE access.user_id = %s
                          AND access.salon_id = %s
                          AND access.active = TRUE
                        ORDER BY
                            COALESCE(ot.sales, 0) DESC,
                            st.display_name ASC
                        """,
                        (
                            selected_salon_id,
                            selected_salon_id,
                            user_id,
                            selected_salon_id,
                        ),
                    )
                    stylist_rows = cur.fetchall()

                cur.execute(
                    """
                    SELECT
                        po.order_id,
                        po.paid_at,
                        st.display_name,
                        s.name,
                        s.location_label,
                        po.amount_total_cents,
                        po.payment_status
                    FROM partner_orders AS po
                    JOIN salon_user_access AS access
                      ON access.salon_id = po.salon_id
                     AND access.user_id = %s
                     AND access.active = TRUE
                    JOIN salons AS s
                      ON s.id = po.salon_id
                     AND s.active = TRUE
                    JOIN stylists AS st
                      ON st.id = po.stylist_id
                     AND st.salon_id = po.salon_id
                    WHERE po.livemode = TRUE
                      AND po.payment_status IN ('paid', 'no_payment_required')
                      AND po.salon_id = %s
                    ORDER BY po.paid_at DESC
                    LIMIT 50
                    """,
                    (user_id, selected_salon_id),
                )
                order_rows = cur.fetchall()

                cur.execute(
                    """
                    SELECT
                        pp.id,
                        pp.paid_at,
                        s.name,
                        s.location_label,
                        st.display_name,
                        pp.amount_cents,
                        pp.currency,
                        COUNT(item.order_id)::BIGINT,
                        ARRAY_AGG(
                            item.order_id
                            ORDER BY item.order_id
                        )
                    FROM partner_payouts AS pp
                    JOIN salon_user_access AS access
                      ON access.salon_id = pp.salon_id
                     AND access.user_id = %s
                     AND access.active = TRUE
                    JOIN salons AS s
                      ON s.id = pp.salon_id
                     AND s.active = TRUE
                    JOIN stylists AS st
                      ON st.id = pp.stylist_id
                     AND st.salon_id = pp.salon_id
                    JOIN partner_payout_items AS item
                      ON item.payout_id = pp.id
                     AND item.payout_type = pp.payout_type
                    WHERE pp.payout_type = 'stylist_credit'
                      AND pp.salon_id = %s
                    GROUP BY
                        pp.id,
                        pp.paid_at,
                        s.name,
                        s.location_label,
                        st.display_name,
                        pp.amount_cents,
                        pp.currency
                    ORDER BY pp.paid_at DESC, pp.id DESC
                    LIMIT 100
                    """,
                    (user_id, selected_salon_id),
                )
                payout_history_rows = cur.fetchall()

        total_stylist_earned_cents = int(totals_row[2] or 0)
        total_stylist_paid_cents = int(payout_totals_row[0] or 0)
        totals = {
            "paid_sales": int(totals_row[0] or 0),
            "customer_revenue_cents": int(totals_row[1] or 0),
            "stylist_credits_cents": total_stylist_earned_cents,
            "stylist_paid_cents": total_stylist_paid_cents,
            "stylist_owed_cents": max(
                0,
                total_stylist_earned_cents - total_stylist_paid_cents,
            ),
            "last_stylist_payout_at": payout_totals_row[1],
            "salon_share_cents": int(totals_row[3] or 0),
        }
        salon_breakdown = [
            {
                "salon_id": int(row[0]),
                "salon_code": str(row[1]),
                "salon_name": str(row[2]),
                "location_label": str(row[3] or ""),
                "active_stylist_count": int(row[4] or 0),
                "paid_sales": int(row[5] or 0),
                "customer_revenue_cents": int(row[6] or 0),
                "stylist_credits_cents": int(row[7] or 0),
                "salon_share_cents": int(row[8] or 0),
                "stylist_paid_cents": int(row[9] or 0),
                "stylist_owed_cents": max(
                    0,
                    int(row[7] or 0) - int(row[9] or 0),
                ),
                "last_stylist_payout_at": row[10],
            }
            for row in salon_rows
        ]
        selected_salon_summary = next(
            (
                salon
                for salon in salon_breakdown
                if selected_salon is not None
                and salon["salon_code"] == selected_salon["salon_code"]
            ),
            None,
        )
        stylists = [
            {
                "stylist_id": int(row[0]),
                "display_name": str(row[1]),
                "stylist_code": str(row[2]),
                "sales": int(row[3] or 0),
                "customer_revenue_cents": int(row[4] or 0),
                "stylist_credits_cents": int(row[5] or 0),
                "salon_share_cents": int(row[6] or 0),
                "stylist_paid_cents": int(row[7] or 0),
                "stylist_owed_cents": int(row[8] or 0),
                "last_payout_at": row[9],
                "mark_paid_url": url_for(
                    "partner_mark_stylist_paid",
                    salon_code=str(selected_salon["salon_code"]),
                    stylist_code=str(row[2]),
                ),
            }
            for row in stylist_rows
        ]
        qr_stylists = []
        for row in qr_rows:
            salon_code = str(row[0])
            stylist_code = str(row[3])
            qr_stylists.append(
                {
                    "salon_code": salon_code,
                    "salon_name": str(row[1]),
                    "location_label": str(row[2] or ""),
                    "stylist_code": stylist_code,
                    "display_name": str(row[4]),
                    "partner_link": _partner_link(
                        salon_code,
                        stylist_code,
                    ),
                    "qr_preview_url": url_for(
                        "partner_qr_png",
                        salon_code=salon_code,
                        stylist_code=stylist_code,
                    ),
                    "qr_download_url": url_for(
                        "partner_qr_png",
                        salon_code=salon_code,
                        stylist_code=stylist_code,
                        download="1",
                    ),
                    "avery_pdf_download_url": url_for(
                        "partner_avery_8471_pdf",
                        salon_code=salon_code,
                        stylist_code=stylist_code,
                    ),
                }
            )
        orders = [
            {
                "order_id": str(row[0]),
                "paid_at": row[1],
                "stylist_name": str(row[2]),
                "salon_name": str(row[3]),
                "location_label": str(row[4] or ""),
                "amount_total_cents": int(row[5] or 0),
                "payment_status": str(row[6] or "unknown"),
            }
            for row in order_rows
        ]
        payout_history = [
            {
                "payout_id": int(row[0]),
                "paid_at": row[1],
                "salon_name": str(row[2]),
                "location_label": str(row[3] or ""),
                "stylist_name": str(row[4]),
                "amount_cents": int(row[5] or 0),
                "currency": str(row[6] or "usd").upper(),
                "sales_count": int(row[7] or 0),
                "order_ids": [str(order_id) for order_id in (row[8] or [])],
            }
            for row in payout_history_rows
        ]
        partner_notice = session.pop("partner_notice", None)

        return render_template(
            "partner.html",
            mode="dashboard",
            current_user=current_user,
            totals=totals,
            salon_breakdown=salon_breakdown,
            selected_salon=selected_salon,
            selected_salon_summary=selected_salon_summary,
            stylists=stylists,
            qr_stylists=qr_stylists,
            orders=orders,
            payout_history=payout_history,
            partner_notice=partner_notice,
            csrf_token=_partner_csrf_token(),
        )
    except Exception as exc:
        print(f"🟠 Partner dashboard failed safely: {exc}")
        return (
            render_template(
                "partner.html",
                mode="unavailable",
                error="The dashboard is temporarily unavailable.",
            ),
            503,
        )


# ----------------------------
# Routes
# ----------------------------
@app.route("/")
def index():
    return "✅ Krezz server is live (Stripe + Slant)."


@app.route("/health")
def health():
    return jsonify(
        {
            "ok": True,
            "time": utc_iso(),
            "version": APP_VERSION,
            "slant_enabled": CFG.slant_enabled,
            "slant_auto_submit": CFG.slant_auto_submit,
            "slant_base_url": CFG.slant_base_url,
            "has_slant_platform_id": bool((CFG.slant_platform_id or "").strip()),
            "has_slant_webhook_secret": bool((CFG.slant_webhook_secret or "").strip()),
            "public_base_url": CFG.public_base_url,
            "upload_dir": CFG.upload_dir,
            "orders": STORE.count(),
            "filaments_cache_ttl_sec": _FILAMENT_CACHE_TTL_SEC,
            "slant_file_url_field": CFG.slant_file_url_field,
            "slant_stl_route": CFG.slant_stl_route,
            "slant_upload_method": "direct_presigned",
            "build_marker": "presigned-direct-upload-public-monitor-admin-2026-07-17",
            "monitor_configured": bool((CFG.monitor_api_key or "").strip()),
            "admin_configured": bool((CFG.admin_api_key or "").strip()),
            "partner_reporting_configured": PARTNER_REPORTING.enabled,
            "partner_dashboard_configured": _partner_dashboard_ready(),
            "public_monitor_enabled": True,
            "monitor_stuck_minutes": CFG.monitor_stuck_minutes,
            "monitor_lookback_hours": CFG.monitor_lookback_hours,
        }
    )


@app.route("/daily-capacity", methods=["GET"])
def daily_capacity():
    """Read-only, anonymous capacity snapshot for the iOS checkout counter.

    'used' includes paid molds AND currently reserved Stripe sessions, so
    the customer-facing counter must not call this a sold-order count.
    The existing atomic reservation at checkout remains authoritative.
    """
    info = QUOTA.stats()
    cap = max(0, int(info.get("cap") or 0))
    paid = max(0, int(info.get("paid_count") or 0))
    reserved = max(0, int(info.get("reserved_count") or 0))
    used = paid + reserved
    response = jsonify({
        "day": info.get("day"),
        "limit": cap,
        "used": used,
        "remaining": max(0, cap - used) if cap else None,
        "next_reset": info.get("next_reset"),
    })
    response.headers["Cache-Control"] = "no-store, max-age=0"
    return response


@app.route("/monitor/status", methods=["GET"])
def monitor_status():
    """Private read-only operational status. Never retries or changes an order."""
    if not _monitor_authorized():
        return jsonify({"error": "unauthorized"}), 401
    return jsonify(_build_monitor_status())


@app.route("/monitor/public-status", methods=["GET"])
def monitor_public_status():
    """
    Public, read-only summary for external uptime checkers.

    Deliberately excludes order IDs, customer details, addresses, payment data,
    error messages, signed URLs, and all other sensitive order information.
    It never retries, submits, or changes an order.
    """
    full = _build_monitor_status()
    configuration = full.get("configuration") or {}
    orders = full.get("orders") or {}
    disk = full.get("disk") or {}

    return jsonify(
        {
            "ok": bool(full.get("ok")),
            "time": full.get("time"),
            "version": APP_VERSION,
            "build_marker": "presigned-direct-upload-public-monitor-admin-2026-07-17",
            "configuration": {
                "slant_enabled": bool(configuration.get("slant_enabled")),
                "slant_auto_submit": bool(configuration.get("slant_auto_submit")),
                "slant_upload_method": configuration.get("slant_upload_method"),
                "slant_recover_pending": bool(configuration.get("slant_recover_pending")),
                "monitor_stuck_minutes": configuration.get("monitor_stuck_minutes"),
                "monitor_lookback_hours": configuration.get("monitor_lookback_hours"),
            },
            "orders": {
                "total_saved": orders.get("total_saved"),
                "submitted_in_lookback": orders.get("submitted_in_lookback"),
                "failed_count": orders.get("failed_count"),
                "stuck_count": orders.get("stuck_count"),
                "waiting_for_stl_count": orders.get("waiting_for_stl_count"),
                "retrying_count": orders.get("retrying_count"),
                "last_successful_slant_order_at": orders.get("last_successful_slant_order_at"),
            },
            "disk": {
                "percent_used": disk.get("percent_used"),
                "warning": bool(disk.get("warning")),
                "urgent": bool(disk.get("urgent")),
            },
        }
    )


# --- success/cancel pages ---
@app.route("/success", methods=["GET"])
def success():
    session_id = (request.args.get("session_id") or "").strip()
    order_id = (request.args.get("order_id") or "").strip()

    receipt_url = ""
    try:
        if session_id:
            stripe_session = stripe.checkout.Session.retrieve(
                session_id,
                expand=["payment_intent.charges"]
            )
            s = stripe_to_dict(stripe_session)

            if not order_id:
                order_id = ((s.get("metadata") or {}).get("order_id") or "").strip()

            pi = s.get("payment_intent") or {}
            charges = (pi.get("charges") or {}).get("data") or []
            if charges and isinstance(charges[0], dict):
                receipt_url = charges[0].get("receipt_url") or ""
    except Exception as e:
        print(f"⚠️ success() receipt lookup failed: {e}")

    app_url = f"krezzapp://order-confirmed?order_id={order_id}&session_id={session_id}"

    esc_order = html.escape(order_id or "")
    esc_sess = html.escape(session_id or "")
    esc_app = html.escape(app_url)

    receipt_html = ""
    if receipt_url:
        receipt_html = f'<p><a href="{html.escape(receipt_url)}" target="_blank">View card receipt</a></p>'

    page = f"""
<!doctype html>
<html>
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Payment successful</title>
</head>
<body style="font-family:-apple-system,system-ui; padding:24px;">
  <h2>✅ Payment successful</h2>
  <p><b>Order ID:</b> {esc_order if esc_order else "unknown"}</p>
  <p><b>Session:</b><br><code style="word-break:break-all;">{esc_sess}</code></p>

  <p style="margin-top:18px;">
    <a id="openApp" href="{esc_app}" style="font-size:18px;">Open Krezz App</a>
  </p>
  {receipt_html}

  <p style="color:#666; margin-top:18px;">
    If the app doesn’t open automatically, tap “Open Krezz App”.
  </p>

  <script>
    setTimeout(function () {{
      window.location.href = "{esc_app}";
    }}, 350);
  </script>
</body>
</html>
"""
    return make_response(page, 200)


@app.route("/cancel", methods=["GET"])
def cancel():
    order_id = (request.args.get("order_id") or "").strip()

    # A visit to /cancel does not expire the Stripe Checkout Session.
    # Keep its reservation until Stripe sends checkout.session.expired.
    # Releasing it on this public GET would risk charging customer #101.

    esc_order = html.escape(order_id)
    page = f"""
<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Payment canceled</title></head>
<body style="font-family:-apple-system,system-ui; padding:24px;">
  <h2>❌ Payment canceled</h2>
  <p>Order ID: <b>{esc_order if esc_order else "unknown"}</b></p>
  <p><a href="krezzapp://checkout-canceled?order_id={esc_order}">Return to Krezz App</a></p>
</body></html>
"""
    return make_response(page, 200)



# --- uploads + STL serving ---
@app.route("/upload", methods=["POST"])
def upload_stl():
    job_id = (request.form.get("job_id") or "").strip()
    order_id = (request.form.get("order_id") or "").strip()
    file = request.files.get("file")

    if not job_id or not file:
        return jsonify({"error": "Missing job_id or file"}), 400

    if not _valid_stl_job_id(job_id):
        return jsonify({"error": "Invalid job_id", "code": "INVALID_STL"}), 400

    save_path = stl_path_for(job_id)
    try:
        stl_info = _save_validated_stl(file, job_id)
    except STLValidationError as exc:
        print(f"⚠️ STL rejected job_id={job_id}: {exc}")
        return jsonify({
            "success": False,
            "error": "The mold file is incomplete or invalid. Please regenerate the mold and try again.",
            "code": "INVALID_STL",
        }), 422
    except OSError as exc:
        print(f"❌ STL save failed job_id={job_id}: {exc}")
        return jsonify({"success": False, "error": "Could not save mold file. Please try again."}), 500

    if stl_info["repaired_extra_cr"]:
        print(f"🛠 STL_EXTRA_CR_REPAIRED job_id={job_id} triangles={stl_info['triangles']}")
    print(f"✅ Uploaded STL job_id={job_id} -> {save_path} order_id={order_id or 'none'} "
          f"triangles={stl_info['triangles']} size_bytes={stl_info['size_bytes']}")

    if order_id:

        def _note_upload(order_obj: Dict[str, Any]):
            u = order_obj.get("uploads") or []
            u.append({"job_id": job_id, "path": save_path, "at": utc_iso()})
            order_obj["uploads"] = u[-50:]
            return order_obj, True

        STORE.update(order_id, _note_upload)

        if CFG.slant_enabled and CFG.slant_auto_submit and CFG.auto_submit_on_upload_if_paid:
            order = STORE.get(order_id) or {}
            if order.get("status") == "paid_waiting_for_stl":
                missing = missing_stls_for_items(order.get("items") or [])
                if not missing:
                    print(f"➡️ Upload completed missing STLs resolved; queueing Slant submit: order_id={order_id}")
                    submit_to_slant_async(order_id)

    return jsonify({"success": True, "job_id": job_id, "path": save_path})


# Physical molds are not public digital products. Slant receives each STL
# through the server-side presigned direct-upload flow in slant_upload_stl().
# Retain old paths for compatibility, but never serve the files to customers.
@app.route("/stl-raw/<job_id>.stl", methods=["GET", "HEAD"])
def serve_stl_raw(job_id: str):
    return abort(404)


@app.route("/stl-full/<job_id>.stl", methods=["GET", "HEAD"])
def serve_stl_full(job_id: str):
    return abort(404)


@app.route("/debug/stl/info/<job_id>", methods=["GET"])
def debug_stl_info(job_id: str):
    denied = _require_admin()
    if denied is not None:
        return denied
    p = stl_path_for(job_id)
    if not os.path.exists(p):
        return jsonify({"ok": False, "error": "not found", "path": p}), 404
    size = os.path.getsize(p)
    return jsonify(
        {
            "ok": True,
            "job_id": job_id,
            "path": p,
            "size_bytes": size,
            "customer_downloads_enabled": False,
        }
    )


# --- checkout session ---
@app.route("/create-checkout-session", methods=["POST"])
def create_checkout_session():
    try:
        data = request.get_json(silent=True) or {}
        print("📥 /create-checkout-session payload:", {"keys": list(data.keys())})

        items = data.get("items", []) or []
        shipping_info = data.get("shippingInfo", {}) or {}
        if not items:
            return jsonify({"error": "No items provided"}), 400

        order_id = (data.get("order_id") or "").strip() or str(uuid.uuid4())

        salon_id = str(data.get("salon_id") or "").strip()
        stylist_id = str(data.get("stylist_id") or "").strip()

        if bool(salon_id) != bool(stylist_id):
            return (
                jsonify(
                    {
                        "error": "salon_id and stylist_id must be provided together",
                    }
                ),
                400,
            )

        # Stripe metadata values must be strings and should stay compact.
        if len(salon_id) > 200 or len(stylist_id) > 200:
            return jsonify({"error": "Partner attribution value is too long"}), 400

        email = (shipping_info.get("email") or "").strip() or None
        if email:
            shipping_info["email"] = email

        if not isinstance(items, list) or not all(isinstance(it, dict) for it in items):
            return jsonify({"error": "Invalid items payload"}), 400

        normalized_items = []
        for it in items:
            job_id = (it.get("job_id") or it.get("jobId") or "").strip()
            if not job_id:
                return (
                    jsonify(
                        {
                            "error": "Missing job_id on item. You must use the SAME job_id you uploaded as the STL filename.",
                            "hint": "Upload STL first with /upload (job_id), then send that same job_id in /create-checkout-session.",
                        }
                    ),
                    400,
                )

            quantity = safe_int(it.get("quantity", 1), 0)
            if quantity < 1:
                return jsonify({"error": "Each item must have a positive quantity"}), 400
            it["job_id"] = job_id
            it["quantity"] = quantity
            normalized_items.append(it)

        # Every line item currently flows to Slant for printing, regardless of
        # its client-supplied "type". Count ALL quantities so a forged type of
        # "digital" cannot bypass the physical production cap.
        mold_units = sum(it["quantity"] for it in normalized_items)

        if CFG.require_stl_before_checkout:
            missing = missing_stls_for_items(normalized_items)
            if missing:
                return (
                    jsonify(
                        {
                            "error": "A mold file is missing or invalid. Please regenerate or upload the mold and try again. You have not been charged.",
                            "missing_job_ids": missing,
                            "hint": "Make sure iOS uses the same job_id for upload AND checkout.",
                        }
                    ),
                    409,
                )

        # Never reuse an order ID after payment; this also protects the
        # existing Stripe idempotency key (checkout_{order_id}).
        previous_order = STORE.get(order_id) or {}
        if (previous_order.get("payment") or {}).get("fulfillment_allowed"):
            return jsonify({
                "error": "This order has already been paid. Start a new checkout.",
                "code": "ORDER_ALREADY_PAID",
            }), 409

        q_ok, q_info = QUOTA.reserve(order_id, units=mold_units)
        print(f"🧮 QUOTA reserve: order_id={order_id} molds={mold_units} ok={q_ok} info={q_info}")

        if not q_ok:
            if q_info.get("status") in ("already_paid", "order_quantity_changed"):
                return jsonify({
                    "error": "This checkout has changed or was completed. Go back and start a new checkout.",
                    "code": "CHECKOUT_RESTART_REQUIRED",
                }), 409
            if q_info.get("status") == "invalid_units":
                return jsonify({"error": "Invalid mold quantity"}), 400
            print(f"🚫 DAILY CAP HIT: order_id={order_id} info={q_info}")
            return (
                jsonify(
                    {
                        "error": (
                            "This order would exceed our limit of 100 custom beard molds "
                            "per day. Please return after midnight Eastern to order. "
                            "You have not been charged."
                        ),
                        "code": "DAILY_ORDER_LIMIT",
                        "quota": q_info,
                    }
                ),
                429,
            )

        quota_day = (q_info.get("day") or "").strip() or QUOTA.day_key()
        reservation_created = bool(q_info.get("created", False))

        STORE.upsert(
            order_id,
            {
                "items": normalized_items,
                "shipping": shipping_info,
                "salon_id": salon_id,
                "stylist_id": stylist_id,
                "status": "created",
                "created_at": utc_iso(),
                "quota_day": quota_day,
                "quota_units": mold_units,
                "quota_reserved_at": utc_iso(),
            },
        )

        line_items = [
            {
                "price_data": {
                    "currency": "usd",
                    "product_data": {
                        "name": it.get("name", "Beard Mold"),
                    },
                    "unit_amount": int(it.get("price", 7500)),
                },
                "quantity": int(it.get("quantity", 1)),
            }
            for it in normalized_items
        ]

        idem_key = f"checkout_{order_id}"

        checkout_metadata = {"order_id": order_id}
        if salon_id and stylist_id:
            checkout_metadata["salon_id"] = salon_id
            checkout_metadata["stylist_id"] = stylist_id

        session_kwargs = dict(
            mode="payment",
            line_items=line_items,
            automatic_tax={"enabled": True},
            shipping_address_collection={"allowed_countries": ["US"]},
            success_url=build_success_url(order_id),
            cancel_url=build_cancel_url(order_id),
            metadata=checkout_metadata,
            client_reference_id=order_id,
            idempotency_key=idem_key,
        )

        if email:
            session_kwargs["customer_email"] = email
            session_kwargs["payment_intent_data"] = {"receipt_email": email}

        session_kwargs["allow_promotion_codes"] = True

        stripe_session = stripe.checkout.Session.create(**session_kwargs)

        session_id = stripe_field(stripe_session, "id", "") or ""
        session_url = stripe_field(stripe_session, "url", "") or ""
        expires_at = stripe_field(stripe_session, "expires_at", None)

        try:
            QUOTA.attach_session(
                order_id,
                session_id,
                expires_at,
                day=quota_day,
            )
            print(
                f"🧮 QUOTA attach_session: order_id={order_id} "
                f"session={session_id} expires_at={expires_at}"
            )
        except Exception as e:
            print(f"🧯 QUOTA attach_session error: {e}")

        if not session_url:
            raise RuntimeError("Stripe checkout session created but no URL was returned.")

        print(f"✅ Created checkout session: {session_id} order_id={order_id} email={email or 'none'}")
        return jsonify({"url": session_url, "order_id": order_id})

    except Exception as e:
        tb = traceback.format_exc()
        print(f"❌ Error in checkout session: {e}\n{tb}")

        try:
            if "reservation_created" in locals() and reservation_created and "order_id" in locals():
                QUOTA.release_reservation(order_id)
        except Exception:
            pass

        return jsonify({"error": str(e)}), 500
# --- Stripe webhook ---
@app.route("/webhook", methods=["POST"])
def stripe_webhook():
    payload = request.data
    sig_header = request.headers.get("Stripe-Signature")

    try:
        stripe_event = stripe.Webhook.construct_event(
            payload,
            sig_header,
            CFG.stripe_endpoint_secret,
        )
    except Exception as e:
        print(f"❌ Stripe webhook error: {e}")
        return "Webhook error", 400

    event_type = stripe_field(stripe_event, "type")
    event_id = stripe_field(stripe_event, "id")
    livemode = bool(stripe_field(stripe_event, "livemode", False))
    print(f"📦 Stripe event: {event_type} ({event_id}) livemode={livemode}")

    if event_type == "checkout.session.completed":
        data_obj = stripe_field(stripe_event, "data", {}) or {}
        session = stripe_field(data_obj, "object", {}) or {}

        metadata = stripe_field(session, "metadata", {}) or {}
        order_id = (stripe_field(metadata, "order_id", "") or "").strip()
        salon_id = (stripe_field(metadata, "salon_id", "") or "").strip()
        stylist_id = (stripe_field(metadata, "stylist_id", "") or "").strip()

        if not order_id:
            print("❌ Missing order_id in Stripe metadata")
            return jsonify(success=True)

        def _apply_payment(order_obj: Dict[str, Any]):
            seen = order_obj.get("stripe_event_ids") or []
            if event_id in seen:
                return order_obj, False

            order_obj["stripe_event_ids"] = (seen + [event_id])[-20:]

            # Preserve the attribution carried by the paid Checkout Session.
            # Existing stored values remain untouched for non-partner orders.
            if salon_id and stylist_id:
                order_obj["salon_id"] = salon_id
                order_obj["stylist_id"] = stylist_id

            cd = stripe_field(session, "customer_details", {}) or {}
            email = (
                stripe_field(cd, "email", "")
                or stripe_field(session, "customer_email", "")
                or ""
            ).strip()

            if not email:
                ship = order_obj.get("shipping") or {}
                email = (ship.get("email") or "").strip()

            if not email:
                email = "unknown"

            created_ts = stripe_field(session, "created", None)
            created_iso = utc_iso()
            try:
                if created_ts is not None:
                    created_iso = datetime.utcfromtimestamp(int(created_ts)).isoformat() + "Z"
            except Exception:
                pass

            session_livemode = bool(
                stripe_field(session, "livemode", livemode)
            )
            payment_status = str(
                stripe_field(session, "payment_status", "") or ""
            ).strip()
            amount_total = stripe_field(session, "amount_total", 0) or 0

            # Stripe uses no_payment_required for valid $0 coupon orders.
            fulfillment_allowed = payment_status in (
                "paid",
                "no_payment_required",
            )

            order_obj["status"] = (
                "paid" if fulfillment_allowed else "payment_pending"
            )
            order_obj["payment"] = {
                "stripe_session_id": stripe_field(session, "id"),
                "amount_total": amount_total,
                "currency": stripe_field(session, "currency"),
                "created": created_iso,
                "email": email,
                "status": payment_status or "unknown",
                "fulfillment_allowed": fulfillment_allowed,
                "livemode": session_livemode,
            }

            items = order_obj.get("items") or []
            for it in items:
                it["status"] = "paid"
            order_obj["items"] = items

            return order_obj, True

        updated_order, changed = STORE.update(order_id, _apply_payment)
        payment_info = updated_order.get("payment") or {}
        print(
            f"✅ Checkout completed: order_id={order_id} "
            f"payment_status={payment_info.get('status')} "
            f"amount_total={payment_info.get('amount_total')}"
        )

        if not payment_info.get("fulfillment_allowed"):
            print(
                f"🟡 Fulfillment blocked because Stripe payment is not "
                f"complete: order_id={order_id}"
            )
            return jsonify(success=True)

        # Reporting-only partner attribution. Every exception is contained so
        # PostgreSQL can never prevent quota handling or Slant fulfillment.
        if salon_id and stylist_id:
            try:
                total_details = stripe_field(session, "total_details", {}) or {}
                amount_total_cents = safe_int(
                    stripe_field(session, "amount_total", 0),
                    0,
                )
                amount_subtotal_cents = safe_int(
                    stripe_field(
                        session,
                        "amount_subtotal",
                        amount_total_cents,
                    ),
                    amount_total_cents,
                )
                discount_cents = safe_int(
                    stripe_field(total_details, "amount_discount", 0),
                    0,
                )
                tax_cents = safe_int(
                    stripe_field(total_details, "amount_tax", 0),
                    0,
                )

                paid_at = utc_iso()
                event_created = stripe_field(stripe_event, "created", None)
                if event_created is not None:
                    try:
                        paid_at = datetime.fromtimestamp(
                            int(event_created),
                            tz=timezone.utc,
                        ).isoformat()
                    except Exception:
                        pass

                PARTNER_REPORTING.upsert_paid_order(
                    order_id=order_id,
                    stripe_session_id=stripe_field(session, "id", "") or "",
                    stripe_event_id=event_id or "",
                    salon_code=salon_id,
                    stylist_code=stylist_id,
                    amount_subtotal_cents=amount_subtotal_cents,
                    discount_cents=discount_cents,
                    tax_cents=tax_cents,
                    amount_total_cents=amount_total_cents,
                    currency=stripe_field(session, "currency", "usd") or "usd",
                    payment_status=payment_info.get("status") or "unknown",
                    livemode=bool(
                        stripe_field(session, "livemode", livemode)
                    ),
                    paid_at=paid_at,
                )
            except Exception as exc:
                print(
                    f"🟠 Partner reporting failed without blocking fulfillment: "
                    f"order_id={order_id} error={exc}"
                )

        if changed:
            q_day = (updated_order.get("quota_day") or "").strip() or QUOTA.day_key()
            saved_items = updated_order.get("items") or []
            saved_molds = sum(
                max(0, safe_int(item.get("quantity", 1), 1))
                for item in saved_items
                if isinstance(item, dict)
            )
            q_ok, q_info = QUOTA.mark_paid(
                order_id,
                session_id=(stripe_field(session, "id", "") or ""),
                day=q_day,
                units=saved_molds,
            )
            if not q_ok:
                print(f"🟠 Paid but daily cap reached; holding fulfillment. info={q_info}")
                _set_order_status(order_id, "paid_cap_hold", {"quota": q_info})
                _set_slant_step(order_id, "cap_hold", {"quota": q_info})
                return jsonify(success=True)

        if CFG.slant_enabled and CFG.slant_auto_submit:
            session_livemode = bool(stripe_field(session, "livemode", livemode))
            if CFG.slant_require_live_stripe and not session_livemode:
                print("🟡 Blocking Slant auto-submit (Stripe TEST). Set SLANT_REQUIRE_LIVE_STRIPE=false to allow test.")
            else:
                order = STORE.get(order_id) or {}
                missing = missing_stls_for_items(order.get("items") or [])
                if missing:
                    print(f"🟡 Paid but missing STL(s): {missing} -> setting paid_waiting_for_stl")
                    _set_order_status(order_id, "paid_waiting_for_stl", {"missing_stls": missing})
                    _set_slant_step(order_id, "waiting_for_stl", {"missing_stls": missing})
                else:
                    print(f"➡️ Queueing Slant submit: order_id={order_id}")
                    submit_to_slant_async(order_id)
        else:
            print(f"🟡 SLANT_AUTO_SUBMIT={int(CFG.slant_auto_submit)} skipping Slant submission.")

    elif event_type == "checkout.session.expired":
        data_obj = stripe_field(stripe_event, "data", {}) or {}
        session = stripe_field(data_obj, "object", {}) or {}
        metadata = stripe_field(session, "metadata", {}) or {}
        order_id = (stripe_field(metadata, "order_id", "") or "").strip()

        if order_id:
            # Stripe-signed expiry, with session ID check; unlike /cancel,
            # this is proof the Checkout Session can no longer be paid.
            expired_session_id = stripe_field(session, "id", "") or ""
            try:
                QUOTA.release_reservation(order_id, session_id=expired_session_id)
            except Exception as exc:
                print(f"🧯 QUOTA release (expired session) failed: {exc}")

            def _mark_expired(order_obj: Dict[str, Any]):
                payment = order_obj.get("payment") or {}
                if payment.get("fulfillment_allowed"):
                    # Never overwrite a paid order due to delayed event delivery.
                    return order_obj, False
                order_obj["status"] = "checkout_expired"
                order_obj["status_at"] = utc_iso()
                return order_obj, True

            STORE.update(order_id, _mark_expired)

        return jsonify(success=True)

    return jsonify(success=True)

# --- Resend: guest-friendly shipment notification (off until explicitly enabled) ---
def _shipment_email_recipient(order_obj: Dict[str, Any]) -> str:
    """Stripe's paid checkout email is authoritative; never use a public URL param."""
    pay = order_obj.get("payment") or {}
    if not pay.get("fulfillment_allowed"):
        return ""
    recipient = str(pay.get("email") or (order_obj.get("shipping") or {}).get("email") or "").strip()
    if len(recipient) > 254 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", recipient):
        return ""
    return recipient


def _shipment_tracking_link(tracking_number: str) -> str:
    """USPS lookup for USPS-shaped labels in the current Slant shipments.

    Do not claim the carrier is USPS: Slant reports SHIPPO (label platform),
    not the actual carrier. If a different tracking format arrives, only send
    the number rather than guessing a carrier or directing to a wrong site.
    """
    number = re.sub(r"[\s-]", "", str(tracking_number or ""))
    if number.isascii() and number.isdigit() and len(number) in (20, 22) and number.startswith("9"):
        return "https://tools.usps.com/go/TrackConfirmAction?" + urlencode({"tLabels": number})
    return ""


def _send_shipment_email_for_order(order_id: str, tracking_number: str) -> bool:
    """Best-effort notification; never changes payment or Slant submission.

    A file-locked claim prevents simultaneous webhook deliveries from emailing
    twice. Resend's 24h idempotency key protects retries with the same payload.
    This only runs for new shipped events after explicit activation.
    """
    if not env_bool("RESEND_TRACKING_EMAILS_ENABLED", False):
        print(f"ℹ️ Tracking email disabled: order_id={order_id}")
        return True

    api_key = env_str("RESEND_API_KEY")
    if not api_key:
        print(f"❌ Tracking email unavailable: RESEND_API_KEY missing order_id={order_id}")
        return False

    tracking_number = str(tracking_number or "").strip()
    if not tracking_number:
        print(f"🟡 Tracking email skipped (no number): order_id={order_id}")
        return True

    claim_id = uuid.uuid4().hex
    now = datetime.now(timezone.utc)

    def _claim(order_obj: Dict[str, Any]):
        fulfillment = order_obj.get("fulfillment") or {}
        if str(fulfillment.get("tracking_number") or "").strip() != tracking_number:
            return order_obj, False
        recipient = _shipment_email_recipient(order_obj)
        if not recipient:
            print(f"🟡 Tracking email skipped (no valid paid checkout email): order_id={order_id}")
            return order_obj, False
        previous = order_obj.get("tracking_email") or {}
        if previous.get("tracking_number") == tracking_number:
            if previous.get("status") == "sent":
                return order_obj, False
            if previous.get("status") == "sending":
                try:
                    started = datetime.fromisoformat(str(previous.get("started_at") or "").replace("Z", "+00:00"))
                    if started.tzinfo is None:
                        started = started.replace(tzinfo=timezone.utc)
                    if (now - started).total_seconds() < 120:
                        return order_obj, False
                except (ValueError, TypeError):
                    pass
        order_obj["tracking_email"] = {
            "status": "sending",
            "tracking_number": tracking_number,
            "recipient": recipient,
            "claim_id": claim_id,
            "started_at": utc_iso(),
            "attempts": int(previous.get("attempts") or 0) + 1,
        }
        return order_obj, True

    saved, claimed = STORE.update(order_id, _claim)
    if not claimed:
        print(f"ℹ️ Tracking email already sent, in progress or not eligible: order_id={order_id}")
        return True

    recipient = saved["tracking_email"]["recipient"]
    tracking_url = _shipment_tracking_link(tracking_number)
    safe_number = html.escape(tracking_number)
    if tracking_url:
        text_line = f"Check tracking status: {tracking_url}"
        link_html = '<p><a href="' + html.escape(tracking_url, quote=True) + '">Check tracking status</a></p>'
    else:
        text_line = "Use this number on your shipping carrier's tracking website."
        link_html = ""

    body_text = (
        "Your KrezzCut custom beard stencil has shipped!\n\n"
        f"Tracking number: {tracking_number}\n"
        f"{text_line}\n\n"
        "Questions? Reply to this email and our team will help.\n\n"
        "KrezzCut | Scan It. Shape It. Shave It."
    )
    body_html = (
        '<div style="font-family:Arial,sans-serif;max-width:580px;margin:auto;color:#202020">'
        '<h2>Your KrezzCut order has shipped!</h2>'
        '<p>Your custom beard stencil is on its way.</p>'
        f'<p><strong>Tracking number:</strong> {safe_number}</p>'
        f'{link_html}'
        '<p>Questions? Reply to this email and our team will help.</p>'
        '<p>Thanks for choosing KrezzCut.<br><strong>Scan It. Shape It. Shave It.</strong></p>'
        '</div>'
    )
    idem_hash = hashlib.sha256(
        f"krezzcut-shipped:{order_id}:{tracking_number}:{recipient.lower()}".encode("utf-8")
    ).hexdigest()
    payload = {
        "from": "KrezzCut Shipping <tracking@krezzcut.com>",
        "to": [recipient],
        "reply_to": "krezzcut@gmail.com",
        "subject": "Your KrezzCut order has shipped",
        "text": body_text,
        "html": body_html,
    }

    def _finalize(status: str, resend_id: str = "", error: str = "") -> None:
        def _save(order_obj: Dict[str, Any]):
            state = order_obj.get("tracking_email") or {}
            if state.get("claim_id") != claim_id:
                return order_obj, False
            state["status"] = status
            state["updated_at"] = utc_iso()
            if resend_id:
                state["resend_id"] = resend_id
            if error:
                state["error"] = error[:180]
            state.pop("claim_id", None)
            order_obj["tracking_email"] = state
            return order_obj, True
        STORE.update(order_id, _save)

    try:
        response = requests.post(
            "https://api.resend.com/emails",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "Idempotency-Key": "krezzcut-shipped-" + idem_hash,
            },
            json=payload,
            timeout=12,
        )
        if response.status_code < 200 or response.status_code >= 300:
            raise RuntimeError(f"Resend HTTP {response.status_code}")
        resend_id = str((response.json() or {}).get("id") or "").strip()
        if not resend_id:
            raise RuntimeError("Resend did not return an email id")
        _finalize("sent", resend_id=resend_id)
        print(f"✅ Tracking email accepted: order_id={order_id} resend_id={resend_id}")
        return True
    except Exception as exc:
        _finalize("failed", error=str(exc))
        print(f"❌ Tracking email failed: order_id={order_id} error={type(exc).__name__}: {exc}")
        return False

# --- Slant webhook (order.shipped) ---
def verify_slant_webhook_signature(raw_body: bytes) -> Tuple[bool, str]:
    secret = (getattr(CFG, "slant_webhook_secret", "") or "").strip()
    if not secret:
        return False, "SLANT_WEBHOOK_SECRET not set"

    timestamp = (request.headers.get("X-Webhook-Timestamp") or "").strip()
    sig_header = (request.headers.get("X-Webhook-Signature-256") or "").strip()

    if not timestamp or not sig_header:
        return False, "Missing X-Webhook-Timestamp or X-Webhook-Signature-256"

    try:
        ts = int(timestamp)
    except Exception:
        return False, "Bad timestamp"

    # allow ms or seconds
    ts_ms = ts * 1000 if ts < 10_000_000_000 else ts
    now_ms = int(time.time() * 1000)
    age_ms = now_ms - ts_ms

    # ✅ allow small clock skew (up to 30s in the future)
    if age_ms < -30_000 or age_ms > 5 * 60 * 1000:
        return False, "Timestamp too old"

    signed_payload = timestamp.encode("utf-8") + b"." + (raw_body or b"")
    computed = hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()

    # ✅ support "sha256=..." and also multiple values separated by commas
    candidates = [s.strip() for s in sig_header.split(",") if s.strip()]
    for cand in candidates:
        expected = cand.replace("sha256=", "").strip()
        if hmac.compare_digest(computed, expected):
            return True, "ok"

    return False, "Bad signature"


@app.route("/slant/webhook", methods=["POST"])
@app.route("/slant-webhook", methods=["POST"])
def slant_webhook():
    raw = request.get_data(cache=False) or b""

    ok, reason = verify_slant_webhook_signature(raw)
    if not ok:
        print(f"❌ Slant webhook rejected: {reason}")
        return jsonify({"error": reason}), 401

    try:
        event = json.loads(raw.decode("utf-8"))
    except Exception:
        return jsonify({"error": "Bad JSON"}), 400

    event_type = (event.get("event_type") or "").strip()
    if event_type != "order.shipped":
        return jsonify({"ok": True, "ignored": event_type}), 200

    data_obj = event.get("data") or {}
    order_obj = data_obj.get("order") or {}

    slant_public_id = (order_obj.get("public_id") or order_obj.get("publicId") or "").strip()
    tracking_number = (order_obj.get("tracking_number") or "").strip()
    shipment_status = (order_obj.get("shipment_status") or order_obj.get("status") or "SHIPPED").strip()

    if not slant_public_id:
        return jsonify({"ok": True, "warning": "missing public_id"}), 200

    internal_order_id = STORE.find_by_slant_public_order_id(slant_public_id)
    if not internal_order_id:
        print(f"🟡 Slant shipped webhook unmatched: public_id={slant_public_id}")
        return jsonify({"ok": True, "unmatched": True}), 200

    def _apply_shipped(order_state: Dict[str, Any]):
        ful = order_state.get("fulfillment") or {}
        ful["slant_public_id"] = slant_public_id
        ful["status"] = "shipped"
        ful["shipment_status"] = shipment_status
        if tracking_number:
            ful["tracking_number"] = tracking_number
        ful["updated_at"] = utc_iso()
        order_state["fulfillment"] = ful

        # mirror a couple fields into shipping for convenience
        shipping = order_state.get("shipping") or {}
        if tracking_number:
            shipping["tracking_number"] = tracking_number
        shipping["shipment_status"] = shipment_status
        order_state["shipping"] = shipping

        # per-item fulfillment status (do NOT overwrite item["status"] = "paid")
        items = order_state.get("items") or []
        for it in items:
            t = str(it.get("type") or "").lower()
            is_digital = (t == "digital") or bool(it.get("is_digital"))
            if not is_digital:
                it["fulfillment_status"] = "shipped"
        order_state["items"] = items

        return order_state, True

    STORE.update(internal_order_id, _apply_shipped)

    print(f"✅ Slant shipped saved: order_id={internal_order_id} tracking={tracking_number}")
    if not _send_shipment_email_for_order(internal_order_id, tracking_number):
        # Shipment is already saved. A non-2xx response may trigger provider retry;
        # the on-disk claim and Resend idempotency key guard against duplicates.
        return jsonify({"ok": False, "shipment_saved": True, "email_retry_needed": True}), 503
    return jsonify({"ok": True}), 200


# --- order status ---
@app.route("/order-data/<order_id>", methods=["GET"])
def get_order_data(order_id):
    data = STORE.get(order_id)
    if not data:
        return jsonify({"error": "Order ID not found"}), 404
    return jsonify(
        {
            "order_id": order_id,
            "salon_id": data.get("salon_id", ""),
            "stylist_id": data.get("stylist_id", ""),
            "status": data.get("status", "created"),
            "payment": data.get("payment", {}),
            "items": data.get("items", []),
            "shipping": data.get("shipping", {}),
            "uploads": data.get("uploads", []),
            "slant": data.get("slant", {}),
            "slant_error": data.get("slant_error"),
            "slant_error_trace": data.get("slant_error_trace"),
            "missing_stls": data.get("missing_stls"),
            "fulfillment": data.get("fulfillment", {}),  # ✅ NEW
        }
    )


# --- debug helpers ---
@app.route("/debug/slant/ping", methods=["GET"])
def debug_slant_ping():
    denied = _require_admin()
    if denied is not None:
        return denied
    try:
        filaments = slant_get_filaments_cached()
        sample = []
        for f in filaments[:5]:
            sample.append(
                {
                    "id": _extract_filament_id(f),
                    "name": _filament_name(f),
                    "profile": _filament_profile(f),
                    "color": _filament_color(f),
                    "available": _filament_available(f),
                }
            )
        return jsonify({"ok": True, "filaments_count": len(filaments), "sample": sample})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/debug/slant/upload/<job_id>", methods=["POST"])
def debug_slant_upload(job_id):
    denied = _require_admin()
    if denied is not None:
        return denied
    try:
        pfsid = slant_upload_stl(job_id, owner_id=f"debug:{job_id}")
        return jsonify({"ok": True, "job_id": job_id, "publicFileServiceId": pfsid})
    except Exception as e:
        tb = traceback.format_exc()
        return jsonify({"ok": False, "error": str(e), "trace": tb[:4000]}), 500


@app.route("/debug/slant/submit/<order_id>", methods=["POST"])
def debug_slant_submit(order_id):
    denied = _require_admin()
    if denied is not None:
        return denied
    try:
        submit_paid_order_to_slant(order_id)
        return jsonify({"ok": True})
    except Exception as e:
        tb = traceback.format_exc()
        return jsonify({"ok": False, "error": str(e), "trace": tb[:4000]}), 500


@app.route("/debug/order/missing-stl/<order_id>", methods=["GET"])
def debug_order_missing_stl(order_id):
    denied = _require_admin()
    if denied is not None:
        return denied
    order = STORE.get(order_id) or {}
    items = order.get("items") or []
    missing = missing_stls_for_items(items)
    return jsonify({"ok": True, "order_id": order_id, "missing_job_ids": missing, "upload_dir": CFG.upload_dir})


# Optional STL cleanup: disabled by default. First enable report-only mode
# with STL_CLEANUP_AUTOMATIC=true, inspect logs, then separately opt into deletion
# via STL_CLEANUP_ALLOW_DELETE=true. Multiple workers share the disk and lock.
def _start_stl_cleanup_worker() -> None:
    if not env_bool("STL_CLEANUP_AUTOMATIC", False):
        return

    def _worker():
        time.sleep(90)
        while True:
            try:
                from stl_cleanup import audit_and_maybe_cleanup
                report = audit_and_maybe_cleanup(
                    upload_dir=CFG.upload_dir,
                    order_data_path=CFG.order_data_path,
                    grace_days=14,
                    apply=env_bool("STL_CLEANUP_ALLOW_DELETE", False),
                    max_delete=100,
                )
                print("🧹 STL cleanup:", json.dumps(report, ensure_ascii=False))
            except Exception as exc:
                print(f"⚠️ STL cleanup skipped safely: {exc}")
            time.sleep(24 * 60 * 60)

    threading.Thread(
        target=_worker,
        daemon=True,
        name="stl-cleanup",
    ).start()


_start_stl_cleanup_worker()


# Start the recovery scanner. render.yaml uses one Gunicorn worker.
_start_slant_recovery_worker()


if __name__ == "__main__":
    port = int(env_str("PORT", "10000"))
    app.run(host="0.0.0.0", port=port)
