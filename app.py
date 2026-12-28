from __future__ import annotations

import json
import os
import io
import re
import ast
import operator
import secrets
import base64
import hashlib
import csv
import zipfile
import zlib
import sqlite3
from decimal import Decimal
from dataclasses import dataclass
from datetime import datetime, date, timedelta, timezone
from typing import Optional, Any, Iterable, cast
from functools import wraps

from dotenv import load_dotenv
load_dotenv()

from flask import Flask, flash, redirect, render_template, request, session, abort, url_for, send_file, jsonify
from flask_sqlalchemy import SQLAlchemy
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from sqlalchemy import func, text, or_, and_
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from werkzeug.security import generate_password_hash, check_password_hash
from io import BytesIO
from product_mix import MAX_ARCHIVE_BYTES, parse_product_mix
from sqlalchemy import text
try:
    # Python 3.9+
    from zoneinfo import ZoneInfo
except Exception:
    ZoneInfo = None  # type: ignore


# ============================================================
# APP SETUP
# ============================================================
app = Flask(__name__)

# Load SECRET_KEY from environment or use secure default for development
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///draftroom_inventory.db"
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

# Security headers and session configuration
app.config["SESSION_COOKIE_HTTPONLY"] = True  # Prevent JavaScript from accessing session cookie
app.config["SESSION_COOKIE_SECURE"] = os.environ.get("FLASK_ENV") == "production"  # HTTPS only in production
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"  # Prevent CSRF attacks
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(hours=24)
app.config["PREFERRED_URL_SCHEME"] = "https" if os.environ.get("FLASK_ENV") == "production" else "http"

db = SQLAlchemy(app)

# Initialize rate limiter — no blanket per-IP limit: this app is used by
# multiple staff sharing one bar/restaurant network (one public IP), so a
# global request cap causes false-positive lockouts during normal use.
# The login route below has its own dedicated brute-force limit.
limiter = Limiter(
    app=app,
    key_func=get_remote_address,
    default_limits=[]
)

# Register before_request to add security headers
@app.before_request
def log_page_visits():
    """Log all page visits for audit trail"""
    # Only log for logged-in users (not login page, not static files)
    if request.endpoint and request.endpoint not in ('login', 'static') and is_logged_in():
        # Map endpoints to human-readable page names
        page_names = {
            'index': 'Dashboard',
            'items': 'Items',
            'items_bulk': 'Bulk Edit Items',
            'item': 'Item Details',
            'item_hub': 'Item Hub',
            'item_lots': 'Item Lots',
            'lot_add': 'Add Lot',
            'lot_view': 'View Lot',
            'lot_edit': 'Edit Lot',
            'lot_bulk': 'Bulk Lots',
            'lots': 'Lots',
            'order': 'Create Order',
            'orders': 'Orders',
            'order_edit': 'Edit Order',
            'edit_order': 'Edit Order',
            'beers': 'Beers',
            'beers_dashboard': 'Beer Dashboard',
            'beers_manage': 'Manage Beers',
            'beers_bulk_edit': 'Bulk Edit Beers',
            'suppliers': 'Suppliers',
            'supplier_form': 'Supplier Form',
            'users': 'Users',
            'user_form': 'User Form',
            'audit': 'Audit Log',
            'audit_log': 'Audit Log',
            'prep': 'Prep',
            'reconcile': 'Reconcile',
            'reconcile_edit': 'Reconcile Edit',
            'reconcile_history': 'Reconcile History',
            'sales_edit': 'Sales Edit',
            'move_boxes': 'Move Boxes',
            'batch': 'Batch',
            'settings_page': 'Settings',
        }
        
        page_title = page_names.get(request.endpoint, request.endpoint or 'Unknown')
        
        try:
            audit_log(
                action='page_visit',
                entity_type='Page',
                entity_id=None,
                page=request.path,
                page_title=page_title,
                message=f'User visited {page_title}',
                details={'endpoint': request.endpoint, 'method': request.method}
            )
            db.session.commit()
        except Exception:
            pass  # Don't block request if audit fails

@app.after_request
def add_security_headers_response(response):
    """Add security headers to all responses"""
    # Prevent clickjacking attacks
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    
    # Enable XSS protection in older browsers
    response.headers["X-XSS-Protection"] = "1; mode=block"
    
    # Prevent MIME type sniffing
    response.headers["X-Content-Type-Options"] = "nosniff"
    
    # Content Security Policy - restrictive by default
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline' https://cdnjs.cloudflare.com; "
        "style-src 'self' 'unsafe-inline' https://cdnjs.cloudflare.com; "
        "font-src 'self' https://cdnjs.cloudflare.com; "
        "img-src 'self' data:; "
        "connect-src 'self'; "
        "frame-ancestors 'self'"
    )
    
    # Referrer policy
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    
    # Feature policy
    response.headers["Permissions-Policy"] = (
        "geolocation=(), "
        "microphone=(), "
        "camera=(), "
        "payment=()"
    )
    
    return response


# ============================================================
# TIMEZONE (DISPLAY LOCAL, STORE UTC)
# ============================================================
APP_TZ = "America/New_York"

def utcnow() -> datetime:
    # store in UTC
    return datetime.now(timezone.utc)

def local_now() -> datetime:
    if ZoneInfo is None:
        # fallback - still avoids "wrong timezone" issues by staying consistent
        return datetime.now()
    return datetime.now(ZoneInfo(APP_TZ))

def to_local(dt: Optional[datetime]) -> Optional[datetime]:
    if not dt:
        return None
    if ZoneInfo is None:
        return dt
    # if naive, treat as UTC (legacy)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(ZoneInfo(APP_TZ))

def _db_tables():
    # Only real tables (skip sqlite internal)
    rows = db.session.execute(text("""
        SELECT name FROM sqlite_master
        WHERE type='table'
          AND name NOT LIKE 'sqlite_%'
        ORDER BY name
    """)).fetchall()
    return [r[0] for r in rows]

def _export_db_to_dict():
    tables = _db_tables()
    payload = {
        "meta": {
            "exported_at": datetime.utcnow().isoformat() + "Z",
            "app": "inventory_system",
            "format": "sqlite-json-backup-v1",
        },
        "tables": {}
    }

    for t in tables:
        cols = db.session.execute(text(f"PRAGMA table_info({t})")).fetchall()
        col_names = [c[1] for c in cols]  # (cid, name, type, notnull, dflt_value, pk)

        data_rows = db.session.execute(text(f"SELECT * FROM {t}")).fetchall()
        payload["tables"][t] = {
            "columns": col_names,
            "rows": [list(r) for r in data_rows]
        }

    return payload

def _import_db_from_dict(payload):
    """
    Import a JSON backup into the CURRENT database using an isolated engine transaction.

    Fixes:
      - Avoids: "A transaction is already begun on this Session."
      - Avoids: NOT NULL constraint failures when the backup is missing newer NOT NULL columns
               (e.g., items.main_bar_on_hand) by auto-filling safe defaults.

    Supports:
      A) New format:
        {"meta": {...}, "tables": {"items": {"columns": [...], "rows": [[...], ...]}, ...}}

      B) Legacy format:
        {"items": [ {col: val, ...}, ... ], "inventory_lots": [...], ...}
    """
    if not isinstance(payload, dict):
        raise ValueError("Invalid backup file (payload is not a JSON object).")

    # Ensure the ORM session isn't left mid-transaction from earlier work in the request
    try:
        db.session.rollback()
    except Exception:
        pass

    existing_tables = _db_tables()  # your helper that returns current sqlite tables (excluding sqlite_*)

    def _pragma_table_info(conn, table_name):
        # returns list of dicts: name, type, notnull, dflt_value, pk
        rows = conn.exec_driver_sql(f'PRAGMA table_info("{table_name}")').fetchall()
        out = []
        for r in rows:
            out.append({
                "name": r[1],
                "type": (r[2] or "").upper(),
                "notnull": int(r[3] or 0),
                "dflt_value": r[4],  # can be None
                "pk": int(r[5] or 0),
            })
        return out

    def _default_for_col(colinfo):
        """
        Pick a safe default for a missing NOT NULL col with no DB default.
        We keep this conservative to satisfy constraints without guessing business logic.
        """
        t = (colinfo.get("type") or "").upper()

        # Common numeric types
        if "INT" in t or "REAL" in t or "FLOA" in t or "DOUB" in t or "NUM" in t or "DEC" in t:
            return 0

        # Boolean-ish stored as integer in sqlite often
        if "BOOL" in t:
            return 0

        # Dates/timestamps: allow empty string (better than NULL if NOT NULL)
        if "DATE" in t or "TIME" in t:
            return ""

        # Text-like
        return ""

    def _compute_insert_plan(conn, table_name, backup_cols):
        """
        Determine:
          - columns to insert (backup_cols that exist in DB + any required missing cols)
          - required missing cols that must be filled to satisfy NOT NULL constraints
        """
        tinfo = _pragma_table_info(conn, table_name)
        db_cols = [c["name"] for c in tinfo]

        # Only keep backup columns that exist in the current DB
        base_cols = [c for c in backup_cols if c in db_cols]

        # Missing required cols: NOT NULL and no default and not present in base_cols
        required_fill = []
        for c in tinfo:
            if c["name"] in base_cols:
                continue
            if c["notnull"] == 1 and c["dflt_value"] is None:
                required_fill.append(c)

        # Insert columns = base + required_fill names (required_fill appended so we can fill)
        insert_cols = base_cols + [c["name"] for c in required_fill]
        return insert_cols, required_fill

    # ---------------------------
    # Case A: New format (tables)
    # ---------------------------
    if isinstance(payload.get("tables"), dict):
        tables = payload["tables"]

        with db.engine.begin() as conn:
            conn.exec_driver_sql("PRAGMA foreign_keys=OFF")

            # Clear existing data
            for t in reversed(existing_tables):
                conn.exec_driver_sql(f'DELETE FROM "{t}"')

            # Insert
            for t, block in tables.items():
                if t not in existing_tables:
                    continue
                if not isinstance(block, dict):
                    continue

                backup_cols = block.get("columns", [])
                rows = block.get("rows", [])

                if not isinstance(backup_cols, list) or not backup_cols:
                    continue
                if not isinstance(rows, list):
                    continue

                insert_cols, required_fill = _compute_insert_plan(conn, t, backup_cols)
                if not insert_cols:
                    continue

                col_sql = ", ".join([f'"{c}"' for c in insert_cols])
                placeholders = ", ".join([f":{c}" for c in insert_cols])
                sql = f'INSERT INTO "{t}" ({col_sql}) VALUES ({placeholders})'

                # Map backup column index positions for quick lookup
                idx = {name: i for i, name in enumerate(backup_cols)}

                for row in rows:
                    if not isinstance(row, (list, tuple)):
                        continue

                    params = {}

                    # Fill from backup where available
                    for c in insert_cols:
                        if c in idx:
                            i = idx[c]
                            params[c] = row[i] if i < len(row) else None

                    # Fill required missing NOT NULL cols when missing/None
                    for cinfo in required_fill:
                        name = cinfo["name"]
                        if name not in params or params[name] is None:
                            params[name] = _default_for_col(cinfo)

                    conn.execute(text(sql), params)

            conn.exec_driver_sql("PRAGMA foreign_keys=ON")

        try:
            db.session.expire_all()
        except Exception:
            pass
        return

    # --------------------------------
    # Case B: Legacy format (list rows)
    # --------------------------------
    legacy_table_blocks = {
        k: v for k, v in payload.items()
        if isinstance(k, str) and k in existing_tables and isinstance(v, list)
    }

    if not legacy_table_blocks:
        raise ValueError("Invalid backup file (missing 'tables' and no recognizable legacy table lists).")

    with db.engine.begin() as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys=OFF")

        # Clear existing data
        for t in reversed(existing_tables):
            conn.exec_driver_sql(f'DELETE FROM "{t}"')

        for t, rows in legacy_table_blocks.items():
            if not isinstance(rows, list):
                continue

            # Determine columns based on DB + backup keys
            # Use union of all backup keys (filtered to DB columns) plus required fills
            # so we don't miss fields spread across records.
            backup_keys = set()
            for r in rows:
                if isinstance(r, dict):
                    backup_keys.update(r.keys())

            insert_cols, required_fill = _compute_insert_plan(conn, t, list(backup_keys))
            if not insert_cols:
                continue

            col_sql = ", ".join([f'"{c}"' for c in insert_cols])
            placeholders = ", ".join([f":{c}" for c in insert_cols])
            sql = f'INSERT INTO "{t}" ({col_sql}) VALUES ({placeholders})'

            for r in rows:
                if not isinstance(r, dict):
                    continue

                params = {c: r.get(c, None) for c in insert_cols}

                for cinfo in required_fill:
                    name = cinfo["name"]
                    if params.get(name) is None:
                        params[name] = _default_for_col(cinfo)

                conn.execute(text(sql), params)

        conn.exec_driver_sql("PRAGMA foreign_keys=ON")

    try:
        db.session.expire_all()
    except Exception:
        pass


@app.post("/items/<int:item_id>/on-hand/save")
def save_on_hand(item_id):
    item = db.session.get(Item, item_id)
    if not item:
        flash("Item not found.", "error")
        return redirect("/items")

    def to_float(v):
        try:
            return float(v)
        except Exception:
            return 0.0

    # These field names must match your form input names:
    item.main_bar_on_hand = to_float(request.form.get("main_bar_on_hand"))
    item.low_bar_on_hand = to_float(request.form.get("low_bar_on_hand"))

    db.session.commit()
    flash("On-hand saved.", "success")
    return redirect(f"/items/{item_id}")

@app.template_filter("fmt_dt")
def fmt_dt(dt: Optional[datetime], fmt: str = "%b %d, %Y %I:%M %p") -> str:
    d = to_local(dt)
    if not d:
        return "—"
    return d.strftime(fmt)


# ============================================================
# AUTH SETTINGS (hardcoded fallback)
# ============================================================
# IMPORTANT: Change these credentials in production via environment variables!
# Set BREAK_GLASS_ADMIN_USERNAME and BREAK_GLASS_ADMIN_PASSWORD environment variables
BREAK_GLASS_ADMIN_USERNAME = os.environ.get("BREAK_GLASS_ADMIN_USERNAME", "admin")
BREAK_GLASS_ADMIN_PASSWORD = os.environ.get("BREAK_GLASS_ADMIN_PASSWORD", "change_me_immediately")

# Helper function for password validation
def validate_password_strength(password: str) -> tuple[bool, str]:
    """
    Validate password meets minimum security requirements:
    - Minimum 12 characters
    - Mix of uppercase and lowercase
    - Numbers
    - Special characters
    Returns (is_valid, error_message)
    """
    if len(password) < 12:
        return False, "Password must be at least 12 characters long"
    if not any(c.isupper() for c in password):
        return False, "Password must contain at least one uppercase letter"
    if not any(c.islower() for c in password):
        return False, "Password must contain at least one lowercase letter"
    if not any(c.isdigit() for c in password):
        return False, "Password must contain at least one number"
    if not any(c in "!@#$%^&*()_+-=[]{}|;:,.<>?" for c in password):
        return False, "Password must contain at least one special character"
    return True, ""


# Helper functions for input validation
def sanitize_input(value: str, max_length: int = 512, allow_special: bool = True) -> str:
    """
    Sanitize user input by stripping whitespace and enforcing length limits.
    Note: This does NOT prevent XSS - rely on Jinja2 auto-escaping for that.
    """
    if not isinstance(value, str):
        return ""
    sanitized = value.strip()
    return sanitized[:max_length]

def is_valid_username(username: str) -> bool:
    """Validate username format"""
    if not username or len(username) < 3 or len(username) > 255:
        return False
    # Allow alphanumeric, dots, underscores, hyphens
    import re
    return bool(re.match(r'^[a-zA-Z0-9._-]+$', username))

def is_valid_email(email: str) -> bool:
    """Validate email format"""
    if not email or len(email) > 255:
        return False
    import re
    pattern = r'^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$'
    return bool(re.match(pattern, email))


# ============================================================
# PERMISSIONS
# ============================================================
ROLE_RANK = {"staff": 1, "manager": 2, "admin": 3}

def role_rank(role: str | None) -> int:
    if not role:
        return 0
    return ROLE_RANK.get(role.strip().lower(), 0)

def current_user() -> Optional["User"]:
    uid = session.get("user_id")
    if not uid:
        return None
    try:
        return User.query.get(int(uid))
    except Exception:
        return None

def current_user_role() -> str:
    if session.get("break_glass_admin") is True:
        return "admin"
    u = current_user()
    if not u:
        return ""
    return (u.role or "").lower()

def is_logged_in() -> bool:
    return (session.get("break_glass_admin") is True) or (session.get("user_id") is not None)

def can_manage_users() -> bool:
    u = current_user()
    if not u:
        return False
    # Break glass admin bypass
    if session.get("break_glass_admin") is True:
        return True
    # Check new role-based admin flag
    if u.role_id:
        role = Role.query.get(u.role_id)
        if role and role.is_admin:
            return True
    # Fallback: legacy admin role
    if u.role == "admin":
        return True
    return False

def can_edit_inventory() -> bool:
    # Break glass admin bypass (checked before requiring a real User row)
    if session.get("break_glass_admin") is True:
        return True
    u = current_user()
    if not u:
        return False
    # Check new role-based permissions
    if u.role_id:
        role = Role.query.get(u.role_id)
        if role and role.has_permission("can_edit_items"):
            return True
    # Fallback: legacy admin role
    if u.role == "admin":
        return True
    return False

def can_view_inventory() -> bool:
    if session.get("break_glass_admin") is True:
        return True
    u = current_user()
    if not u:
        return False
    # Check new role-based permissions
    if u.role_id:
        role = Role.query.get(u.role_id)
        if role and role.has_permission("can_view_items"):
            return True
    # Fallback: legacy admin role
    if u.role == "admin":
        return True
    return False

def require_view_access():
    if not is_logged_in():
        return redirect("/login")
    if session.get("break_glass_admin") is True:
        return None
    if not can_view_inventory():
        session.clear()
        flash("Access denied.", "error")
        return redirect("/login")
    return None

def require_inventory_edit():
    if not is_logged_in():
        return redirect("/login")
    if session.get("break_glass_admin") is True:
        return None
    if not can_edit_inventory():
        flash("Manager or Admin required for changes.", "error")
        return redirect("/")
    return None

def require_admin():
    if not is_logged_in():
        return redirect("/login")
    if session.get("break_glass_admin") is True:
        return None
    if not can_manage_users():
        flash("Admin required.", "error")
        return redirect("/")
    return None

def _load_reconcile_or_404(rec_id: int) -> tuple["ReconcileRecord", "Item"]:
    rec = ReconcileRecord.query.get_or_404(rec_id)
    item = Item.query.get_or_404(rec.item_id)
    return rec, item

def require_beer_edit():
    # Hook into your real permission logic
    guard = require_inventory_edit()
    return guard

def _asset_version(filename: str) -> int:
    path = os.path.join(app.static_folder, filename)
    try:
        return int(os.path.getmtime(path))
    except OSError:
        return 0

@app.context_processor
def inject_user():
    u = current_user()
    role_name = u.get_role_name() if u else None
    return {
        "current_user": u,
        "auth_user": u,
        "auth_break_glass": bool(session.get("break_glass_admin") is True),
        "auth_role": current_user_role(),
        "auth_role_name": role_name,
        "can_edit_inventory": can_edit_inventory(),
        "can_manage_users": can_manage_users(),
        "asset_v": _asset_version("style.css"),
        "app_js_v": _asset_version("app.js"),
        "business_name": get_app_setting("business_name"),
    }


# ============================================================
# MODELS
# ============================================================

class Role(db.Model):
    __tablename__ = "roles"
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), unique=True, nullable=False)
    is_admin = db.Column(db.Boolean, nullable=False, default=False)
    permissions = db.Column(db.JSON, nullable=False, default=dict)  # Store permissions as JSON
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    
    def has_permission(self, permission):
        """Check if role has a specific permission"""
        if self.is_admin:
            return True
        return self.permissions.get(permission, False)
    
    def set_permission(self, permission, value):
        """Set a permission for this role"""
        if not isinstance(self.permissions, dict):
            self.permissions = {}
        self.permissions[permission] = bool(value)


class User(db.Model):
    __tablename__ = "users"
    id = db.Column(db.Integer, primary_key=True)

    username = db.Column(db.String(80), unique=True, nullable=False)
    first_name = db.Column(db.String(80), nullable=True)
    last_name = db.Column(db.String(80), nullable=True)

    password_hash = db.Column(db.String(255), nullable=False)
    role = db.Column(db.String(20), nullable=False, default="staff")  # Backward compatibility
    role_id = db.Column(db.Integer, db.ForeignKey('roles.id'), nullable=True)  # New: reference to Role
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    
    # Relationship
    role_obj = db.relationship('Role', backref='users')

    def display_name(self) -> str:
        full = f"{(self.first_name or '').strip()} {(self.last_name or '').strip()}".strip()
        return full if full else self.username
    
    def get_role_name(self):
        """Get the role name (from Role object or legacy string)"""
        if self.role_obj:
            return self.role_obj.name
        return self.role
    
    def has_permission(self, permission):
        """Check if user has a specific permission"""
        if self.role_obj:
            return self.role_obj.has_permission(permission)
        # Fallback: legacy admin role can do everything
        if self.role == "admin":
            return True
        return False


class Beer(db.Model):
    __tablename__ = "beers"

    id = db.Column(db.Integer, primary_key=True)

    # Product info
    name = db.Column(db.String(200), nullable=False)
    brewery = db.Column(db.String(200), nullable=True)
    style = db.Column(db.String(120), nullable=True)

    abv = db.Column(db.Float, nullable=True)
    cost = db.Column(db.Float, nullable=True)          # cost per keg
    price = db.Column(db.Float, nullable=True)         # selling price per pour

    # "full" or "half" (or allow "sixtel" later)
    keg_size = db.Column(db.String(40), nullable=True)

    # Optional user-entered estimate
    cups_per_keg = db.Column(db.Integer, nullable=True)

    # ✅ Canonical name (OPTION A)
    on_hand_kegs = db.Column(db.Integer, nullable=False, default=0)

    # Ordering: how many individual units (cans/bottles) come in one case,
    # for beers ordered by the case rather than by the keg.
    units_per_case = db.Column(db.Integer, nullable=True)


    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    taps = db.relationship("BeerTap", backref="beer", lazy=True)

class BeerTap(db.Model):
    __tablename__ = "beer_taps"

    id = db.Column(db.Integer, primary_key=True)

    # ✅ Canonical: store which bar this tap belongs to
    # values: "main" or "lower"
    bar_location = db.Column(db.String(20), nullable=False)

    beer_id = db.Column(db.Integer, db.ForeignKey("beers.id"), nullable=True)

    # 0–100
    percent_remaining = db.Column(db.Integer, nullable=False, default=100)

    tapped_on = db.Column(db.Date, nullable=True)
    notes = db.Column(db.Text, nullable=True)

    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)


class AppSetting(db.Model):
    """Simple key/value store for global, business-wide settings
    (business name, etc.) — edited from Settings > General."""
    __tablename__ = "app_settings"
    key = db.Column(db.String(60), primary_key=True)
    value = db.Column(db.String(400), nullable=True)


_APP_SETTING_DEFAULTS = {
    "business_name": "The Draft Room",
}

def get_app_setting(key: str) -> str:
    default = _APP_SETTING_DEFAULTS.get(key, "")
    row = AppSetting.query.get(key)
    if not row or not (row.value or "").strip():
        return default
    return row.value


class Supplier(db.Model):
    __tablename__ = "suppliers"
    id = db.Column(db.Integer, primary_key=True)

    name = db.Column(db.String(160), nullable=False, unique=True)
    contact_name = db.Column(db.String(160), nullable=True)
    phone = db.Column(db.String(60), nullable=True)
    email = db.Column(db.String(160), nullable=True)
    notes = db.Column(db.String(400), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    # ✅ FIX: no backref here
    items = db.relationship("Item", back_populates="supplier", lazy=True)


class AuditLog(db.Model):
    __tablename__ = "audit_logs"
    id = db.Column(db.Integer, primary_key=True)

    # who
    actor_user_id = db.Column(db.Integer, nullable=True)
    actor_name = db.Column(db.String(120), nullable=False, default="unknown")
    actor_role = db.Column(db.String(30), nullable=True)

    # what
    action = db.Column(db.String(40), nullable=False)          # create/update/delete/move/prep/reconcile/login/logout/page_visit
    entity_type = db.Column(db.String(60), nullable=False)     # InventoryLot, Item, Supplier, PrepBatch, ReconcileRecord, User, Page
    entity_id = db.Column(db.Integer, nullable=True)

    # page context
    page = db.Column(db.String(200), nullable=True)            # URL path visited
    page_title = db.Column(db.String(200), nullable=True)      # Human-readable page name

    # details
    message = db.Column(db.String(400), nullable=True)
    details = db.Column(db.Text, nullable=True)  # JSON string or long text

    # request context
    ip = db.Column(db.String(60), nullable=True)
    user_agent = db.Column(db.String(240), nullable=True)

    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)


class Item(db.Model):
    __tablename__ = "items"

    id = db.Column(db.Integer, primary_key=True)

    name = db.Column(db.String(200), nullable=False)
    category = db.Column(db.String(120), nullable=False)
    prep_type = db.Column(db.String(50), nullable=False, default="generic")

    supplier_id = db.Column(db.Integer, db.ForeignKey("suppliers.id"), nullable=True)
    supplier = db.relationship("Supplier", back_populates="items")


    unit = db.Column(db.String(50), nullable=True)
    default_units_per_box = db.Column(
    db.Integer,
    nullable=True,
)
    multiplier = db.Column(db.Float, nullable=True)
    
    raw_freezer_days = db.Column(db.Integer, nullable=True)
    raw_cooler_days = db.Column(db.Integer, nullable=True)
    raw_out_days = db.Column(db.Integer, nullable=True)

    prepped_freezer_days = db.Column(db.Integer, nullable=True)
    prepped_cooler_days = db.Column(db.Integer, nullable=True)
    prepped_out_days = db.Column(db.Integer, nullable=True)

    sales_mode = db.Column(db.String(40), nullable=True)

    pack1_label = db.Column(db.String(80), nullable=True)
    pack1_mult  = db.Column(db.Integer, nullable=True)
    pack2_label = db.Column(db.String(80), nullable=True)
    pack2_mult  = db.Column(db.Integer, nullable=True)
    pack3_label = db.Column(db.String(80), nullable=True)
    pack3_mult  = db.Column(db.Integer, nullable=True)
    pack4_label = db.Column(db.String(80), nullable=True)
    pack4_mult  = db.Column(db.Integer, nullable=True)

    # ✅ ADD THESE (generic bar on-hand)
    main_bar_on_hand = db.Column(
        db.Integer,
        nullable=False,
        default=0,
        server_default=db.text("0"),
    )

    low_bar_on_hand = db.Column(
        db.Integer,
        nullable=False,
        default=0,
        server_default=db.text("0"),
    )

    # Simple Count items with "Track by Bar Location" enabled: stock not yet
    # sent to a bar. on_hand_count is kept in sync as backup_stock + main_bar_on_hand + low_bar_on_hand.
    backup_stock = db.Column(
        db.Integer,
        nullable=False,
        default=0,
        server_default=db.text("0"),
    )

    on_hand_count = db.Column(
        db.Integer,
        nullable=False,
        default=0,
        server_default=db.text("0"),
    )

    # Desired on-hand target ("par level"). When set, Order/Dashboard show
    # how far below par the item is (par - on_hand) instead of a fixed
    # hardcoded low-stock threshold.
    par_level = db.Column(db.Integer, nullable=True)

    # Raw manual on-hand override per location (JSON: {"cooler": 42, ...}).
    # Works for any mode's location set (lot-tracking, generic, custom).
    # A location with an entry here shows that number directly on the item
    # page instead of the lot-derived count, bypassing box/lot math for it.
    location_overrides = db.Column(db.Text, nullable=True)

    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class ProductMixReport(db.Model):
    __tablename__ = "product_mix_reports"

    id = db.Column(db.Integer, primary_key=True)
    filename = db.Column(db.String(255), nullable=False)
    digest = db.Column(db.String(64), nullable=False, unique=True)
    archive = db.Column(db.Text, nullable=False)
    owner = db.Column(db.String(80), nullable=False)
    status = db.Column(db.String(20), nullable=False, default="pending")
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    imported_at = db.Column(db.DateTime, nullable=True)


class ProductMixProduct(db.Model):
    __tablename__ = "product_mix_products"

    id = db.Column(db.Integer, primary_key=True)
    source_key = db.Column(db.String(420), nullable=False, unique=True)
    name = db.Column(db.String(200), nullable=False)
    category = db.Column(db.String(100), nullable=False, default="")
    selling_price = db.Column(db.String(50), nullable=True)
    item_cogs = db.Column(db.String(50), nullable=True)
    item_id = db.Column(db.Integer, db.ForeignKey("items.id"), nullable=True)
    beer_id = db.Column(db.Integer, db.ForeignKey("beers.id"), nullable=True)
    item = db.relationship("Item")
    beer = db.relationship("Beer")


class InventoryLot(db.Model):
    __tablename__ = "inventory_lots"
    id = db.Column(db.Integer, primary_key=True)

    item_id = db.Column(db.Integer, db.ForeignKey("items.id"), nullable=False)

    lot_number = db.Column(db.Integer, nullable=True)
    lot_label = db.Column(db.String(60), nullable=True)

    received_date = db.Column(db.Date, nullable=False, default=date.today)

    quantity = db.Column(db.Float, nullable=False, default=1.0)

    count_units = db.Column(db.Integer, nullable=True)

    unit_cost = db.Column(db.Float, nullable=True)

    storage = db.Column(db.String(20), nullable=False, default="cooler")  # freezer|cooler|out
    state = db.Column(db.String(20), nullable=False, default="raw")       # raw|prepped

    expiration_override = db.Column(db.Date, nullable=True)
    notes = db.Column(db.String(400), nullable=True)

    is_consumed = db.Column(db.Boolean, nullable=False, default=False)

    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)


class Order(db.Model):
    __tablename__ = "orders"
    id = db.Column(db.Integer, primary_key=True)

    item_id = db.Column(db.Integer, db.ForeignKey("items.id"), nullable=False)
    item = db.relationship("Item", backref="orders")

    quantity = db.Column(db.Integer, nullable=False, default=0)  # total individual units (boxes/eaches, or cases x case_size if ordered by the case)
    order_date = db.Column(db.Date, nullable=True)
    notes = db.Column(db.String(400), nullable=True)

    # How the quantity was entered: "individual" (the default) or "case".
    order_unit = db.Column(db.String(20), nullable=False, default="individual")
    # Snapshot of the case size used at order time, when order_unit == "case".
    case_size = db.Column(db.Integer, nullable=True)

    status = db.Column(db.String(20), nullable=False, default="pending")  # pending|ordered|received|cancelled
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow, onupdate=utcnow)


class ItemSetting(db.Model):
    """
    Stores admin-managed dropdown lists for the item form.
    setting_type = "category" | "unit"

    Category-specific columns (NULL for unit rows):
      inv_mode          — maps to prep_type: generic | generic_food | items | wings | raw_protein | portion_pack
      default_sales_mode— simple | packs_4
      has_reconcile     — participates in reconciliation workflow
      has_locations     — tracks stock by bar location (main / lower)

    Unit-specific columns (NULL for category rows):
      abbreviation      — short label, e.g. "ea", "lb"
    """
    __tablename__ = "item_settings"

    id                 = db.Column(db.Integer,     primary_key=True)
    setting_type       = db.Column(db.String(50),  nullable=False)
    value              = db.Column(db.String(100), nullable=False)
    description        = db.Column(db.String(300), nullable=True)
    display_order      = db.Column(db.Integer,     nullable=False, default=0)
    created_at         = db.Column(db.DateTime,    nullable=False, default=datetime.utcnow)

    # ── category properties ──────────────────────────────────
    inv_mode           = db.Column(db.String(50),  nullable=True)   # maps to prep_type
    default_sales_mode = db.Column(db.String(30),  nullable=True)   # simple | packs_4
    has_reconcile      = db.Column(db.Boolean,     nullable=True, default=False)
    has_locations      = db.Column(db.Boolean,     nullable=True, default=False)
    has_cooler_stock   = db.Column(db.Boolean,     nullable=True, default=False)  # independent of has_locations

    # ── state / storage display labels (category rows) ──────────
    state_label_raw       = db.Column(db.String(50), nullable=True)   # display label for "raw"
    state_label_prepped   = db.Column(db.String(50), nullable=True)   # display label for "prepped"
    storage_label_freezer = db.Column(db.String(50), nullable=True)   # display label for "freezer"
    storage_label_cooler  = db.Column(db.String(50), nullable=True)   # display label for "cooler"
    storage_label_out     = db.Column(db.String(50), nullable=True)   # display label for "out"

    # ── appearance (category rows) — shown as a colored icon badge
    # anywhere the category appears (Items list, Item Hub, Settings) ──
    icon  = db.Column(db.String(40), nullable=True)   # Font Awesome icon name, e.g. "beer"
    color = db.Column(db.String(20), nullable=True)   # hex color, e.g. "#f59e0b"

    # ── new-item defaults (category rows) — pre-fill when adding an
    # item in this category; the item can still override either ──
    default_par_level    = db.Column(db.Integer, nullable=True)
    default_supplier_id  = db.Column(db.Integer, db.ForeignKey("suppliers.id"), nullable=True)
    default_supplier     = db.relationship("Supplier", foreign_keys=[default_supplier_id])

    # ── unit properties ──────────────────────────────────────
    abbreviation       = db.Column(db.String(20),  nullable=True)

    __table_args__ = (db.UniqueConstraint("setting_type", "value", name="uq_item_setting"),)

    def to_dict(self):
        mode = InventoryMode.query.filter_by(slug=self.inv_mode).first() if self.inv_mode else None
        return {
            "id": self.id, "value": self.value,
            "description": self.description or "",
            "display_order": self.display_order,
            # category behavior
            "inv_mode": self.inv_mode or "",
            "default_sales_mode": self.default_sales_mode or "simple",
            "has_reconcile": bool(self.has_reconcile),
            "has_locations": bool(self.has_locations),
            "has_cooler_stock": bool(self.has_cooler_stock),
            # state / storage labels (fall back to sensible defaults if not set)
            "state_label_raw":       self.state_label_raw       or "Raw",
            "state_label_prepped":   self.state_label_prepped   or "Prepped",
            "storage_label_freezer": self.storage_label_freezer or "Freezer",
            "storage_label_cooler":  self.storage_label_cooler  or "Cooler",
            "storage_label_out":     self.storage_label_out     or "Out",
            # appearance
            "icon": self.icon or "",
            "color": self.color or "",
            # new-item defaults
            "default_par_level": self.default_par_level,
            "default_supplier_id": self.default_supplier_id,
            "default_supplier_name": self.default_supplier.name if self.default_supplier else "",
            # unit
            "abbreviation": self.abbreviation or "",
            # the category's Inventory Mode states/locations (for dynamic shelf-life UI)
            "mode_name": mode.name if mode else "",
            "mode_engine": mode.engine if mode else "",
            "mode_states": [s.to_dict() for s in mode.states] if mode else [],
            "mode_locations": [l.to_dict() for l in mode.locations] if mode else [],
        }


class CategoryField(db.Model):
    """
    Admin-defined custom field attached to a category (matched by category
    name string, same loose-coupling convention as Item.category).

    field_type = "number" | "currency" | "text" | "formula"
    formula (only for field_type="formula") is a restricted arithmetic
    expression referencing other fields' field_key in the same category,
    e.g. "cost_per_bottle / (bottle_size / 29.5735)".
    """
    __tablename__ = "category_fields"

    id            = db.Column(db.Integer,   primary_key=True)
    category      = db.Column(db.String(120), nullable=False)
    field_key     = db.Column(db.String(60),  nullable=False)
    label         = db.Column(db.String(100), nullable=False)
    field_type    = db.Column(db.String(20),  nullable=False, default="number")
    unit_suffix   = db.Column(db.String(20),  nullable=True)
    formula       = db.Column(db.String(300), nullable=True)
    display_order = db.Column(db.Integer,     nullable=False, default=0)
    created_at    = db.Column(db.DateTime,    nullable=False, default=datetime.utcnow)

    __table_args__ = (db.UniqueConstraint("category", "field_key", name="uq_category_field"),)

    def to_dict(self):
        return {
            "id": self.id,
            "category": self.category,
            "field_key": self.field_key,
            "label": self.label,
            "field_type": self.field_type,
            "unit_suffix": self.unit_suffix or "",
            "formula": self.formula or "",
            "display_order": self.display_order,
        }


class ItemFieldValue(db.Model):
    """Stores one item's value for one CategoryField (formula fields don't get rows — they're computed)."""
    __tablename__ = "item_field_values"

    id                = db.Column(db.Integer, primary_key=True)
    item_id           = db.Column(db.Integer, db.ForeignKey("items.id"), nullable=False)
    category_field_id = db.Column(db.Integer, db.ForeignKey("category_fields.id"), nullable=False)
    value             = db.Column(db.String(200), nullable=True)

    __table_args__ = (db.UniqueConstraint("item_id", "category_field_id", name="uq_item_field_value"),)


class InventoryMode(db.Model):
    """
    Admin-defined inventory tracking mode (replaces the old fixed prep_type
    enum). `slug` is the stable key stored on Item.prep_type / ItemSetting.inv_mode.

    engine:
      "simple_count" — bare on-hand counter, no lots at all (today's "items" mode)
      "lot_tracking" — full lot/state/location tracking with Prep + Reconcile

    reconcile_style (lot_tracking only):
      "unit_count"   — Reconcile consumes individual units from the sellable state's lots
                       (today's wings/raw_protein/portion_pack/generic behavior)
      "box_quantity" — Reconcile consumes raw box/case quantity × item.multiplier
                       (today's generic_food behavior)
    """
    __tablename__ = "inventory_modes"

    id          = db.Column(db.Integer, primary_key=True)
    name        = db.Column(db.String(100), nullable=False)
    slug        = db.Column(db.String(50),  nullable=False, unique=True)
    engine      = db.Column(db.String(20),  nullable=False, default="lot_tracking")
    description = db.Column(db.String(300), nullable=True)

    reconcile_style     = db.Column(db.String(20), nullable=True)  # unit_count | box_quantity
    on_hand_style       = db.Column(db.String(20), nullable=True)  # unit_count | box_quantity (independent of reconcile_style)
    on_hand_state_key   = db.Column(db.String(60), nullable=True)
    on_hand_location_key= db.Column(db.String(60), nullable=True)

    # box_quantity modes normally count on-hand from ONE location only
    # (on_hand_location_key) — right for prep-based modes where stock in
    # other locations genuinely isn't sellable yet. When a mode has no prep
    # step at all (everything received is immediately sellable, e.g. cases
    # of liquor split across a cooler/cage/multiple bars), every location's
    # stock should count toward on-hand. Default False preserves exact
    # existing behavior for every mode that predates this flag.
    sums_all_locations  = db.Column(db.Boolean, nullable=False, default=False)

    default_sales_mode   = db.Column(db.String(30), nullable=False, default="simple")
    default_has_reconcile= db.Column(db.Boolean, nullable=False, default=False)
    default_has_locations= db.Column(db.Boolean, nullable=False, default=False)

    display_order = db.Column(db.Integer, nullable=False, default=0)
    created_at    = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    states    = db.relationship("InventoryModeState", backref="mode",
                                 order_by="InventoryModeState.sort_order", cascade="all, delete-orphan")
    locations = db.relationship("InventoryModeLocation", backref="mode",
                                 order_by="InventoryModeLocation.sort_order", cascade="all, delete-orphan")

    def to_dict(self):
        return {
            "id": self.id,
            "name": self.name,
            "slug": self.slug,
            "engine": self.engine,
            "description": self.description or "",
            "reconcile_style": self.reconcile_style or "",
            "on_hand_style": self.on_hand_style or "",
            "on_hand_state_key": self.on_hand_state_key or "",
            "on_hand_location_key": self.on_hand_location_key or "",
            "sums_all_locations": bool(self.sums_all_locations),
            "default_sales_mode": self.default_sales_mode or "simple",
            "default_has_reconcile": bool(self.default_has_reconcile),
            "default_has_locations": bool(self.default_has_locations),
            "states": [s.to_dict() for s in self.states],
            "locations": [l.to_dict() for l in self.locations],
        }


class InventoryModeState(db.Model):
    """One step in a mode's ordered state chain, e.g. Raw -> Prepped, or Unbrined -> Brined -> Fried."""
    __tablename__ = "inventory_mode_states"

    id         = db.Column(db.Integer, primary_key=True)
    mode_id    = db.Column(db.Integer, db.ForeignKey("inventory_modes.id"), nullable=False)
    key        = db.Column(db.String(60),  nullable=False)
    label      = db.Column(db.String(100), nullable=False)
    sort_order = db.Column(db.Integer, nullable=False, default=0)
    is_sellable= db.Column(db.Boolean, nullable=False, default=False)

    __table_args__ = (db.UniqueConstraint("mode_id", "key", name="uq_mode_state_key"),)

    def to_dict(self):
        return {"id": self.id, "key": self.key, "label": self.label,
                "sort_order": self.sort_order, "is_sellable": bool(self.is_sellable)}


class InventoryModeLocation(db.Model):
    """One storage location available to a mode, e.g. Freezer/Cooler/Out, or Walk-in/Reach-in/Line."""
    __tablename__ = "inventory_mode_locations"

    id         = db.Column(db.Integer, primary_key=True)
    mode_id    = db.Column(db.Integer, db.ForeignKey("inventory_modes.id"), nullable=False)
    key        = db.Column(db.String(60),  nullable=False)
    label      = db.Column(db.String(100), nullable=False)
    sort_order = db.Column(db.Integer, nullable=False, default=0)

    __table_args__ = (db.UniqueConstraint("mode_id", "key", name="uq_mode_location_key"),)

    def to_dict(self):
        return {"id": self.id, "key": self.key, "label": self.label, "sort_order": self.sort_order}


class ItemShelfLife(db.Model):
    """Per-item shelf-life day count for one (state, location) pair. Replaces the old fixed 6 columns on Item."""
    __tablename__ = "item_shelf_life"

    id         = db.Column(db.Integer, primary_key=True)
    item_id    = db.Column(db.Integer, db.ForeignKey("items.id"), nullable=False)
    state_key  = db.Column(db.String(60), nullable=False)
    location_key= db.Column(db.String(60), nullable=False)
    days       = db.Column(db.Integer, nullable=True)

    __table_args__ = (db.UniqueConstraint("item_id", "state_key", "location_key", name="uq_item_shelf_life"),)


class ItemUnitConfig(db.Model):
    """Per-item Receiving Unit -> Base Unit conversion definition. 1:1 with Item.
    Replaces Item.unit/default_units_per_box as the source of truth."""
    __tablename__ = "item_unit_configs"

    id = db.Column(db.Integer, primary_key=True)
    item_id = db.Column(db.Integer, db.ForeignKey("items.id"), nullable=False, unique=True)

    receiving_unit = db.Column(db.String(50), nullable=True)
    base_unit = db.Column(db.String(50), nullable=True)
    conversion_type = db.Column(db.String(20), nullable=False, default="fixed")  # "fixed" | "variable"
    fixed_ratio = db.Column(db.Float, nullable=True)  # base units per 1 receiving unit; only meaningful when fixed

    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow, onupdate=utcnow)

    item = db.relationship("Item", backref=db.backref("unit_config", uselist=False, cascade="all, delete-orphan"))

    def to_dict(self):
        return {
            "id": self.id,
            "item_id": self.item_id,
            "receiving_unit": self.receiving_unit,
            "base_unit": self.base_unit,
            "conversion_type": self.conversion_type,
            "fixed_ratio": self.fixed_ratio,
        }


class ItemPackUnit(db.Model):
    """Per-item Sell/Pack Unit: a named POS-facing bundle mapping to N base units.
    Replaces Item.pack1..pack4_label/_mult and Item.multiplier (single 'Per Order' pack)."""
    __tablename__ = "item_pack_units"

    id = db.Column(db.Integer, primary_key=True)
    item_id = db.Column(db.Integer, db.ForeignKey("items.id"), nullable=False)

    name = db.Column(db.String(100), nullable=False)
    base_units_per_pack = db.Column(db.Float, nullable=False, default=1)
    sort_order = db.Column(db.Integer, nullable=False, default=0)

    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    item = db.relationship(
        "Item",
        backref=db.backref("pack_units", order_by="ItemPackUnit.sort_order", cascade="all, delete-orphan"),
    )

    def to_dict(self):
        return {
            "id": self.id,
            "item_id": self.item_id,
            "name": self.name,
            "base_units_per_pack": self.base_units_per_pack,
            "sort_order": self.sort_order,
        }


class BeerOrder(db.Model):
    __tablename__ = "beer_orders"
    id = db.Column(db.Integer, primary_key=True)

    beer_id = db.Column(db.Integer, db.ForeignKey("beers.id"), nullable=False)
    beer = db.relationship("Beer", backref="orders")

    quantity = db.Column(db.Integer, nullable=False, default=0)  # total individual units (kegs, or cans/bottles if ordered by the case)
    order_date = db.Column(db.Date, nullable=True)
    notes = db.Column(db.String(400), nullable=True)

    # How the quantity was entered: "individual" (kegs/units, the default) or "case".
    order_unit = db.Column(db.String(20), nullable=False, default="individual")
    # Snapshot of the beer's units_per_case at order time, when order_unit == "case"
    # (kept even if the beer's case size changes later, so past orders stay readable).
    case_size = db.Column(db.Integer, nullable=True)

    status = db.Column(db.String(20), nullable=False, default="pending")  # pending|ordered|received|cancelled
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow, onupdate=utcnow)


class PrepBatch(db.Model):
    __tablename__ = "prep_batches"
    id = db.Column(db.Integer, primary_key=True)

    item_id = db.Column(db.Integer, db.ForeignKey("items.id"), nullable=False)
    prep_date = db.Column(db.Date, nullable=False, default=date.today)

    from_loc = db.Column(db.String(20), nullable=False, default="cooler")
    to_loc = db.Column(db.String(20), nullable=False, default="cooler")

    from_state = db.Column(db.String(60), nullable=True)
    to_state = db.Column(db.String(60), nullable=True)

    mode = db.Column(db.String(20), nullable=False, default="first_n")
    boxes_used = db.Column(db.Integer, nullable=False, default=0)

    source_lot_ids = db.Column(db.String(800), nullable=True)

    produced_units = db.Column(db.Integer, nullable=False, default=0)

    # legacy DB requires this
    output_units = db.Column(db.Integer, nullable=False, default=0)

    # Variable-yield logging: amount consumed, in the item's receiving unit, and the
    # resulting yield (produced_units / received_amount) stored for reporting only —
    # never assumed for future batches.
    received_amount = db.Column(db.Float, nullable=True)
    computed_yield = db.Column(db.Float, nullable=True)

    created_prepped_lot_id = db.Column(db.Integer, nullable=True)
    expires_on = db.Column(db.Date, nullable=True)

    shelf_life_days = db.Column(db.Integer, nullable=False, default=0)

    notes = db.Column(db.String(400), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    item = db.relationship("Item")


class ReconcileRecord(db.Model):
    __tablename__ = "reconcile_records"
    id = db.Column(db.Integer, primary_key=True)

    item_id = db.Column(db.Integer, db.ForeignKey("items.id"), nullable=False)
    event_date = db.Column(db.Date, nullable=False, default=date.today)

    starting_units = db.Column(db.Integer, nullable=False, default=0)

    pack1_qty = db.Column(db.Integer, nullable=False, default=0)
    pack2_qty = db.Column(db.Integer, nullable=False, default=0)
    pack3_qty = db.Column(db.Integer, nullable=False, default=0)
    pack4_qty = db.Column(db.Integer, nullable=False, default=0)

    sales_units = db.Column(db.Integer, nullable=False, default=0)
    expected_units = db.Column(db.Integer, nullable=False, default=0)

    actual_units = db.Column(db.Integer, nullable=False, default=0)
    missing_units = db.Column(db.Integer, nullable=False, default=0)

    notes = db.Column(db.String(400), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    source_prepped_lot_ids = db.Column(db.String(800), nullable=True)
    is_applied = db.Column(db.Boolean, nullable=False, default=False)
    applied_at = db.Column(db.DateTime, nullable=True)
    applied_lot_units = db.Column(db.Text, nullable=True)  # JSON: {"before":{lot_id:units}, "after":{lot_id:units}}


    item = db.relationship("Item")

class ReconcileConsumption(db.Model):
    __tablename__ = "reconcile_consumptions"
    id = db.Column(db.Integer, primary_key=True)

    rec_id = db.Column(db.Integer, db.ForeignKey("reconcile_records.id"), nullable=False)
    lot_id = db.Column(db.Integer, db.ForeignKey("inventory_lots.id"), nullable=False)

    units_used = db.Column(db.Integer, nullable=False, default=0)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    rec = db.relationship("ReconcileRecord")
    lot = db.relationship("InventoryLot")

# ============================================================
# AUDIT LOGGER (safe, never blocks)
# ============================================================
def audit_log(
    action: str,
    entity_type: str,
    entity_id: int | None = None,
    message: str | None = None,
    details: dict | str | None = None,
    page: str | None = None,
    page_title: str | None = None
):
    """
    Log audit trail with optional page tracking.
    Call this BEFORE commit. It's ok if entity_id isn't known yet.
    """
    try:
        u = current_user()
        actor_id = u.id if u else None
        actor_name = "Break-glass Admin" if session.get("break_glass_admin") else (u.display_name() if u else "unknown")
        actor_role = "admin" if session.get("break_glass_admin") else ((u.role or "") if u else "")

        ip = request.headers.get("X-Forwarded-For", request.remote_addr)
        ua = (request.headers.get("User-Agent") or "")[:240]

        # If page not provided, try to get from request
        if page is None:
            page = request.path

        if isinstance(details, dict):
            details_str = json.dumps(details, ensure_ascii=False)
        elif isinstance(details, str):
            details_str = details
        else:
            details_str = None

        db.session.add(AuditLog(
            actor_user_id=actor_id,
            actor_name=actor_name,
            actor_role=actor_role,
            action=(action or "").strip().lower(),
            entity_type=(entity_type or "").strip(),
            entity_id=entity_id,
            page=page,
            page_title=page_title,
            message=message,
            details=details_str,
            ip=ip,
            user_agent=ua,
        ))
    except Exception:
        pass

def ensure_default_beer_taps():
    """
    Creates 25 taps for main + 25 taps for lower if they don't exist.
    This ensures the dashboard always has tap rows.
    """
    main_count = BeerTap.query.filter_by(bar_location="main").count()
    lower_count = BeerTap.query.filter_by(bar_location="lower").count()

    changed = False

    if main_count < 25:
        for _ in range(25 - main_count):
            db.session.add(BeerTap(bar_location="main", percent_remaining=100))
        changed = True

    if lower_count < 25:
        for _ in range(25 - lower_count):
            db.session.add(BeerTap(bar_location="lower", percent_remaining=100))
        changed = True

    if changed:
        db.session.commit()

def ensure_beer_taps():
    for bar in ["main", "lower"]:
        existing = BeerTap.query.filter_by(bar_location=bar).count()
        if existing < 25:
            # create missing taps
            for _ in range(25 - existing):
                db.session.add(BeerTap(bar_location=bar, beer_id=None, percent_remaining=100))
            db.session.commit()

# ============================================================
# HELPERS
# ============================================================
def to_int(val: str | None, default: int = 0) -> int:
    try:
        if val is None or str(val).strip() == "":
            return default
        return int(val)
    except Exception:
        return default

def _to_float_or_none(val) -> float | None:
    try:
        if val is None or str(val).strip() == "":
            return None
        return float(val)
    except Exception:
        return None


# ============================================================
# CUSTOM FIELD FORMULAS (safe arithmetic evaluator — no eval())
# ============================================================
class FormulaError(Exception):
    pass

_FORMULA_BINOPS = {
    ast.Add: operator.add, ast.Sub: operator.sub,
    ast.Mult: operator.mul, ast.Div: operator.truediv,
    ast.Pow: operator.pow,
}
_FORMULA_UNARYOPS = {ast.UAdd: operator.pos, ast.USub: operator.neg}

def _eval_formula_node(node, values: dict):
    if isinstance(node, ast.Expression):
        return _eval_formula_node(node.body, values)
    if isinstance(node, ast.Constant):
        if isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            return float(node.value)
        raise FormulaError("Only numeric literals are allowed")
    if isinstance(node, ast.BinOp) and type(node.op) in _FORMULA_BINOPS:
        left = _eval_formula_node(node.left, values)
        right = _eval_formula_node(node.right, values)
        if left is None or right is None:
            return None
        try:
            return _FORMULA_BINOPS[type(node.op)](left, right)
        except ZeroDivisionError:
            return None
    if isinstance(node, ast.UnaryOp) and type(node.op) in _FORMULA_UNARYOPS:
        operand = _eval_formula_node(node.operand, values)
        if operand is None:
            return None
        return _FORMULA_UNARYOPS[type(node.op)](operand)
    if isinstance(node, ast.Name):
        if node.id not in values:
            raise FormulaError(f"Unknown field reference: {node.id}")
        v = values[node.id]
        return None if v is None else float(v)
    raise FormulaError("Unsupported expression in formula")

def evaluate_formula(formula: str, values: dict):
    """
    Safely evaluate a restricted arithmetic expression (+ - * / ** and
    parens) referencing field_key names in `values`. Returns a float, or
    None if a referenced value is missing or a division by zero occurs.
    Raises FormulaError for invalid syntax or disallowed constructs.
    """
    try:
        tree = ast.parse(formula, mode="eval")
    except SyntaxError:
        raise FormulaError("Invalid formula syntax")
    return _eval_formula_node(tree, values)


def parse_date(val: str | None, fallback: Optional[date]) -> Optional[date]:
    try:
        if not val or not val.strip():
            return fallback
        return datetime.strptime(val.strip(), "%Y-%m-%d").date()
    except Exception:
        return fallback

def parse_required_date(val: str | None, fallback: date) -> date:
    d = parse_date(val, fallback)
    return d if d else fallback

# ============================================================
# INVENTORY MODE HELPERS (states / locations are now admin-defined
# per InventoryMode, not a fixed raw/prepped x freezer/cooler/out set)
# ============================================================
def get_mode_by_slug(slug: str | None) -> Optional["InventoryMode"]:
    if not slug:
        return None
    return InventoryMode.query.filter_by(slug=slug.strip().lower()).first()

def get_item_mode(item: "Item") -> Optional["InventoryMode"]:
    return get_mode_by_slug(item.prep_type if item else None)

def mode_state_keys(mode: Optional["InventoryMode"]) -> list[str]:
    return [s.key for s in mode.states] if mode else []

def mode_location_keys(mode: Optional["InventoryMode"]) -> list[str]:
    return [l.key for l in mode.locations] if mode else []

def mode_sellable_state_key(mode: Optional["InventoryMode"]) -> Optional[str]:
    if not mode:
        return None
    for s in mode.states:
        if s.is_sellable:
            return s.key
    return mode.on_hand_state_key

def mode_next_state_key(mode: Optional["InventoryMode"], current_key: str | None) -> Optional[str]:
    """Next state after current_key in the mode's ordered chain, or None if terminal/unknown."""
    keys = mode_state_keys(mode)
    v = (current_key or "").strip().lower()
    if v not in keys:
        return None
    idx = keys.index(v)
    return keys[idx + 1] if idx + 1 < len(keys) else None

def is_initial_state(item: Optional["Item"], state_key: str | None) -> bool:
    """True if state_key is the item mode's first (not-yet-processed) state — generalizes today's `state == 'raw'`."""
    mode = get_item_mode(item) if item else None
    keys = mode_state_keys(mode)
    first = keys[0] if keys else "raw"
    return (state_key or "").strip().lower() == first

def norm_state(val: str | None, item: Optional["Item"] = None) -> str:
    """Validate a state value against the item's mode (falls back to raw/prepped for legacy callers with no item)."""
    v = (val or "").strip().lower()
    mode = get_item_mode(item) if item else None
    keys = mode_state_keys(mode) if mode else ["raw", "prepped"]
    if v in keys:
        return v
    return keys[0] if keys else "raw"

def norm_storage(val: str | None, item: Optional["Item"] = None) -> str:
    """Validate a storage value against the item's mode (falls back to freezer/cooler/out for legacy callers with no item)."""
    v = (val or "").strip().lower()
    mode = get_item_mode(item) if item else None
    keys = mode_location_keys(mode) if mode else ["freezer", "cooler", "out"]
    if v in keys:
        return v
    if "cooler" in keys:
        return "cooler"
    # Key may have drifted from the literal "cooler" (e.g. re-saving the mode
    # in Settings) — fall back to matching by label instead of giving up and
    # defaulting to the first location, which is often the wrong one.
    if mode:
        for loc in mode.locations:
            if loc.label.strip().lower() == "cooler":
                return loc.key
    return keys[0] if keys else "cooler"

def compute_lot_expiration(item: Item, lot: InventoryLot) -> Optional[date]:
    if lot.expiration_override:
        return lot.expiration_override

    storage = (lot.storage or "cooler").lower()
    state = (lot.state or "raw").lower()

    row = ItemShelfLife.query.filter_by(item_id=item.id, state_key=state, location_key=storage).first()
    days = row.days if row else None

    if not days or days <= 0:
        return None
    return lot.received_date + timedelta(days=int(days))

def days_left(exp: Optional[date]) -> Optional[int]:
    if not exp:
        return None
    return (exp - date.today()).days

def next_lot_number(item_id: int) -> int:
    # Get all existing lot numbers for this item
    existing = db.session.query(InventoryLot.lot_number)\
        .filter(InventoryLot.item_id == item_id, InventoryLot.lot_number.isnot(None))\
        .all()
    
    if not existing:
        return 1
    
    # Extract the numbers and sort them
    numbers = sorted([int(row[0]) for row in existing if row[0] is not None])
    
    # Find the first gap
    for i in range(1, len(numbers) + 2):
        if i not in numbers:
            return i
    
    return 1

def parse_csv_ints(csv: Optional[str]) -> list[int]:
    if not csv:
        return []
    out: list[int] = []
    for p in csv.split(","):
        p = p.strip()
        if p.isdigit():
            out.append(int(p))
    return out

def unique_ints(values: Iterable[Any]) -> list[int]:
    out: list[int] = []
    seen: set[int] = set()
    for v in values:
        try:
            i = int(v)
        except Exception:
            continue
        if i not in seen:
            seen.add(i)
            out.append(i)
    return out

def _lots_fifo_distribute_remaining(lots: list["InventoryLot"], remaining_units: int) -> dict[int, int]:
    """
    Given FIFO-ordered lots, distribute 'remaining_units' across them in order:
    - Fill earlier lots to 0 first
    - Put any remaining into the last lot(s) in order
    Returns mapping lot_id -> new_units
    """
    remaining_units = max(int(remaining_units), 0)
    after: dict[int, int] = {}

    for lot in lots:
        cur = int(lot.count_units or 0)
        if remaining_units <= 0:
            after[lot.id] = 0
            continue

        if remaining_units >= cur:
            # this lot can remain full (we are distributing remaining, not consuming)
            # BUT we want the FIFO distribution where earlier lots hold as much as possible first.
            # So we keep this lot as-is until remaining runs out.
            after[lot.id] = cur
            remaining_units -= cur
        else:
            after[lot.id] = remaining_units
            remaining_units = 0

    # If remaining_units is still > 0, that means remaining exceeded total current units.
    # Clamp to current totals (can't invent inventory).
    return after
def _safe_int(val, default=0):
    try:
        if val is None or val == "":
            return default
        return int(val)
    except Exception:
        return default

def _safe_float(val, default=None):
    try:
        if val is None or val == "":
            return default
        return float(val)
    except Exception:
        return default

def _safe_date(val):
    # Accept YYYY-MM-DD or None
    try:
        if not val:
            return None
        return date.fromisoformat(val)
    except Exception:
        return None




def _apply_reconcile_inventory(item_id: int, selected_lot_ids: list[int], actual_left: int,
                                sellable_state: str = "prepped") -> dict[str, dict[str, int]]:
    """
    Updates inventory_lots.count_units for the selected sellable-state lots so their total equals actual_left.
    Saves FIFO distribution across the selected lots.
    Marks is_consumed=True for lots that become 0.
    Returns snapshot dict with before/after mappings for undo.
    """
    # Pull FIFO lots (only the mode's sellable state, not consumed)
    lots = (
        InventoryLot.query
        .filter(
            InventoryLot.item_id == item_id,
            InventoryLot.state == sellable_state,
            InventoryLot.id.in_(selected_lot_ids),
        )
        .order_by(InventoryLot.received_date.asc(), InventoryLot.id.asc())
        .all()
    )

    before: dict[str, int] = {}
    for l in lots:
        before[str(l.id)] = int(l.count_units or 0)

    total_before = sum(before.values())
    actual_left = max(int(actual_left), 0)
    if actual_left > total_before:
        actual_left = total_before  # clamp

    # Distribute remaining across FIFO lots
    after_int = _lots_fifo_distribute_remaining(lots, actual_left)
    after: dict[str, int] = {str(k): int(v) for k, v in after_int.items()}

    # Apply updates
    for l in lots:
        new_units = int(after.get(str(l.id), 0))
        l.count_units = new_units

        # Mark consumed if zero
        if new_units <= 0:
            l.is_consumed = True
        else:
            l.is_consumed = False

    return {"before": before, "after": after}


def _undo_reconcile_inventory(snapshot: dict[str, dict[str, int]]):
    """
    Restores lots to the 'before' state in snapshot.
    Handles both prepped items (count_units) and generic_food (quantity + is_consumed).
    """
    before = snapshot.get("before") or {}
    if not isinstance(before, dict):
        return

    lot_ids = []
    for k in before.keys():
        try:
            lot_ids.append(int(k))
        except Exception:
            pass

    if not lot_ids:
        return

    lots = InventoryLot.query.filter(InventoryLot.id.in_(lot_ids)).all()
    lot_map = {l.id: l for l in lots}

    for k, state_data in before.items():
        try:
            lid = int(k)
        except Exception:
            continue

        l = lot_map.get(lid)
        if not l:
            continue

        # Handle both prepped items (count_units) and generic_food (quantity)
        if isinstance(state_data, dict):
            # generic_food: restore quantity and is_consumed
            if "quantity" in state_data:
                l.quantity = float(state_data.get("quantity", 1.0))
            if "is_consumed" in state_data:
                l.is_consumed = bool(state_data.get("is_consumed", False))
            # Also restore count_units if present (for prepped items)
            if "count_units" in state_data:
                l.count_units = int(state_data.get("count_units", 0))
        else:
            # Legacy: just a number (count_units)
            u = int(state_data or 0)
            l.count_units = u
            l.is_consumed = True if u <= 0 else False


# -------------------------
# Helpers
# -------------------------
def _clamp_percent(val):
    try:
        n = int(val)
    except Exception:
        return 0
    return max(0, min(100, n))

def _natural_sort_key(s: str):
    """Natural (human) sort key: '10. Foo' sorts after '9. Bar', not before '2. Baz'."""
    return [int(c) if c.isdigit() else c.lower() for c in re.split(r'(\d+)', s or '')]


def _ensure_taps_exist():
    """
    Ensure we always have exactly two tap rows: main + lower.
    """
    main = BeerTap.query.filter_by(bar_location="main").first()
    lower = BeerTap.query.filter_by(bar_location="lower").first()

    created = False
    if not main:
        main = BeerTap(bar_location="main", beer_id=None, percent_remaining=0, tapped_on=None)
        db.session.add(main)
        created = True
    if not lower:
        lower = BeerTap(bar_location="lower", beer_id=None, percent_remaining=0, tapped_on=None)
        db.session.add(lower)
        created = True
    if created:
        db.session.commit()

def _beer_dashboard_rows():
    """
    Builds lists used by the dashboard: low tap, low backstock, etc.
    """
    _ensure_taps_exist()

    taps = BeerTap.query.order_by(BeerTap.bar_location.asc()).all()
    beers = Beer.query.order_by(Beer.name.asc()).all()

    # thresholds (easy to change later)
    TAP_LOW = 30
    TAP_CRITICAL = 15
    BACKSTOCK_LOW = 1
    BACKSTOCK_CRITICAL = 0

    # Low on tap
    low_on_tap = []
    for t in taps:
        if t.beer_id is None:
            continue
        if t.percent_remaining <= TAP_LOW:
            status = "low"
            if t.percent_remaining <= TAP_CRITICAL:
                status = "critical"

            cups_left = None
            if t.beer and t.beer.cups_per_keg:
                cups_left = int(round((t.percent_remaining / 100.0) * t.beer.cups_per_keg))

            low_on_tap.append({
                "tap": t,
                "status": status,
                "cups_left": cups_left
            })

    low_on_tap.sort(key=lambda x: x["tap"].percent_remaining)

    # Low backstock
    low_backstock = []
    for b in beers:
        if b.on_hand_kegs <= BACKSTOCK_LOW:
            status = "low"
            if b.on_hand_kegs <= BACKSTOCK_CRITICAL:
                status = "critical"
            low_backstock.append({"beer": b, "status": status})
    low_backstock.sort(key=lambda x: x["beer"].on_hand_kegs)

    # “panic list”: low tap AND no backstock
    panic = []
    for row in low_on_tap:
        b = row["tap"].beer
        if b and b.on_hand_kegs <= 0 and row["tap"].percent_remaining <= 20:
            panic.append(row)

    return {
        "taps": taps,
        "beers": beers,
        "low_on_tap": low_on_tap,
        "low_backstock": low_backstock,
        "panic": panic
    }
# ============================================================
# SIMPLE SQLITE MIGRATION
# ============================================================
def sqlite_table_exists(table_name: str) -> bool:
    row = db.session.execute(
        text("SELECT name FROM sqlite_master WHERE type='table' AND name=:t"),
        {"t": table_name},
    ).fetchone()
    return row is not None


def _get(d, key, default=None):
    try:
        v = d.get(key, default)
        return default if v is None else v
    except Exception:
        return default

def sqlite_table_columns(table_name: str) -> set[str]:
    rows = db.session.execute(text(f"PRAGMA table_info({table_name})")).fetchall()
    return {r[1] for r in rows}

def sqlite_add_column_if_missing(table_name: str, col_name: str, col_sql: str):
    if not sqlite_table_exists(table_name):
        return
    cols = sqlite_table_columns(table_name)
    if col_name in cols:
        return
    db.session.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_sql}"))
    db.session.commit()

def run_migrations():
    sqlite_add_column_if_missing("items", "prep_type", "VARCHAR(40) NOT NULL DEFAULT 'generic'")
    sqlite_add_column_if_missing("items", "sales_mode", "VARCHAR(30) NOT NULL DEFAULT 'simple'")
    sqlite_add_column_if_missing("items", "pack1_label", "VARCHAR(80) DEFAULT 'Single (10)'")
    sqlite_add_column_if_missing("items", "pack1_mult", "INTEGER DEFAULT 10")
    sqlite_add_column_if_missing("items", "pack2_label", "VARCHAR(80) DEFAULT 'Double (20)'")
    sqlite_add_column_if_missing("items", "pack2_mult", "INTEGER DEFAULT 20")
    sqlite_add_column_if_missing("items", "pack3_label", "VARCHAR(80) DEFAULT 'Room 120 Single (10)'")
    sqlite_add_column_if_missing("items", "pack3_mult", "INTEGER DEFAULT 10")
    sqlite_add_column_if_missing("items", "pack4_label", "VARCHAR(80) DEFAULT 'Room 120 Double (20)'")
    sqlite_add_column_if_missing("items", "pack4_mult", "INTEGER DEFAULT 20")
    sqlite_add_column_if_missing("reconcile_records", "source_prepped_lot_ids", "VARCHAR(800)")
    sqlite_add_column_if_missing("reconcile_records", "is_applied", "BOOLEAN NOT NULL DEFAULT 0")
    sqlite_add_column_if_missing("reconcile_records", "applied_at", "DATETIME")
    sqlite_add_column_if_missing("reconcile_records", "applied_lot_units", "TEXT")

    sqlite_add_column_if_missing("items", "on_hand_count", "INTEGER NOT NULL DEFAULT 0")
    sqlite_add_column_if_missing("items", "par_level", "INTEGER")
    sqlite_add_column_if_missing("items", "backup_stock", "INTEGER NOT NULL DEFAULT 0")
    sqlite_add_column_if_missing("items", "location_overrides", "TEXT")
    sqlite_add_column_if_missing("beers", "units_per_case", "INTEGER")
    sqlite_add_column_if_missing("beer_orders", "order_unit", "VARCHAR(20) NOT NULL DEFAULT 'individual'")
    sqlite_add_column_if_missing("beer_orders", "case_size", "INTEGER")
    sqlite_add_column_if_missing("orders", "order_unit", "VARCHAR(20) NOT NULL DEFAULT 'individual'")
    sqlite_add_column_if_missing("orders", "case_size", "INTEGER")
    
    # ✅ FIX: Set any NULL on_hand_count values to 0
    try:
        db.session.execute(text("UPDATE items SET on_hand_count = 0 WHERE on_hand_count IS NULL"))
        db.session.commit()
    except Exception:
        pass

    sqlite_add_column_if_missing("inventory_lots", "count_units", "INTEGER")
    sqlite_add_column_if_missing("inventory_lots", "lot_label", "VARCHAR(60)")
    sqlite_add_column_if_missing("inventory_lots", "expiration_override", "DATE")
    sqlite_add_column_if_missing("inventory_lots", "lot_number", "INTEGER")
    sqlite_add_column_if_missing("inventory_lots", "notes", "VARCHAR(400)")
    sqlite_add_column_if_missing("inventory_lots", "is_consumed", "BOOLEAN NOT NULL DEFAULT 0")

    sqlite_add_column_if_missing("prep_batches", "from_loc", "VARCHAR(20) DEFAULT 'cooler'")
    sqlite_add_column_if_missing("prep_batches", "to_loc", "VARCHAR(20) DEFAULT 'cooler'")
    sqlite_add_column_if_missing("prep_batches", "mode", "VARCHAR(20) DEFAULT 'first_n'")
    sqlite_add_column_if_missing("prep_batches", "boxes_used", "INTEGER DEFAULT 0")
    sqlite_add_column_if_missing("prep_batches", "source_lot_ids", "VARCHAR(800)")
    sqlite_add_column_if_missing("prep_batches", "produced_units", "INTEGER DEFAULT 0")
    sqlite_add_column_if_missing("prep_batches", "created_prepped_lot_id", "INTEGER")
    sqlite_add_column_if_missing("prep_batches", "expires_on", "DATE")
    sqlite_add_column_if_missing("prep_batches", "notes", "VARCHAR(400)")
    sqlite_add_column_if_missing("prep_batches", "created_at", "DATETIME")
    sqlite_add_column_if_missing("prep_batches", "output_units", "INTEGER NOT NULL DEFAULT 0")
    sqlite_add_column_if_missing("prep_batches", "from_state", "VARCHAR(60)")
    sqlite_add_column_if_missing("prep_batches", "to_state", "VARCHAR(60)")
    sqlite_add_column_if_missing("prep_batches", "received_amount", "FLOAT")
    sqlite_add_column_if_missing("prep_batches", "computed_yield", "FLOAT")
    sqlite_add_column_if_missing("inventory_modes", "on_hand_style", "VARCHAR(20)")
    sqlite_add_column_if_missing("inventory_modes", "description", "VARCHAR(300)")
    sqlite_add_column_if_missing("inventory_modes", "sums_all_locations", "BOOLEAN NOT NULL DEFAULT 0")

    # item_settings columns
    sqlite_add_column_if_missing("item_settings", "description",        "VARCHAR(300)")
    sqlite_add_column_if_missing("item_settings", "inv_mode",           "VARCHAR(50)")
    sqlite_add_column_if_missing("item_settings", "default_sales_mode", "VARCHAR(30)")
    sqlite_add_column_if_missing("item_settings", "has_reconcile",      "BOOLEAN DEFAULT 0")
    sqlite_add_column_if_missing("item_settings", "has_locations",      "BOOLEAN DEFAULT 0")
    _had_has_cooler_stock = "has_cooler_stock" in sqlite_table_columns("item_settings")
    sqlite_add_column_if_missing("item_settings", "has_cooler_stock",   "BOOLEAN DEFAULT 0")
    if not _had_has_cooler_stock:
        # One-time backfill: "Track by Bar Location" used to also imply cooler/
        # backup-stock tracking, before the two became independent settings.
        # Preserve existing categories' current behavior on first upgrade.
        db.session.execute(text(
            "UPDATE item_settings SET has_cooler_stock = has_locations WHERE setting_type = 'category'"))
        db.session.commit()
    sqlite_add_column_if_missing("item_settings", "abbreviation",       "VARCHAR(20)")
    sqlite_add_column_if_missing("item_settings", "state_label_raw",       "VARCHAR(50)")
    sqlite_add_column_if_missing("item_settings", "state_label_prepped",   "VARCHAR(50)")
    sqlite_add_column_if_missing("item_settings", "storage_label_freezer", "VARCHAR(50)")
    sqlite_add_column_if_missing("item_settings", "storage_label_cooler",  "VARCHAR(50)")
    sqlite_add_column_if_missing("item_settings", "storage_label_out",     "VARCHAR(50)")
    sqlite_add_column_if_missing("item_settings", "icon",  "VARCHAR(40)")
    sqlite_add_column_if_missing("item_settings", "color", "VARCHAR(20)")
    sqlite_add_column_if_missing("item_settings", "default_par_level",   "INTEGER")
    sqlite_add_column_if_missing("item_settings", "default_supplier_id", "INTEGER")

    # audit table safety (if older DB)
    sqlite_add_column_if_missing("audit_logs", "created_at", "DATETIME")
    sqlite_add_column_if_missing("audit_logs", "details", "TEXT")
    sqlite_add_column_if_missing("audit_logs", "ip", "VARCHAR(60)")
    sqlite_add_column_if_missing("audit_logs", "user_agent", "VARCHAR(240)")

def seed_item_settings():
    """
    One-time seed: populate item_settings from live data if the table is empty.
    Runs at startup after db.create_all() so new installs get sensible defaults.
    """
    DEFAULT_CATEGORIES = ["Food", "Alcohol", "NA Beverages"]
    DEFAULT_UNITS = ["each", "case", "lb", "oz", "box", "bag"]

    # -- Categories --
    if not ItemSetting.query.filter_by(setting_type="category").first():
        # Merge defaults + anything already used in the items table
        live_cats = [r[0] for r in db.session.execute(
            text("SELECT DISTINCT category FROM items ORDER BY category")
        ).fetchall() if r[0]]
        all_cats = list(dict.fromkeys(DEFAULT_CATEGORIES + live_cats))  # preserve order, dedupe
        for i, name in enumerate(all_cats):
            db.session.add(ItemSetting(setting_type="category", value=name, display_order=i))
        db.session.commit()

    # -- Units --
    if not ItemSetting.query.filter_by(setting_type="unit").first():
        live_units = [r[0] for r in db.session.execute(
            text("SELECT DISTINCT unit FROM items ORDER BY unit")
        ).fetchall() if r[0]]
        all_units = list(dict.fromkeys(DEFAULT_UNITS + live_units))
        for i, name in enumerate(all_units):
            db.session.add(ItemSetting(setting_type="unit", value=name, display_order=i))
        db.session.commit()


# Legacy prep_type -> (states, locations, reconcile_style, on_hand) definition.
# Keys are IDENTICAL to today's literal raw/prepped/freezer/cooler/out strings so
# existing Item.prep_type / ItemSetting.inv_mode / InventoryLot rows need zero migration.
_LEGACY_STATES = [("raw", "Raw"), ("prepped", "Prepped")]
_LEGACY_LOCATIONS = [("freezer", "Freezer"), ("cooler", "Cooler"), ("out", "Out")]

_LEGACY_MODES = [
    # slug,          name,             engine,          reconcile_style, on_hand_style,   on_hand_state, on_hand_location
    ("items",        "Simple Count",   "simple_count",  None,            None,            None,      None),
    ("generic",      "Box / Case",     "lot_tracking",  "unit_count",    "box_quantity",  "raw",     "cooler"),
    ("generic_food", "Prep Food",      "lot_tracking",  "box_quantity",  "box_quantity",  "raw",     "cooler"),
    ("wings",        "Wings Prep",     "lot_tracking",  "unit_count",    "unit_count",    "prepped", "cooler"),
    ("raw_protein",  "Raw Protein",    "lot_tracking",  "unit_count",    "unit_count",    "prepped", "cooler"),
    ("portion_pack", "Portion Packs",  "lot_tracking",  "unit_count",    "unit_count",    "prepped", "cooler"),
]

def seed_inventory_modes():
    """
    One-time seed: create the 6 built-in InventoryMode rows (matching today's
    fixed prep_type behavior exactly) if the table is empty, then backfill
    ItemShelfLife rows from each Item's old 6 fixed shelf-life columns so
    compute_lot_expiration keeps returning identical values with zero manual
    migration. Runs at startup after db.create_all().
    """
    if InventoryMode.query.first():
        return

    # Pull any category-level label customizations already set (e.g. a category
    # that renamed "Raw"/"Cooler" etc.) so those aren't lost in the move to
    # per-mode labels. First category found with a given inv_mode + a custom
    # label wins; uncustomized slots fall back to the default English label.
    cat_rows = ItemSetting.query.filter_by(setting_type="category").all()
    custom_labels_by_mode: dict[str, dict] = {}
    for c in cat_rows:
        if not c.inv_mode:
            continue
        slot = custom_labels_by_mode.setdefault(c.inv_mode, {})
        for key, val in (
            ("raw", c.state_label_raw), ("prepped", c.state_label_prepped),
            ("freezer", c.storage_label_freezer), ("cooler", c.storage_label_cooler),
            ("out", c.storage_label_out),
        ):
            if val and key not in slot:
                slot[key] = val

    for slug, name, engine, reconcile_style, on_hand_style, on_hand_state, on_hand_loc in _LEGACY_MODES:
        mode = InventoryMode(
            name=name, slug=slug, engine=engine,
            reconcile_style=reconcile_style,
            on_hand_style=on_hand_style,
            on_hand_state_key=on_hand_state,
            on_hand_location_key=on_hand_loc,
            default_sales_mode="simple",
            display_order=len(_LEGACY_MODES),
        )
        db.session.add(mode)
        db.session.flush()

        if engine == "lot_tracking":
            labels = custom_labels_by_mode.get(slug, {})
            for i, (key, default_label) in enumerate(_LEGACY_STATES):
                db.session.add(InventoryModeState(
                    mode_id=mode.id, key=key, label=labels.get(key, default_label),
                    sort_order=i, is_sellable=(key == "prepped"),
                ))
            for i, (key, default_label) in enumerate(_LEGACY_LOCATIONS):
                db.session.add(InventoryModeLocation(
                    mode_id=mode.id, key=key, label=labels.get(key, default_label), sort_order=i,
                ))

    db.session.commit()

    # Backfill ItemShelfLife from the old fixed columns for every existing item
    # (skip if already backfilled — this whole function only runs once anyway
    # since it's gated by the InventoryMode.query.first() check above, but stay
    # idempotent in case it's ever invoked again against a partially-seeded DB).
    if ItemShelfLife.query.first():
        return
    shelf_map = [
        ("raw", "freezer", "raw_freezer_days"), ("raw", "cooler", "raw_cooler_days"), ("raw", "out", "raw_out_days"),
        ("prepped", "freezer", "prepped_freezer_days"), ("prepped", "cooler", "prepped_cooler_days"),
        ("prepped", "out", "prepped_out_days"),
    ]
    for item in Item.query.all():
        for state_key, loc_key, col in shelf_map:
            days = getattr(item, col, None)
            if days is None:
                continue
            db.session.add(ItemShelfLife(item_id=item.id, state_key=state_key, location_key=loc_key, days=days))
    db.session.commit()


def seed_item_unit_configs():
    """
    One-time seed: give every existing Item an ItemUnitConfig (receiving/base
    unit + fixed conversion ratio from its old `unit`/`default_units_per_box`
    columns) and ItemPackUnit row(s) (from its old pack1..pack4 fields, or a
    single "Per Order" pack from `multiplier`), so nothing changes behavior
    until someone edits it in Settings > Unit Conversion. Runs at startup
    after seed_inventory_modes(). Idempotent — only runs once.
    """
    if ItemUnitConfig.query.first():
        return

    for item in Item.query.all():
        db.session.add(ItemUnitConfig(
            item_id=item.id,
            receiving_unit=item.unit,
            base_unit=item.unit,
            conversion_type="fixed",
            fixed_ratio=float(item.default_units_per_box) if item.default_units_per_box else 1.0,
        ))

        if (item.sales_mode or "") == "packs_4":
            packs = [
                (item.pack1_label, item.pack1_mult), (item.pack2_label, item.pack2_mult),
                (item.pack3_label, item.pack3_mult), (item.pack4_label, item.pack4_mult),
            ]
            for i, (label, mult) in enumerate(packs):
                if not label or not mult:
                    continue
                db.session.add(ItemPackUnit(item_id=item.id, name=label, base_units_per_pack=float(mult), sort_order=i))
        elif item.multiplier:
            db.session.add(ItemPackUnit(item_id=item.id, name="Per Order", base_units_per_pack=float(item.multiplier), sort_order=0))

    db.session.commit()


def fifo_reduce_prepped_lots(item_id: int, lot_ids: list[int], units_to_reduce: int,
                              sellable_state: str = "prepped") -> list[dict]:
    """
    Reduce count_units across the given sellable-state lots in FIFO order.
    Returns a list of {"lot_id": int, "used": int, "before": int, "after": int}.
    Raises ValueError if inventory isn't sufficient.
    """
    if units_to_reduce <= 0:
        return []

    lots = (
        InventoryLot.query
        .filter(
            InventoryLot.item_id == item_id,
            InventoryLot.state == sellable_state,
            InventoryLot.is_consumed == False,
            InventoryLot.id.in_(lot_ids),
        )
        .order_by(InventoryLot.received_date.asc(), InventoryLot.id.asc())
        .all()
    )

    remaining = int(units_to_reduce)
    moves: list[dict] = []

    total_available = sum(int(l.count_units or 0) for l in lots)
    if total_available < remaining:
        raise ValueError(f"Not enough units in selected lots. Need {remaining}, have {total_available}.")

    for lot in lots:
        before = int(lot.count_units or 0)
        if before <= 0:
            lot.is_consumed = True
            continue

        use = min(before, remaining)
        after = before - use

        lot.count_units = after
        if after <= 0:
            lot.count_units = 0
            lot.is_consumed = True

        moves.append({"lot_id": lot.id, "used": use, "before": before, "after": int(lot.count_units or 0)})

        remaining -= use
        if remaining <= 0:
            break

    return moves


def restore_prepped_lots(consumptions: list["ReconcileConsumption"]):
    """
    Undo reductions from a reconcile by restoring count_units and is_consumed.
    """
    lot_ids = [c.lot_id for c in consumptions]
    lots = InventoryLot.query.filter(InventoryLot.id.in_(lot_ids)).all()
    lot_map = {l.id: l for l in lots}

    for c in consumptions:
        lot = lot_map.get(c.lot_id)
        if not lot:
            continue
        before = int(lot.count_units or 0)
        lot.count_units = before + int(c.units_used or 0)
        lot.is_consumed = False

# ============================================================
# AUTH ROUTES
# ============================================================
@app.get("/login")
def login():
    if is_logged_in():
        return redirect("/")
    return render_template("login.html")

@app.post("/login")
@limiter.limit("5 per minute")  # Rate limit: max 5 login attempts per minute
def login_post():
    username = (request.form.get("username") or "").strip()
    password = request.form.get("password") or ""

    # Input validation
    if not username or not password:
        flash("Username and password are required.", "error")
        return redirect("/login")
    
    if len(username) > 255 or len(password) > 512:
        flash("Invalid input.", "error")
        return redirect("/login")

    if username.lower() == BREAK_GLASS_ADMIN_USERNAME.lower() and password == BREAK_GLASS_ADMIN_PASSWORD:
        session.clear()
        session["break_glass_admin"] = True
        session.permanent = True  # Use permanent session with configured lifetime

        audit_log(
            action="login",
            entity_type="User",
            entity_id=None,
            message="Logged in via break-glass admin",
            details={"username": username, "method": "break_glass"}
        )
        db.session.commit()

        flash("Logged in (break-glass admin).", "success")
        return redirect("/")

    u = User.query.filter(func.lower(User.username) == username.lower()).first()
    if not u or not u.is_active:
        # Use generic message to prevent user enumeration
        flash("Invalid username/password.", "error")
        return redirect("/login")

    if not check_password_hash(u.password_hash, password):
        # Use generic message to prevent user enumeration
        flash("Invalid username/password.", "error")
        return redirect("/login")

    session.clear()
    session["user_id"] = u.id
    session.permanent = True  # Use permanent session with configured lifetime

    audit_log(
        action="login",
        entity_type="User",
        entity_id=u.id,
        message="Logged in",
        details={"username": u.username, "role": u.role}
    )
    db.session.commit()

    flash("Logged in.", "success")
    return redirect("/")

@app.get("/logout")
def logout():
    # log before clearing session (we want actor in record)
    u = current_user()
    is_bg = bool(session.get("break_glass_admin") is True)

    audit_log(
        action="logout",
        entity_type="User",
        entity_id=(u.id if u else None),
        message="Logged out",
        details={"break_glass": is_bg}
    )
    db.session.commit()

    session.clear()
    flash("Logged out.", "success")
    return redirect("/login")

# -------------------------
# ============================================================
# BEERS ROUTES
# ============================================================
@app.route("/beers/dashboard", methods=["GET"])
def beers_dashboard():
    guard = require_view_access()
    if guard:
        return guard
    ensure_beer_taps()

    beers = sorted(Beer.query.all(), key=lambda b: _natural_sort_key(b.name))

    main_taps = BeerTap.query.filter_by(bar_location="main").order_by(BeerTap.id.asc()).all()
    lower_taps = BeerTap.query.filter_by(bar_location="lower").order_by(BeerTap.id.asc()).all()

    return render_template(
        "beers_dashboard.html",
        beers=beers,
        main_taps=main_taps,
        lower_taps=lower_taps,
        bulk_delete_token=session.setdefault("bulk_beer_delete_token", secrets.token_urlsafe(32))
        if session.get("break_glass_admin") is True or can_manage_users() else None,
    )


@app.post("/beers/bulk-delete")
def beers_bulk_delete():
    guard = require_admin()
    if guard:
        return guard
    token = request.form.get("token", "")
    if not token or not secrets.compare_digest(session.get("bulk_beer_delete_token", ""), token):
        abort(400, "Invalid form token. Reload the page and try again.")
    if request.form.get("confirmation", "").strip() != "DELETE":
        flash("Type DELETE to confirm bulk deletion.", "error")
        return redirect(url_for("beers_dashboard"))
    raw_ids = request.form.getlist("beer_id")
    if not raw_ids or len(raw_ids) > 2000 or any(
        not value.isascii() or not value.isdecimal() or len(value) > 10 or int(value) <= 0
        for value in raw_ids
    ):
        flash("Select valid beers to delete (up to 2,000 at a time).", "error")
        return redirect(url_for("beers_dashboard"))
    beer_ids = set(map(int, raw_ids))
    beers = Beer.query.filter(Beer.id.in_(beer_ids)).all()
    if len(beers) != len(beer_ids):
        flash("A selected beer no longer exists. Reload and review your selection.", "error")
        return redirect(url_for("beers_dashboard"))

    try:
        BeerTap.query.filter(BeerTap.beer_id.in_(beer_ids)).update({
            BeerTap.beer_id: None, BeerTap.percent_remaining: 0,
            BeerTap.tapped_on: None, BeerTap.notes: None,
        }, synchronize_session=False)
        BeerOrder.query.filter(BeerOrder.beer_id.in_(beer_ids)).delete(synchronize_session=False)
        ProductMixProduct.query.filter(ProductMixProduct.beer_id.in_(beer_ids)).update(
            {ProductMixProduct.beer_id: None}, synchronize_session=False
        )
        for beer in beers:
            audit_log(action="delete", entity_type="Beer", entity_id=beer.id,
                      message="Admin bulk delete (including tap assignments and beer orders)",
                      details={"name": beer.name, "brewery": beer.brewery})
            db.session.delete(beer)
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        app.logger.exception("Beer bulk deletion failed")
        flash("Could not complete beer deletion. Check the beer list and server log.", "error")
        return redirect(url_for("beers_dashboard"))
    flash(f"Deleted {len(beers)} beer(s), their tap assignments and linked orders.", "success")
    return redirect(url_for("beers_dashboard"))


@app.get("/beers/taps/report.pdf")
def beer_taps_report_pdf():
    guard = require_view_access()
    if guard:
        return guard

    from reportlab.lib.pagesizes import letter
    from reportlab.lib import colors
    from reportlab.lib.units import inch
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph

    ensure_beer_taps()
    main_taps = BeerTap.query.filter_by(bar_location="main").order_by(BeerTap.id.asc()).all()
    lower_taps = BeerTap.query.filter_by(bar_location="lower").order_by(BeerTap.id.asc()).all()

    u = current_user()
    generated_by = "Break-glass Admin" if session.get("break_glass_admin") else (u.display_name() if u else "Unknown")

    styles = getSampleStyleSheet()
    sub_style = ParagraphStyle("sub", parent=styles["Normal"], textColor=colors.grey, fontSize=9)
    summary_style = ParagraphStyle("summary", parent=styles["Normal"], fontSize=11, spaceBefore=4, spaceAfter=10)
    note_style = ParagraphStyle("note", parent=styles["Normal"], fontSize=8.5, textColor=colors.grey,
                                 spaceBefore=8, spaceAfter=4)
    section_style = ParagraphStyle("section", parent=styles["Heading2"], spaceBefore=16, spaceAfter=6,
                                    textColor=colors.HexColor("#18181b"))

    story = [
        Paragraph(f"{get_app_setting('business_name')} — Beer On Tap Report", styles["Title"]),
        Paragraph(f"Generated {local_now().strftime('%B %d, %Y at %I:%M %p %Z')} by {generated_by}", sub_style),
    ]

    all_taps = main_taps + lower_taps
    total_taps = len(all_taps)
    on_taps = sum(1 for t in all_taps if t.beer_id)
    low_taps = sum(1 for t in all_taps if t.beer_id and (t.percent_remaining or 0) <= 20)

    story.append(Paragraph(
        f"{total_taps} taps total &nbsp;&bull;&nbsp; "
        f"{on_taps} on tap &nbsp;&bull;&nbsp; "
        f"<font color='#dc2626'><b>{low_taps} running low</b></font>",
        summary_style
    ))

    # ── One row per beer, Main % and Lower % side by side (instead of two
    # separate Main Bar / Lower Bar sections) — most beers run on one tap at
    # each bar, so this puts the two numbers you actually compare next to
    # each other. If a beer is on more than one tap at the same bar (not
    # normal, but possible), the extra tap gets its own row directly below,
    # labeled with which bar/tap it is, rather than being squeezed in.
    main_by_beer: dict[int, list] = {}
    for idx, t in enumerate(main_taps, start=1):
        if t.beer_id:
            main_by_beer.setdefault(t.beer_id, []).append((idx, t))

    lower_by_beer: dict[int, list] = {}
    for idx, t in enumerate(lower_taps, start=1):
        if t.beer_id:
            lower_by_beer.setdefault(t.beer_id, []).append((idx, t))

    beer_ids_on_tap = set(main_by_beer) | set(lower_by_beer)
    beers_on_tap = sorted(
        [b for b in Beer.query.filter(Beer.id.in_(beer_ids_on_tap)).all()],
        key=lambda b: _natural_sort_key(b.name or "")
    )

    pending_orders = BeerOrder.query.filter_by(status="pending").all()
    on_order = {o.beer_id: o.quantity for o in pending_orders}

    def pct_cell(entry):
        if not entry:
            return "—"
        idx, t = entry
        return f"Tap {idx}: {t.percent_remaining or 0}%"

    def pct_is_low(entry):
        return bool(entry) and (entry[1].percent_remaining or 0) <= 20

    header = ["Beer", "Brewery / Style", "ABV", "Main %", "Lower %", "Backup Kegs", "On Order"]
    col_widths = [1.35 * inch, 1.55 * inch, 0.55 * inch, 1.05 * inch, 1.05 * inch, 0.8 * inch, 0.75 * inch]
    table_data = [header]
    row_flags = []  # (main_low, lower_low, kegs_low, is_continuation)

    for beer in beers_on_tap:
        m_list = main_by_beer.get(beer.id, [])
        l_list = lower_by_beer.get(beer.id, [])
        rows_needed = max(len(m_list), len(l_list), 1)
        sub = " / ".join([x for x in [beer.brewery, beer.style] if x]) or "—"
        abv = f"{beer.abv:.1f}%" if beer.abv is not None else "—"
        kegs = str(beer.on_hand_kegs or 0)
        qty_ordered = on_order.get(beer.id)

        for i in range(rows_needed):
            is_primary = (i == 0)
            m_entry = m_list[i] if i < len(m_list) else None
            l_entry = l_list[i] if i < len(l_list) else None
            table_data.append([
                beer.name if is_primary else "↳ (same beer, extra tap)",
                sub if is_primary else "",
                abv if is_primary else "",
                pct_cell(m_entry),
                pct_cell(l_entry),
                kegs if is_primary else "",
                (str(qty_ordered) if qty_ordered else "—") if is_primary else "",
            ])
            row_flags.append((
                pct_is_low(m_entry),
                pct_is_low(l_entry),
                is_primary and (beer.on_hand_kegs or 0) <= 1,
                not is_primary,
                is_primary and bool(qty_ordered),
            ))

    t_table = Table(table_data, colWidths=col_widths, repeatRows=1)
    style_cmds = [
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f4f4f5")),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 9),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#d4d4d8")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN", (2, 0), (6, -1), "CENTER"),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#fafafa")]),
    ]
    for i, (main_low, lower_low, kegs_low, is_cont, has_order) in enumerate(row_flags, start=1):
        if is_cont:
            style_cmds.append(("FONTNAME", (0, i), (0, i), "Helvetica-Oblique"))
            style_cmds.append(("TEXTCOLOR", (0, i), (0, i), colors.grey))
        if main_low:
            style_cmds.append(("TEXTCOLOR", (3, i), (3, i), colors.HexColor("#dc2626")))
            style_cmds.append(("FONTNAME", (3, i), (3, i), "Helvetica-Bold"))
        if lower_low:
            style_cmds.append(("TEXTCOLOR", (4, i), (4, i), colors.HexColor("#dc2626")))
            style_cmds.append(("FONTNAME", (4, i), (4, i), "Helvetica-Bold"))
        if kegs_low:
            style_cmds.append(("TEXTCOLOR", (5, i), (5, i), colors.HexColor("#dc2626")))
            style_cmds.append(("FONTNAME", (5, i), (5, i), "Helvetica-Bold"))
        if has_order:
            style_cmds.append(("TEXTCOLOR", (6, i), (6, i), colors.HexColor("#16a34a")))
            style_cmds.append(("FONTNAME", (6, i), (6, i), "Helvetica-Bold"))
    t_table.setStyle(TableStyle(style_cmds))

    story.append(t_table)
    story.append(Paragraph(
        "<b>Backup Kegs</b> = unopened kegs in storage. It does not include the keg currently pouring on tap "
        "(that's what Main % / Lower % show).",
        note_style
    ))

    # ── Empty taps — not tied to a beer, so they live in their own list ──
    empty_main = [idx for idx, t in enumerate(main_taps, start=1) if not t.beer_id]
    empty_lower = [idx for idx, t in enumerate(lower_taps, start=1) if not t.beer_id]
    if empty_main or empty_lower:
        story.append(Paragraph("Empty Taps", section_style))
        parts = []
        if empty_main:
            parts.append("Main — Tap " + ", ".join(str(i) for i in empty_main))
        if empty_lower:
            parts.append("Lower — Tap " + ", ".join(str(i) for i in empty_lower))
        story.append(Paragraph(" &nbsp;&bull;&nbsp; ".join(parts), styles["Normal"]))

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=letter, topMargin=0.6 * inch, bottomMargin=0.6 * inch,
                             leftMargin=0.5 * inch, rightMargin=0.5 * inch)
    doc.build(story)
    buf.seek(0)
    return send_file(buf, mimetype="application/pdf", as_attachment=True,
                      download_name=f"TDR Beer On Tap Report.pdf")


@app.route("/beers/taps/assign", methods=["POST"])
def assign_beer_to_tap():
    guard = require_beer_edit()
    if guard:
        return guard
    tap_id = request.form.get("tap_id")
    beer_id = request.form.get("beer_id")  # can be blank for "None"
    tapped_on = request.form.get("tapped_on")  # optional
    notes = request.form.get("notes")  # optional
    set_percent = request.form.get("set_percent")

    if not tap_id:
        flash("Missing tap selection.", "error")
        return redirect(url_for("beers_dashboard"))

    tap = BeerTap.query.get(int(tap_id))
    if not tap:
        flash("Tap not found.", "error")
        return redirect(url_for("beers_dashboard"))

    # assign / clear
    tap.beer_id = int(beer_id) if (beer_id and beer_id.strip()) else None

    # percent (default to 100 when assigning a new beer unless provided)
    if set_percent and str(set_percent).strip() != "":
        try:
            tap.percent_remaining = max(0, min(100, int(set_percent)))
        except:
            tap.percent_remaining = 100
    else:
        tap.percent_remaining = 100 if tap.beer_id else tap.percent_remaining

    # tapped_on optional
    if tapped_on and tapped_on.strip():
        try:
            tap.tapped_on = datetime.strptime(tapped_on, "%Y-%m-%d").date()
        except:
            tap.tapped_on = None
    else:
        tap.tapped_on = None

    tap.notes = notes.strip() if notes else None

    db.session.commit()

    # ── JSON response (AJAX callers) ──
    if request.headers.get("Accept", "").startswith("application/json") or \
       request.form.get("format") == "json":
        beer_name = tap.beer.name if tap.beer else None
        return jsonify(success=True, tap_id=tap.id, beer_id=tap.beer_id,
                       beer_name=beer_name, percent=tap.percent_remaining)

    flash("Tap updated.", "success")
    redirect_to = request.form.get("redirect_to", "")
    if redirect_to == "manage":
        return redirect(url_for("beers_manage"))
    if redirect_to == "bulk_edit":
        return redirect(url_for("beers_bulk_edit"))
    return redirect(url_for("beers_dashboard"))


@app.route("/beers/taps/remove", methods=["POST"])
def remove_beer_from_tap():
    guard = require_beer_edit()
    if guard:
        return guard
    tap_id = request.form.get("tap_id")
    if not tap_id:
        flash("Missing tap.", "error")
        return redirect(url_for("beers_dashboard"))

    tap = BeerTap.query.get(int(tap_id))
    if not tap:
        flash("Tap not found.", "error")
        return redirect(url_for("beers_dashboard"))

    tap.beer_id = None
    tap.tapped_on = None
    tap.notes = None
    # leave percent as-is, or reset — your call; resetting feels cleaner:
    tap.percent_remaining = 0

    db.session.commit()
    flash("Beer removed from tap.", "success")
    return redirect(url_for("beers_dashboard"))


@app.route("/beers/taps/save", methods=["POST"])
def save_tap_percents():
    guard = require_beer_edit()
    if guard:
        return guard
    # expects inputs like percent_<tap_id>
    taps = BeerTap.query.all()
    updated = 0

    for tap in taps:
        key = f"percent_{tap.id}"
        if key in request.form:
            raw = request.form.get(key)
            try:
                val = int(raw)
                val = max(0, min(100, val))
                if tap.percent_remaining != val:
                    tap.percent_remaining = val
                    updated += 1
            except:
                pass

    if updated:
        db.session.commit()
        flash("Saved changes.", "success")
    else:
        flash("No changes to save.", "info")

    return redirect(url_for("beers_dashboard"))

@app.get("/beers/bulk")
def beers_bulk_get():
    guard = require_inventory_edit()
    if guard:
        return guard
    return render_template("beers_bulk_add.html")

@app.post("/beers/bulk")
def beers_bulk_post():
    guard = require_inventory_edit()
    if guard:
        return guard

    payload = request.form.get("payload", "[]")
    try:
        rows = json.loads(payload)
        if not isinstance(rows, list):
            raise ValueError("payload must be list")
    except Exception:
        flash("Invalid bulk payload JSON.", "error")
        return redirect("/beers/bulk")

    created = 0
    for r in rows:
        name = (r.get("name") or "").strip()
        if not name:
            continue

        keg_size = (r.get("keg_size") or "").strip().lower()
        if keg_size not in ("full", "half"):
            keg_size = None

        b = Beer(
            name=name,
            brewery=(r.get("brewery") or "").strip() or None,
            style=(r.get("style") or "").strip() or None,
            abv=_safe_float(r.get("abv")),
            cost=_safe_float(r.get("cost")),
            price=_safe_float(r.get("price")),
            keg_size=keg_size,
            cups_per_keg=_safe_int(r.get("cups_per_keg"), default=None),
            on_hand_kegs=_safe_int(r.get("on_hand_kegs"), default=0),
        )
        db.session.add(b)
        created += 1

    db.session.commit()
    flash(f"Bulk add complete. Added {created} beer(s).", "success")
    return redirect("/beers/dashboard")

@app.get("/beers/bulk-edit")
def beers_bulk_edit():
    guard = require_inventory_edit()
    if guard:
        return guard

    beers = sorted(Beer.query.all(), key=lambda b: _natural_sort_key(b.name))
    _ensure_taps_exist()
    main_taps  = BeerTap.query.filter_by(bar_location="main").order_by(BeerTap.id.asc()).all()
    lower_taps = BeerTap.query.filter_by(bar_location="lower").order_by(BeerTap.id.asc()).all()

    # Serializable tap data for the front-end (avoids Jinja loops inside <script>)
    main_taps_data  = [{"id": t.id, "idx": i + 1, "beer_id": t.beer_id,
                        "pct": t.percent_remaining} for i, t in enumerate(main_taps)]
    lower_taps_data = [{"id": t.id, "idx": i + 1, "beer_id": t.beer_id,
                        "pct": t.percent_remaining} for i, t in enumerate(lower_taps)]

    return render_template("beers_bulk_edit.html", beers=beers,
                           main_taps=main_taps, lower_taps=lower_taps,
                           main_taps_data=main_taps_data, lower_taps_data=lower_taps_data)

@app.post("/beers/bulk-edit-save")
def beers_bulk_edit_save():
    guard = require_inventory_edit()
    if guard:
        return guard

    data = request.get_json()
    if not data or "beers" not in data:
        return {"error": "No beers data"}, 400

    try:
        for beer_data in data["beers"]:
            beer_id = beer_data.get("id")
            beer = Beer.query.get(beer_id)
            if not beer:
                continue

            # Update basic fields
            if "name" in beer_data:
                beer.name = beer_data["name"].strip()
            if "brewery" in beer_data:
                beer.brewery = beer_data["brewery"].strip() or None
            if "style" in beer_data:
                beer.style = beer_data["style"].strip() or None

            # Update numeric fields
            if "abv" in beer_data:
                try:
                    beer.abv = float(beer_data["abv"]) if beer_data["abv"] else None
                except (ValueError, TypeError):
                    pass

            if "cost" in beer_data:
                try:
                    beer.cost = float(beer_data["cost"]) if beer_data["cost"] else None
                except (ValueError, TypeError):
                    pass

            if "price" in beer_data:
                try:
                    beer.price = float(beer_data["price"]) if beer_data["price"] else None
                except (ValueError, TypeError):
                    pass

            if "keg_size" in beer_data:
                keg_size = beer_data["keg_size"].strip().lower() if beer_data["keg_size"] else None
                if keg_size in ("full", "half"):
                    beer.keg_size = keg_size
                else:
                    beer.keg_size = None

            if "cups_per_keg" in beer_data:
                try:
                    beer.cups_per_keg = int(beer_data["cups_per_keg"]) if beer_data["cups_per_keg"] else None
                except (ValueError, TypeError):
                    pass

            if "on_hand_kegs" in beer_data:
                try:
                    beer.on_hand_kegs = int(beer_data["on_hand_kegs"])
                except (ValueError, TypeError):
                    pass

            if "units_per_case" in beer_data:
                try:
                    beer.units_per_case = int(beer_data["units_per_case"]) if beer_data["units_per_case"] else None
                except (ValueError, TypeError):
                    pass

        db.session.commit()
        return {"success": True, "message": f"Updated {len(data['beers'])} beers", "redirect": "/beers"}
    except Exception as e:
        db.session.rollback()
        print(f"Error bulk saving beers: {e}")
        import traceback
        traceback.print_exc()
        return {"error": str(e)}, 500

@app.route("/beers", methods=["GET", "POST"])
def beers_manage():
    guard = require_view_access()
    if guard:
        return guard
    user_can_edit_inventory = can_edit_inventory()

    if request.method == "POST":
        guard = require_beer_edit()
        if guard:
            return guard

        name = (request.form.get("name") or "").strip()
        brewery = (request.form.get("brewery") or "").strip()
        style = (request.form.get("style") or "").strip()

        abv = request.form.get("abv")
        cost = request.form.get("cost")
        price = request.form.get("price")

        keg_size = (request.form.get("keg_size") or "half").strip().lower()
        cups_per_keg = request.form.get("cups_per_keg")
        on_hand_kegs = request.form.get("on_hand_kegs")

        if not name or not brewery:
            flash("Name and brewery are required.", "error")
            return redirect("/beers")

        b = Beer(
            name=name,
            brewery=brewery,
            style=style if style else None,
            abv=float(abv) if abv else None,
            cost=float(cost) if cost else None,
            price=float(price) if price else None,
            keg_size="full" if keg_size == "full" else "half",
            cups_per_keg=int(cups_per_keg) if cups_per_keg else None,
            on_hand_kegs=int(on_hand_kegs) if on_hand_kegs else 0
        )
        db.session.add(b)
        db.session.commit()

        flash("Beer added.", "success")
        return redirect("/beers")

    beers = sorted(Beer.query.all(), key=lambda b: _natural_sort_key(b.name))
    _ensure_taps_exist()
    main_taps  = BeerTap.query.filter_by(bar_location="main").order_by(BeerTap.id.asc()).all()
    lower_taps = BeerTap.query.filter_by(bar_location="lower").order_by(BeerTap.id.asc()).all()

    return render_template("beers_manage.html", beers=beers,
                           main_taps=main_taps, lower_taps=lower_taps,
                           can_edit_inventory=user_can_edit_inventory)


@app.get("/beers/report.pdf")
def beers_report_pdf():
    guard = require_view_access()
    if guard:
        return guard

    from reportlab.lib.pagesizes import letter
    from reportlab.lib import colors
    from reportlab.lib.units import inch
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph

    beers = sorted(Beer.query.all(), key=lambda b: _natural_sort_key(b.name))

    pending_orders = BeerOrder.query.filter_by(status="pending").all()
    on_order = {o.beer_id: o.quantity for o in pending_orders}

    u = current_user()
    generated_by = "Break-glass Admin" if session.get("break_glass_admin") else (u.display_name() if u else "Unknown")

    styles = getSampleStyleSheet()
    sub_style = ParagraphStyle("sub", parent=styles["Normal"], textColor=colors.grey, fontSize=9)
    summary_style = ParagraphStyle("summary", parent=styles["Normal"], fontSize=11, spaceBefore=4, spaceAfter=14)

    header = ["Beer", "Style", "ABV", "Keg", "Cups", "Cost", "Price", "Backstock", "On Order"]
    col_widths = [1.5 * inch, 0.9 * inch, 0.55 * inch, 0.55 * inch, 0.55 * inch, 0.6 * inch, 0.6 * inch, 0.7 * inch, 0.7 * inch]

    story = [
        Paragraph(f"{get_app_setting('business_name')} — Beer List Report", styles["Title"]),
        Paragraph(f"Generated {local_now().strftime('%B %d, %Y at %I:%M %p %Z')} by {generated_by}", sub_style),
    ]

    zero_stock = sum(1 for b in beers if (b.on_hand_kegs or 0) == 0)
    story.append(Paragraph(
        f"{len(beers)} beers total &nbsp;&bull;&nbsp; "
        f"<font color='#dc2626'><b>{zero_stock} out of backstock</b></font> &nbsp;&bull;&nbsp; "
        f"<font color='#16a34a'><b>{len(on_order)} on order</b></font>",
        summary_style
    ))

    table_data = [header]
    zero_rows = []
    for b in beers:
        abv = f"{b.abv:.1f}%" if b.abv is not None else "—"
        cost = f"${b.cost:.2f}" if b.cost is not None else "—"
        price = f"${b.price:.2f}" if b.price is not None else "—"
        kegs = b.on_hand_kegs or 0
        qty_ordered = on_order.get(b.id)
        table_data.append([
            f"{b.name}\n{b.brewery or ''}", b.style or "—", abv,
            (b.keg_size or "—").capitalize(), str(b.cups_per_keg or "—"),
            cost, price, str(kegs), str(qty_ordered) if qty_ordered else "—"
        ])
        zero_rows.append(kegs == 0)

    t = Table(table_data, colWidths=col_widths, repeatRows=1)
    style_cmds = [
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f4f4f5")),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 9),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#d4d4d8")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN", (2, 0), (8, -1), "CENTER"),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#fafafa")]),
    ]
    for idx, is_zero in enumerate(zero_rows, start=1):
        if is_zero:
            style_cmds.append(("BACKGROUND", (0, idx), (-1, idx), colors.HexColor("#fdecea")))
            style_cmds.append(("TEXTCOLOR", (7, idx), (7, idx), colors.HexColor("#dc2626")))
            style_cmds.append(("FONTNAME", (7, idx), (7, idx), "Helvetica-Bold"))
        if table_data[idx][8] != "—":
            style_cmds.append(("TEXTCOLOR", (8, idx), (8, idx), colors.HexColor("#16a34a")))
            style_cmds.append(("FONTNAME", (8, idx), (8, idx), "Helvetica-Bold"))
    t.setStyle(TableStyle(style_cmds))
    story.append(t)

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=letter, topMargin=0.6 * inch, bottomMargin=0.6 * inch,
                             leftMargin=0.5 * inch, rightMargin=0.5 * inch)
    doc.build(story)
    buf.seek(0)
    return send_file(buf, mimetype="application/pdf", as_attachment=True,
                      download_name=f"TDR Beer Keg Inventory Report.pdf")


@app.route("/beers/taps/cups_preview", methods=["POST"])
def taps_cups_preview():
    """
    Returns computed cups left for each tap row using:
    cups_left = round((percent_left/100) * cups_per_keg)
    cups_per_keg comes from the selected Beer record (or null if not set)
    """
    guard = require_view_access()
    if guard:
        return guard
    try:
        data = request.get_json(force=True)
        taps = data.get("taps", [])
        if not isinstance(taps, list):
            return jsonify(ok=False, error="Invalid payload"), 400
    except Exception:
        return jsonify(ok=False, error="Invalid JSON"), 400

    out = {}
    for t in taps:
        tap_id = str(t.get("id"))
        beer_id = t.get("beer_id")
        percent_left = t.get("percent_left", 0)
        try:
            percent_left = float(percent_left)
        except Exception:
            percent_left = 0

        if not beer_id:
            out[tap_id] = None
            continue

        beer = Beer.query.get(int(beer_id))
        if not beer or not beer.cups_per_keg:
            out[tap_id] = None
            continue

        cups_left = round((max(0, min(100, percent_left)) / 100.0) * float(beer.cups_per_keg))
        out[tap_id] = int(cups_left)

    return jsonify(ok=True, cups_left=out)

@app.route("/beers/<int:beer_id>/edit", methods=["GET", "POST"])
def beers_edit(beer_id):
    guard = require_view_access()
    if guard:
        return guard
    user_can_edit_inventory = can_edit_inventory()
    b = Beer.query.get_or_404(beer_id)

    def _clean(s):
        return (s or "").strip()

    def _to_int(val, default=None):
        val = _clean(val)
        if val == "":
            return default
        return int(val)

    def _to_float(val, default=None):
        val = _clean(val)
        if val == "":
            return default
        return float(val)

    if request.method == "POST":
        guard = require_beer_edit()
        if guard:
            return guard

        try:
            # ---- text fields ----
            b.name = _clean(request.form.get("name"))
            b.brewery = _clean(request.form.get("brewery"))
            b.style = _clean(request.form.get("style")) or None

            if not b.name or not b.brewery:
                flash("Name and brewery are required.", "error")
                return redirect(url_for("beers_edit", beer_id=beer_id))

            # ---- numeric fields ----
            b.abv = _to_float(request.form.get("abv"), None)
            b.cost = _to_float(request.form.get("cost"), None)
            b.price = _to_float(request.form.get("price"), None)

            keg_size = _clean(request.form.get("keg_size")).lower() or "half"
            b.keg_size = "full" if keg_size == "full" else "half"

            b.cups_per_keg = _to_int(request.form.get("cups_per_keg"), None)
            b.units_per_case = _to_int(request.form.get("units_per_case"), None)

            # ---- ON HAND KEGS (accept many possible input names) ----
            # We will look for the first one that exists in the POST.
            possible_on_hand_names = [
                "on_hand_kegs",          # most common
                "kegs_on_hand",
                "kegs_onhand",
                "kegs_on_hand",
                "onhand_kegs",
                "on_hand",               # sometimes people shorten it
            ]

            possible_extra_names = [
                "extra_kegs_on_hand",    # if you intended "add extra"
                "extra_kegs",
                "add_kegs",
                "add_on_hand_kegs",
            ]

            posted_on_hand = None
            for n in possible_on_hand_names:
                if n in request.form:
                    posted_on_hand = request.form.get(n)
                    break

            posted_extra = None
            for n in possible_extra_names:
                if n in request.form:
                    posted_extra = request.form.get(n)
                    break

            current = int(b.on_hand_kegs or 0)

            # If "extra" exists, ADD it. Otherwise SET absolute value if provided.
            if posted_extra is not None and _clean(posted_extra) != "":
                extra = _to_int(posted_extra, 0)
                if extra < 0:
                    extra = 0
                b.on_hand_kegs = current + extra
            elif posted_on_hand is not None and _clean(posted_on_hand) != "":
                b.on_hand_kegs = _to_int(posted_on_hand, current)
            else:
                # Nothing came through -> do NOT pretend it updated
                flash(
                    "Kegs on hand was NOT received from the form. "
                    "Fix beers_edit.html input name or make sure the input is inside the form.",
                    "error",
                )
                # This tells you exactly what the server received
                flash("POST keys received: " + ", ".join(sorted(request.form.keys())), "error")
                return redirect(url_for("beers_edit", beer_id=beer_id))

            db.session.add(b)
            db.session.commit()

            flash(
                f"Beer updated. Kegs on hand is now {b.on_hand_kegs}.",
                "success",
            )
            return redirect("/beers")

        except ValueError:
            db.session.rollback()
            flash("Please enter valid numbers for ABV/cost/price/cups/kegs.", "error")
            flash("POST keys received: " + ", ".join(sorted(request.form.keys())), "error")
            return redirect(url_for("beers_edit", beer_id=beer_id))
        except Exception as e:
            db.session.rollback()
            flash("Could not save changes (server error).", "error")
            flash(f"Error: {e}", "error")
            flash("POST keys received: " + ", ".join(sorted(request.form.keys())), "error")
            return redirect(url_for("beers_edit", beer_id=beer_id))

    return render_template("beers_edit.html", beer=b, can_edit_inventory=user_can_edit_inventory)



@app.post("/beers/<int:beer_id>/delete")
def beers_delete(beer_id: int):
    guard = require_inventory_edit()
    if guard:
        return guard

    b = Beer.query.get_or_404(beer_id)

    # Block delete if on tap
    on_tap = BeerTap.query.filter_by(beer_id=b.id).first()
    if on_tap:
        flash("This beer is currently on a tap. Clear the tap first.", "error")
        return redirect("/beers/dashboard")

    db.session.delete(b)
    db.session.commit()
    flash("Beer deleted.", "success")
    return redirect("/beers/dashboard")




@app.post("/beers/on-tap/save/main")
def beers_on_tap_save_main():
    guard = require_beer_edit()
    if guard:
        return guard
    rows = BeerTap.query.filter_by(bar="main").all()
    for r in rows:
        key = f"percent_full_{r.id}"
        if key in request.form:
            val = request.form.get(key, type=int)
            if val is None:
                continue
            r.percent_full = max(0, min(100, int(val)))
            r.updated_at = datetime.utcnow()
    db.session.commit()
    flash("Main Bar tap levels saved.", "success")
    return redirect("/beers/dashboard")


@app.post("/beers/on-tap/save/lower")
def beers_on_tap_save_lower():
    guard = require_beer_edit()
    if guard:
        return guard
    rows = BeerTap.query.filter_by(bar="lower").all()
    for r in rows:
        key = f"percent_full_{r.id}"
        if key in request.form:
            val = request.form.get(key, type=int)
            if val is None:
                continue
            r.percent_full = max(0, min(100, int(val)))
            r.updated_at = datetime.utcnow()
    db.session.commit()
    flash("Lower Bar tap levels saved.", "success")
    return redirect("/beers/dashboard")


@app.get("/beers/on-tap/<int:on_tap_id>/remove")
def beers_on_tap_remove(on_tap_id):
    guard = require_beer_edit()
    if guard:
        return guard
    r = BeerTap.query.get_or_404(on_tap_id)
    db.session.delete(r)
    db.session.commit()
    flash("Removed from tap.", "success")
    return redirect("/beers/dashboard")

@app.route("/beers/receive", methods=["POST"])
def beers_receive_kegs():
    guard = require_beer_edit()
    if guard:
        return guard

    beer_id = request.form.get("beer_id")
    qty = request.form.get("qty")

    try:
        beer_id = int(beer_id)
        qty = int(qty)
    except Exception:
        flash("Invalid receive input.", "error")
        return redirect("/beers")

    if qty <= 0:
        flash("Qty must be positive.", "error")
        return redirect("/beers")

    b = Beer.query.get_or_404(beer_id)
    b.on_hand_kegs += qty
    db.session.commit()

    flash(f"Received {qty} keg(s) for {b.name}.", "success")
    return redirect("/beers")

@app.post("/beers/save_sheet")
def beers_save_sheet():
    guard = require_inventory_edit()
    if guard:
        return jsonify(ok=False, error="Not authorized"), 403

    try:
        data = request.get_json(force=True, silent=False)
    except Exception as e:
        print("❌ /beers/save_sheet invalid JSON:", e)
        return jsonify(ok=False, error="Invalid JSON"), 400

    print("✅ /beers/save_sheet RECEIVED:", data)

    updated = 0
    saved = []

    beers_in = data.get("beers", [])
    if not isinstance(beers_in, list):
        beers_in = []

    for row in beers_in:
        bid = row.get("id")
        if not bid:
            print("⚠️  Missing beer id in row:", row)
            continue

        b = Beer.query.get(int(bid))
        if not b:
            print("⚠️  Beer not found id:", bid)
            continue

        # Accept multiple key names from frontend
        raw_on_hand = None
        for k in ("on_hand_kegs", "kegs_on_hand", "kegsOnHand", "onHandKegs", "on_hand"):
            if k in row:
                raw_on_hand = row.get(k)
                break

        if raw_on_hand is None:
            print("⚠️  Missing kegs field for beer id:", bid, "row:", row)
            continue

        try:
            b.on_hand_kegs = int(raw_on_hand or 0)
        except Exception:
            b.on_hand_kegs = 0

        updated += 1

    db.session.commit()

    # Re-read saved values to confirm persistence
    for row in beers_in:
        bid = row.get("id")
        if not bid:
            continue
        b = Beer.query.get(int(bid))
        if b:
            saved.append({"id": b.id, "name": b.name, "on_hand_kegs": b.on_hand_kegs})

    print("✅ /beers/save_sheet UPDATED:", updated, "SAVED:", saved)
    return jsonify(ok=True, updated=updated, saved=saved)

def _simple_item_tracking(item: "Item", cat_cfg: dict) -> tuple[bool, bool]:
    """(track_bars, track_cooler) — Simple Count items only. "Track by Bar
    Location" and "Track Cooler Stock" are independent category settings;
    either, both, or neither can be on."""
    is_simple = (item.prep_type or "").lower() == "items"
    return (
        is_simple and bool(cat_cfg.get("has_locations")),
        is_simple and bool(cat_cfg.get("has_cooler_stock")),
    )


def _apply_simple_item_on_hand(item: "Item", cat_cfg: dict, main_val: int, low_val: int, backup_val: int | None):
    """Update whichever of Main/Lower bar + Cooler/backup stock are tracked
    for this Simple Count item, then recompute on_hand_count as the sum of
    only the tracked pools (an untracked pool never contributes, even if its
    column has a stale nonzero value from before a setting was turned off)."""
    track_bars, track_cooler = _simple_item_tracking(item, cat_cfg)

    if track_bars:
        item.main_bar_on_hand = main_val
        item.low_bar_on_hand = low_val
    if track_cooler:
        item.backup_stock = backup_val if backup_val is not None else (item.backup_stock or 0)

    if track_bars or track_cooler:
        total = 0
        if track_cooler:
            total += item.backup_stock or 0
        if track_bars:
            total += (item.main_bar_on_hand or 0) + (item.low_bar_on_hand or 0)
        item.on_hand_count = total


def _get_location_overrides(item: "Item") -> dict[str, int]:
    """Manual per-location on-hand overrides, keyed by location key. Works
    for any mode's location set (not just Simple Count's fixed bar/cooler
    columns) — used by lot-tracking/custom modes that have no other way to
    set an initial or corrected count without going through box receiving."""
    if not item.location_overrides:
        return {}
    try:
        raw = json.loads(item.location_overrides)
        if not isinstance(raw, dict):
            return {}
        return {str(k): int(v) for k, v in raw.items() if str(v).lstrip("-").isdigit()}
    except Exception:
        return {}


def _set_location_overrides(item: "Item", overrides: dict[str, int]) -> None:
    item.location_overrides = json.dumps(overrides) if overrides else None


@app.post("/items/<int:item_id>/location_overrides")
def save_location_overrides(item_id: int):
    """Save raw manual on-hand counts per location, for any item/mode. A
    blank field clears that location's override so it goes back to being
    lot-derived (for modes that track lots) or left as-is (for modes that
    don't)."""
    guard = require_inventory_edit()
    if guard:
        return guard

    item = Item.query.get_or_404(item_id)
    inv_mode = get_item_mode(item)
    loc_keys = mode_location_keys(inv_mode)
    if not loc_keys:
        flash("This item's mode has no locations to set.", "error")
        return redirect(f"/items/{item_id}")

    overrides = _get_location_overrides(item)
    for lk in loc_keys:
        raw = (request.form.get(f"loc_{lk}") or "").strip()
        if raw == "":
            overrides.pop(lk, None)
        else:
            n = to_int(raw, None)
            if n is not None and n >= 0:
                overrides[lk] = n

    _set_location_overrides(item, overrides)
    db.session.commit()

    flash("On-hand counts saved.", "success")
    return redirect(f"/items/{item_id}")


@app.post("/items/<int:item_id>/generic_on_hand")
def item_generic_on_hand(item_id: int):
    guard = require_inventory_edit()
    if guard:
        return guard

    item = Item.query.get_or_404(item_id)

    # Allowed for generic items, or any category tracking bars/cooler stock
    cat_cfg = _get_cat_cfg(item.category)
    track_bars, track_cooler = _simple_item_tracking(item, cat_cfg)
    if (item.prep_type or "").lower() != "generic" and not (track_bars or track_cooler):
        flash("On-hand entry is only for generic items or categories with bar/cooler tracking enabled.", "error")
        return redirect(f"/items/{item_id}")

    # Parse + sanitize
    def _to_int(val, default=0):
        try:
            n = int(val)
            return n if n >= 0 else 0
        except Exception:
            return default

    main_val = _to_int(request.form.get("main_bar_on_hand", 0), 0)

    # ✅ accept either key (supports older templates)
    low_raw = request.form.get("low_bar_on_hand", None)
    if low_raw is None:
        low_raw = request.form.get("lower_bar_on_hand", 0)
    low_val = _to_int(low_raw, 0)

    if (item.prep_type or "").lower() == "generic":
        item.main_bar_on_hand = main_val
        item.low_bar_on_hand = low_val
    else:
        backup_raw = request.form.get("backup_stock")
        backup_val = _to_int(backup_raw, item.backup_stock or 0) if backup_raw is not None else None
        _apply_simple_item_on_hand(item, cat_cfg, main_val, low_val, backup_val)

    db.session.commit()

    flash("On-hand counts saved.", "success")
    return redirect(f"/items/{item_id}")

@app.route("/items/<int:item_id>/on_hand", methods=["POST"])
def update_item_on_hand(item_id):
    guard = require_inventory_edit()
    if guard:
        return guard

    item = Item.query.get_or_404(item_id)

    # Allowed for generic items, or any category tracking bars/cooler stock
    cat_cfg = _get_cat_cfg(item.category)
    track_bars, track_cooler = _simple_item_tracking(item, cat_cfg)
    if (item.prep_type or "").lower() != "generic" and not (track_bars or track_cooler):
        abort(400, "On-hand counts only apply to generic items or categories with bar/cooler tracking enabled.")

    def _to_int_strict(val):
        # strict int parsing (keeps your existing behavior)
        return int(val)

    try:
        main_bar = _to_int_strict(request.form.get("main_bar_on_hand", 0))

        # ✅ accept either key
        low_raw = request.form.get("low_bar_on_hand", None)
        if low_raw is None:
            low_raw = request.form.get("lower_bar_on_hand", 0)

        low_bar = _to_int_strict(low_raw)

    except ValueError:
        flash("On-hand values must be whole numbers.", "error")
        return redirect(request.referrer or url_for("item_hub", item_id=item.id))

    if main_bar < 0 or low_bar < 0:
        flash("On-hand values cannot be negative.", "error")
        return redirect(request.referrer or url_for("item_hub", item_id=item.id))

    if (item.prep_type or "").lower() == "generic":
        item.main_bar_on_hand = main_bar
        item.low_bar_on_hand = low_bar
    else:
        try:
            backup_val = _to_int_strict(request.form.get("backup_stock", item.backup_stock or 0))
        except ValueError:
            backup_val = item.backup_stock or 0
        if backup_val < 0:
            backup_val = item.backup_stock or 0
        _apply_simple_item_on_hand(item, cat_cfg, main_bar, low_bar, backup_val)

    db.session.commit()
    flash("On-hand counts updated.", "success")

    return redirect(url_for("item_hub", item_id=item.id))


@app.post("/items/<int:item_id>/receive_boxes")
def item_receive_boxes(item_id: int):
    """Quick-add boxes to a Simple Count item's cooler/backup stock: boxes x units/box.
    Only available for categories with 'Track Cooler Stock' enabled."""
    guard = require_inventory_edit()
    if guard:
        return guard

    item = Item.query.get_or_404(item_id)
    cat_cfg = _get_cat_cfg(item.category)
    track_bars, track_cooler = _simple_item_tracking(item, cat_cfg)
    if not track_cooler:
        flash("Receiving boxes is only for Simple Count categories with cooler-stock tracking enabled.", "error")
        return redirect(url_for("item_hub", item_id=item.id))

    def _to_pos_int(val, default=None):
        try:
            n = int(val)
            return n if n > 0 else default
        except Exception:
            return default

    boxes = _to_pos_int(request.form.get("boxes"))
    if not boxes:
        flash("Enter how many boxes were received.", "error")
        return redirect(url_for("item_hub", item_id=item.id))

    units_per_box_raw = (request.form.get("units_per_box") or "").strip()
    units_per_box = _to_pos_int(units_per_box_raw) if units_per_box_raw else (item.default_units_per_box or 1)
    if not units_per_box:
        units_per_box = 1

    # Remember the box size for next time (only if the user actually set one)
    if units_per_box_raw:
        item.default_units_per_box = units_per_box

    new_backup = (item.backup_stock or 0) + (boxes * units_per_box)
    _apply_simple_item_on_hand(item, cat_cfg, item.main_bar_on_hand or 0, item.low_bar_on_hand or 0, new_backup)

    db.session.commit()
    flash(f"Added {boxes} box(es) × {units_per_box} = {boxes * units_per_box} units to cooler stock.", "success")

    return redirect(url_for("item_hub", item_id=item.id))


@app.post("/items/<int:item_id>/set_units_per_box")
def item_set_units_per_box(item_id: int):
    """Set an item's box size directly from the Item Hub — independent of
    receiving stock. Works for every item regardless of mode: it's what
    Receive Boxes prefills and what case-based ordering uses as the case size."""
    guard = require_inventory_edit()
    if guard:
        return guard

    item = Item.query.get_or_404(item_id)
    raw = (request.form.get("default_units_per_box") or "").strip()

    if not raw:
        item.default_units_per_box = None
        db.session.commit()
        flash("Box size cleared.", "success")
        return redirect(url_for("item_hub", item_id=item.id))

    if not raw.isdigit() or int(raw) < 1:
        flash("Units per box must be a whole number of 1 or more.", "error")
        return redirect(url_for("item_hub", item_id=item.id))

    item.default_units_per_box = int(raw)
    db.session.commit()
    flash(f"Box size set to {item.default_units_per_box} {item.unit or 'units'} per box.", "success")
    return redirect(url_for("item_hub", item_id=item.id))








@app.post("/beers/create")
def beers_create():
    guard = require_inventory_edit()
    if guard:
        return guard

    name = (request.form.get("name") or "").strip()
    if not name:
        flash("Beer name is required.", "error")
        return redirect("/beers/dashboard")

    b = Beer(
        name=name,
        brewery=(request.form.get("brewery") or "").strip() or None,
        style=(request.form.get("style") or "").strip() or None,
        abv=_safe_float(request.form.get("abv")),
        cost=_safe_float(request.form.get("cost")),
        price=_safe_float(request.form.get("price")),
        keg_size=((request.form.get("keg_size") or "").strip().lower() or None),
        cups_per_keg=_safe_int(request.form.get("cups_per_keg"), default=None),
        on_hand_kegs=_safe_int(request.form.get("on_hand_kegs"), default=0),
    )
    if b.keg_size not in (None, "full", "half"):
        b.keg_size = None

    db.session.add(b)
    db.session.commit()

    flash("Beer added.", "success")
    return redirect("/beers/dashboard")





@app.route("/beers/tap/set", methods=["POST"])
def beers_set_tap():
    guard = require_beer_edit()
    if guard:
        return guard

    _ensure_taps_exist()

    bar = (request.form.get("bar") or "").strip().lower()     # main / lower
    beer_id = request.form.get("beer_id")
    percent = request.form.get("percent_remaining")

    if bar not in ("main", "lower"):
        flash("Invalid bar.", "error")
        return redirect("/beers/dashboard")

    tap = BeerTap.query.filter_by(bar_location=bar).first()

    # allow empty selection
    if not beer_id:
        tap.beer_id = None
        tap.percent_remaining = 0
        tap.tapped_on = None
        tap.updated_at = datetime.utcnow()
        db.session.commit()
        flash("Tap cleared.", "success")
        return redirect("/beers/dashboard")

    try:
        beer_id = int(beer_id)
    except Exception:
        flash("Invalid beer.", "error")
        return redirect("/beers/dashboard")

    tap.beer_id = beer_id
    tap.percent_remaining = _clamp_percent(percent)
    tap.tapped_on = date.today()
    tap.updated_at = datetime.utcnow()
    db.session.commit()

    flash("Tap updated.", "success")
    return redirect("/beers/dashboard")

@app.route("/beers/tap/percent", methods=["POST"])
def beers_update_tap_percent():
    guard = require_beer_edit()
    if guard:
        return guard

    _ensure_taps_exist()
    bar = (request.form.get("bar") or "").strip().lower()
    percent = request.form.get("percent_remaining")

    if bar not in ("main", "lower"):
        flash("Invalid bar.", "error")
        return redirect("/beers/dashboard")

    tap = BeerTap.query.filter_by(bar_location=bar).first()
    tap.percent_remaining = _clamp_percent(percent)
    tap.updated_at = datetime.utcnow()
    db.session.commit()

    flash("Tap percentage updated.", "success")
    return redirect("/beers/dashboard")



@app.route("/beers/taps/save_json", methods=["POST"])
def save_beer_taps():
    guard = require_beer_edit()
    if guard:
        return jsonify(ok=False, error="Not authorized"), 403
    try:
        data = request.get_json(force=True)
        taps = data.get("taps", [])
        if not isinstance(taps, list):
            return jsonify(ok=False, error="Invalid taps payload"), 400
    except Exception:
        return jsonify(ok=False, error="Invalid JSON"), 400

    for t in taps:
        tap_id = t.get("id")
        tap = BeerTap.query.get(int(tap_id)) if tap_id else None
        if not tap:
            continue

        bar = (t.get("bar") or "").strip().lower()
        if bar not in ("main", "lower"):
            bar = tap.bar

        percent_left = t.get("percent_left")
        try:
            percent_left = int(percent_left) if percent_left is not None else tap.percent_left
        except Exception:
            percent_left = tap.percent_left
        percent_left = max(0, min(100, percent_left))

        keg_size = (t.get("keg_size") or "half").lower()
        if keg_size not in ("full", "half"):
            keg_size = "half"

        beer_id = t.get("beer_id")
        if beer_id is not None:
            # allow clearing
            if beer_id:
                beer = Beer.query.get(int(beer_id))
                tap.beer_id = beer.id if beer else None
            else:
                tap.beer_id = None

        price = t.get("price")
        try:
            price = float(price) if price is not None else None
        except Exception:
            price = None

        tap.bar = bar
        tap.keg_size = keg_size
        tap.percent_left = percent_left
        tap.price = price

    db.session.commit()
    return jsonify(ok=True)



@app.get("/beers/export")
def beers_export():
    guard = require_view_access()
    if guard:
        return guard
    # Export all beer + tap data in a single JSON blob
    beers = Beer.query.order_by(Beer.id.asc()).all()
    taps = BeerTap.query.order_by(BeerTap.id.asc()).all()

    payload = {
        "schema_version": 1,
        "exported_at": datetime.utcnow().isoformat(),
        "beers": [],
        "beer_taps": []
    }

    for b in beers:
        payload["beers"].append({
            "id": b.id,
            "name": b.name,
            "brewery": b.brewery,
            "style": b.style,
            "abv": b.abv,
            "cost": b.cost,
            "price": b.price,
            "keg_size": b.keg_size,
            "cups_per_keg": b.cups_per_keg,

            # ✅ Canonical export key (Option A)
            "on_hand_kegs": b.on_hand_kegs,

            "created_at": b.created_at.isoformat() if b.created_at else None
        })

    for t in taps:
        payload["beer_taps"].append({
            "id": t.id,
            "bar_location": t.bar_location,
            "beer_id": t.beer_id,
            "percent_remaining": t.percent_remaining,
            "tapped_on": t.tapped_on.isoformat() if t.tapped_on else None,
            "notes": t.notes,
            "updated_at": t.updated_at.isoformat() if t.updated_at else None
        })

    data = json.dumps(payload, indent=2)
    mem = io.BytesIO(data.encode("utf-8"))
    mem.seek(0)

    return send_file(
        mem,
        mimetype="application/json",
        as_attachment=True,
        download_name=f"beers_export_{datetime.utcnow().strftime('%Y%m%d_%H%M%S')}.json"
    )

@app.post("/beers/import")
def beers_import():
    """
    Accepts JSON file exported from /beers/export.

    Supports older exports too:
    - beers.on_hand_kegs -> beers.on_hand_kegs
    - taps may have missing bar_location or use 'bar' -> map
    """
    guard = require_beer_edit()
    if guard:
        return guard
    file = request.files.get("file")
    mode = request.form.get("mode", "replace")  # "replace" or "merge"

    if not file:
        flash("No file uploaded.", "error")
        return redirect("/beers")

    try:
        raw = file.read().decode("utf-8")
        payload = json.loads(raw)
    except Exception as e:
        flash(f"Import failed: invalid JSON ({e})", "error")
        return redirect("/beers")

    beers_in = payload.get("beers", [])
    taps_in = payload.get("beer_taps", [])

    try:
        if mode == "replace":
            # ✅ wipe only beer tables (safe: won’t touch other inventory tables)
            BeerTap.query.delete()
            Beer.query.delete()
            db.session.commit()

        # --- import beers ---
        for row in beers_in:
            beer_id = row.get("id")
            if mode == "merge" and beer_id:
                b = Beer.query.get(beer_id)
            else:
                b = None

            if not b:
                b = Beer()
                if beer_id is not None:
                    b.id = beer_id

            b.name = (row.get("name") or "").strip()
            b.brewery = (row.get("brewery") or "").strip() or None
            b.style = (row.get("style") or "").strip() or None

            b.abv = _safe_float(row.get("abv"))
            b.cost = _safe_float(row.get("cost"))
            b.price = _safe_float(row.get("price"))

            b.keg_size = (row.get("keg_size") or "").strip() or None
            b.cups_per_keg = _safe_int(row.get("cups_per_keg"), default=None)

            # ✅ OPTION A canonical column, but accept legacy key "kegs_on_hand"
            on_hand = row.get("on_hand_kegs", None)
            if on_hand is None:
                on_hand = row.get("kegs_on_hand", None)  # legacy key
            b.on_hand_kegs = _safe_int(on_hand, default=0)

            # created_at is optional; don’t crash if missing
            ca = row.get("created_at")
            if ca:
                try:
                    b.created_at = datetime.fromisoformat(ca)
                except Exception:
                    pass

            db.session.add(b)

        db.session.commit()

        # --- import taps ---
        for row in taps_in:
            tap_id = row.get("id")
            if mode == "merge" and tap_id:
                t = BeerTap.query.get(tap_id)
            else:
                t = None

            if not t:
                t = BeerTap()
                if tap_id is not None:
                    t.id = tap_id

            # ✅ Canonical key: bar_location
            bar_loc = row.get("bar_location")
            if not bar_loc:
                bar_loc = row.get("bar")  # legacy key support
            bar_loc = (bar_loc or "main").strip().lower()
            if bar_loc not in ("main", "lower"):
                bar_loc = "main"
            t.bar_location = bar_loc

            t.beer_id = row.get("beer_id", None)

            pr = row.get("percent_remaining", 100)
            t.percent_remaining = max(0, min(100, _safe_int(pr, 100)))

            t.tapped_on = _safe_date(row.get("tapped_on"))
            t.notes = row.get("notes")

            ua = row.get("updated_at")
            if ua:
                try:
                    t.updated_at = datetime.fromisoformat(ua)
                except Exception:
                    pass

            db.session.add(t)

        db.session.commit()

        flash(f"Import complete ({mode}).", "success")
        return redirect("/beers")

    except Exception as e:
        db.session.rollback()
        flash(f"Import failed: {e}", "error")
        return redirect("/beers")
    
@app.route("/beers/dashboard/add-to-tap", methods=["POST"])
def beers_add_to_tap():
    guard = require_beer_edit()
    if guard:
        return guard

    ensure_default_beer_taps()

    beer_id = request.form.get("beer_id", type=int)
    bar_choice = request.form.get("bar_choice", "").strip()

    tap_main_id = request.form.get("tap_main_id", type=int)
    tap_lower_id = request.form.get("tap_lower_id", type=int)

    tapped_on_raw = request.form.get("tapped_on", "").strip()
    notes = request.form.get("notes", "").strip()

    if not beer_id:
        flash("Select a beer first.", "error")
        return redirect("/beers/dashboard")

    beer = Beer.query.get(beer_id)
    if not beer:
        flash("That beer was not found.", "error")
        return redirect("/beers/dashboard")

    tapped_on = None
    if tapped_on_raw:
        try:
            tapped_on = datetime.strptime(tapped_on_raw, "%Y-%m-%d").date()
        except ValueError:
            flash("Tapped On date is invalid.", "error")
            return redirect("/beers/dashboard")

    def assign_to_tap(tap_id, expected_bar):
        if not tap_id:
            return False, f"Select a {expected_bar} bar tap."

        tap = BeerTap.query.get(tap_id)
        if not tap:
            return False, "Tap not found."
        if tap.bar_location != expected_bar:
            return False, "Selected tap does not match the bar."

        tap.beer_id = beer.id
        tap.percent_remaining = 100  # default full when assigned
        tap.tapped_on = tapped_on
        tap.notes = notes if notes else None
        return True, None

    if bar_choice == "main":
        ok, err = assign_to_tap(tap_main_id, "main")
        if not ok:
            flash(err, "error")
            return redirect("/beers/dashboard")

    elif bar_choice == "lower":
        ok, err = assign_to_tap(tap_lower_id, "lower")
        if not ok:
            flash(err, "error")
            return redirect("/beers/dashboard")

    elif bar_choice == "both":
        ok1, err1 = assign_to_tap(tap_main_id, "main")
        ok2, err2 = assign_to_tap(tap_lower_id, "lower")
        if not ok1 or not ok2:
            flash(err1 or err2 or "Select both taps.", "error")
            return redirect("/beers/dashboard")

    else:
        flash("Choose Main Bar, Lower Bar, or Both Bars.", "error")
        return redirect("/beers/dashboard")

    db.session.commit()
    flash("Beer assigned to tap(s).", "success")
    return redirect("/beers/dashboard")


@app.post("/beer-taps/assign")
def beer_taps_assign():
    beer_id = request.form.get("beer_id", type=int)
    assign_where = request.form.get("assign_where", default="main")
    default_percent = request.form.get("default_percent", type=int)

    main_tap_id = request.form.get("main_tap_id", type=int)
    lower_tap_id = request.form.get("lower_tap_id", type=int)

    if not beer_id:
        flash("Select a beer.", "error")
        return redirect("/beers/dashboard")

    if default_percent is None:
        default_percent = 100
    default_percent = max(0, min(100, default_percent))

    # Helper to assign a beer to a specific tap
    def assign_to_tap(tap_id):
        if not tap_id:
            return False, "Select a tap."
        tap = BeerTap.query.get(tap_id)
        if not tap:
            return False, "Tap not found."

        tap.beer_id = beer_id
        tap.percent_remaining = default_percent
        tap.tapped_on = datetime.utcnow().date()
        tap.updated_at = datetime.utcnow()
        return True, None

    # Assign based on selection
    if assign_where == "main":
        ok, err = assign_to_tap(main_tap_id)
        if not ok:
            flash(err, "error")
            return redirect("/beers/dashboard")

    elif assign_where == "lower":
        ok, err = assign_to_tap(lower_tap_id)
        if not ok:
            flash(err, "error")
            return redirect("/beers/dashboard")

    elif assign_where == "both":
        ok1, err1 = assign_to_tap(main_tap_id)
        ok2, err2 = assign_to_tap(lower_tap_id)
        if not ok1 or not ok2:
            flash(err1 or err2 or "Select taps for both bars.", "error")
            return redirect("/beers/dashboard")

    else:
        flash("Invalid bar selection.", "error")
        return redirect("/beers/dashboard")

    db.session.commit()
    flash("Beer assigned to tap successfully.", "success")
    return redirect("/beers/dashboard")


@app.post("/beer-taps/bulk-update")
def beer_taps_bulk_update():
    # Expects inputs like name="percent_<tap_id>"
    taps = BeerTap.query.all()
    updated = 0

    for tap in taps:
        key = f"percent_{tap.id}"
        if key not in request.form:
            continue

        # Only update if tap currently has a beer
        if not tap.beer_id:
            continue

        val = request.form.get(key, type=int)
        if val is None:
            continue

        val = max(0, min(100, val))
        tap.percent_remaining = val
        tap.updated_at = datetime.utcnow()
        updated += 1

    db.session.commit()
    flash(f"Saved changes for {updated} tap(s).", "success")
    return redirect("/beers/dashboard")


@app.post("/beer-taps/<int:tap_id>/clear")
def beer_taps_clear(tap_id):
    tap = BeerTap.query.get_or_404(tap_id)

    # hard clear
    tap.beer_id = None
    tap.percent_remaining = 0
    tap.tapped_on = None
    tap.notes = None
    tap.updated_at = datetime.utcnow()

    db.session.add(tap)
    db.session.commit()

    # ensure next request cannot reuse a cached relationship/object
    db.session.expire_all()

    flash("Beer removed from tap.", "success")
    return redirect("/beers/dashboard")

@app.post("/beer-taps/<int:tap_id>/clear")
def clear_beer_tap(tap_id):
    tap = BeerTap.query.get_or_404(tap_id)

    # Clear what’s on the tap
    tap.beer_id = None
    tap.percent_remaining = 0          # optional: set to 0 when empty
    tap.tapped_on = None
    tap.notes = None
    tap.updated_at = datetime.utcnow()

    db.session.commit()
    flash("Tap cleared.", "success")
    return redirect(url_for("beers_dashboard"))

# ============================================================
# DASHBOARD + CATEGORIES
# ============================================================
CATEGORY_ORDER = ["Food", "Alcohol", "NA Beverages"]

# ============================================================
# DASHBOARD + CATEGORIES
# ============================================================
@app.get("/dashboard")
def dashboard_alias():
    return redirect("/")

@app.get("/")
def dashboard():
    guard = require_view_access()
    if guard:
        return guard

    counts = db.session.query(Item.category, func.count(Item.id)).group_by(Item.category).all()
    counts_map = {c: int(n) for (c, n) in counts}

    categories = [{"name": cat, "count": counts_map.get(cat, 0)} for cat in CATEGORY_ORDER]
    extras = sorted([c for c in counts_map.keys() if c not in CATEGORY_ORDER])
    for cat in extras:
        categories.append({"name": cat, "count": counts_map.get(cat, 0)})

    # Ordering Analytics — prefer each item's own Par level when set (below
    # par = low stock); items with no par configured yet fall back to the
    # old fixed "<5" heuristic so nothing regresses before pars are set up.
    total_items = Item.query.count()
    low_stock_items = Item.query.filter(
        or_(
            and_(Item.par_level.isnot(None), Item.on_hand_count < Item.par_level),
            and_(Item.par_level.is_(None), Item.on_hand_count < 5),
        )
    ).count()
    items_needing_order = Item.query.filter(Item.on_hand_count == 0).count()
    average_stock = db.session.query(func.avg(Item.on_hand_count)).scalar() or 0
    
    order_analytics = {
        "total_items": total_items,
        "low_stock": low_stock_items,
        "out_of_stock": items_needing_order,
        "avg_stock": round(float(average_stock), 1)
    }

    return render_template("dashboard.html", categories=categories, order_analytics=order_analytics)

@app.get("/category/<path:category_name>")
def category_view(category_name: str):
    guard = require_view_access()
    if guard:
        return guard

    category_name = (category_name or "").strip()
    if not category_name:
        return redirect("/")

    q = (request.args.get("q") or "").strip()
    query = Item.query.filter(Item.category == category_name)
    if q:
        query = query.filter(Item.name.ilike(f"%{q}%"))
    items = query.order_by(Item.name.asc()).all()

    # Get all categories for sidebar
    counts = db.session.query(Item.category, func.count(Item.id)).group_by(Item.category).all()
    counts_map = {c: int(n) for (c, n) in counts}
    all_categories = [cat for cat in CATEGORY_ORDER if counts_map.get(cat, 0) > 0]
    extras = sorted([c for c in counts_map.keys() if c not in CATEGORY_ORDER and counts_map.get(c, 0) > 0])
    all_categories.extend(extras)

    return render_template("category.html", category_name=category_name, items=items, q=q, all_categories=all_categories)


# ============================================================
# ITEMS (single /items route only - fixes your duplicate)
# ============================================================
# ============================================================
# ITEMS ROUTES
# ============================================================
@app.get("/items")
def items_all():
    guard = require_view_access()
    if guard:
        return guard

    q = (request.args.get("q") or "").strip()

    query = Item.query
    if q:
        query = query.filter(Item.name.ilike(f"%{q}%"))

    items = query.order_by(Item.category.asc(), Item.name.asc()).all()
    suppliers = Supplier.query.order_by(Supplier.name.asc()).all()
    on_hand = _compute_on_hand_map(items)
    storage = _compute_storage_map(items)
    cat_appearance = _get_category_appearance_map()

    return render_template("items.html", items=items, suppliers=suppliers, q=q, on_hand=on_hand,
                           storage=storage, cat_appearance=cat_appearance)

@app.get("/api/beers")
def api_get_beers():
    """API endpoint to get all beers as JSON"""
    guard = require_view_access()
    if guard:
        return guard
    
    beers = sorted(Beer.query.all(), key=lambda b: _natural_sort_key(b.name or ''))
    beers_data = [
        {
            'id': b.id,
            'name': b.name,
            'brewery': b.brewery,
            'style': b.style,
            'abv': b.abv,
            'cost': b.cost,
            'price': b.price,
            'keg_size': b.keg_size,
            'cups_per_keg': b.cups_per_keg,
            'on_hand_kegs': b.on_hand_kegs,
            'units_per_case': b.units_per_case
        }
        for b in beers
    ]
    return jsonify(beers_data)

def _compute_on_hand_map(items):
    """Actual on-hand per item from live lot data, falling back to on_hand_count
    for simple-count items. Shared by the Order page and the Inventory Report PDF."""
    on_hand = {i.id: (i.on_hand_count or 0) for i in items}

    item_id_list = [i.id for i in items]
    upb_map = {i.id: int(i.default_units_per_box or 1) for i in items}

    # Bucket items by their mode's on_hand_style/on_hand_state/on_hand_location
    # (replaces the old hardcoded prep_type tuples — works for any admin-defined mode too)
    modes_by_slug = {m.slug: m for m in InventoryMode.query.all()}
    box_qty_by_loc: dict[str, list[int]] = {}
    box_qty_all_locs_ids: list[int] = []
    unit_count_by_key: dict[tuple[str, str], list[int]] = {}
    mode_by_item_id: dict[int, "InventoryMode"] = {}
    for i in items:
        mode = modes_by_slug.get((i.prep_type or "").lower())
        if not mode or mode.engine != "lot_tracking" or not mode.on_hand_style:
            continue
        mode_by_item_id[i.id] = mode
        if mode.on_hand_style == "box_quantity":
            if mode.sums_all_locations:
                box_qty_all_locs_ids.append(i.id)
            else:
                loc = mode.on_hand_location_key or "cooler"
                box_qty_by_loc.setdefault(loc, []).append(i.id)
        else:
            loc = mode.on_hand_location_key or "cooler"
            state = mode.on_hand_state_key or "prepped"
            unit_count_by_key.setdefault((state, loc), []).append(i.id)

    items_by_id = {i.id: i for i in items}

    if item_id_list:
        # box_quantity style: sum raw-lot quantity in the on-hand location × units_per_box
        for loc, ids in box_qty_by_loc.items():
            rows = db.session.query(
                InventoryLot.item_id,
                func.coalesce(func.sum(InventoryLot.quantity), 0)
            ).filter(
                InventoryLot.item_id.in_(ids),
                InventoryLot.storage == loc,
                InventoryLot.is_consumed == False
            ).group_by(InventoryLot.item_id).all()
            for item_id, qty in rows:
                on_hand[item_id] = int(round(float(qty or 0) * upb_map.get(item_id, 1)))
            # A manual override on the on-hand location replaces the
            # lot-derived total outright for that item.
            for item_id in ids:
                override = _get_location_overrides(items_by_id[item_id]).get(loc)
                if override is not None:
                    on_hand[item_id] = override

        # box_quantity style, no-prep-step modes: every location is equally
        # sellable (nothing to prep), so sum quantity across ALL locations —
        # per location though, so a manual override on one location (e.g.
        # Cooler) can stand in for that location's lot-derived count while
        # the rest keep coming from actual received boxes.
        if box_qty_all_locs_ids:
            rows = db.session.query(
                InventoryLot.item_id, InventoryLot.storage,
                func.coalesce(func.sum(InventoryLot.quantity), 0)
            ).filter(
                InventoryLot.item_id.in_(box_qty_all_locs_ids),
                InventoryLot.is_consumed == False
            ).group_by(InventoryLot.item_id, InventoryLot.storage).all()
            lot_units_by_item_loc: dict[int, dict[str, float]] = {}
            for item_id, loc_key, qty in rows:
                lot_units_by_item_loc.setdefault(item_id, {})[loc_key] = (
                    float(qty or 0) * upb_map.get(item_id, 1)
                )

            for item_id in box_qty_all_locs_ids:
                mode = mode_by_item_id.get(item_id)
                loc_keys_for_item = mode_location_keys(mode) if mode else []
                overrides = _get_location_overrides(items_by_id[item_id])
                lot_by_loc = lot_units_by_item_loc.get(item_id, {})
                seen_locs = set(loc_keys_for_item) | set(lot_by_loc.keys()) | set(overrides.keys())
                total = 0
                for lk in seen_locs:
                    total += overrides[lk] if lk in overrides else int(round(lot_by_loc.get(lk, 0)))
                on_hand[item_id] = total

        # unit_count style: sum sellable-state lot count_units in the on-hand location
        for (state, loc), ids in unit_count_by_key.items():
            rows = db.session.query(
                InventoryLot.item_id,
                func.coalesce(func.sum(InventoryLot.count_units), 0)
            ).filter(
                InventoryLot.item_id.in_(ids),
                InventoryLot.state == state,
                InventoryLot.storage == loc,
                InventoryLot.is_consumed == False
            ).group_by(InventoryLot.item_id).all()
            for item_id, units in rows:
                on_hand[item_id] = int(units or 0)
            for item_id in ids:
                override = _get_location_overrides(items_by_id[item_id]).get(loc)
                if override is not None:
                    on_hand[item_id] = override

    return on_hand


def _compute_storage_map(items):
    """What's physically in storage for each item — the same breakdown the
    Item Hub page shows, so the Items list doesn't require opening each item
    individually to see it. Returns {item_id: {"unit", "total", "breakdown"}}:
      - Simple Count + "Track Cooler Stock": a single cooler/backup-stock count
        (no per-location breakdown — that pool isn't location-differentiated).
      - Lot-tracking modes (Box/Case, Wings, Raw Protein, Portion Packs, custom
        modes): box/case counts broken out by every one of the mode's storage
        locations (Freezer/Cooler/Out, etc.), same as the Item Hub cards.
    Items with neither get no entry."""
    storage: dict[int, dict] = {}
    unit_by_id = {i.id: (i.unit or "").strip() for i in items}

    cat_has_cooler_stock = {
        row.value: bool(row.has_cooler_stock)
        for row in ItemSetting.query.filter_by(setting_type="category").all()
    }
    for i in items:
        if (i.prep_type or "").lower() == "items" and cat_has_cooler_stock.get(i.category):
            storage[i.id] = {
                "unit": unit_by_id[i.id] or "units",
                "total": i.backup_stock or 0,
                "breakdown": None,
            }

    modes_by_slug = {m.slug: m for m in InventoryMode.query.all()}
    items_by_mode: dict[int, list["Item"]] = {}
    for i in items:
        if i.id in storage:
            continue
        mode = modes_by_slug.get((i.prep_type or "").lower())
        if not mode or mode.engine != "lot_tracking":
            continue
        items_by_mode.setdefault(mode.id, []).append(i)

    if items_by_mode:
        modes_by_id = {m.id: m for m in InventoryMode.query.filter(InventoryMode.id.in_(items_by_mode.keys())).all()}
        for mode_id, mode_items in items_by_mode.items():
            mode = modes_by_id[mode_id]
            loc_labels = [(l.key, l.label) for l in mode.locations]
            item_ids = [i.id for i in mode_items]
            rows = db.session.query(
                InventoryLot.item_id, InventoryLot.storage,
                func.coalesce(func.sum(InventoryLot.quantity), 0)
            ).filter(
                InventoryLot.item_id.in_(item_ids),
                InventoryLot.is_consumed == False
            ).group_by(InventoryLot.item_id, InventoryLot.storage).all()
            by_item: dict[int, dict[str, float]] = {}
            for item_id, loc_key, qty in rows:
                by_item.setdefault(item_id, {})[loc_key] = float(qty or 0)

            for i in mode_items:
                counts = by_item.get(i.id, {})
                upb = int(i.default_units_per_box or 1)
                # Units, not raw box quantity — matches the "On Hand" figure
                # and avoids a fractional box (e.g. 1 bottle of a 12-pack
                # case) silently rounding down to a misleading 0.
                breakdown = [(label, int(round(counts.get(key, 0) * upb))) for key, label in loc_labels]
                total = sum(b for _, b in breakdown)
                storage[i.id] = {
                    "unit": unit_by_id.get(i.id) or "units",
                    "total": total,
                    "breakdown": breakdown if len(breakdown) > 1 else None,
                }

    return storage


@app.get("/order")
def order_items():
    guard = require_view_access()
    if guard:
        return guard

    q = (request.args.get("q") or "").strip()
    category_filter = (request.args.get("category") or "").strip()

    query = Item.query
    if q:
        query = query.filter(Item.name.ilike(f"%{q}%"))
    if category_filter:
        query = query.filter(Item.category == category_filter)

    items = query.order_by(Item.category.asc(), Item.name.asc()).all()
    categories = db.session.query(Item.category).distinct().order_by(Item.category.asc()).all()
    categories = [c[0] for c in categories if c[0]]

    on_hand = _compute_on_hand_map(items)

    return render_template("order.html", items=items, categories=categories,
                           q=q, category_filter=category_filter, on_hand=on_hand)


@app.get("/items/report.pdf")
def items_report_pdf():
    guard = require_view_access()
    if guard:
        return guard

    from reportlab.lib.pagesizes import letter
    from reportlab.lib import colors
    from reportlab.lib.units import inch
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer

    items = Item.query.order_by(Item.category.asc(), Item.name.asc()).all()
    on_hand = _compute_on_hand_map(items)

    pending_orders = Order.query.filter_by(status="pending").all()
    on_order = {o.item_id: o.quantity for o in pending_orders}

    u = current_user()
    generated_by = "Break-glass Admin" if session.get("break_glass_admin") else (u.display_name() if u else "Unknown")

    by_category: dict[str, list] = {}
    for item in items:
        by_category.setdefault(item.category or "Uncategorized", []).append(item)
    ordered_categories = [c for c in CATEGORY_ORDER if c in by_category]
    ordered_categories += sorted([c for c in by_category if c not in CATEGORY_ORDER])

    styles = getSampleStyleSheet()
    sub_style = ParagraphStyle("sub", parent=styles["Normal"], textColor=colors.grey, fontSize=9)
    summary_style = ParagraphStyle("summary", parent=styles["Normal"], fontSize=11, spaceBefore=4, spaceAfter=14)
    cat_style = ParagraphStyle("cat", parent=styles["Heading2"], spaceBefore=16, spaceAfter=6,
                                textColor=colors.HexColor("#18181b"))

    header = ["Item", "Unit", "On Hand", "Par", "Status", "On Order"]
    col_widths = [2.3 * inch, 0.85 * inch, 0.8 * inch, 0.6 * inch, 1.15 * inch, 0.9 * inch]

    story = [
        Paragraph(f"{get_app_setting('business_name')} — Inventory Report", styles["Title"]),
        Paragraph(f"Generated {local_now().strftime('%B %d, %Y at %I:%M %p %Z')} by {generated_by}", sub_style),
    ]

    total_short = 0
    category_tables = []
    for cat in ordered_categories:
        cat_items = by_category[cat]
        table_data = [header]
        short_rows = []
        for item in cat_items:
            oh = on_hand.get(item.id, 0)
            has_par = item.par_level is not None
            needed = max(0, item.par_level - oh) if has_par else 0
            if has_par and needed > 0:
                status, is_short = f"{needed} short", True
                total_short += 1
            elif has_par:
                status, is_short = "At par", False
            else:
                status, is_short = "—", False
            qty_ordered = on_order.get(item.id)
            table_data.append([item.name, item.unit or "—", str(oh),
                                str(item.par_level) if has_par else "—", status,
                                str(qty_ordered) if qty_ordered else "—"])
            short_rows.append(is_short)

        t = Table(table_data, colWidths=col_widths, repeatRows=1)
        style_cmds = [
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f4f4f5")),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, -1), 9),
            ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#d4d4d8")),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("ALIGN", (2, 0), (5, -1), "CENTER"),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#fafafa")]),
        ]
        for idx, is_short in enumerate(short_rows, start=1):
            if is_short:
                style_cmds.append(("BACKGROUND", (0, idx), (-1, idx), colors.HexColor("#fdecea")))
                style_cmds.append(("TEXTCOLOR", (4, idx), (4, idx), colors.HexColor("#dc2626")))
                style_cmds.append(("FONTNAME", (4, idx), (4, idx), "Helvetica-Bold"))
            if table_data[idx][5] != "—":
                style_cmds.append(("TEXTCOLOR", (5, idx), (5, idx), colors.HexColor("#16a34a")))
                style_cmds.append(("FONTNAME", (5, idx), (5, idx), "Helvetica-Bold"))
        t.setStyle(TableStyle(style_cmds))
        category_tables.append((cat, t))

    story.append(Paragraph(
        f"{len(items)} items total &nbsp;&bull;&nbsp; "
        f"<font color='#dc2626'><b>{total_short} below par</b></font> &nbsp;&bull;&nbsp; "
        f"<font color='#16a34a'><b>{len(on_order)} on order</b></font>",
        summary_style
    ))
    for cat, t in category_tables:
        story.append(Paragraph(cat, cat_style))
        story.append(t)

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=letter, topMargin=0.6 * inch, bottomMargin=0.6 * inch,
                             leftMargin=0.5 * inch, rightMargin=0.5 * inch)
    doc.build(story)
    buf.seek(0)
    return send_file(buf, mimetype="application/pdf", as_attachment=True,
                      download_name=f"TDR Inventory Report.pdf")

@app.post("/items/<int:item_id>/update-onhand")
def update_item_onhand(item_id):
    # Quick-edit used by the Order page's pencil icon. This only makes sense
    # for Simple Count items — lot-tracking items get their on-hand number
    # from real Receive/Prep/Reconcile activity, and previously this route
    # would silently fabricate untracked "raw"/"cooler" boxes to fake the
    # difference, corrupting those items' real lot data. Just set the count.
    guard = require_inventory_edit()
    if guard:
        return {"error": "Permission denied"}, 403

    try:
        item = Item.query.get_or_404(item_id)
        data = request.get_json(silent=True) or {}

        if "on_hand_count" in data:
            item.on_hand_count = int(data["on_hand_count"])

        db.session.commit()
        return {"success": True, "message": "On-hand count updated"}
    except Exception as e:
        db.session.rollback()
        print(f"Error updating on-hand count: {e}")
        import traceback
        traceback.print_exc()
        return {"error": str(e)}, 500

@app.post("/order/save")
def save_order():
    guard = require_view_access()
    if guard:
        return guard

    try:
        data = request.get_json()
        item_id = data.get("item_id")
        quantity = data.get("quantity", 0)
        order_date = (data.get("order_date") or "").strip() or None
        notes = data.get("notes", "")

        # Ordered by the case (e.g. "3 cases of 24") vs. individual units.
        # `quantity` is always the resolved total; case_size is kept for display.
        order_unit = (data.get("order_unit") or "individual").strip().lower()
        if order_unit not in ("individual", "case"):
            order_unit = "individual"
        case_size = data.get("case_size")
        try:
            case_size = int(case_size) if order_unit == "case" and case_size else None
        except (ValueError, TypeError):
            case_size = None

        if not item_id:
            return {"error": "Invalid item"}, 400

        # Convert order_date string to date object if provided
        if order_date:
            try:
                order_date = datetime.strptime(order_date, "%Y-%m-%d").date()
            except (ValueError, TypeError):
                order_date = None

        # Remember the case size on the item for next time (only if the user set one)
        if case_size:
            item = Item.query.get(item_id)
            if item:
                item.default_units_per_box = case_size

        # Check if order already exists for this item
        existing_order = Order.query.filter(
            Order.item_id == item_id,
            Order.status == "pending"
        ).first()

        if existing_order:
            existing_order.quantity = quantity
            existing_order.order_date = order_date
            existing_order.notes = notes
            existing_order.order_unit = order_unit
            existing_order.case_size = case_size
            existing_order.updated_at = utcnow()
        else:
            new_order = Order(
                item_id=item_id,
                quantity=quantity,
                order_date=order_date,
                notes=notes,
                order_unit=order_unit,
                case_size=case_size
            )
            db.session.add(new_order)

        db.session.commit()
        return {"success": True, "message": "Order saved"}
    except Exception as e:
        db.session.rollback()
        print(f"Error in save_order: {e}")
        import traceback
        traceback.print_exc()
        return {"error": str(e)}, 500

@app.post("/beer-order/save")
def save_beer_order():
    guard = require_view_access()
    if guard:
        return guard

    try:
        data = request.get_json()
        beer_id = data.get("beer_id")
        quantity = data.get("quantity", 0)
        order_date = (data.get("order_date") or "").strip() or None
        notes = data.get("notes", "")

        # Ordered by the case (e.g. "3 cases of 24") vs. individual units/kegs.
        # `quantity` is always the resolved total; case_size is kept only for display.
        order_unit = (data.get("order_unit") or "individual").strip().lower()
        if order_unit not in ("individual", "case"):
            order_unit = "individual"
        case_size = data.get("case_size")
        try:
            case_size = int(case_size) if order_unit == "case" and case_size else None
        except (ValueError, TypeError):
            case_size = None

        if not beer_id:
            return {"error": "Invalid beer"}, 400

        # Convert order_date string to date object if provided
        if order_date:
            try:
                order_date = datetime.strptime(order_date, "%Y-%m-%d").date()
            except (ValueError, TypeError):
                order_date = None

        # Remember the case size on the beer for next time (only if the user set one)
        if case_size:
            beer = Beer.query.get(beer_id)
            if beer:
                beer.units_per_case = case_size

        # Check if order already exists for this beer
        existing_order = BeerOrder.query.filter(
            BeerOrder.beer_id == beer_id,
            BeerOrder.status == "pending"
        ).first()

        if existing_order:
            existing_order.quantity = quantity
            existing_order.order_date = order_date
            existing_order.notes = notes
            existing_order.order_unit = order_unit
            existing_order.case_size = case_size
            existing_order.updated_at = utcnow()
        else:
            new_order = BeerOrder(
                beer_id=beer_id,
                quantity=quantity,
                order_date=order_date,
                notes=notes,
                order_unit=order_unit,
                case_size=case_size
            )
            db.session.add(new_order)

        db.session.commit()
        return {"success": True, "message": "Beer order saved"}
    except Exception as e:
        db.session.rollback()
        print(f"Error in save_beer_order: {e}")
        import traceback
        traceback.print_exc()
        return {"error": str(e)}, 500

@app.get("/orders")
def view_orders():
    guard = require_view_access()
    if guard:
        return guard

    status_filter = request.args.get("status", "pending")
    
    query = Order.query.join(Item)
    if status_filter and status_filter != "all":
        query = query.filter(Order.status == status_filter)
    
    orders = query.order_by(Order.created_at.desc()).all()

    # Get beer orders
    beer_query = BeerOrder.query.join(Beer)
    if status_filter and status_filter != "all":
        beer_query = beer_query.filter(BeerOrder.status == status_filter)
    
    beer_orders = beer_query.order_by(BeerOrder.created_at.desc()).all()
    
    return render_template("orders.html", orders=orders, beer_orders=beer_orders, status_filter=status_filter)


@app.get("/orders/report.pdf")
def orders_report_pdf():
    """A printable 'what's being ordered' sheet — items grouped by supplier
    (so it doubles as a call/email list) plus a beers section, for whichever
    status filter the Orders page was on when the download was clicked."""
    guard = require_view_access()
    if guard:
        return guard

    from reportlab.lib.pagesizes import letter
    from reportlab.lib import colors
    from reportlab.lib.units import inch
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph

    status_filter = request.args.get("status", "pending")

    item_query = Order.query.join(Item)
    beer_query = BeerOrder.query.join(Beer)
    if status_filter and status_filter != "all":
        item_query = item_query.filter(Order.status == status_filter)
        beer_query = beer_query.filter(BeerOrder.status == status_filter)

    item_orders = item_query.order_by(Item.category.asc(), Item.name.asc()).all()
    beer_orders = beer_query.order_by(BeerOrder.created_at.desc()).all()

    u = current_user()
    generated_by = "Break-glass Admin" if session.get("break_glass_admin") else (u.display_name() if u else "Unknown")

    status_label = {"pending": "Pending", "ordered": "Ordered", "received": "Received", "all": "All"}.get(status_filter, status_filter.title())

    styles = getSampleStyleSheet()
    sub_style = ParagraphStyle("sub", parent=styles["Normal"], textColor=colors.grey, fontSize=9)
    summary_style = ParagraphStyle("summary", parent=styles["Normal"], fontSize=11, spaceBefore=4, spaceAfter=14)
    section_style = ParagraphStyle("section", parent=styles["Heading2"], spaceBefore=18, spaceAfter=6,
                                    textColor=colors.HexColor("#18181b"))
    supplier_style = ParagraphStyle("supplier", parent=styles["Heading3"], spaceBefore=12, spaceAfter=4,
                                     fontSize=11, textColor=colors.HexColor("#3f3f46"))
    empty_style = ParagraphStyle("empty", parent=styles["Normal"], textColor=colors.grey, spaceBefore=6)

    def qty_cell(quantity, order_unit, case_size):
        if order_unit == "case" and case_size:
            cases = quantity / case_size
            unit_word = "case" if cases == 1 else "cases"
            return f"{quantity}\n({cases:g} {unit_word} x {case_size})"
        return str(quantity)

    story = [
        Paragraph(f"{get_app_setting('business_name')} — {status_label} Orders", styles["Title"]),
        Paragraph(f"Generated {local_now().strftime('%B %d, %Y at %I:%M %p %Z')} by {generated_by}", sub_style),
    ]

    story.append(Paragraph(
        f"{len(item_orders) + len(beer_orders)} order(s) total &nbsp;&bull;&nbsp; "
        f"{len(item_orders)} item(s) &nbsp;&bull;&nbsp; "
        f"{len(beer_orders)} beer(s)",
        summary_style
    ))

    if not item_orders and not beer_orders:
        story.append(Paragraph(f"No {status_label.lower()} orders.", empty_style))

    # ── Items, grouped by supplier so this doubles as a call/email list ──
    if item_orders:
        story.append(Paragraph("Items", section_style))
        by_supplier: dict[str, list] = {}
        for o in item_orders:
            supplier_name = o.item.supplier.name if o.item.supplier else "No Supplier Set"
            by_supplier.setdefault(supplier_name, []).append(o)

        header = ["Item", "Category", "Qty", "Unit", "Order By", "Status", "Notes"]
        col_widths = [1.5 * inch, 1.0 * inch, 0.9 * inch, 0.6 * inch, 0.9 * inch, 0.8 * inch, 1.3 * inch]

        for supplier_name in sorted(by_supplier.keys()):
            story.append(Paragraph(supplier_name, supplier_style))
            table_data = [header]
            for o in by_supplier[supplier_name]:
                table_data.append([
                    o.item.name, o.item.category or "—",
                    qty_cell(o.quantity, o.order_unit, o.case_size), o.item.unit or "—",
                    o.order_date.strftime("%b %d, %Y") if o.order_date else "—",
                    o.status.title(), o.notes or "—",
                ])
            t = Table(table_data, colWidths=col_widths, repeatRows=1)
            t.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f4f4f5")),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("FONTSIZE", (0, 0), (-1, -1), 9),
                ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#d4d4d8")),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("ALIGN", (2, 0), (5, -1), "CENTER"),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#fafafa")]),
            ]))
            story.append(t)

    # ── Beers ──
    if beer_orders:
        story.append(Paragraph("Beers", section_style))
        header = ["Beer", "Brewery", "Qty", "Order By", "Status", "Notes"]
        col_widths = [1.6 * inch, 1.5 * inch, 1.0 * inch, 0.9 * inch, 0.8 * inch, 1.3 * inch]
        table_data = [header]
        for o in beer_orders:
            table_data.append([
                o.beer.name, o.beer.brewery or "—",
                qty_cell(o.quantity, o.order_unit, o.case_size),
                o.order_date.strftime("%b %d, %Y") if o.order_date else "—",
                o.status.title(), o.notes or "—",
            ])
        t = Table(table_data, colWidths=col_widths, repeatRows=1)
        t.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f4f4f5")),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, -1), 9),
            ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#d4d4d8")),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("ALIGN", (2, 0), (4, -1), "CENTER"),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#fafafa")]),
        ]))
        story.append(t)

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=letter, topMargin=0.6 * inch, bottomMargin=0.6 * inch,
                             leftMargin=0.5 * inch, rightMargin=0.5 * inch)
    doc.build(story)
    buf.seek(0)
    return send_file(buf, mimetype="application/pdf", as_attachment=True,
                      download_name=f"TDR {status_label} Orders.pdf")


@app.get("/order/<int:order_id>/edit")
def edit_order(order_id):
    guard = require_view_access()
    if guard:
        return guard
    
    order = Order.query.get_or_404(order_id)
    return render_template("edit_order.html", order=order)

@app.post("/order/<int:order_id>/update")
def update_order(order_id):
    guard = require_view_access()
    if guard:
        return guard

    try:
        order = Order.query.get_or_404(order_id)
        data = request.get_json()
        old_status = order.status

        if "quantity" in data:
            order.quantity = int(data["quantity"])
        if "order_date" in data:
            order_date = data["order_date"]
            if order_date:
                try:
                    order.order_date = datetime.strptime(order_date, "%Y-%m-%d").date()
                except (ValueError, TypeError):
                    order.order_date = None
            else:
                order.order_date = None
        if "notes" in data:
            order.notes = data["notes"]
        if "status" in data:
            order.status = data["status"]

        # If status is changing to "received", add the order quantity to the item's on_hand_count and create individual lots
        if old_status != "received" and order.status == "received":
            item = Item.query.get(order.item_id)
            if item:
                item.on_hand_count += order.quantity
                
                # Get the next lot number for this item
                max_lot = db.session.query(func.max(InventoryLot.lot_number)).filter(
                    InventoryLot.item_id == order.item_id
                ).scalar()
                next_lot_number = (max_lot + 1) if max_lot else 1
                
                # Create individual InventoryLot records for each box
                for i in range(order.quantity):
                    lot = InventoryLot(
                        item_id=order.item_id,
                        lot_number=next_lot_number + i,
                        quantity=1.0,  # One box per lot
                        storage="cooler",  # Default storage location
                        state="raw",  # Default state for items
                        received_date=date.today(),
                        is_consumed=False
                    )
                    db.session.add(lot)

        order.updated_at = utcnow()
        db.session.commit()
        return {"success": True, "message": "Order updated"}
    except Exception as e:
        db.session.rollback()
        print(f"Error in update_order: {e}")
        import traceback
        traceback.print_exc()
        return {"error": str(e)}, 500

@app.post("/order/<int:order_id>/delete")
def delete_order(order_id):
    guard = require_view_access()
    if guard:
        return guard

    try:
        order = Order.query.get_or_404(order_id)
        db.session.delete(order)
        db.session.commit()
        return {"success": True, "message": "Order deleted"}
    except Exception as e:
        db.session.rollback()
        return {"error": str(e)}, 500

@app.get("/beer-order/<int:order_id>/edit")
def edit_beer_order(order_id):
    guard = require_view_access()
    if guard:
        return guard

    order = BeerOrder.query.get_or_404(order_id)
    return render_template("edit_beer_order.html", order=order)

@app.post("/beer-order/<int:order_id>/update")
def update_beer_order(order_id):
    guard = require_view_access()
    if guard:
        return guard

    try:
        order = BeerOrder.query.get_or_404(order_id)
        data = request.get_json()
        old_status = order.status

        if "quantity" in data:
            order.quantity = int(data["quantity"])
        if "order_date" in data:
            order_date = data["order_date"]
            if order_date:
                try:
                    order.order_date = datetime.strptime(order_date, "%Y-%m-%d").date()
                except (ValueError, TypeError):
                    order.order_date = None
            else:
                order.order_date = None
        if "notes" in data:
            order.notes = data["notes"]
        if "status" in data:
            order.status = data["status"]

        # If status is changing to "received", add the order quantity to the beer's on-hand kegs
        if old_status != "received" and order.status == "received":
            beer = Beer.query.get(order.beer_id)
            if beer:
                beer.on_hand_kegs = (beer.on_hand_kegs or 0) + order.quantity

        order.updated_at = utcnow()
        db.session.commit()
        return {"success": True, "message": "Order updated"}
    except Exception as e:
        db.session.rollback()
        print(f"Error in update_beer_order: {e}")
        import traceback
        traceback.print_exc()
        return {"error": str(e)}, 500

@app.post("/beer-order/<int:order_id>/delete")
def delete_beer_order(order_id):
    guard = require_view_access()
    if guard:
        return guard

    try:
        order = BeerOrder.query.get_or_404(order_id)
        db.session.delete(order)
        db.session.commit()
        return {"success": True, "message": "Order deleted"}
    except Exception as e:
        db.session.rollback()
        return {"error": str(e)}, 500

@app.get("/items/bulk")
def items_bulk():
    guard = require_inventory_edit()
    if guard:
        return guard

    items = Item.query.order_by(Item.category.asc(), Item.name.asc()).all()
    suppliers = Supplier.query.order_by(Supplier.name.asc()).all()
    categories, units = _item_form_options()

    # Shelf life now lives in ItemShelfLife, not the legacy raw_*_days columns.
    # This grid only edits the "raw" state (matches its 3 existing columns).
    shelf_rows = ItemShelfLife.query.filter(
        ItemShelfLife.item_id.in_([i.id for i in items]), ItemShelfLife.state_key == "raw"
    ).all()
    shelf_life: dict[int, dict[str, int]] = {}
    for row in shelf_rows:
        shelf_life.setdefault(row.item_id, {})[row.location_key] = row.days

    return render_template("items_bulk.html", items=items, suppliers=suppliers,
                           categories=categories, units=units, shelf_life=shelf_life)

@app.post("/items/bulk-save")
def items_bulk_save():
    guard = require_inventory_edit()
    if guard:
        return guard

    data = request.get_json()
    if not data or "items" not in data:
        return {"error": "No items data"}, 400

    try:
        for item_data in data["items"]:
            item_id = item_data.get("id")
            item = Item.query.get(item_id)
            if not item:
                continue

            # Update basic fields
            if "name" in item_data:
                item.name = item_data["name"].strip()
            if "category" in item_data:
                item.category = item_data["category"].strip()
            if "unit" in item_data:
                item.unit = item_data["unit"].strip()
            if "supplier_id" in item_data:
                supplier_id = item_data["supplier_id"]
                item.supplier_id = int(supplier_id) if supplier_id and str(supplier_id).isdigit() else None

            # Update items-specific fields
            if "on_hand_count" in item_data:
                try:
                    item.on_hand_count = int(item_data["on_hand_count"])
                except (ValueError, TypeError):
                    pass

            # Update generic-specific fields
            if "default_units_per_box" in item_data:
                try:
                    item.default_units_per_box = int(item_data["default_units_per_box"])
                except (ValueError, TypeError):
                    pass

            if "multiplier" in item_data:
                try:
                    item.multiplier = float(item_data["multiplier"])
                except (ValueError, TypeError):
                    pass

            # Update shelf-life fields (saved to ItemShelfLife, state="raw" — the
            # table this grid edits — not the legacy raw_*_days columns, which
            # nothing else in the app reads anymore)
            for loc_key, field_name in (("freezer", "raw_freezer_days"), ("cooler", "raw_cooler_days"), ("out", "raw_out_days")):
                if field_name not in item_data:
                    continue
                raw_val = item_data[field_name]
                try:
                    days = int(raw_val) if raw_val else None
                except (ValueError, TypeError):
                    continue
                row = ItemShelfLife.query.filter_by(item_id=item.id, state_key="raw", location_key=loc_key).first()
                if days is None or days <= 0:
                    if row:
                        db.session.delete(row)
                    continue
                if row:
                    row.days = days
                else:
                    db.session.add(ItemShelfLife(item_id=item.id, state_key="raw", location_key=loc_key, days=days))

        db.session.commit()
        return {"success": True, "message": f"Updated {len(data['items'])} items"}
    except Exception as e:
        db.session.rollback()
        print(f"Error bulk saving items: {e}")
        import traceback
        traceback.print_exc()
        return {"error": str(e)}, 500

_KNOWN_UNIT_TOKENS = {
    "each", "ea", "case", "cs", "lb", "lbs", "#", "oz", "box", "bx", "bag",
    "gal", "gallon", "qt", "quart", "can", "btl", "bottle", "jar", "dz",
    "dozen", "pal", "pack", "roll", "tank", "cont", "container", "ct",
}

# Heuristic (no-API-key-required) category classifier — ordered keyword ->
# category rules, first match wins. Used as the fallback when no AI key is
# configured, and as a per-row safety net if an AI batch call fails.
_CATEGORY_KEYWORD_RULES = [
    ("Liquor", ["vodka", "whiskey", "whisky", "bourbon", "rum", "tequila", "gin ", "scotch", "liqueur", "schnapps"]),
    ("Bottled Beer", ["bottled beer", "beer bottle"]),
    ("Canned Beer", ["canned", "budweiser", "bud light", "coors", "miller", "michelob", "modelo", "corona", "labatt", "guinness", "peroni", "molson"]),
    ("Canned Seltzer", ["seltzer", "surfside", "highnoon", "hard seltzer", "nutrl"]),
    ("NA Beverages", ["soda", "coke", "sierra mist", "tonic", "ginger ale", "lemonade", "cranberry juice", "orange juice", "grapefruit juice", "pineapple juice", "red bull", "bib,", "loganberry", "juice"]),
    ("Condiments", ["ketchup", "mustard", "mayonnaise", "vinegar", "hot sauce", "red hot", "barbecue", "sriracha", "ranch", "caesar", "italian dressing", "hollandaise", "salsa", "olive,", "jalapeno", "pizza sauce", "demi glace", "jus mix", "chimichurri"]),
    ("Fryer Food", ["fries,", "onion ring", "calamari", "fingers", "pizza log", "mozzarella sticks"]),
    ("Grill Food", ["burger", "steak", "chicken breast", "chopped chicken", "sausage", "meatball", "shrimp", "salmon", "tenderloin", "roast beef", "bacon"]),
    ("Oven Food", ["pizza crust", "pretzel", "bagel", "hard roll", "hoagie", "slider roll", "sourdough"]),
    ("Food", [
        "wings", "cheese", "lettuce", "tomato", "onion", "cucumber", "carrot",
        "mushroom", "celery", "broccoli", "cauliflower", "pepper", "olive",
        "egg", "cream", "flour", "panko", "crouton", "cracker", "sun dried",
        "prosciutto", "pepperoni", "salami", "capicola", "tortilla", "pita",
    ]),
]

_PAPER_CLEANING_KEYWORDS = [
    "napkin", "cup,", "cup ", "lid", "to-go", "container", "cutlery", "straw",
    "foil", "plastic wrap", "parchment", "wax paper", "plate", "gloves",
    "toilet", "towel", "wipes", "wiper", "soap", "bleach", "brillo", "broom",
    "degreaser", "delimer", "dishwasher", "glass cleaner", "grill pad",
    "mop", "oven cleaner", "test strip", "register tape", "ribbon cart",
    "scour pad", "urinal", "spray bottle", "spray trigger", "freshener",
]

_BAR_SUPPLY_KEYWORDS = ["tank", "c02", "nitrus", "grinder", "sugar pack", "sweet & low"]


def _classify_category_heuristic(name: str) -> str:
    n = name.lower()
    for kw in _PAPER_CLEANING_KEYWORDS:
        if kw in n:
            return "Paper & Cleaning Supplies"
    for kw in _BAR_SUPPLY_KEYWORDS:
        if kw in n:
            return "Bar Supplies"
    for category, keywords in _CATEGORY_KEYWORD_RULES:
        for kw in keywords:
            if kw in n:
                return category
    return "Food"


def _classify_categories_ai(names: list[str], existing_categories: list[str]) -> dict[str, str] | None:
    """Batch-classify item names into categories using Claude, if ANTHROPIC_API_KEY
    is configured. Returns None (caller should fall back to heuristics) on any
    failure — missing key, import error, API error, or unparseable response."""
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        return None
    try:
        import anthropic
    except ImportError:
        return None

    try:
        client = anthropic.Anthropic(api_key=api_key)
        cat_list = ", ".join(existing_categories) or "Food"
        numbered = "\n".join(f"{i}. {n}" for i, n in enumerate(names))
        prompt = (
            "You are categorizing bar/restaurant inventory items for a stock-tracking app.\n"
            f"Existing categories: {cat_list}\n\n"
            "For each numbered item below, pick the best-fitting existing category. "
            "If none fit reasonably, propose a short new category name (Title Case, "
            "2-3 words, e.g. \"Paper & Cleaning Supplies\", \"Bar Supplies\").\n\n"
            "Respond with ONLY a JSON object mapping the item's number (as a string) "
            "to its category name — no other text, no markdown fences.\n\n"
            f"Items:\n{numbered}"
        )
        resp = client.messages.create(
            model="claude-sonnet-5",
            max_tokens=4096,
            messages=[{"role": "user", "content": prompt}],
        )
        text_out = "".join(b.text for b in resp.content if hasattr(b, "text")).strip()
        if text_out.startswith("```"):
            text_out = text_out.strip("`")
            if text_out.startswith("json"):
                text_out = text_out[4:]
        by_index = json.loads(text_out)
        return {names[int(i)]: cat for i, cat in by_index.items() if int(i) < len(names)}
    except Exception:
        return None


def _classify_item_categories(names: list[str], existing_categories: list[str]) -> dict[str, str]:
    """Classify every name into a category, AI first (batched, chunked to stay
    well under any context/token limit), falling back to keyword heuristics
    for anything the AI call didn't cover or if it's unavailable/fails."""
    result: dict[str, str] = {}
    chunk_size = 60
    chunks = [names[i:i + chunk_size] for i in range(0, len(names), chunk_size)]
    for chunk in chunks:
        ai_result = _classify_categories_ai(chunk, existing_categories)
        if ai_result:
            result.update(ai_result)
    for n in names:
        if n not in result:
            result[n] = _classify_category_heuristic(n)
    return result


def _normalize_unit_token(token: str) -> str:
    """Map a raw unit token from a sheet (gal, #, btl, ea, cs, ...) to the
    app's canonical unit name."""
    t = (token or "").strip().lower().rstrip(".,")
    mapping = {
        "ea": "each", "ct": "each", "#": "lb", "lbs": "lb",
        "cs": "case", "bx": "box", "btl": "bottle", "dz": "dozen",
        "cont": "container", "gal": "gallon", "qt": "quart",
    }
    return mapping.get(t, t)


def _detect_unit_from_row(cells: list[str]) -> str | None:
    """Look across a spreadsheet row's other cells for a recognizable unit token."""
    for cell in cells:
        token = str(cell).strip().lower().rstrip(".,")
        if token in _KNOWN_UNIT_TOKENS:
            return _normalize_unit_token(token)
    return None


def _extract_leading_number(text: str) -> float | None:
    """Pull the first number out of a messy cell like '1 case', '25 lbs',
    '2 cases', or '48/case' — returns None if the cell has no digits at all
    (e.g. a bare 'case' with no count)."""
    if text is None:
        return None
    m = re.search(r"-?\d+\.?\d*", str(text))
    if not m:
        return None
    try:
        return float(m.group())
    except ValueError:
        return None


def _detect_column_roles(rows: list[list[str]]) -> dict:
    """Find which column index plays which role (name/on_hand/unit/par/order)
    by scanning for a header row with recognizable labels, since real-world
    sheets like this rarely have a single clean header. Falls back to
    position-based heuristics for anything a header doesn't explain:
      - name: the column with the most product-name-looking text (existing
        heuristic), used whether or not a header word for it was found.
      - on_hand: the numeric column immediately after the name column,
        per the user's sheet layout (an unlabeled qty column right after
        the item name) — only used if that slot isn't already claimed by
        a header-detected column.
    """
    num_cols = max((len(r) for r in rows), default=0)
    roles: dict[str, int] = {}

    # Look for a header row: whichever row has the most keyword hits.
    header_keywords = {
        "name_col": ("item", "name", "product"),
        "unit_col": ("count", "uom", "unit"),
        "par_col": ("par", "pars"),
        "order_col": ("order", "qty to order", "reorder"),
    }
    best_row_idx, best_hits = -1, 0
    for ri, row in enumerate(rows[:5]):  # header is always near the top
        hits = 0
        for cell in row:
            c = (cell or "").strip().lower()
            if any(c == kw or c.startswith(kw) for kws in header_keywords.values() for kw in kws):
                hits += 1
        if hits > best_hits:
            best_hits, best_row_idx = hits, ri

    if best_row_idx >= 0:
        header = [(cell or "").strip().lower() for cell in rows[best_row_idx]]
        for role, kws in header_keywords.items():
            for i, cell in enumerate(header):
                if any(cell == kw or cell.startswith(kw) for kw in kws):
                    roles[role] = i
                    break

    # Name column: reuse the "most product-name-looking text" heuristic,
    # ignoring the header row itself, unless a header already found it.
    if "name_col" not in roles:
        best_score, name_col = -1, 0
        for col in range(num_cols):
            score = 0
            for ri, row in enumerate(rows):
                if ri == best_row_idx or col >= len(row):
                    continue
                val = (row[col] or "").strip()
                if not val or not any(ch.isalpha() for ch in val):
                    continue
                if val.lower().rstrip(".,") in _KNOWN_UNIT_TOKENS:
                    continue
                score += 1
            if score > best_score:
                best_score, name_col = score, col
        roles["name_col"] = name_col

    # On-hand column: the unlabeled column immediately after the name column.
    on_hand_candidate = roles["name_col"] + 1
    if on_hand_candidate < num_cols and on_hand_candidate not in roles.values():
        roles["on_hand_col"] = on_hand_candidate

    roles["header_row_idx"] = best_row_idx
    return roles


def _extract_rows_from_pdf(raw: bytes) -> list[list[str]]:
    """Extract table rows from a PDF using pdfplumber. Tries line/border-based
    table detection first (works well for PDFs printed from Excel with visible
    gridlines, like a typical inventory sheet export); falls back to a
    text-alignment strategy per page if a page has no detected lines."""
    import pdfplumber

    rows: list[list[str]] = []
    with pdfplumber.open(io.BytesIO(raw)) as pdf:
        for page in pdf.pages:
            tables = page.extract_tables()
            if not tables:
                try:
                    text_table = page.extract_table(table_settings={
                        "vertical_strategy": "text",
                        "horizontal_strategy": "text",
                    })
                except Exception:
                    text_table = None
                tables = [text_table] if text_table else []
            for table in tables:
                for r in table:
                    r = ["" if c is None else str(c).strip() for c in r]
                    if any(r):
                        rows.append(r)
    return rows


def _parse_inventory_file(file_storage) -> list[dict]:
    """Parse an uploaded .xlsx/.xls/.csv/.pdf inventory sheet into a flat list
    of {"name", "unit_hint", "on_hand", "par", "order_qty"} rows, matching
    this app's sheet convention: ITEM, an unlabeled on-hand qty column right
    after it, PACK BRK (ignored), Count (the counting unit), Pars (target
    on-hand level), order (qty to order). Column roles are detected from
    whatever header text is present — real-world sheets like this are rarely
    clean, so we don't assume a fixed layout."""
    filename = (file_storage.filename or "").lower()
    raw = file_storage.read()

    if filename.endswith(".csv"):
        import csv as csv_mod
        text_data = raw.decode("utf-8-sig", errors="ignore")
        reader = csv_mod.reader(io.StringIO(text_data))
        rows = [r for r in reader if any((c or "").strip() for c in r)]
    elif filename.endswith(".pdf"):
        rows = _extract_rows_from_pdf(raw)
    else:
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(raw), data_only=True, read_only=True)
        ws = wb.worksheets[0]
        rows = []
        for r in ws.iter_rows(values_only=True):
            r = ["" if c is None else str(c) for c in r]
            if any(c.strip() for c in r):
                rows.append(r)

    if not rows:
        return []

    roles = _detect_column_roles(rows)
    name_col = roles["name_col"]
    on_hand_col = roles.get("on_hand_col")
    unit_col = roles.get("unit_col")
    par_col = roles.get("par_col")
    order_col = roles.get("order_col")
    header_row_idx = roles.get("header_row_idx", -1)

    out = []
    seen_in_file = set()
    header_words = {"item", "name", "product", "pack", "brk", "count", "pars", "order", "qty", "par", "uom", "unit"}
    for ri, row in enumerate(rows):
        if ri == header_row_idx or name_col >= len(row):
            continue
        name = (row[name_col] or "").strip()
        if not name or not any(ch.isalpha() for ch in name):
            continue
        if name.lower().strip() in header_words:
            continue
        key = name.lower()
        if key in seen_in_file:
            continue
        seen_in_file.add(key)

        def cell(idx):
            return row[idx] if idx is not None and idx < len(row) else None

        unit_hint = _normalize_unit_token(cell(unit_col)) if unit_col is not None and cell(unit_col) else None
        if not unit_hint:
            other_cells = [c for i, c in enumerate(row) if i != name_col]
            unit_hint = _detect_unit_from_row(other_cells)

        on_hand = _extract_leading_number(cell(on_hand_col))
        par = _extract_leading_number(cell(par_col))
        order_qty = _extract_leading_number(cell(order_col))

        out.append({
            "name": name,
            "unit_hint": unit_hint,
            "on_hand": int(on_hand) if on_hand is not None else None,
            "par": int(par) if par is not None else None,
            "order_qty": int(order_qty) if order_qty else None,
        })
    return out


def _item_form_options():
    """Return (categories, units) lists for the item form dropdowns."""
    cats  = ItemSetting.query.filter_by(setting_type="category").order_by(
        ItemSetting.display_order.asc(), ItemSetting.value.asc()).all()
    units = ItemSetting.query.filter_by(setting_type="unit").order_by(
        ItemSetting.display_order.asc(), ItemSetting.value.asc()).all()
    return [c.value for c in cats], [u.value for u in units]


_CAT_CFG_DEFAULTS = {
    "inv_mode": "", "default_sales_mode": "simple",
    "has_reconcile": True, "has_locations": False, "has_cooler_stock": False,
    "description": "", "abbreviation": "",
    # state / storage labels — shown in dropdowns and lot tables
    "state_label_raw": "Raw", "state_label_prepped": "Prepped",
    "storage_label_freezer": "Freezer", "storage_label_cooler": "Cooler", "storage_label_out": "Out",
}

def _get_category_appearance_map() -> dict:
    """{category_name: {'icon':..., 'color':...}} for every configured category —
    used to render the colored icon badge on list pages without an N+1 query."""
    rows = ItemSetting.query.filter_by(setting_type="category").all()
    return {r.value: {"icon": r.icon or "tag", "color": r.color or ""} for r in rows}


def _get_cat_cfg(category_name: str) -> dict:
    """
    Return the ItemSetting config dict for a category name.
    Falls back to safe defaults when the category isn't in the settings table yet.
    """
    row = ItemSetting.query.filter_by(setting_type="category", value=category_name).first()
    if row:
        return row.to_dict()
    # Legacy / unconfigured category — derive sane defaults from prep_type
    return dict(_CAT_CFG_DEFAULTS)


def _get_cat_fields(category_name: str) -> list["CategoryField"]:
    """Return the admin-defined custom fields for a category, in display order."""
    return (CategoryField.query.filter_by(category=category_name)
            .order_by(CategoryField.display_order.asc(), CategoryField.id.asc()).all())


def _format_field_value(value: float | str | None, field_type: str, unit_suffix: str) -> str:
    """Render a custom field's raw value for display, e.g. '$0.42/oz', '1750 mL'."""
    if value is None:
        return "—"
    suffix = (unit_suffix or "").strip()
    if field_type in ("number", "currency", "formula"):
        try:
            num = float(value)
        except (TypeError, ValueError):
            return "—"
        is_money = field_type == "currency" or suffix.startswith("$")
        if is_money:
            rest = suffix[1:] if suffix.startswith("$") else ""
            return f"${num:,.2f}{rest}"
        # plain number: trim trailing zeros, keep the suffix
        text_val = f"{num:,.4f}".rstrip("0").rstrip(".")
        return f"{text_val} {suffix}".strip()
    if field_type == "checkbox":
        return "Yes" if str(value).strip().lower() in ("1", "true", "yes", "on") else "No"
    if field_type == "date":
        try:
            return datetime.strptime(str(value), "%Y-%m-%d").strftime("%b %d, %Y")
        except (TypeError, ValueError):
            return "—"
    return str(value)


def _get_item_custom_fields(item: "Item") -> list[dict]:
    """
    Build the display-ready list of custom field entries for an item's category:
    each dict has label/field_type/unit_suffix/value(raw)/display_value(formatted str).
    Formula fields are computed live from the item's other stored values.
    """
    fields = _get_cat_fields(item.category)
    if not fields:
        return []

    values = {v.category_field_id: v.value for v in
              ItemFieldValue.query.filter_by(item_id=item.id).all()}

    # raw values keyed by field_key, for formula evaluation (numeric fields only —
    # text/date/checkbox pass their raw value through unconverted since formulas
    # only meaningfully operate on numbers)
    by_key = {}
    for f in fields:
        if f.field_type in ("number", "currency"):
            by_key[f.field_key] = _to_float_or_none(values.get(f.id))
        elif f.field_type != "formula":
            by_key[f.field_key] = values.get(f.id)

    out = []
    for f in fields:
        if f.field_type == "formula":
            try:
                computed = evaluate_formula(f.formula or "", by_key)
            except FormulaError:
                computed = None
            raw_value = computed
        else:
            raw_value = values.get(f.id)
        out.append({
            "label": f.label,
            "field_type": f.field_type,
            "unit_suffix": f.unit_suffix or "",
            "value": raw_value,
            "display_value": _format_field_value(raw_value, f.field_type, f.unit_suffix or ""),
        })
    return out


def _save_item_custom_fields(item: "Item", category: str, form) -> None:
    """Upsert ItemFieldValue rows from submitted `cf_<field_key>` form fields (formula fields are skipped)."""
    for f in _get_cat_fields(category):
        if f.field_type == "formula":
            continue
        if f.field_type == "checkbox":
            # unchecked checkboxes aren't submitted at all — presence means checked
            value = "1" if f"cf_{f.field_key}" in form else "0"
        else:
            raw = form.get(f"cf_{f.field_key}")
            if f.field_type in ("text", "date"):
                value = (raw or "").strip()
            else:
                value = _to_float_or_none(raw)
        row = ItemFieldValue.query.filter_by(item_id=item.id, category_field_id=f.id).first()
        if value in (None, ""):
            if row:
                db.session.delete(row)
            continue
        if row:
            row.value = str(value)
        else:
            db.session.add(ItemFieldValue(item_id=item.id, category_field_id=f.id, value=str(value)))


def _save_item_shelf_life(item: "Item", mode: Optional["InventoryMode"], form) -> None:
    """Upsert ItemShelfLife rows from submitted `sl_<state_key>_<location_key>` form fields."""
    if not mode:
        return
    for state in mode.states:
        for loc in mode.locations:
            field_name = f"sl_{state.key}_{loc.key}"
            days = to_int(form.get(field_name), 0) if (form.get(field_name) or "").strip() else None
            row = ItemShelfLife.query.filter_by(
                item_id=item.id, state_key=state.key, location_key=loc.key).first()
            if days is None or days <= 0:
                if row:
                    db.session.delete(row)
                continue
            if row:
                row.days = days
            else:
                db.session.add(ItemShelfLife(item_id=item.id, state_key=state.key, location_key=loc.key, days=days))


@app.get("/items/new")
def item_new():
    guard = require_inventory_edit()
    if guard:
        return guard

    suppliers = Supplier.query.order_by(Supplier.name.asc()).all()
    categories, units = _item_form_options()
    return render_template("item_form.html", item=None, suppliers=suppliers,
                           categories=categories, units=units, cat_cfg={},
                           category_fields=[], field_values={},
                           mode_states=[], mode_locations=[], shelf_life={})

@app.post("/items/new")
def item_new_post():
    guard = require_inventory_edit()
    if guard:
        return guard

    name = (request.form.get("name") or "").strip()
    category = (request.form.get("category") or "Food").strip()
    unit = (request.form.get("unit") or "each").strip()
    prep_type = (request.form.get("prep_type") or "generic").strip()
    sales_mode = (request.form.get("sales_mode") or "simple").strip()

    supplier_id_raw = (request.form.get("supplier_id") or "").strip()
    supplier_id = int(supplier_id_raw) if supplier_id_raw.isdigit() else None

    # ✅ NEW: on_hand_count for items prep type
    on_hand_count = to_int(request.form.get("on_hand_count"), 0)
    par_level = to_int(request.form.get("par_level"), 0) or None

    # Units per box (Simple Count items with bar-location tracking use this
    # to convert "boxes received" into backup stock — see /receive_boxes)
    dupb_raw = (request.form.get("default_units_per_box") or "").strip()
    default_units_per_box = int(dupb_raw) if dupb_raw.isdigit() else None

    if not name:
        flash("Item name is required.", "error")
        return redirect("/items/new")

    existing = Item.query.filter(func.lower(Item.name) == name.lower()).first()
    if existing:
        flash("That item already exists.", "error")
        return redirect("/items/new")

    item = Item(
        name=name,
        category=category,
        unit=unit,
        prep_type=prep_type,
        sales_mode=sales_mode,
        supplier_id=supplier_id,
        on_hand_count=on_hand_count,
        par_level=par_level,
        default_units_per_box=default_units_per_box,
    )

    db.session.add(item)
    db.session.flush()

    # Give every new item a default (fixed, 1:1) unit conversion so it's
    # immediately editable in Settings > Unit Conversion, same as existing
    # items got from the one-time migration seed.
    db.session.add(ItemUnitConfig(item_id=item.id, receiving_unit=unit, base_unit=unit, conversion_type="fixed", fixed_ratio=1.0))

    _save_item_custom_fields(item, category, request.form)
    _save_item_shelf_life(item, get_item_mode(item), request.form)

    audit_log(
        action="create",
        entity_type="Item",
        entity_id=item.id,
        message="Item created",
        details={
            "name": item.name,
            "category": item.category,
            "supplier_id": item.supplier_id,
        }
    )

    try:
        db.session.commit()
        flash("Item created.", "success")
        return redirect(f"/items/{item.id}")
    except Exception as e:
        db.session.rollback()
        print(f"Error creating item: {e}")
        import traceback
        traceback.print_exc()
        flash(f"Error creating item: {str(e)}", "error")
        return redirect("/items/new")


@app.get("/items/<int:item_id>/edit")
def item_edit(item_id: int):
    guard = require_inventory_edit()
    if guard:
        return guard

    item = Item.query.get_or_404(item_id)
    suppliers = Supplier.query.order_by(Supplier.name.asc()).all()
    categories, units = _item_form_options()
    cat_cfg = _get_cat_cfg(item.category)

    category_fields = _get_cat_fields(item.category)
    values_by_field_id = {v.category_field_id: v.value for v in
                          ItemFieldValue.query.filter_by(item_id=item.id).all()}
    field_values = {f.field_key: values_by_field_id.get(f.id) for f in category_fields}

    inv_mode = get_item_mode(item)
    shelf_life = {f"{sl.state_key}_{sl.location_key}": sl.days for sl in
                  ItemShelfLife.query.filter_by(item_id=item.id).all()}

    return render_template("item_form.html", item=item, suppliers=suppliers,
                           categories=categories, units=units, cat_cfg=cat_cfg,
                           category_fields=[f.to_dict() for f in category_fields],
                           field_values=field_values,
                           mode_states=[s.to_dict() for s in inv_mode.states] if inv_mode else [],
                           mode_locations=[l.to_dict() for l in inv_mode.locations] if inv_mode else [],
                           mode_obj=inv_mode,
                           shelf_life=shelf_life)


def _migrate_item_stock_on_mode_change(item: "Item", old_prep_type: str, new_prep_type: str) -> Optional[int]:
    """An item's on-hand number is computed completely differently depending
    on its Inventory Mode (a flat counter for Simple Count vs. summed lots for
    everything else). Switching modes with no migration makes stock silently
    look like it vanished. This carries the current total across as an
    opening lot (moving into lot-tracking — added directly to the session) or
    returns a summed count (moving into Simple Count — caller assigns it to
    on_hand_count, since that field gets set separately below).

    MUST be called before item.prep_type is reassigned to the new value —
    it relies on item.prep_type still reflecting old_prep_type to correctly
    read the item's current lot-based on-hand total."""
    if (old_prep_type or "").lower() == (new_prep_type or "").lower():
        return None

    old_mode = get_mode_by_slug(old_prep_type)
    new_mode = get_mode_by_slug(new_prep_type)
    old_is_simple = (old_prep_type or "").lower() == "items"
    new_is_simple = (new_prep_type or "").lower() == "items"
    old_is_lot = bool(old_mode) and old_mode.engine == "lot_tracking"
    new_is_lot = bool(new_mode) and new_mode.engine == "lot_tracking"

    if old_is_simple and new_is_lot:
        current = item.on_hand_count or 0
        if current <= 0:
            return None
        loc = new_mode.on_hand_location_key or (new_mode.locations[0].key if new_mode.locations else None)
        if not loc:
            return None
        max_lot = db.session.query(func.max(InventoryLot.lot_number)).filter(
            InventoryLot.item_id == item.id).scalar()
        next_lot_number = (max_lot + 1) if max_lot else 1

        if new_mode.on_hand_style == "box_quantity":
            upb = item.default_units_per_box or 1
            qty = (current / upb) if upb else current
            state = new_mode.states[0].key if new_mode.states else "raw"
            db.session.add(InventoryLot(
                item_id=item.id, lot_number=next_lot_number, quantity=qty,
                storage=loc, state=state, received_date=date.today(), is_consumed=False,
                lot_label="Opening balance (from Simple Count)",
            ))
        else:
            state = mode_sellable_state_key(new_mode) or (new_mode.states[0].key if new_mode.states else "prepped")
            db.session.add(InventoryLot(
                item_id=item.id, lot_number=next_lot_number, quantity=1, count_units=current,
                storage=loc, state=state, received_date=date.today(), is_consumed=False,
                lot_label="Opening balance (from Simple Count)",
            ))
        return None

    elif old_is_lot and new_is_simple:
        return _compute_on_hand_map([item]).get(item.id, 0)

    return None


@app.post("/items/<int:item_id>/edit")
def item_edit_post(item_id: int):
    guard = require_inventory_edit()
    if guard:
        return guard

    item = Item.query.get_or_404(item_id)
    before = {
        "name": item.name,
        "category": item.category,
        "prep_type": item.prep_type,
        "sales_mode": item.sales_mode,
        "supplier_id": item.supplier_id,
        "on_hand_count": item.on_hand_count,
        "par_level": item.par_level,
    }

    name = (request.form.get("name") or "").strip()
    category = (request.form.get("category") or "Food").strip()
    prep_type = (request.form.get("prep_type") or "generic").strip()
    sales_mode = (request.form.get("sales_mode") or "simple").strip()

    supplier_id_raw = (request.form.get("supplier_id") or "").strip()
    supplier_id = int(supplier_id_raw) if supplier_id_raw.isdigit() else None

    if not name:
        flash("Item name is required.", "error")
        return redirect(f"/items/{item.id}/edit")

    existing = Item.query.filter(func.lower(Item.name) == name.lower(), Item.id != item.id).first()
    if existing:
        flash("Another item already uses that name.", "error")
        return redirect(f"/items/{item.id}/edit")

    # Carry current stock across a mode change BEFORE prep_type is reassigned —
    # the migration needs item.prep_type to still be the OLD mode to read the
    # existing on-hand correctly. An unchecked checkbox submits nothing at all
    # (standard HTML behavior), so absence here correctly means "skip it".
    carried_on_hand = None
    if request.form.get("carry_over_stock") == "1":
        carried_on_hand = _migrate_item_stock_on_mode_change(item, item.prep_type, prep_type)

    item.name = name
    item.category = category
    item.prep_type = prep_type
    item.sales_mode = sales_mode
    item.supplier_id = supplier_id

    # NOTE: shelf life is no longer read from the legacy fixed columns — the
    # item form submits dynamic sl_<state>_<location> fields, saved to
    # ItemShelfLife via _save_item_shelf_life() below.
    #
    # NOTE: unit/multiplier/pack1-4 are no longer read here — that
    # configuration now lives in ItemUnitConfig/ItemPackUnit, edited
    # centrally in Settings > Unit Conversion (see
    # settings_save_unit_conversion()). The legacy columns are left untouched
    # (not nulled) for rollback safety. default_units_per_box (box/case size)
    # IS still read here, though — it's live and used everywhere box/case
    # math happens (on-hand totals, Receive Boxes prefill, order-by-the-case).

    # ✅ ITEMS SETTINGS
    cat_cfg_for_save = _get_cat_cfg(category)
    is_simple = prep_type.lower() == "items"
    track_bars_save = is_simple and cat_cfg_for_save.get("has_locations")
    track_cooler_save = is_simple and cat_cfg_for_save.get("has_cooler_stock")

    dupb_raw = (request.form.get("default_units_per_box") or "").strip()
    if dupb_raw:
        item.default_units_per_box = int(dupb_raw) if dupb_raw.isdigit() else item.default_units_per_box
    elif "default_units_per_box" in request.form:
        # Field was present but cleared — treat blank as "unset", not "keep old value"
        item.default_units_per_box = None

    if carried_on_hand is not None:
        # A lot_tracking -> Simple Count switch just carried the real total
        # over — that overrides whatever stale number was in the (now-hidden)
        # Current Stock field when the page was loaded under the old mode.
        item.on_hand_count = carried_on_hand
    elif not (track_bars_save or track_cooler_save):
        item.on_hand_count = to_int(request.form.get("on_hand_count"), 0)
    # else: on_hand is derived from backup stock and/or Main/Lower bar counts
    # (set on the Item Hub page) — don't let this form zero it out.
    item.par_level = to_int(request.form.get("par_level"), 0) or None

    _save_item_custom_fields(item, category, request.form)
    _save_item_shelf_life(item, get_item_mode(item), request.form)

    after = {
        "name": item.name,
        "category": item.category,
        "prep_type": item.prep_type,
        "sales_mode": item.sales_mode,
        "supplier_id": item.supplier_id,
        "on_hand_count": item.on_hand_count,
        "par_level": item.par_level,
    }

    audit_log(
        action="update",
        entity_type="Item",
        entity_id=item.id,
        message="Item updated",
        details={"before": before, "after": after}
    )

    try:
        db.session.commit()
        flash("Item updated.", "success")
        return redirect(f"/items/{item.id}")
    except Exception as e:
        db.session.rollback()
        print(f"Error updating item: {e}")
        import traceback
        traceback.print_exc()
        flash(f"Error saving item: {str(e)}", "error")
        return redirect(f"/items/{item.id}/edit")

@app.post("/items/<int:item_id>/delete")
def item_delete(item_id: int):
    guard = require_inventory_edit()
    if guard:
        return guard

    item = Item.query.get_or_404(item_id)
    name, category = item.name, item.category

    lots_count = InventoryLot.query.filter(InventoryLot.item_id == item.id).count()
    prep_count = PrepBatch.query.filter(PrepBatch.item_id == item.id).count()
    rec_count = ReconcileRecord.query.filter(ReconcileRecord.item_id == item.id).count()
    has_history = lots_count > 0 or prep_count > 0 or rec_count > 0

    # Deleting was previously silently BLOCKED whenever an item had any
    # receiving/prep/reconcile history — which by now is most real items —
    # with only a flash message as the explanation, easy to miss and easy to
    # read as "delete is broken." Now it cascade-deletes that history too
    # (same mechanism the admin bulk-delete already used), gated behind an
    # explicit confirmation on the frontend that says so.
    audit_log(
        action="delete",
        entity_type="Item",
        entity_id=item.id,
        message="Item deleted" + (" (with history)" if has_history else ""),
        details={"name": name, "category": category, "lots": lots_count, "preps": prep_count, "reconciles": rec_count}
    )

    try:
        _cascade_delete_item(item)
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        flash(f"Couldn't delete '{name}': {e}", "error")
        return redirect("/items")

    if has_history:
        flash(f"'{name}' deleted, along with its receiving/prep/reconcile history.", "success")
    else:
        flash("Item deleted.", "success")
    return redirect("/items")


def _cascade_delete_item(item):
    """
    Hard-delete an item and ALL associated data in dependency order:
      ReconcileConsumption → ReconcileRecord → PrepBatch
      → InventoryLot → Order → Item
    """
    # 1. ReconcileConsumption rows (FK to both ReconcileRecord and InventoryLot)
    lot_ids = [l.id for l in InventoryLot.query.filter_by(item_id=item.id).all()]
    rec_ids = [r.id for r in ReconcileRecord.query.filter_by(item_id=item.id).all()]
    if rec_ids:
        ReconcileConsumption.query.filter(
            ReconcileConsumption.rec_id.in_(rec_ids)
        ).delete(synchronize_session=False)
    if lot_ids:
        ReconcileConsumption.query.filter(
            ReconcileConsumption.lot_id.in_(lot_ids)
        ).delete(synchronize_session=False)

    # 2. ReconcileRecord
    ReconcileRecord.query.filter_by(item_id=item.id).delete(synchronize_session=False)

    # 3. PrepBatch
    PrepBatch.query.filter_by(item_id=item.id).delete(synchronize_session=False)

    # 4. InventoryLot
    InventoryLot.query.filter_by(item_id=item.id).delete(synchronize_session=False)

    # 5. Orders referencing this item
    Order.query.filter_by(item_id=item.id).delete(synchronize_session=False)

    # 6. The item itself
    db.session.delete(item)


@app.post("/items/bulk-delete")
def items_bulk_delete():
    guard = require_admin()
    if guard:
        return jsonify(error="Admin required"), 403

    data = request.get_json() or {}
    ids  = [int(i) for i in (data.get("ids") or []) if str(i).isdigit()]
    if not ids:
        return jsonify(error="No item IDs provided"), 400

    deleted, skipped = [], []
    try:
        for item_id in ids:
            item = Item.query.get(item_id)
            if not item:
                skipped.append({"id": item_id, "reason": "not found"})
                continue
            audit_log(action="delete", entity_type="Item", entity_id=item.id,
                      message="Admin bulk delete (with cascade)",
                      details={"name": item.name, "category": item.category})
            _cascade_delete_item(item)
            deleted.append(item_id)

        db.session.commit()
    except Exception as e:
        db.session.rollback()
        return jsonify(error=str(e)), 500

    return jsonify(success=True, deleted=deleted, skipped=skipped)


# ============================================================
# ITEM IMPORT (upload a spreadsheet, AI-classify + bulk-create, skip dupes)
# ============================================================
@app.get("/items/import")
def items_import_page():
    guard = require_inventory_edit()
    if guard:
        return guard
    ai_enabled = bool(os.environ.get("ANTHROPIC_API_KEY"))
    return render_template("items_import.html", ai_enabled=ai_enabled, result=None)


@app.post("/items/import")
def items_import_post():
    guard = require_inventory_edit()
    if guard:
        return guard

    ai_enabled = bool(os.environ.get("ANTHROPIC_API_KEY"))
    file = request.files.get("file")
    if not file or not file.filename:
        flash("Choose a file to upload.", "error")
        return redirect("/items/import")

    filename = file.filename.lower()
    if not (filename.endswith(".xlsx") or filename.endswith(".xls") or filename.endswith(".csv") or filename.endswith(".pdf")):
        flash("Please upload a .xlsx, .xls, .csv, or .pdf file.", "error")
        return redirect("/items/import")

    try:
        rows = _parse_inventory_file(file)
    except Exception as e:
        flash(f"Could not read that file: {e}", "error")
        return redirect("/items/import")

    if not rows:
        flash("No item rows were found in that file.", "error")
        return redirect("/items/import")

    existing_items_by_name = {i.name.lower(): i for i in Item.query.all()}
    existing_categories, existing_units = _item_form_options()

    to_create = [r for r in rows if r["name"].lower() not in existing_items_by_name]
    existing_rows = [r for r in rows if r["name"].lower() in existing_items_by_name]

    categories_by_name = _classify_item_categories([r["name"] for r in to_create], existing_categories) if to_create else {}

    created = []
    par_updated = []
    orders_created = []
    known_categories = set(existing_categories)

    def _queue_order(item_id: int, item_name: str, qty: int):
        """Upsert a pending Order for this item, same rule save_order() uses:
        one pending order per item, so re-importing the same sheet twice
        just updates the quantity instead of piling up duplicate orders."""
        existing_order = Order.query.filter_by(item_id=item_id, status="pending").first()
        if existing_order:
            existing_order.quantity = qty
            existing_order.order_date = date.today()
        else:
            db.session.add(Order(item_id=item_id, quantity=qty, order_date=date.today(), status="pending"))
        orders_created.append({"name": item_name, "quantity": qty})

    for r in to_create:
        name = r["name"]
        category = categories_by_name.get(name, "Food")
        unit = r["unit_hint"] or "each"

        # Auto-expand the category/unit lists so anything new (an AI-proposed
        # category, or a unit token straight from the sheet's Count column)
        # shows up in Settings/dropdowns immediately instead of erroring.
        if category not in known_categories:
            max_order = db.session.query(db.func.max(ItemSetting.display_order)).filter_by(setting_type="category").scalar() or 0
            db.session.add(ItemSetting(setting_type="category", value=category, display_order=max_order + 1))
            known_categories.add(category)
        if unit not in existing_units:
            max_order = db.session.query(db.func.max(ItemSetting.display_order)).filter_by(setting_type="unit").scalar() or 0
            db.session.add(ItemSetting(setting_type="unit", value=unit, display_order=max_order + 1))
            existing_units.append(unit)

        item = Item(
            name=name, category=category, unit=unit, prep_type="items", sales_mode="simple",
            on_hand_count=r["on_hand"] or 0, par_level=r["par"],
        )
        db.session.add(item)
        db.session.flush()
        db.session.add(ItemUnitConfig(item_id=item.id, receiving_unit=unit, base_unit=unit, conversion_type="fixed", fixed_ratio=1.0))
        created.append({"name": name, "category": category, "unit": unit, "par": r["par"], "on_hand": r["on_hand"] or 0})

        if r["order_qty"]:
            _queue_order(item.id, name, r["order_qty"])

    # Existing items: never touch name/category/unit/prep_type — only bring
    # in the Par value (this sheet IS the par list) and queue an order if
    # the sheet has one, exactly like the user's normal ordering workflow.
    for r in existing_rows:
        item = existing_items_by_name[r["name"].lower()]
        if r["par"] is not None and item.par_level != r["par"]:
            item.par_level = r["par"]
            par_updated.append({"name": item.name, "par": r["par"]})
        if r["order_qty"]:
            _queue_order(item.id, item.name, r["order_qty"])

    skipped = [r["name"] for r in existing_rows]

    audit_log(
        action="create",
        entity_type="Item",
        entity_id=None,
        message=f"Bulk import from {file.filename}",
        details={
            "created_count": len(created), "skipped_count": len(skipped),
            "par_updated_count": len(par_updated), "orders_created_count": len(orders_created),
            "created": created, "skipped": skipped, "par_updated": par_updated, "orders_created": orders_created,
        },
    )

    db.session.commit()

    result = {
        "created": created, "skipped": skipped, "par_updated": par_updated,
        "orders_created": orders_created, "filename": file.filename,
    }
    flash(
        f"Imported {len(created)} new item(s), skipped {len(skipped)} existing, "
        f"updated par for {len(par_updated)}, queued {len(orders_created)} order(s).",
        "success",
    )
    return render_template("items_import.html", ai_enabled=ai_enabled, result=result)


# ============================================================
# PRODUCT MIX REPORTS
# ============================================================
def _product_mix_owner():
    return "break-glass" if session.get("break_glass_admin") else f"user:{session.get('user_id')}"


def _product_mix_token():
    if "product_mix_token" not in session:
        session["product_mix_token"] = secrets.token_urlsafe(32)
    return session["product_mix_token"]


def _check_product_mix_token():
    token = request.form.get("token", "")
    if not secrets.compare_digest(session.get("product_mix_token", ""), token) or not token:
        abort(400, "Invalid form token. Reload the page and try again.")


def _product_mix_rows(report):
    return parse_product_mix(base64.b64decode(report.archive, validate=True))


@app.get("/product-mix")
def product_mix_index():
    guard = require_inventory_edit()
    if guard:
        return guard
    reports = ProductMixReport.query.filter_by(status="imported").order_by(ProductMixReport.id.desc()).all()
    products = ProductMixProduct.query.order_by(ProductMixProduct.name).all()
    return render_template("product_mix.html", reports=reports, products=products, token=_product_mix_token())


@app.post("/product-mix/upload")
def product_mix_upload():
    guard = require_inventory_edit()
    if guard:
        return guard
    _check_product_mix_token()
    upload = request.files.get("file")
    if not upload or not upload.filename or not upload.filename.lower().endswith(".zip"):
        flash("Choose a product mix ZIP file.", "error")
        return redirect("/product-mix")
    raw = upload.stream.read(MAX_ARCHIVE_BYTES + 1)
    try:
        parse_product_mix(raw)
    except (ValueError, csv.Error, OSError, EOFError, NotImplementedError, zlib.error) as exc:
        flash(f"Could not read the report: {exc}", "error")
        return redirect("/product-mix")
    digest = hashlib.sha256(raw).hexdigest()
    existing = ProductMixReport.query.filter_by(digest=digest).first()
    if existing:
        if existing.status == "imported":
            flash("This exact report has already been imported.", "error")
            return redirect(url_for("product_mix_detail", report_id=existing.id))
        if existing.owner != _product_mix_owner():
            flash("This report is already awaiting review by another user.", "error")
            return redirect("/product-mix")
        return redirect(url_for("product_mix_review", report_id=existing.id))
    report = ProductMixReport(
        filename=os.path.basename(upload.filename.replace("\\", "/"))[:255],
        digest=digest, archive=base64.b64encode(raw).decode("ascii"),
        owner=_product_mix_owner(),
    )
    db.session.add(report)
    db.session.commit()
    return redirect(url_for("product_mix_review", report_id=report.id))


def _product_mix_review_page(report, rows, selected=None):
    items = Item.query.order_by(Item.name).all()
    beers = Beer.query.order_by(Beer.name).all()
    products = {p.source_key: p for p in ProductMixProduct.query.all()}
    item_names = {}
    beer_names = {}
    for item in items:
        item_names.setdefault(item.name.casefold(), []).append(item.id)
    for beer in beers:
        beer_names.setdefault(beer.name.casefold(), []).append(beer.id)
    for index, row in enumerate(rows):
        product = products.get(row["guid"])
        if selected is not None:
            row["selection"] = selected.get(str(index), "none")
        elif product and product.item_id and product.item:
            row["selection"] = f"item:{product.item_id}"
        elif product and product.beer_id and product.beer:
            row["selection"] = f"beer:{product.beer_id}"
        elif row["open_item"]:
            row["selection"] = "none"
        elif len(beer_names.get(row["name"].casefold(), [])) > 1 or len(item_names.get(row["name"].casefold(), [])) > 1:
            row["selection"] = "none"
        elif beer_names.get(row["name"].casefold()) and item_names.get(row["name"].casefold()):
            row["selection"] = "none"
        elif len(beer_names.get(row["name"].casefold(), [])) == 1:
            row["selection"] = f"beer:{beer_names[row['name'].casefold()][0]}"
        elif len(item_names.get(row["name"].casefold(), [])) == 1:
            row["selection"] = f"item:{item_names[row['name'].casefold()][0]}"
        elif row["category"].lower().startswith("draft beer"):
            row["selection"] = "new-beer"
        else:
            row["selection"] = "new-item"
    return render_template("product_mix_review.html", report=report, rows=rows,
                           items=items, beers=beers, token=_product_mix_token())


@app.get("/product-mix/<int:report_id>/review")
def product_mix_review(report_id):
    guard = require_inventory_edit()
    if guard:
        return guard
    report = ProductMixReport.query.get_or_404(report_id)
    if report.status != "pending" or report.owner != _product_mix_owner():
        abort(404)
    return _product_mix_review_page(report, _product_mix_rows(report))


@app.post("/product-mix/<int:report_id>/confirm")
def product_mix_confirm(report_id):
    guard = require_inventory_edit()
    if guard:
        return guard
    _check_product_mix_token()
    report = ProductMixReport.query.get_or_404(report_id)
    if report.status != "pending" or report.owner != _product_mix_owner():
        abort(404)
    rows = _product_mix_rows(report)
    selected = {str(i): request.form.get(f"selection_{i}", "") for i in range(len(rows))}
    items = {item.id: item for item in Item.query.all()}
    beers = {beer.id: beer for beer in Beer.query.all()}
    beer_prices = {}
    for index, row in enumerate(rows):
        choice = selected[str(index)]
        if choice in ("none", "new-item", "new-beer"):
            continue
        kind, separator, identifier = choice.partition(":")
        if not separator or not identifier.isdecimal() or kind not in ("item", "beer"):
            flash("A product has an invalid inventory selection.", "error")
            return _product_mix_review_page(report, rows, selected), 400
        target_id = int(identifier)
        if target_id not in (items if kind == "item" else beers):
            flash("An inventory selection no longer exists. Review the report again.", "error")
            return _product_mix_review_page(report, rows, selected), 400
        if kind == "beer" and row["price"] is not None:
            if target_id in beer_prices and Decimal(beer_prices[target_id]) != Decimal(row["price"]):
                flash("A beer was selected for products with different prices. Choose one price source.", "error")
                return _product_mix_review_page(report, rows, selected), 400
            beer_prices[target_id] = row["price"]

    claimed = ProductMixReport.query.filter_by(
        id=report.id, status="pending", owner=_product_mix_owner()
    ).update({"status": "importing"}, synchronize_session=False)
    if not claimed:
        db.session.rollback()
        flash("This report has already been processed.", "error")
        return redirect("/product-mix")
    products = {p.source_key: p for p in ProductMixProduct.query.all()}
    categories = {c.value for c in ItemSetting.query.filter_by(setting_type="category").all()}
    max_order = db.session.query(db.func.max(ItemSetting.display_order)).filter_by(setting_type="category").scalar() or 0
    for index, row in enumerate(rows):
        product = products.get(row["guid"])
        if product is None:
            product = ProductMixProduct(source_key=row["guid"], name=row["name"], category=row["category"])
            db.session.add(product)
            products[row["guid"]] = product
        product.name = row["name"]
        product.category = row["category"]
        if row["price"] is not None:
            product.selling_price = row["price"]
        if row["item_cogs"] is not None:
            product.item_cogs = row["item_cogs"]
        choice = selected[str(index)]
        if choice == "none":
            continue
        if choice == "new-item":
            category = row["category"] or "Uncategorized"
            if category not in categories:
                max_order += 1
                db.session.add(ItemSetting(setting_type="category", value=category, display_order=max_order))
                categories.add(category)
            item = Item(name=row["name"], category=category, unit="each", prep_type="items",
                        sales_mode="simple", on_hand_count=0)
            db.session.add(item)
            db.session.flush()
            db.session.add(ItemUnitConfig(item_id=item.id, receiving_unit="each", base_unit="each",
                                          conversion_type="fixed", fixed_ratio=1.0))
            product.item_id, product.beer_id = item.id, None
        elif choice == "new-beer":
            beer = Beer(name=row["name"], on_hand_kegs=0)
            db.session.add(beer)
            db.session.flush()
            product.item_id, product.beer_id = None, beer.id
            if row["price"] is not None:
                beer.price = float(row["price"])
        elif choice.startswith("item:"):
            product.item_id, product.beer_id = int(choice[5:]), None
        elif choice.startswith("beer:"):
            beer = beers[int(choice[5:])]
            product.item_id, product.beer_id = None, beer.id
            if row["price"] is not None:
                beer.price = float(row["price"])
    report.status = "imported"
    report.imported_at = datetime.utcnow()
    audit_log(action="create", entity_type="ProductMixReport", entity_id=report.id,
              message=f"Imported product mix: {report.filename}", details={"products": len(rows)})
    db.session.commit()
    flash(f"Imported {len(rows)} products. Inventory quantities were not taken from sales.", "success")
    return redirect(url_for("product_mix_detail", report_id=report.id))


@app.get("/product-mix/<int:report_id>")
def product_mix_detail(report_id):
    guard = require_inventory_edit()
    if guard:
        return guard
    report = ProductMixReport.query.filter_by(id=report_id, status="imported").first_or_404()
    with zipfile.ZipFile(io.BytesIO(base64.b64decode(report.archive, validate=True))) as archive:
        sections = [entry.filename for entry in archive.infolist()
                    if not entry.is_dir() and entry.filename.lower().endswith(".csv")]
    return render_template("product_mix_detail.html", report=report, rows=_product_mix_rows(report), sections=sections)


@app.get("/product-mix/<int:report_id>/section/<int:section>")
def product_mix_section(report_id, section):
    guard = require_inventory_edit()
    if guard:
        return guard
    report = ProductMixReport.query.filter_by(id=report_id, status="imported").first_or_404()
    with zipfile.ZipFile(io.BytesIO(base64.b64decode(report.archive, validate=True))) as archive:
        sections = [entry for entry in archive.infolist()
                    if not entry.is_dir() and entry.filename.lower().endswith(".csv")]
        if section >= len(sections):
            abort(404)
        entry = sections[section]
        try:
            data = archive.read(entry).decode("utf-8-sig")
            rows = list(csv.reader(io.StringIO(data, newline="")))
        except (UnicodeDecodeError, csv.Error, RuntimeError, zipfile.BadZipFile,
                OSError, EOFError, NotImplementedError, zlib.error) as exc:
            flash(f"Could not read report section: {exc}", "error")
            return redirect(url_for("product_mix_detail", report_id=report.id))
    page = request.args.get("page", 1, type=int)
    if page is None or page < 1:
        abort(400)
    headers = rows[0] if rows else []
    data_rows = rows[1:]
    pages = max(1, (len(data_rows) + 99) // 100)
    if page > pages:
        abort(404)
    return render_template("product_mix_section.html", report=report, name=entry.filename,
                           headers=headers, rows=data_rows[(page - 1) * 100:page * 100],
                           page=page, pages=pages, section=section)


@app.get("/product-mix/<int:report_id>/download")
def product_mix_download(report_id):
    guard = require_inventory_edit()
    if guard:
        return guard
    report = ProductMixReport.query.filter_by(id=report_id, status="imported").first_or_404()
    return send_file(io.BytesIO(base64.b64decode(report.archive, validate=True)), mimetype="application/zip",
                     as_attachment=True, download_name=report.filename)


# ============================================================
# ITEM HUB
# ============================================================
# ============================================================
# ITEM HUB (adds LIVE inventory counters)
# ============================================================
# ============================================================
# ITEM HUB
# ============================================================
@app.get("/items/<int:item_id>")
def item_hub(item_id: int):
    guard = require_view_access()
    if guard:
        return guard

    item = Item.query.get_or_404(item_id)
    inv_mode = get_item_mode(item)
    on_hand_loc = (inv_mode.on_hand_location_key if inv_mode and inv_mode.on_hand_location_key else None) or "cooler"
    sellable_state = mode_sellable_state_key(inv_mode) or "prepped"

    # ✅ Get all non-consumed lots for calculations
    all_lots = (
        InventoryLot.query
        .filter(
            InventoryLot.item_id == item.id,
            InventoryLot.is_consumed == False
        )
        .all()
    )

    # ✅ Calculate totals by storage location (dynamic per the item's mode locations)
    loc_keys = mode_location_keys(inv_mode) or ["freezer", "cooler", "out"]
    totals = {}
    for lk in loc_keys:
        totals[f"{lk}_boxes"] = 0
        totals[f"{lk}_units"] = 0

    units_per_box = int(item.default_units_per_box or 1)

    for lot in all_lots:
        # Use actual quantity without rounding (preserves fractional boxes = fractional units)
        lot_quantity = lot.quantity or 1.0

        # For display: box_count for box totals
        box_count = int(round(lot_quantity))
        if box_count < 1:
            box_count = 1

        # For units: calculate from actual quantity (don't round quantity first)
        lot_units = int(round(lot_quantity * units_per_box))

        loc = lot.storage if lot.storage in loc_keys else (loc_keys[-1] if loc_keys else "out")
        totals[f"{loc}_boxes"] = totals.get(f"{loc}_boxes", 0) + box_count
        totals[f"{loc}_units"] = totals.get(f"{loc}_units", 0) + lot_units

    # Manual per-location overrides stand in for the lot-derived unit count
    # for that location (the box count is left alone — it stops meaning
    # anything once a location is overridden; the template shows "manual"
    # instead of a box count in that case).
    location_overrides = _get_location_overrides(item)
    for lk, val in location_overrides.items():
        if lk in loc_keys:
            totals[f"{lk}_units"] = val

    cooler_boxes_available = totals.get(f"{on_hand_loc}_boxes", 0)
    cooler_units_available = totals.get(f"{on_hand_loc}_units", 0)

    # ✅ Units available = total sellable-state units not consumed (what you can sell from)
    prepped_units_available = (
        db.session.query(func.coalesce(func.sum(InventoryLot.count_units), 0))
        .filter(
            InventoryLot.item_id == item.id,
            InventoryLot.state == sellable_state,
            InventoryLot.storage == on_hand_loc,
            InventoryLot.is_consumed == False
        )
        .scalar()
    )
    try:
        prepped_units_available = int(prepped_units_available or 0)
    except Exception:
        prepped_units_available = 0

    # ✅ Expiring soon = on-hand-location lots (any state) that have an expiration date within next 2 days
    #    (and not consumed)
    cooler_lots = (
        InventoryLot.query
        .filter(
            InventoryLot.item_id == item.id,
            InventoryLot.storage == on_hand_loc,
            InventoryLot.is_consumed == False
        )
        .order_by(InventoryLot.received_date.asc(), InventoryLot.id.asc())
        .all()
    )

    expiring_soon = []
    for lot in cooler_lots:
        exp = compute_lot_expiration(item, lot)
        left = days_left(exp)
        if exp and left is not None and 0 <= left <= 4:
            expiring_soon.append({
                "lot": lot,
                "expires_on": exp,
                "days_left": left,
                "units": int(lot.count_units or 0)
            })

    # Sort by soonest expiration first, then limit list for display
    expiring_soon = sorted(expiring_soon, key=lambda r: (r["days_left"], r["lot"].id))[:8]
    expiring_soon_count = len(expiring_soon)

    cat_cfg = _get_cat_cfg(item.category)
    custom_fields = _get_item_custom_fields(item)
    current_on_hand = _compute_on_hand_map([item]).get(item.id, 0)

    return render_template(
        "item_hub.html",
        item=item,
        cat_cfg=cat_cfg,
        custom_fields=custom_fields,
        prepped_units_available=prepped_units_available,
        cooler_boxes_available=cooler_boxes_available,
        cooler_units_available=cooler_units_available,
        current_on_hand=current_on_hand,
        totals=totals,
        location_overrides=location_overrides,
        expiring_soon=expiring_soon,
        expiring_soon_count=expiring_soon_count,
        mode_obj=inv_mode,
        locations=[l.to_dict() for l in inv_mode.locations] if inv_mode else [],
    )


# ============================================================
# ITEMS STOCK ADJUSTMENT (for "items" prep type)
# ============================================================
@app.post("/items/<int:item_id>/adjust-stock")
def adjust_item_stock(item_id: int):
    guard = require_inventory_edit()
    if guard:
        return guard

    item = Item.query.get_or_404(item_id)

    # Check if this is an "items" prep type
    if (item.prep_type or "").lower() != "items":
        flash("Stock adjustment only available for 'items' prep type.", "error")
        return redirect(f"/items/{item_id}")

    # Categories tracking bars and/or cooler stock derive on_hand_count from
    # those pools — adjust those instead.
    cat_cfg = _get_cat_cfg(item.category)
    if cat_cfg.get("has_locations") or cat_cfg.get("has_cooler_stock"):
        flash("This item tracks backup stock and/or bar counts separately — adjust those below instead.", "error")
        return redirect(f"/items/{item_id}")

    notes = (request.form.get("notes") or "").strip() or None

    old_count = item.on_hand_count or 0
    new_count = max(0, to_int(request.form.get("new_count"), old_count))
    adjustment = new_count - old_count
    item.on_hand_count = new_count
    
    audit_log(
        action="stock_adjust",
        entity_type="Item",
        entity_id=item.id,
        message=f"Stock adjusted for {item.name}",
        details={
            "item_id": item.id,
            "old_count": old_count,
            "adjustment": adjustment,
            "new_count": new_count,
            "notes": notes,
        }
    )
    
    db.session.commit()
    flash(f"Stock updated: {old_count} → {new_count}", "success")
    return redirect(f"/items/{item_id}")


# ============================================================
# ADMIN BACKUP
# ============================================================
@app.route("/admin/backup/download", methods=["POST"])
def admin_backup_download():
    guard = require_admin()
    if guard:
        return guard

    payload = _export_db_to_dict()
    raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")

    stamp = local_now().strftime("%Y-%m-%d_%H-%M-%S")
    filename = f"inventory_backup_{stamp}.json"

    bio = BytesIO(raw)
    bio.seek(0)
    return send_file(
        bio,
        mimetype="application/json",
        as_attachment=True,
        download_name=filename
    )

@app.route("/admin/backup/import", methods=["POST"])
def admin_backup_import():
    guard = require_admin()
    if guard:
        return guard

    f = request.files.get("backup_file")
    if not f or not f.filename:
        flash("No backup file selected.", "error")
        return redirect(request.referrer or url_for("home"))

    try:
        payload = json.loads(f.read().decode("utf-8"))
        _import_db_from_dict(payload)
        db.session.commit()
        flash("Import completed successfully.", "success")
    except Exception as e:
        db.session.rollback()
        flash(f"Import failed: {str(e)}", "error")

    return redirect(request.referrer or url_for("home"))

# ============================================================
# SUPPLIERS
# ============================================================
# ============================================================
# SUPPLIERS ROUTES
# ============================================================
@app.get("/suppliers")
def suppliers():
    guard = require_view_access()
    if guard:
        return guard

    q = (request.args.get("q") or "").strip()
    query = Supplier.query
    if q:
        query = query.filter(Supplier.name.ilike(f"%{q}%"))
    suppliers = query.order_by(Supplier.name.asc()).all()
    return render_template("suppliers.html", suppliers=suppliers, q=q)

@app.get("/suppliers/new")
def supplier_new():
    guard = require_inventory_edit()
    if guard:
        return guard
    return render_template("supplier_form.html", supplier=None)

@app.post("/suppliers/new")
def supplier_new_post():
    guard = require_inventory_edit()
    if guard:
        return guard

    name = (request.form.get("name") or "").strip()
    contact_name = (request.form.get("contact_name") or "").strip() or None
    phone = (request.form.get("phone") or "").strip() or None
    email = (request.form.get("email") or "").strip() or None
    notes = (request.form.get("notes") or "").strip() or None

    if not name:
        flash("Supplier name is required.", "error")
        return redirect("/suppliers/new")

    existing = Supplier.query.filter(func.lower(Supplier.name) == name.lower()).first()
    if existing:
        flash("That supplier already exists.", "error")
        return redirect("/suppliers/new")

    s = Supplier(name=name, contact_name=contact_name, phone=phone, email=email, notes=notes)
    db.session.add(s)
    db.session.flush()

    audit_log(
        action="create",
        entity_type="Supplier",
        entity_id=s.id,
        message="Supplier created",
        details={"name": s.name, "contact_name": s.contact_name, "phone": s.phone, "email": s.email}
    )

    db.session.commit()
    flash("Supplier added.", "success")
    return redirect("/suppliers")

@app.get("/suppliers/<int:supplier_id>/edit")
def supplier_edit(supplier_id: int):
    guard = require_inventory_edit()
    if guard:
        return guard
    supplier = Supplier.query.get_or_404(supplier_id)
    return render_template("supplier_form.html", supplier=supplier)

@app.post("/suppliers/<int:supplier_id>/edit")
def supplier_edit_post(supplier_id: int):
    guard = require_inventory_edit()
    if guard:
        return guard

    supplier = Supplier.query.get_or_404(supplier_id)
    before = {"name": supplier.name, "contact_name": supplier.contact_name, "phone": supplier.phone, "email": supplier.email, "notes": supplier.notes}

    name = (request.form.get("name") or "").strip()
    contact_name = (request.form.get("contact_name") or "").strip() or None
    phone = (request.form.get("phone") or "").strip() or None
    email = (request.form.get("email") or "").strip() or None
    notes = (request.form.get("notes") or "").strip() or None

    if not name:
        flash("Supplier name is required.", "error")
        return redirect(f"/suppliers/{supplier.id}/edit")

    existing = Supplier.query.filter(func.lower(Supplier.name) == name.lower(), Supplier.id != supplier.id).first()
    if existing:
        flash("Another supplier already uses that name.", "error")
        return redirect(f"/suppliers/{supplier.id}/edit")

    supplier.name = name
    supplier.contact_name = contact_name
    supplier.phone = phone
    supplier.email = email
    supplier.notes = notes

    after = {"name": supplier.name, "contact_name": supplier.contact_name, "phone": supplier.phone, "email": supplier.email, "notes": supplier.notes}

    audit_log(
        action="update",
        entity_type="Supplier",
        entity_id=supplier.id,
        message="Supplier updated",
        details={"before": before, "after": after}
    )

    db.session.commit()
    flash("Supplier updated.", "success")
    return redirect("/suppliers")

@app.post("/suppliers/<int:supplier_id>/delete")
def supplier_delete(supplier_id: int):
    guard = require_inventory_edit()
    if guard:
        return guard

    supplier = Supplier.query.get_or_404(supplier_id)
    linked_count = Item.query.filter(Item.supplier_id == supplier.id).count()
    if linked_count > 0:
        flash(f"Can't delete. {linked_count} item(s) are linked to this supplier.", "error")
        return redirect("/suppliers")

    audit_log(
        action="delete",
        entity_type="Supplier",
        entity_id=supplier.id,
        message="Supplier deleted",
        details={"name": supplier.name}
    )

    db.session.delete(supplier)
    db.session.commit()
    flash("Supplier deleted.", "success")
    return redirect("/suppliers")


# ============================================================
# USERS
# ============================================================
# ============================================================
# USERS ROUTES
# ============================================================
@app.get("/users")
def users_page():
    guard = require_admin()
    if guard:
        return guard
    users = User.query.order_by(User.created_at.desc(), User.id.desc()).all()
    roles = Role.query.order_by(Role.name).all()
    return render_template("users.html", users=users, roles=roles)

@app.get("/users/new")
def users_new():
    guard = require_admin()
    if guard:
        return guard
    roles = Role.query.order_by(Role.name).all()
    return render_template("user_form.html", user=None, roles=roles)

@app.get("/users/<int:user_id>/edit")
def users_edit(user_id: int):
    guard = require_admin()
    if guard:
        return guard
    user = User.query.get_or_404(user_id)
    roles = Role.query.order_by(Role.name).all()
    return render_template("user_form.html", user=user, roles=roles)

@app.post("/users/create")
def users_create():
    guard = require_admin()
    if guard:
        return guard

    username = (request.form.get("username") or "").strip()
    first_name = (request.form.get("first_name") or "").strip() or None
    last_name = (request.form.get("last_name") or "").strip() or None
    role_id_str = (request.form.get("role_id") or "").strip()
    password = (request.form.get("password") or "").strip()

    if not username:
        flash("Username is required.", "error")
        return redirect("/users")

    if not password or len(password) < 6:
        flash("Password must be at least 6 characters.", "error")
        return redirect("/users")

    if not role_id_str:
        flash("Role is required.", "error")
        return redirect("/users")

    # Validate and get role_id
    try:
        role_id = int(role_id_str)
        role = Role.query.get(role_id)
        if not role:
            flash("Invalid role selected.", "error")
            return redirect("/users")
    except (ValueError, TypeError):
        flash("Invalid role selected.", "error")
        return redirect("/users")

    exists = User.query.filter(func.lower(User.username) == username.lower()).first()
    if exists:
        flash("That username already exists.", "error")
        return redirect("/users")

    u = User(
        username=username,
        first_name=first_name,
        last_name=last_name,
        role_id=role_id,
        role="",  # Don't set role field anymore
        is_active=True,
        password_hash=generate_password_hash(password),
    )
    db.session.add(u)
    db.session.flush()

    audit_log(
        action="create",
        entity_type="User",
        entity_id=u.id,
        message="User created",
        details={"username": u.username, "role": role.name}
    )

    db.session.commit()
    flash(f"User '{username}' created with role '{role.name}'.", "success")
    return redirect("/users")

@app.post("/users/<int:user_id>/edit")
def users_edit_post(user_id: int):
    guard = require_admin()
    if guard:
        return guard

    user = User.query.get_or_404(user_id)
    
    first_name = (request.form.get("first_name") or "").strip() or None
    last_name = (request.form.get("last_name") or "").strip() or None
    role_id_str = (request.form.get("role_id") or "").strip()
    password = (request.form.get("password") or "").strip()

    if not role_id_str:
        flash("Role is required.", "error")
        return redirect(f"/users/{user_id}/edit")

    # Validate and get role_id
    try:
        role_id = int(role_id_str)
        role = Role.query.get(role_id)
        if not role:
            flash("Invalid role selected.", "error")
            return redirect(f"/users/{user_id}/edit")
    except (ValueError, TypeError):
        flash("Invalid role selected.", "error")
        return redirect(f"/users/{user_id}/edit")

    user.first_name = first_name
    user.last_name = last_name
    user.role_id = role_id

    if password:
        if len(password) < 6:
            flash("Password must be at least 6 characters.", "error")
            return redirect(f"/users/{user_id}/edit")
        user.password_hash = generate_password_hash(password)

    db.session.commit()
    
    audit_log(
        action="update",
        entity_type="User",
        entity_id=user_id,
        message="User updated",
        details={"username": user.username, "role": role.name}
    )

    flash(f"User '{user.username}' updated.", "success")
    return redirect("/users")

@app.post("/users/<int:user_id>/toggle_active")
def users_toggle_active(user_id: int):
    guard = require_admin()
    if guard:
        return guard

    if session.get("break_glass_admin") is not True and session.get("user_id") == user_id:
        flash("You can't deactivate your own account.", "error")
        return redirect("/users")

    u = User.query.get_or_404(user_id)
    before = bool(u.is_active)
    u.is_active = not bool(u.is_active)

    audit_log(
        action="update",
        entity_type="User",
        entity_id=u.id,
        message="User active toggled",
        details={"username": u.username, "before": before, "after": bool(u.is_active)}
    )

    db.session.commit()
    flash("User status updated.", "success")
    return redirect("/users")

@app.post("/users/<int:user_id>/reset_password")
def users_reset_password(user_id: int):
    guard = require_admin()
    if guard:
        return guard

    new_pw = (request.form.get("new_password") or "").strip()
    if not new_pw or len(new_pw) < 6:
        flash("New password must be at least 6 characters.", "error")
        return redirect("/users")

    u = User.query.get_or_404(user_id)
    u.password_hash = generate_password_hash(new_pw)

    audit_log(
        action="update",
        entity_type="User",
        entity_id=u.id,
        message="Password reset",
        details={"username": u.username}
    )

    db.session.commit()
    flash("Password reset.", "success")
    return redirect("/users")

@app.post("/users/<int:user_id>/delete")
def users_delete(user_id: int):
    guard = require_admin()
    if guard:
        return guard

    if session.get("break_glass_admin") is not True and session.get("user_id") == user_id:
        flash("You can't delete your own account.", "error")
        return redirect("/users")

    u = User.query.get_or_404(user_id)

    audit_log(
        action="delete",
        entity_type="User",
        entity_id=u.id,
        message="User deleted",
        details={"username": u.username}
    )

    db.session.delete(u)
    db.session.commit()
    flash("User deleted.", "success")
    return redirect("/users")


# ============================================================
# MOVE BOXES
# ============================================================
# ============================================================
# MOVE BOXES
# ============================================================
@app.get("/items/<int:item_id>/move_boxes")
def item_move_boxes(item_id: int):
    guard = require_inventory_edit()
    if guard:
        return guard

    item = Item.query.get_or_404(item_id)
    inv_mode = get_item_mode(item)
    location_keys = mode_location_keys(inv_mode)

    from_loc = norm_storage(request.args.get("from"), item)

    rows = (
        InventoryLot.query
        .filter(
            InventoryLot.item_id == item.id,
            InventoryLot.storage == from_loc,
            InventoryLot.is_consumed == False
        )
        .order_by(
            InventoryLot.received_date.asc(),
            InventoryLot.lot_number.asc().nulls_last(),
            InventoryLot.id.asc()
        )
        .all()
    )

    view_rows = []
    for lot in rows:
        exp = compute_lot_expiration(item, lot)
        left = days_left(exp)
        view_rows.append({"lot": lot, "expires_on": exp, "days_left": left})

    # Smart default: suggest the first other location in the mode's list.
    other_locs = [k for k in location_keys if k != from_loc]
    default_to = other_locs[0] if other_locs else from_loc

    return render_template(
        "move_boxes.html",
        item=item,
        from_loc=from_loc,
        rows=view_rows,
        default_to=default_to,
        locations=[l.to_dict() for l in inv_mode.locations] if inv_mode else []
    )

@app.post("/items/<int:item_id>/move_boxes")
def item_move_boxes_post(item_id: int):
    guard = require_inventory_edit()
    if guard:
        return guard

    item = Item.query.get_or_404(item_id)

    from_loc = norm_storage(request.form.get("from_loc"), item)
    to_loc = norm_storage(request.form.get("to_loc"), item)
    if to_loc == from_loc:
        flash("Destination location must be different.", "error")
        return redirect(f"/items/{item.id}/move_boxes?from={from_loc}")

    mode = (request.form.get("mode") or "first_n").strip().lower()
    if mode not in {"first_n", "selected"}:
        mode = "first_n"

    fifo_lots = (
        InventoryLot.query
        .filter(
            InventoryLot.item_id == item.id,
            InventoryLot.storage == from_loc,
            InventoryLot.is_consumed == False
        )
        .order_by(
            InventoryLot.received_date.asc(),
            InventoryLot.lot_number.asc().nulls_last(),
            InventoryLot.id.asc()
        )
        .all()
    )

    moved_ids: list[int] = []
    moved = 0

    if mode == "first_n":
        n = to_int(request.form.get("first_n"), 0)
        if n <= 0:
            flash("Enter how many boxes to move.", "error")
            return redirect(f"/items/{item.id}/move_boxes?from={from_loc}")

        to_move = fifo_lots[:n]
        if not to_move:
            flash("No boxes available to move.", "error")
            return redirect(f"/items/{item.id}/move_boxes?from={from_loc}")

        for lot in to_move:
            lot.storage = to_loc
            moved += 1
            moved_ids.append(lot.id)

    else:
        selected_ids_int = unique_ints(request.form.getlist("lot_ids"))
        if not selected_ids_int:
            flash("Select at least one box to move.", "error")
            return redirect(f"/items/{item.id}/move_boxes?from={from_loc}")

        selected_lots = (
            InventoryLot.query
            .filter(
                InventoryLot.item_id == item.id,
                InventoryLot.storage == from_loc,
                InventoryLot.is_consumed == False,
                InventoryLot.id.in_(selected_ids_int),
            )
            .all()
        )
        if not selected_lots:
            flash("Nothing matched your selection.", "error")
            return redirect(f"/items/{item.id}/move_boxes?from={from_loc}")

        for lot in selected_lots:
            lot.storage = to_loc
            moved += 1
            moved_ids.append(lot.id)

    audit_log(
        action="move",
        entity_type="InventoryLot",
        entity_id=None,
        message=f"Moved {moved} box(es) from {from_loc} to {to_loc}",
        details={
            "item_id": item.id,
            "from_loc": from_loc,
            "to_loc": to_loc,
            "mode": mode,
            "boxes_moved": moved,
            "lot_ids": moved_ids
        }
    )

    db.session.commit()
    flash(f"Moved {moved} box(es) from {from_loc} to {to_loc}.", "success")
    return redirect(f"/items/{item.id}/lots")


# ============================================================
# LOTS LIST / RECEIVE / EDIT / DELETE / BULK DELETE SELECTED
# ============================================================
# ============================================================
# LOTS LIST / RECEIVE / EDIT / DELETE / BULK DELETE SELECTED
# ============================================================
@app.get("/items/<int:item_id>/lots")
def item_lots(item_id: int):
    guard = require_view_access()
    if guard:
        return guard

    item = Item.query.get_or_404(item_id)
    inv_mode = get_item_mode(item)

    # Only fetch active (non-consumed) lots for display
    lots = (
        InventoryLot.query
        .filter(
            InventoryLot.item_id == item.id,
            InventoryLot.is_consumed == False
        )
        .order_by(
            InventoryLot.received_date.asc(),
            InventoryLot.lot_number.asc().nulls_last(),
            InventoryLot.id.asc()
        )
        .all()
    )

    loc_keys = mode_location_keys(inv_mode) or ["freezer", "cooler", "out"]
    totals = {"count": len(lots)}
    for lk in loc_keys:
        totals[f"{lk}_boxes"] = 0
        totals[f"{lk}_units"] = 0

    rows = []
    for lot in lots:
        exp = compute_lot_expiration(item, lot)
        left = days_left(exp)

        box_count = int(round(lot.quantity or 1.0))
        if box_count < 1:
            box_count = 1

        loc = lot.storage if lot.storage in loc_keys else (loc_keys[-1] if loc_keys else "out")
        totals[f"{loc}_boxes"] = totals.get(f"{loc}_boxes", 0) + box_count
        totals[f"{loc}_units"] = totals.get(f"{loc}_units", 0) + int(lot.count_units or 0)

        rows.append({"lot": lot, "expires_on": exp, "days_left": left})

    # Manual per-location overrides (set from the item's own page) stand in
    # for the lot-derived unit count so both pages agree.
    location_overrides = _get_location_overrides(item)
    for lk, val in location_overrides.items():
        if lk in loc_keys:
            totals[f"{lk}_units"] = val

    start_num = next_lot_number(item.id)
    cat_cfg = _get_cat_cfg(item.category)
    return render_template("item_lots.html", item=item, rows=rows, totals=totals,
                           start_num=start_num, cat_cfg=cat_cfg, inv_mode=inv_mode,
                           location_overrides=location_overrides,
                           states=[s.to_dict() for s in inv_mode.states] if inv_mode else [],
                           locations=[l.to_dict() for l in inv_mode.locations] if inv_mode else [])








@app.get("/items/<int:item_id>/lots/new")
def lot_new(item_id: int):
    # "lot_new.html" doesn't exist — receiving a box is handled by the
    # Receive Boxes form on the item's Lots page. Redirect there instead of 500ing.
    guard = require_inventory_edit()
    if guard:
        return guard

    item = Item.query.get_or_404(item_id)
    return redirect(f"/items/{item.id}/lots")

@app.post("/items/<int:item_id>/lots/receive")
@app.post("/items/<int:item_id>/lots/new")
def lot_new_post(item_id: int):
    guard = require_inventory_edit()
    if guard:
        return guard

    item = Item.query.get_or_404(item_id)

    received_date = parse_required_date(request.form.get("received_date"), date.today())
    state = norm_state(request.form.get("state"), item)
    storage = norm_storage(request.form.get("storage"), item)

    lot_number_raw = (request.form.get("lot_number") or "").strip()
    lot_number = to_int(lot_number_raw, 0) if lot_number_raw else None

    lot_label = (request.form.get("lot_label") or "").strip() or None
    notes = (request.form.get("notes") or "").strip() or None

    count_units_raw = (request.form.get("count_units") or "").strip()
    count_units = to_int(count_units_raw, 0) if count_units_raw else None
    if is_initial_state(item, state) and count_units is not None and count_units <= 0:
        count_units = None

    # Get quantity - default to 1 if not provided
    quantity_raw = (request.form.get("quantity") or "").strip()
    quantity = to_int(quantity_raw, 1) if quantity_raw else 1
    if quantity < 1:
        quantity = 1

    # Check if a single lot_number is being used - if so, use old behavior
    if lot_number is not None and quantity == 1:
        existing = InventoryLot.query.filter(
            InventoryLot.item_id == item.id,
            InventoryLot.lot_number == lot_number
        ).first()
        if existing:
            flash("That box # already exists for this item.", "error")
            return redirect(f"/items/{item.id}/lots/new")

        lot = InventoryLot(
            item_id=item.id,
            received_date=received_date,
            lot_number=lot_number,
            lot_label=lot_label,
            storage=storage,
            state=state,
            count_units=count_units,
            quantity=1.0,
            notes=notes,
            is_consumed=False
        )

        db.session.add(lot)
        db.session.flush()

        audit_log(
            action="create",
            entity_type="InventoryLot",
            entity_id=lot.id,
            message="Box received",
            details={"item_id": item.id, "lot_number": lot.lot_number, "storage": lot.storage, "state": lot.state}
        )

        db.session.commit()
        flash("Box received.", "success")
    else:
        # Create multiple individual lots with auto-incrementing lot numbers
        if lot_number is None:
            lot_number = next_lot_number(item.id)

        for i in range(quantity):
            current_lot_num = lot_number + i

            # Check if this lot number already exists
            existing = InventoryLot.query.filter(
                InventoryLot.item_id == item.id,
                InventoryLot.lot_number == current_lot_num
            ).first()
            if existing:
                flash(f"Box #{current_lot_num} already exists. Skipping.", "warning")
                continue

            lot = InventoryLot(
                item_id=item.id,
                received_date=received_date,
                lot_number=current_lot_num,
                lot_label=lot_label,
                storage=storage,
                state=state,
                count_units=count_units,
                quantity=1.0,
                notes=notes,
                is_consumed=False
            )

            db.session.add(lot)
            db.session.flush()

            audit_log(
                action="create",
                entity_type="InventoryLot",
                entity_id=lot.id,
                message="Box received",
                details={"item_id": item.id, "lot_number": current_lot_num, "storage": storage, "state": state}
            )

        db.session.commit()
        flash(f"{quantity} boxes received with lot numbers {lot_number}-{lot_number + quantity - 1}.", "success")
    return redirect(f"/items/{item.id}/lots")

@app.get("/items/<int:item_id>/lots/bulk")
def lot_bulk(item_id: int):
    guard = require_inventory_edit()
    if guard:
        return guard

    item = Item.query.get_or_404(item_id)
    start_num = next_lot_number(item.id)
    inv_mode = get_item_mode(item)

    return render_template(
        "lot_bulk.html",
        item=item,
        today=date.today().strftime("%Y-%m-%d"),
        start_num=start_num,
        states=[s.to_dict() for s in inv_mode.states] if inv_mode else [],
        locations=[l.to_dict() for l in inv_mode.locations] if inv_mode else []
    )

@app.post("/items/<int:item_id>/lots/bulk")
def lot_bulk_post(item_id: int):
    guard = require_inventory_edit()
    if guard:
        return guard

    item = Item.query.get_or_404(item_id)

    received_date = parse_required_date(request.form.get("received_date"), date.today())
    state = norm_state(request.form.get("state"), item)

    lot_numbers = request.form.getlist("lot_number[]")
    lot_labels = request.form.getlist("lot_label[]")
    storages = request.form.getlist("storage[]")
    count_units_list = request.form.getlist("count_units[]")
    notes_list = request.form.getlist("notes[]")

    n = max(len(lot_numbers), len(lot_labels), len(storages), len(count_units_list), len(notes_list), 0)

    def safe_get(lst, i):
        return lst[i] if i < len(lst) else ""

    created = 0
    skipped = 0
    created_ids: list[int] = []

    existing_nums = set(
        x[0] for x in db.session.query(InventoryLot.lot_number)
        .filter(InventoryLot.item_id == item.id, InventoryLot.lot_number.isnot(None))
        .all()
    )

    for i in range(n):
        ln_raw = (safe_get(lot_numbers, i) or "").strip()
        ll_raw = (safe_get(lot_labels, i) or "").strip()
        st_raw = norm_storage(safe_get(storages, i), item)
        cu_raw = (safe_get(count_units_list, i) or "").strip()
        nt_raw = (safe_get(notes_list, i) or "").strip()

        if not ln_raw and not ll_raw and not cu_raw and not nt_raw:
            skipped += 1
            continue

        lot_number = None
        if ln_raw:
            try:
                lot_number = int(ln_raw)
            except Exception:
                lot_number = None

        lot_label = ll_raw or None
        notes = nt_raw or None

        count_units = None
        if cu_raw:
            try:
                count_units = int(cu_raw)
            except Exception:
                count_units = None

        if is_initial_state(item, state) and (count_units is not None and count_units <= 0):
            count_units = None

        if lot_number is not None:
            if lot_number in existing_nums:
                skipped += 1
                continue
            existing_nums.add(lot_number)

        lot = InventoryLot(
            item_id=item.id,
            received_date=received_date,
            lot_number=lot_number,
            lot_label=lot_label,
            storage=st_raw,
            state=state,
            count_units=count_units,
            quantity=1.0,
            notes=notes,
            is_consumed=False
        )
        db.session.add(lot)
        db.session.flush()
        created += 1
        created_ids.append(lot.id)

    if created == 0:
        db.session.rollback()
        flash("No boxes were saved. (All rows were blank or duplicates.)", "error")
        return redirect(f"/items/{item.id}/lots/bulk")

    audit_log(
        action="create",
        entity_type="InventoryLot",
        entity_id=None,
        message="Bulk receive saved",
        details={"item_id": item.id, "created": created, "skipped": skipped, "lot_ids": created_ids}
    )

    db.session.commit()
    flash(f"Saved {created} box(es). Skipped {skipped} row(s).", "success")
    return redirect(f"/items/{item.id}/lots")

@app.get("/lots/<int:lot_id>/edit")
def lot_edit(lot_id: int):
    guard = require_inventory_edit()
    if guard:
        return guard

    lot = InventoryLot.query.get_or_404(lot_id)
    item = Item.query.get_or_404(lot.item_id)
    cat_cfg = _get_cat_cfg(item.category)
    inv_mode = get_item_mode(item)
    return render_template("lot_edit.html", lot=lot, item=item, cat_cfg=cat_cfg,
                           states=[s.to_dict() for s in inv_mode.states] if inv_mode else [],
                           locations=[l.to_dict() for l in inv_mode.locations] if inv_mode else [])

@app.post("/lots/<int:lot_id>/edit")
def lot_edit_post(lot_id: int):
    guard = require_inventory_edit()
    if guard:
        return guard

    lot = InventoryLot.query.get_or_404(lot_id)
    item = Item.query.get_or_404(lot.item_id)

    before = {
        "received_date": lot.received_date.strftime("%Y-%m-%d") if lot.received_date else None,
        "state": lot.state,
        "storage": lot.storage,
        "lot_number": lot.lot_number,
        "lot_label": lot.lot_label,
        "count_units": lot.count_units,
        "notes": lot.notes
    }

    lot.received_date = parse_required_date(request.form.get("received_date"), lot.received_date or date.today())
    lot.state = norm_state(request.form.get("state"), item)
    lot.storage = norm_storage(request.form.get("storage"), item)

    lot_number_raw = (request.form.get("lot_number") or "").strip()
    lot_label_raw = (request.form.get("lot_label") or "").strip()

    new_num = None
    if lot_number_raw:
        try:
            new_num = int(lot_number_raw)
        except Exception:
            new_num = None

    if new_num is not None and new_num != lot.lot_number:
        exists = InventoryLot.query.filter(
            InventoryLot.item_id == item.id,
            InventoryLot.lot_number == new_num,
            InventoryLot.id != lot.id
        ).first()
        if exists:
            flash("That box # already exists for this item.", "error")
            return redirect(f"/lots/{lot.id}/edit")

    lot.lot_number = new_num
    lot.lot_label = lot_label_raw or None

    cu_raw = (request.form.get("count_units") or "").strip()
    if cu_raw:
        lot.count_units = to_int(cu_raw, 0)
        if is_initial_state(item, lot.state) and lot.count_units <= 0:
            lot.count_units = None
    else:
        lot.count_units = None

    lot.notes = (request.form.get("notes") or "").strip() or None

    after = {
        "received_date": lot.received_date.strftime("%Y-%m-%d") if lot.received_date else None,
        "state": lot.state,
        "storage": lot.storage,
        "lot_number": lot.lot_number,
        "lot_label": lot.lot_label,
        "count_units": lot.count_units,
        "notes": lot.notes
    }

    audit_log(
        action="update",
        entity_type="InventoryLot",
        entity_id=lot.id,
        message="Box updated",
        details={"item_id": item.id, "before": before, "after": after}
    )

    db.session.commit()
    flash("Box updated.", "success")
    return redirect(f"/items/{item.id}/lots")

@app.post("/lots/<int:lot_id>/delete")
def lot_delete(lot_id: int):
    guard = require_inventory_edit()
    if guard:
        return guard

    lot = InventoryLot.query.get_or_404(lot_id)
    item_id = lot.item_id
    item = Item.query.get(item_id)

    audit_log(
        action="delete",
        entity_type="InventoryLot",
        entity_id=lot.id,
        message="Box deleted",
        details={"item_id": item_id, "lot_number": lot.lot_number, "storage": lot.storage, "state": lot.state}
    )

    # Decrease on_hand_count when deleting a lot
    if item and not lot.is_consumed:
        item.on_hand_count -= int(lot.quantity)
        if item.on_hand_count < 0:
            item.on_hand_count = 0

    db.session.delete(lot)
    db.session.commit()
    flash("Box deleted.", "success")
    return redirect(f"/items/{item_id}/lots")

# ✅ BULK DELETE SELECTED BOXES (WORKING + SAFE)
@app.post("/items/<int:item_id>/lots/bulk_delete")
def lots_bulk_delete(item_id: int):
    guard = require_inventory_edit()
    if guard:
        return guard

    item = Item.query.get_or_404(item_id)

    ids = unique_ints(request.form.getlist("lot_ids"))
    if not ids:
        flash("Select at least one box to delete.", "error")
        return redirect(f"/items/{item.id}/lots")

    lots = (
        InventoryLot.query
        .filter(
            InventoryLot.item_id == item.id,
            InventoryLot.id.in_(ids),
        )
        .all()
    )

    if not lots:
        flash("Nothing matched your selection.", "error")
        return redirect(f"/items/{item.id}/lots")

    # Safety: don't allow deleting consumed history lots
    protected = [l for l in lots if bool(l.is_consumed)]
    if protected:
        flash("Some selected boxes are already consumed and cannot be deleted.", "error")
        return redirect(f"/items/{item.id}/lots")

    deleted_ids = [l.id for l in lots]
    deleted_count = len(lots)

    # Calculate total quantity to decrease from on_hand_count
    total_quantity = sum(int(l.quantity) for l in lots if not l.is_consumed)
    
    for l in lots:
        db.session.delete(l)

    # Decrease on_hand_count for all deleted lots
    if total_quantity > 0:
        item.on_hand_count -= total_quantity
        if item.on_hand_count < 0:
            item.on_hand_count = 0

    audit_log(
        action="delete",
        entity_type="InventoryLot",
        entity_id=None,
        message="Bulk delete boxes",
        details={"item_id": item.id, "deleted_count": deleted_count, "lot_ids": deleted_ids}
    )

    db.session.commit()
    flash(f"Deleted {deleted_count} box(es).", "success")
    return redirect(f"/items/{item.id}/lots")



# ============================================================
# PREP + RECONCILE
# ============================================================
# ============================================================
# PREP + RECONCILE
# ============================================================

@app.get("/lots")
def view_all_lots():
    guard = require_view_access()
    if guard:
        return guard

    q = (request.args.get("q") or "").strip()
    category_filter = (request.args.get("category") or "").strip()
    storage_filter = (request.args.get("storage") or "").strip()
    state_filter = (request.args.get("state") or "").strip()

    query = InventoryLot.query.filter(InventoryLot.is_consumed == False)

    if q or category_filter:
        query = query.join(Item)
        if q:
            query = query.filter(Item.name.ilike(f"%{q}%"))
        if category_filter:
            query = query.filter(Item.category == category_filter)

    if storage_filter:
        query = query.filter(InventoryLot.storage == storage_filter)

    if state_filter:
        query = query.filter(InventoryLot.state == state_filter)

    lots = (
        query
        .order_by(
            InventoryLot.received_date.asc(),
            InventoryLot.lot_number.asc().nulls_last(),
            InventoryLot.id.asc()
        )
        .all()
    )

    # Build display rows with expiration info
    lot_rows = []
    for lot in lots:
        item = Item.query.get(lot.item_id)
        if not item:
            continue
        exp = compute_lot_expiration(item, lot)
        lot_rows.append({
            "lot": lot,
            "item": item,
            "expires_on": exp,
            "days_left": days_left(exp),
            "units": int(round(lot.quantity or 1.0)) if is_initial_state(item, lot.state) else int(lot.count_units or 0)
        })

    # Get filter options for dropdowns
    categories = db.session.execute(
        text("SELECT DISTINCT category FROM items ORDER BY category")
    ).fetchall()
    category_list = [row[0] for row in categories if row[0]]

    # Distinct values actually in use (works for any admin-defined states/locations)
    storage_list = [row[0] for row in db.session.execute(
        text("SELECT DISTINCT storage FROM inventory_lots WHERE storage IS NOT NULL ORDER BY storage")
    ).fetchall() if row[0]]
    state_list = [row[0] for row in db.session.execute(
        text("SELECT DISTINCT state FROM inventory_lots WHERE state IS NOT NULL ORDER BY state")
    ).fetchall() if row[0]]

    return render_template(
        "lots.html",
        lot_rows=lot_rows,
        q=q,
        category_filter=category_filter,
        storage_filter=storage_filter,
        state_filter=state_filter,
        categories=category_list,
        storage_options=storage_list,
        state_options=state_list,
    )



@app.get("/items/<int:item_id>/prep")
def prep_home(item_id: int):
    guard = require_view_access()
    if guard:
        return guard

    item = Item.query.get_or_404(item_id)
    inv_mode = get_item_mode(item)
    state_keys = mode_state_keys(inv_mode)

    from_loc = norm_storage(request.args.get("from"), item)

    # Which state are we prepping FROM? Defaults to the mode's first (initial)
    # state — identical to today's fixed "raw" for every 2-state legacy mode.
    from_state = (request.args.get("from_state") or "").strip().lower()
    if from_state not in state_keys:
        from_state = state_keys[0] if state_keys else "raw"
    to_state = mode_next_state_key(inv_mode, from_state) or "prepped"

    raw_boxes = (
        InventoryLot.query
        .filter(
            InventoryLot.item_id == item.id,
            InventoryLot.state == from_state,
            InventoryLot.storage == from_loc,
            InventoryLot.is_consumed == False
        )
        .order_by(
            InventoryLot.received_date.asc(),
            InventoryLot.lot_number.asc().nulls_last(),
            InventoryLot.id.asc()
        )
        .all()
    )

    box_rows = []
    for lot in raw_boxes:
        exp = compute_lot_expiration(item, lot)
        box_rows.append({"lot": lot, "expires_on": exp, "days_left": days_left(exp)})

    history = (
        PrepBatch.query
        .filter(PrepBatch.item_id == item.id)
        .order_by(PrepBatch.prep_date.desc(), PrepBatch.id.desc())
        .limit(25)
        .all()
    )

    default_to = (inv_mode.on_hand_location_key if inv_mode and inv_mode.on_hand_location_key else None) or "cooler"
    # Only surface a "from state" picker when the mode has more than 2 stages —
    # keeps today's 2-state UX (raw -> prepped) completely unchanged otherwise.
    state_choices = [s.to_dict() for s in inv_mode.states[:-1]] if inv_mode and len(state_keys) > 2 else []

    return render_template(
        "prep.html",
        item=item,
        today=date.today().strftime("%Y-%m-%d"),
        from_loc=from_loc,
        default_to=default_to,
        box_rows=box_rows,
        history=history,
        edit_batch=None,
        from_state=from_state,
        to_state=to_state,
        state_choices=state_choices,
        unit_config=item.unit_config,
    )

def _prepped_expiration(item: Item, prep_date: date, to_loc: str, to_state: str = "prepped"):
    row = ItemShelfLife.query.filter_by(item_id=item.id, state_key=to_state, location_key=to_loc).first()
    days = row.days if row else None

    if not days or days <= 0:
        return None, 0

    days_int = int(days)
    return prep_date + timedelta(days=days_int), days_int

@app.post("/items/<int:item_id>/prep")
def prep_create(item_id: int):
    guard = require_inventory_edit()
    if guard:
        return guard

    item = Item.query.get_or_404(item_id)
    inv_mode = get_item_mode(item)

    prep_date = parse_required_date(request.form.get("prep_date"), date.today())
    from_loc = norm_storage(request.form.get("from_loc"), item)
    to_loc = norm_storage(request.form.get("to_loc"), item)

    from_state = norm_state(request.form.get("from_state"), item)
    to_state = mode_next_state_key(inv_mode, from_state)
    if not to_state:
        # Legacy 2-state modes never post a from_state — fall back to raw->prepped.
        from_state, to_state = "raw", "prepped"

    mode = (request.form.get("mode") or "first_n").strip().lower()
    if mode not in {"first_n", "selected"}:
        mode = "first_n"

    unit_cfg = item.unit_config
    received_amount = None
    received_amount_raw = (request.form.get("received_amount") or "").strip()
    if received_amount_raw:
        try:
            received_amount = float(received_amount_raw)
        except ValueError:
            flash("Amount received must be a number.", "error")
            return redirect(f"/items/{item.id}/prep?from={from_loc}")

    is_variable = bool(unit_cfg and unit_cfg.conversion_type == "variable")
    if is_variable and (received_amount is None or received_amount <= 0):
        flash(f"This item requires logging the amount received (in {unit_cfg.receiving_unit or 'its receiving unit'}) for every batch.", "error")
        return redirect(f"/items/{item.id}/prep?from={from_loc}")

    produced_units = to_int(request.form.get("produced_units"), 0)
    if produced_units <= 0 and unit_cfg and unit_cfg.conversion_type == "fixed" and unit_cfg.fixed_ratio and received_amount:
        # Fixed-ratio items can auto-compute the base-unit count from the amount
        # received instead of requiring a manual count — still overridable above.
        produced_units = round(received_amount * unit_cfg.fixed_ratio)

    if produced_units <= 0:
        flash("Enter how many units you produced.", "error")
        return redirect(f"/items/{item.id}/prep?from={from_loc}")

    computed_yield = (produced_units / received_amount) if received_amount else None

    notes = (request.form.get("notes") or "").strip() or None

    fifo = (
        InventoryLot.query
        .filter(
            InventoryLot.item_id == item.id,
            InventoryLot.state == from_state,
            InventoryLot.storage == from_loc,
            InventoryLot.is_consumed == False
        )
        .order_by(
            InventoryLot.received_date.asc(),
            InventoryLot.lot_number.asc().nulls_last(),
            InventoryLot.id.asc()
        )
        .all()
    )

    chosen: list[InventoryLot] = []

    if mode == "first_n":
        n = to_int(request.form.get("first_n"), 0)
        if n <= 0:
            flash("Enter how many boxes you used.", "error")
            return redirect(f"/items/{item.id}/prep?from={from_loc}")
        chosen = fifo[:n]
    else:
        ids_int = unique_ints(request.form.getlist("lot_ids"))
        if not ids_int:
            flash("Select at least one box used for prep.", "error")
            return redirect(f"/items/{item.id}/prep?from={from_loc}")
        chosen = (
            InventoryLot.query
            .filter(
                InventoryLot.item_id == item.id,
                InventoryLot.state == from_state,
                InventoryLot.storage == from_loc,
                InventoryLot.is_consumed == False,
                InventoryLot.id.in_(ids_int),
            )
            .all()
        )

    if not chosen:
        flash("No boxes available for prep.", "error")
        return redirect(f"/items/{item.id}/prep?from={from_loc}")

    chosen_ids = []
    for lot in chosen:
        lot.is_consumed = True
        chosen_ids.append(lot.id)

    prepped_lot = InventoryLot(
        item_id=item.id,
        received_date=prep_date,
        quantity=1.0,
        count_units=produced_units,
        storage=to_loc,
        state=to_state,
        is_consumed=False,
        notes="Auto-created by Prep"
    )
    expires_on, shelf_days = _prepped_expiration(item, prep_date, to_loc, to_state)
    prepped_lot.expiration_override = expires_on

    db.session.add(prepped_lot)
    db.session.flush()

    batch = PrepBatch(
        item_id=item.id,
        prep_date=prep_date,
        from_loc=from_loc,
        to_loc=to_loc,
        from_state=from_state,
        to_state=to_state,
        mode=mode,
        boxes_used=len(chosen_ids),
        source_lot_ids=",".join(str(x) for x in sorted(chosen_ids)),
        produced_units=produced_units,
        created_prepped_lot_id=prepped_lot.id,
        expires_on=prepped_lot.expiration_override,
        shelf_life_days=shelf_days,
        output_units=produced_units,
        received_amount=received_amount,
        computed_yield=computed_yield,
        notes=notes,
    )
    db.session.add(batch)
    db.session.flush()  # ✅ so batch.id exists for audit

    audit_log(
        action="prep",
        entity_type="PrepBatch",
        entity_id=batch.id,
        message=f"Prep created for {item.name}",
        details={
            "item_id": item.id,
            "produced_units": produced_units,
            "received_amount": received_amount,
            "computed_yield": computed_yield,
            "from_loc": from_loc,
            "to_loc": to_loc,
            "from_state": from_state,
            "to_state": to_state,
            "source_lot_ids": chosen_ids,
            "created_prepped_lot_id": prepped_lot.id
        }
    )

    db.session.commit()
    flash("Prep saved. Boxes marked consumed and the next-stage lot was created.", "success")
    return redirect(f"/items/{item.id}/prep?from={from_loc}")

@app.post("/prep/<int:batch_id>/delete")
def prep_delete(batch_id: int):
    guard = require_inventory_edit()
    if guard:
        return guard

    b = PrepBatch.query.get_or_404(batch_id)
    item_id = b.item_id

    source_ids = parse_csv_ints(b.source_lot_ids)
    prepped_lot_id = b.created_prepped_lot_id

    # undo consumed raw lots
    if source_ids:
        raw_lots = InventoryLot.query.filter(InventoryLot.id.in_(source_ids)).all()
        for lot in raw_lots:
            lot.is_consumed = False

    # delete created prepped lot
    if prepped_lot_id:
        pl = InventoryLot.query.filter_by(id=prepped_lot_id).first()
        if pl:
            db.session.delete(pl)

    audit_log(
        action="prep_delete",
        entity_type="PrepBatch",
        entity_id=b.id,
        message="Prep batch deleted (undo raw consumption + remove prepped lot)",
        details={
            "prep_batch_id": b.id,
            "item_id": item_id,
            "prep_date": b.prep_date.strftime("%Y-%m-%d") if b.prep_date else None,
            "from_loc": b.from_loc,
            "to_loc": b.to_loc,
            "produced_units": int(b.produced_units or 0),
            "source_lot_ids": source_ids,
            "created_prepped_lot_id": prepped_lot_id,
        },
    )

    db.session.delete(b)
    db.session.commit()

    flash("Prep deleted and changes were undone.", "success")
    return redirect(f"/items/{item_id}/prep")

@app.get("/items/<int:item_id>/reconcile")
def reconcile_home(item_id: int):
    guard = require_view_access()
    if guard:
        return guard

    item = Item.query.get_or_404(item_id)
    inv_mode = get_item_mode(item)
    on_hand_loc = (inv_mode.on_hand_location_key if inv_mode and inv_mode.on_hand_location_key else None) or "cooler"
    sellable_state = mode_sellable_state_key(inv_mode) or "prepped"
    reconcile_style = (inv_mode.reconcile_style if inv_mode else None) or "unit_count"

    # ✅ Get all non-consumed lots for calculations
    all_lots = (
        InventoryLot.query
        .filter(
            InventoryLot.item_id == item.id,
            InventoryLot.is_consumed == False
        )
        .all()
    )

    # ✅ Calculate totals by storage location (dynamic per the item's mode locations —
    # legacy modes always have freezer/cooler/out, so totals["freezer_boxes"] etc.
    # still exist exactly as before; a custom mode gets its own location-keyed entries)
    loc_keys = mode_location_keys(inv_mode) or ["freezer", "cooler", "out"]
    totals = {"starting_units": 0}
    for lk in loc_keys:
        totals[f"{lk}_boxes"] = 0
        totals[f"{lk}_units"] = 0

    units_per_box = int(item.default_units_per_box or 1)

    for lot in all_lots:
        # Skip lots with 0 or negative quantity
        lot_quantity = lot.quantity or 1.0
        box_count = int(round(lot_quantity))

        if box_count < 1:
            # Mark very small quantities as consumed if not already
            if lot_quantity <= 0 and not lot.is_consumed:
                lot.is_consumed = True
            continue

        # Calculate units from actual quantity (don't round quantity first)
        lot_units = int(round(lot_quantity * units_per_box))

        # Track total units for box_quantity-style reconcile
        totals["starting_units"] += lot_units

        loc = lot.storage if lot.storage in loc_keys else (loc_keys[-1] if loc_keys else "out")
        totals[f"{loc}_boxes"] = totals.get(f"{loc}_boxes", 0) + box_count
        totals[f"{loc}_units"] = totals.get(f"{loc}_units", 0) + lot_units

    cooler_boxes_available = totals.get(f"{on_hand_loc}_boxes", 0)
    cooler_units_available = totals.get(f"{on_hand_loc}_units", 0)

    # ✅ For unit_count reconcile: starting units already in totals
    prepped_lots = (
        InventoryLot.query
        .filter(
            InventoryLot.item_id == item.id,
            InventoryLot.state == sellable_state,
            InventoryLot.is_consumed == False
        )
        .order_by(InventoryLot.received_date.asc(), InventoryLot.id.asc())
        .all()
    )

    prepped_rows = []
    for lot in prepped_lots:
        exp = compute_lot_expiration(item, lot)
        prepped_rows.append({
            "lot": lot,
            "expires_on": exp,
            "days_left": days_left(exp),
            "units": int(lot.count_units or 0)
        })

    # ✅ Expiring soon = on-hand-location lots that have an expiration within next 0-4 days
    cooler_lots = (
        InventoryLot.query
        .filter(
            InventoryLot.item_id == item.id,
            InventoryLot.storage == on_hand_loc,
            InventoryLot.is_consumed == False
        )
        .order_by(InventoryLot.received_date.asc(), InventoryLot.id.asc())
        .all()
    )

    expiring_soon = []
    for lot in cooler_lots:
        exp = compute_lot_expiration(item, lot)
        left = days_left(exp)
        if exp and left is not None and 0 <= left <= 4:
            expiring_soon.append({
                "lot": lot,
                "expires_on": exp,
                "days_left": left,
                "units": int(lot.count_units or 0)
            })

    expiring_soon = sorted(expiring_soon, key=lambda r: (r["days_left"], r["lot"].id))[:8]
    expiring_soon_count = len(expiring_soon)

    history = (
        ReconcileRecord.query
        .filter(ReconcileRecord.item_id == item.id)
        .order_by(ReconcileRecord.event_date.desc(), ReconcileRecord.id.desc())
        .limit(25)
        .all()
    )

    # ✅ For box_quantity reconcile: provide available lots for box selection
    available_lots_for_selection = []
    if reconcile_style == "box_quantity":
        available_lots_for_selection = (
            InventoryLot.query
            .filter(
                InventoryLot.item_id == item.id,
                InventoryLot.is_consumed == False
            )
            .order_by(InventoryLot.received_date.asc(), InventoryLot.id.asc())
            .all()
        )

    return render_template(
        "reconcile.html",
        item=item,
        today=date.today().strftime("%Y-%m-%d"),
        prepped_rows=prepped_rows,
        cooler_boxes_available=cooler_boxes_available,
        cooler_units_available=cooler_units_available,
        totals=totals,
        expiring_soon=expiring_soon,
        expiring_soon_count=expiring_soon_count,
        history=history,
        available_lots_for_selection=available_lots_for_selection,
        rec=None,
        inv_mode=inv_mode,
        locations=[l.to_dict() for l in inv_mode.locations] if inv_mode else [],
        reconcile_style=reconcile_style,
    )


@app.route("/items/<int:item_id>/reconcile/history")
def reconcile_history(item_id):
    # whatever auth check pattern you already use in your app.py goes here

    item = Item.query.get_or_404(item_id)

    # IMPORTANT:
    # Replace ReconcileModelName with the SAME model class used in your existing reconcile routes.
    reconciles = ReconcileRecord.query.filter_by(item_id=item_id).order_by(ReconcileRecord.id.desc()).all()

    return render_template("reconcile_history.html", item=item, reconciles=reconciles)


@app.route("/items/<int:item_id>/history")
def item_history(item_id: int):
    """Comprehensive item history showing all reconciles, lots, and movements."""
    guard = require_view_access()
    if guard:
        return guard

    item = Item.query.get_or_404(item_id)

    # Get filter parameters from query string
    filter_type = request.args.get("type", "all")  # all, reconciles, lots
    filter_location = request.args.get("location", "")
    filter_state = request.args.get("state", "")

    # Get all reconcile records
    reconciles_query = ReconcileRecord.query.filter(ReconcileRecord.item_id == item.id)
    reconciles = reconciles_query.order_by(ReconcileRecord.event_date.desc(), ReconcileRecord.id.desc()).all()

    # Get all lots (including consumed)
    lots_query = InventoryLot.query.filter(InventoryLot.item_id == item.id)
    
    if filter_location:
        lots_query = lots_query.filter(InventoryLot.storage == filter_location)
    if filter_state:
        lots_query = lots_query.filter(InventoryLot.state == filter_state)
    
    all_lots = lots_query.order_by(InventoryLot.received_date.desc(), InventoryLot.id.desc()).all()

    # Build lot details with expiration info
    lot_details = []
    for lot in all_lots:
        exp = compute_lot_expiration(item, lot)
        lot_details.append({
            "lot": lot,
            "expires_on": exp,
            "days_left": days_left(exp),
            "units": int(lot.count_units or 0) if lot.state == "prepped" else int(round(lot.quantity or 1.0)),
        })

    # Get unique storage locations for filter dropdown
    storage_locations = db.session.execute(
        text("SELECT DISTINCT storage FROM inventory_lots WHERE item_id = :item_id ORDER BY storage"),
        {"item_id": item.id}
    ).fetchall()
    storage_list = [row[0] for row in storage_locations if row[0]]

    # Get unique states for filter dropdown
    states = db.session.execute(
        text("SELECT DISTINCT state FROM inventory_lots WHERE item_id = :item_id ORDER BY state"),
        {"item_id": item.id}
    ).fetchall()
    state_list = [row[0] for row in states if row[0]]

    return render_template(
        "item_history.html",
        item=item,
        reconciles=reconciles,
        lot_details=lot_details,
        storage_locations=storage_list,
        states=state_list,
        filter_type=filter_type,
        filter_location=filter_location,
        filter_state=filter_state,
    )
def _calc_sales_units_from_pack_units(item, form):
    """Generic replacement for the old pack1-4/orders_sold*multiplier math —
    reads packunit_<id>_qty for each of the item's ItemPackUnit rows (however
    many there are) and sums qty * base_units_per_pack. Returns
    (sales_units_total, [(pack_unit, qty), ...]) so callers can still
    positionally backfill the legacy pack1_qty..pack4_qty display columns."""
    total = 0
    breakdown = []
    for p in item.pack_units:
        qty = to_int(form.get(f"packunit_{p.id}_qty"), 0)
        total += qty * p.base_units_per_pack
        breakdown.append((p, qty))
    return int(round(total)), breakdown


@app.post("/items/<int:item_id>/reconcile")
def reconcile_create(item_id: int):
    guard = require_inventory_edit()
    if guard:
        return guard

    item = Item.query.get_or_404(item_id)
    inv_mode = get_item_mode(item)
    reconcile_style = (inv_mode.reconcile_style if inv_mode else None) or "unit_count"
    sellable_state = mode_sellable_state_key(inv_mode) or "prepped"
    event_date = parse_required_date(request.form.get("event_date"), date.today())

    # ✅ box_quantity style (e.g. legacy generic_food): simple reconcile (no prep required)
    if reconcile_style == "box_quantity":
        actual_units = to_int(request.form.get("actual_units"), 0)
        notes = (request.form.get("notes") or "").strip() or None

        units_sold, pack_breakdown = _calc_sales_units_from_pack_units(item, request.form)

        # ✅ Get selected lots for generic_food (FIFO selection)
        lot_ids_list = request.form.getlist("generic_lot_ids") or []
        selected_ids = [int(x) for x in lot_ids_list if x.strip().isdigit()]
        
        # If no lots selected, use all non-consumed lots
        if not selected_ids:
            all_lots = InventoryLot.query.filter(
                InventoryLot.item_id == item.id,
                InventoryLot.is_consumed == False
            ).order_by(InventoryLot.received_date.asc(), InventoryLot.id.asc()).all()
        else:
            all_lots = InventoryLot.query.filter(
                InventoryLot.item_id == item.id,
                InventoryLot.is_consumed == False,
                InventoryLot.id.in_(selected_ids)
            ).order_by(InventoryLot.received_date.asc(), InventoryLot.id.asc()).all()
        
        # Calculate starting units: boxes × units per box
        units_per_box = int(item.default_units_per_box or 1)
        starting_units = sum(int(round(l.quantity or 1.0)) * units_per_box for l in all_lots)
        missing_units = starting_units - units_sold - actual_units

        # 📸 SNAPSHOT: Capture BEFORE state for undo
        snapshot_before = {}
        for l in all_lots:
            snapshot_before[str(l.id)] = {
                "quantity": float(l.quantity or 1.0),
                "is_consumed": bool(l.is_consumed)
            }

        # Update inventory: FIFO - consume oldest lots first, keep the last lot with remaining units
        units_remaining = actual_units
        
        for lot in all_lots:
            lot_units = int(round(lot.quantity or 1.0)) * units_per_box
            if units_remaining >= lot_units:
                # This lot is fully consumed (counted as on-hand but we counted past it)
                lot.is_consumed = True
                units_remaining -= lot_units
            elif units_remaining > 0:
                # Partial lot - update quantity to reflect remaining units (converted back to boxes)
                new_quantity = units_remaining / units_per_box
                if new_quantity <= 0:
                    # If quantity would be 0 or negative, mark as consumed instead
                    lot.is_consumed = True
                else:
                    lot.quantity = new_quantity
                units_remaining = 0
            else:
                # No more units left, mark as consumed
                lot.is_consumed = True

        # 📸 SNAPSHOT: Capture AFTER state
        snapshot_after = {}
        for l in all_lots:
            snapshot_after[str(l.id)] = {
                "quantity": float(l.quantity or 1.0),
                "is_consumed": bool(l.is_consumed)
            }

        # Create reconcile record
        rec = ReconcileRecord(
            item_id=item.id,
            event_date=event_date,
            starting_units=starting_units,
            sales_units=int(units_sold),
            actual_units=actual_units,
            missing_units=int(missing_units),
            notes=notes,
            source_prepped_lot_ids=",".join(str(i) for i in selected_ids) if selected_ids else None,
        )
        db.session.add(rec)
        db.session.flush()

        # Save snapshot for undo
        snapshot = {"before": snapshot_before, "after": snapshot_after}
        rec.applied_lot_units = json.dumps(snapshot, ensure_ascii=False)

        audit_log(
            action="reconcile",
            entity_type="ReconcileRecord",
            entity_id=rec.id,
            message=f"Reconcile saved for {item.name} (generic_food)",
            details={
                "item_id": item.id,
                "event_date": event_date.strftime("%Y-%m-%d"),
                "starting_units": starting_units,
                "actual_units": actual_units,
                "units_sold": units_sold,
                "pack_breakdown": [{"name": p.name, "qty": qty} for p, qty in pack_breakdown],
                "missing_units": missing_units,
                "inventory_snapshot": snapshot,
            },
        )

        db.session.commit()
        flash("Reconcile saved and inventory updated.", "success")
        return redirect(f"/items/{item.id}/reconcile")

    # ✅ unit_count style: sellable-state lot reconcile
    # Selected sellable-state lots (required for inventory updates)
    selected_ids = unique_ints(request.form.getlist("prepped_lot_ids"))

    selected_lots = []
    if selected_ids:
        selected_lots = (
            InventoryLot.query
            .filter(
                InventoryLot.item_id == item.id,
                InventoryLot.state == sellable_state,
                InventoryLot.is_consumed == False,
                InventoryLot.id.in_(selected_ids),
            )
            .order_by(InventoryLot.received_date.asc(), InventoryLot.id.asc())
            .all()
        )

    if not selected_lots:
        flash("You must select the prepped lot(s) you’re counting/selling from.", "error")
        return redirect(f"/items/{item.id}/reconcile")

    starting_units = sum(int(l.count_units or 0) for l in selected_lots)

    sales_units, pack_breakdown = _calc_sales_units_from_pack_units(item, request.form)
    # Legacy display columns only hold 4 slots — backfill positionally for
    # items with <=4 pack units (the common case); extras only count toward
    # the aggregate sales_units above, same as box_quantity items always have.
    legacy_qtys = [qty for _, qty in pack_breakdown[:4]] + [0, 0, 0, 0]
    p1, p2, p3, p4 = legacy_qtys[:4]

    expected_units = starting_units - sales_units
    actual_units = to_int(request.form.get("actual_units"), 0)

    # Missing can be negative if actual > expected; clamp to 0 if you want.
    missing_units = expected_units - actual_units

    notes = (request.form.get("notes") or "").strip() or None

    rec = ReconcileRecord(
        item_id=item.id,
        event_date=event_date,
        starting_units=starting_units,
        pack1_qty=p1,
        pack2_qty=p2,
        pack3_qty=p3,
        pack4_qty=p4,
        sales_units=sales_units,
        expected_units=expected_units,
        actual_units=actual_units,
        missing_units=missing_units,
        notes=notes,
        source_prepped_lot_ids=",".join(str(i) for i in selected_ids),
    )
    db.session.add(rec)
    db.session.flush()  # so rec.id exists

    # ✅ APPLY INVENTORY: set selected lots total = actual_units (FIFO distribution)
    snapshot = _apply_reconcile_inventory(item.id, selected_ids, actual_units, sellable_state)
    rec.applied_lot_units = json.dumps(snapshot, ensure_ascii=False)

    audit_log(
        action="reconcile",
        entity_type="ReconcileRecord",
        entity_id=rec.id,
        message=f"Reconcile saved for {item.name} (inventory updated)",
        details={
            "item_id": item.id,
            "event_date": event_date.strftime("%Y-%m-%d"),
            "starting_units": starting_units,
            "sales_units": sales_units,
            "pack_breakdown": [{"name": p.name, "qty": qty} for p, qty in pack_breakdown],
            "actual_units": actual_units,
            "missing_units": missing_units,
            "source_prepped_lot_ids": selected_ids,
            "inventory_snapshot": snapshot,
        },
    )

    db.session.commit()
    flash("Reconcile saved and inventory updated.", "success")
    return redirect(f"/items/{item.id}/reconcile")


@app.post("/reconcile/<int:rec_id>/apply")
def reconcile_apply(rec_id: int):
    guard = require_inventory_edit()
    if guard:
        return guard

    rec = ReconcileRecord.query.get_or_404(rec_id)
    item = Item.query.get_or_404(rec.item_id)

    if rec.is_applied:
        flash("This reconcile is already applied.", "error")
        return redirect(f"/items/{item.id}/reconcile")

    lot_ids = parse_csv_ints(rec.source_prepped_lot_ids)
    if not lot_ids:
        flash("This reconcile has no selected prepped lots. Edit it and select lots before applying.", "error")
        return redirect(f"/items/{item.id}/reconcile")

    # What actually reduces inventory?
    # You want to reduce by the sales units (what left the building).
    units_to_reduce = int(rec.sales_units or 0)
    if units_to_reduce <= 0:
        flash("Sales units are 0 — nothing to apply.", "error")
        return redirect(f"/items/{item.id}/reconcile")

    sellable_state = mode_sellable_state_key(get_item_mode(item)) or "prepped"
    try:
        moves = fifo_reduce_prepped_lots(item.id, lot_ids, units_to_reduce, sellable_state)
    except ValueError as e:
        flash(str(e), "error")
        return redirect(f"/items/{item.id}/reconcile")

    # Save consumption ledger
    for m in moves:
        db.session.add(ReconcileConsumption(
            rec_id=rec.id,
            lot_id=m["lot_id"],
            units_used=m["used"],
        ))

    rec.is_applied = True
    rec.applied_at = utcnow()

    audit_log(
        action="reconcile_apply",
        entity_type="ReconcileRecord",
        entity_id=rec.id,
        message=f"Applied reconcile to inventory for {item.name}",
        details={
            "item_id": item.id,
            "rec_id": rec.id,
            "sales_units_applied": units_to_reduce,
            "moves": moves,
        }
    )

    db.session.commit()
    flash("Reconcile applied to inventory (prepped lots reduced FIFO).", "success")
    return redirect(f"/items/{item.id}/reconcile")


@app.post("/reconcile/<int:rec_id>/unapply")
def reconcile_unapply(rec_id: int):
    guard = require_inventory_edit()
    if guard:
        return guard

    rec = ReconcileRecord.query.get_or_404(rec_id)
    item = Item.query.get_or_404(rec.item_id)

    if not rec.is_applied:
        flash("This reconcile is not applied.", "error")
        return redirect(f"/items/{item.id}/reconcile")

    consumptions = ReconcileConsumption.query.filter_by(rec_id=rec.id).all()
    if not consumptions:
        # still allow unapply to unlock if ledger missing
        rec.is_applied = False
        rec.applied_at = None
        db.session.commit()
        flash("Reconcile unlocked (no ledger found).", "success")
        return redirect(f"/items/{item.id}/reconcile")

    restore_prepped_lots(consumptions)

    # delete ledger rows
    for c in consumptions:
        db.session.delete(c)

    rec.is_applied = False
    rec.applied_at = None

    audit_log(
        action="reconcile_unapply",
        entity_type="ReconcileRecord",
        entity_id=rec.id,
        message=f"Unapplied reconcile from inventory for {item.name}",
        details={"item_id": item.id, "rec_id": rec.id}
    )

    db.session.commit()
    flash("Reconcile unapplied (inventory restored).", "success")
    return redirect(f"/items/{item.id}/reconcile")

# ---------------------------------
# RECONCILE EDIT / DELETE (FIXED)
# ---------------------------------
@app.get("/reconcile/<int:rec_id>/edit")
@app.get("/items/<int:item_id>/reconcile/<int:rec_id>/edit")
def reconcile_edit(rec_id: int, item_id: int | None = None):
    guard = require_inventory_edit()
    if guard:
        return guard

    rec, item = _load_reconcile_or_404(rec_id)
    inv_mode = get_item_mode(item)
    sellable_state = mode_sellable_state_key(inv_mode) or "prepped"
    reconcile_style = (inv_mode.reconcile_style if inv_mode else None) or "unit_count"

    # build list of current available sellable-state lots
    prepped_lots = (
        InventoryLot.query
        .filter(
            InventoryLot.item_id == item.id,
            InventoryLot.state == sellable_state,
            InventoryLot.is_consumed == False
        )
        .order_by(InventoryLot.received_date.asc(), InventoryLot.id.asc())
        .all()
    )

    selected_ids = parse_csv_ints(rec.source_prepped_lot_ids)

    prepped_rows = []
    for lot in prepped_lots:
        exp = compute_lot_expiration(item, lot)
        prepped_rows.append({
            "lot": lot,
            "expires_on": exp,
            "days_left": days_left(exp),
            "units": int(lot.count_units or 0),
            "selected": lot.id in set(selected_ids)
        })

    # ✅ For box_quantity style: provide available lots for box selection during edit
    available_lots_for_selection = []
    current_selected_lot_ids = []
    current_units_on_hand = 0
    if reconcile_style == "box_quantity":
        available_lots_for_selection = (
            InventoryLot.query
            .filter(
                InventoryLot.item_id == item.id,
                InventoryLot.is_consumed == False
            )
            .order_by(InventoryLot.received_date.asc(), InventoryLot.id.asc())
            .all()
        )
        current_selected_lot_ids = parse_csv_ints(rec.source_prepped_lot_ids)
        # Calculate current units on hand from all unconsumed lots
        units_per_box = item.default_units_per_box or 1
        for lot in available_lots_for_selection:
            lot_units = int(round((lot.quantity or 1) * units_per_box))
            current_units_on_hand += lot_units

    # Best-effort reconstruction of "qty sold" per pack unit for the edit
    # form's prefill — the record only stores the aggregate sales_units plus
    # (for unit_count-style records) 4 legacy positional columns, so this is
    # exact for a single pack unit and for the first 4 of a migrated item,
    # same fidelity limit the old form already had.
    pack_units = item.pack_units
    pack_qty_map = {}
    if len(pack_units) == 1 and pack_units[0].base_units_per_pack:
        pack_qty_map[pack_units[0].id] = round(rec.sales_units / pack_units[0].base_units_per_pack, 2)
    else:
        legacy_qtys = [rec.pack1_qty, rec.pack2_qty, rec.pack3_qty, rec.pack4_qty]
        for i, p in enumerate(pack_units[:4]):
            pack_qty_map[p.id] = legacy_qtys[i] or 0

    return render_template(
        "reconcile_edit.html",
        item=item,
        rec=rec,
        prepped_rows=prepped_rows,
        available_lots_for_selection=available_lots_for_selection,
        current_selected_lot_ids=current_selected_lot_ids,
        current_units_on_hand=current_units_on_hand,
        pack_qty_map=pack_qty_map,
        today=date.today().strftime("%Y-%m-%d"),
    )


@app.post("/reconcile/<int:rec_id>/edit")
def reconcile_edit_post(rec_id: int):
    guard = require_inventory_edit()
    if guard:
        return guard

    rec = ReconcileRecord.query.get_or_404(rec_id)
    item = Item.query.get_or_404(rec.item_id)
    inv_mode = get_item_mode(item)
    reconcile_style = (inv_mode.reconcile_style if inv_mode else None) or "unit_count"
    sellable_state = mode_sellable_state_key(inv_mode) or "prepped"

    event_date = parse_required_date(request.form.get("event_date"), rec.event_date or date.today())

    # ✅ box_quantity style: simple reconcile edit
    if reconcile_style == "box_quantity":
        # Undo old inventory effect first
        if rec.applied_lot_units:
            try:
                snapshot_old = json.loads(rec.applied_lot_units)
                if isinstance(snapshot_old, dict):
                    _undo_reconcile_inventory(snapshot_old)
            except Exception:
                pass

        actual_units = to_int(request.form.get("actual_units"), 0)
        notes = (request.form.get("notes") or "").strip() or None

        units_sold, pack_breakdown = _calc_sales_units_from_pack_units(item, request.form)

        # ✅ Get selected lots for generic_food (FIFO selection)
        lot_ids_list = request.form.getlist("generic_lot_ids") or []
        selected_ids = [int(x) for x in lot_ids_list if x.strip().isdigit()]
        
        # Preserve the original starting_units (don't recalculate on edit)
        starting_units = rec.starting_units
        missing_units = starting_units - units_sold - actual_units

        # Get selected lots for inventory update, or all if none selected
        if not selected_ids:
            all_lots = InventoryLot.query.filter(
                InventoryLot.item_id == item.id,
                InventoryLot.is_consumed == False
            ).order_by(InventoryLot.received_date.asc(), InventoryLot.id.asc()).all()
        else:
            all_lots = InventoryLot.query.filter(
                InventoryLot.item_id == item.id,
                InventoryLot.is_consumed == False,
                InventoryLot.id.in_(selected_ids)
            ).order_by(InventoryLot.received_date.asc(), InventoryLot.id.asc()).all()

        # 📸 SNAPSHOT: Capture BEFORE state for undo
        snapshot_before = {}
        for l in all_lots:
            snapshot_before[str(l.id)] = {
                "quantity": float(l.quantity or 1.0),
                "is_consumed": bool(l.is_consumed)
            }

        # Update inventory: distribute actual_units across lots (FIFO)
        units_remaining = actual_units
        
        for lot in all_lots:
            lot_units = int(round(lot.quantity or 1.0)) * int(item.default_units_per_box or 1)
            if units_remaining >= lot_units:
                # This lot is fully consumed
                lot.is_consumed = True
                units_remaining -= lot_units
            elif units_remaining > 0:
                lot.quantity = units_remaining / int(item.default_units_per_box or 1)
                units_remaining = 0
            else:
                lot.is_consumed = True

        # 📸 SNAPSHOT: Capture AFTER state
        snapshot_after = {}
        for l in all_lots:
            snapshot_after[str(l.id)] = {
                "quantity": float(l.quantity or 1.0),
                "is_consumed": bool(l.is_consumed)
            }

        # Update record
        rec.event_date = event_date
        rec.sales_units = int(units_sold)
        rec.actual_units = actual_units
        rec.missing_units = int(missing_units)
        rec.notes = notes
        rec.source_prepped_lot_ids = ",".join(str(i) for i in selected_ids) if selected_ids else None
        
        # Save snapshot for undo
        snapshot = {"before": snapshot_before, "after": snapshot_after}
        rec.applied_lot_units = json.dumps(snapshot, ensure_ascii=False)

        audit_log(
            action="update",
            entity_type="ReconcileRecord",
            entity_id=rec.id,
            message=f"Reconcile edited for {item.name} (generic_food)",
            details={
                "item_id": item.id,
                "event_date": event_date.strftime("%Y-%m-%d"),
                "starting_units": starting_units,
                "actual_units": actual_units,
                "units_sold": units_sold,
                "pack_breakdown": [{"name": p.name, "qty": qty} for p, qty in pack_breakdown],
                "missing_units": missing_units,
                "inventory_snapshot": snapshot,
            }
        )

        db.session.commit()
        flash("Count record updated.", "success")
        return redirect(f"/items/{item.id}/reconcile")

    # ✅ unit_count style: sellable-state lot reconcile edit
    lot_ids_list = request.form.getlist("prepped_lot_ids") or []
    selected_ids = [int(x) for x in lot_ids_list if x.strip().isdigit()]
    selected_lots = []
    if selected_ids:
        selected_lots = (
            InventoryLot.query
            .filter(
                InventoryLot.item_id == item.id,
                InventoryLot.state == sellable_state,
                InventoryLot.is_consumed == False,
                InventoryLot.id.in_(selected_ids),
            )
            .order_by(InventoryLot.received_date.asc(), InventoryLot.id.asc())
            .all()
        )

    if not selected_lots:
        flash("You must select the prepped lot(s) you’re counting/selling from.", "error")
        return redirect(f"/reconcile/{rec.id}/edit")

    starting_units = sum(int(l.count_units or 0) for l in selected_lots)

    sales_units, pack_breakdown = _calc_sales_units_from_pack_units(item, request.form)
    legacy_qtys = [qty for _, qty in pack_breakdown[:4]] + [0, 0, 0, 0]
    p1, p2, p3, p4 = legacy_qtys[:4]

    expected_units = starting_units - sales_units
    actual_units = to_int(request.form.get("actual_units"), 0)
    missing_units = expected_units - actual_units

    notes = (request.form.get("notes") or "").strip() or None

    before = {
        "event_date": rec.event_date.strftime("%Y-%m-%d") if rec.event_date else None,
        "starting_units": rec.starting_units,
        "pack1_qty": rec.pack1_qty, "pack2_qty": rec.pack2_qty, "pack3_qty": rec.pack3_qty, "pack4_qty": rec.pack4_qty,
        "sales_units": rec.sales_units,
        "expected_units": rec.expected_units,
        "actual_units": rec.actual_units,
        "missing_units": rec.missing_units,
        "source_prepped_lot_ids": rec.source_prepped_lot_ids,
        "notes": rec.notes,
        "applied_lot_units": rec.applied_lot_units,
    }

    rec.event_date = event_date
    rec.starting_units = starting_units
    rec.pack1_qty = p1
    rec.pack2_qty = p2
    rec.pack3_qty = p3
    rec.pack4_qty = p4
    rec.sales_units = sales_units
    rec.expected_units = expected_units
    rec.actual_units = actual_units
    rec.missing_units = missing_units
    rec.source_prepped_lot_ids = ",".join(str(i) for i in selected_ids)
    rec.notes = notes

    # ✅ Re-apply inventory using the edited values
    snapshot_new = _apply_reconcile_inventory(item.id, selected_ids, actual_units, sellable_state)
    rec.applied_lot_units = json.dumps(snapshot_new, ensure_ascii=False)

    audit_log(
        action="reconcile_update",
        entity_type="ReconcileRecord",
        entity_id=rec.id,
        message=f"Reconcile updated for {item.name} (inventory updated)",
        details={"item_id": item.id, "before": before, "after": {
            "event_date": event_date.strftime("%Y-%m-%d"),
            "starting_units": starting_units,
            "pack1_qty": p1, "pack2_qty": p2, "pack3_qty": p3, "pack4_qty": p4,
            "pack_breakdown": [{"name": p.name, "qty": qty} for p, qty in pack_breakdown],
            "sales_units": sales_units,
            "expected_units": expected_units,
            "actual_units": actual_units,
            "missing_units": missing_units,
            "source_prepped_lot_ids": selected_ids,
            "notes": notes,
            "inventory_snapshot": snapshot_new,
        }},
    )

    db.session.commit()
    flash("Reconcile updated and inventory updated.", "success")
    return redirect(f"/items/{item.id}/reconcile")



@app.post("/reconcile/<int:rec_id>/delete")
def reconcile_delete(rec_id: int):
    guard = require_inventory_edit()
    if guard:
        return guard

    rec = ReconcileRecord.query.get_or_404(rec_id)
    item_id = rec.item_id
    item = Item.query.get_or_404(item_id)
    inv_mode = get_item_mode(item)
    reconcile_style = (inv_mode.reconcile_style if inv_mode else None) or "unit_count"

    # 📸 For box_quantity style: Restore to BEFORE state, then re-apply remaining reconciles
    if reconcile_style == "box_quantity":
        # Step 1: Restore lots to their state BEFORE this reconcile was applied
        if rec.applied_lot_units:
            try:
                snapshot = json.loads(rec.applied_lot_units)
                _undo_reconcile_inventory(snapshot)
                print(f"DEBUG DELETE: Restored to BEFORE state using snapshot")
            except Exception as e:
                print(f"Error restoring BEFORE state for reconcile {rec_id}: {e}")
                import traceback
                traceback.print_exc()
        
        # Step 2: Re-apply all remaining reconciles in chronological order
        remaining_reconciles = ReconcileRecord.query.filter(
            ReconcileRecord.item_id == item_id,
            ReconcileRecord.id != rec_id
        ).order_by(ReconcileRecord.event_date.asc(), ReconcileRecord.id.asc()).all()
        
        print(f"DEBUG DELETE: Re-applying {len(remaining_reconciles)} remaining reconciles")
        
        for remaining_rec in remaining_reconciles:
            lot_ids = parse_csv_ints(remaining_rec.source_prepped_lot_ids)
            if lot_ids:
                # Get the lots in FIFO order
                all_lots = InventoryLot.query.filter(InventoryLot.item_id == item_id).all()
                fifo_lots = [l for l in all_lots if l.id in lot_ids]
                fifo_lots.sort(key=lambda x: (x.received_date, x.id))
                
                # Re-apply this reconcile
                units_per_box = int(item.default_units_per_box or 1)
                actual_units = remaining_rec.actual_units or 0
                units_remaining = actual_units
                
                for lot in fifo_lots:
                    lot_units = int(round(lot.quantity or 1.0)) * units_per_box
                    if units_remaining >= lot_units:
                        lot.is_consumed = True
                        units_remaining -= lot_units
                    elif units_remaining > 0:
                        new_quantity = units_remaining / units_per_box
                        lot.quantity = max(0, new_quantity)
                        if new_quantity <= 0:
                            lot.is_consumed = True
                        units_remaining = 0
                    else:
                        lot.is_consumed = True
                
                print(f"DEBUG DELETE: Re-applied reconcile {remaining_rec.id}")
        
        print(f"DEBUG DELETE: Inventory recalculated for item {item_id}")
    else:
        # For prepped items: use the snapshot undo mechanism
        if rec.applied_lot_units:
            try:
                snapshot = json.loads(rec.applied_lot_units)
                if isinstance(snapshot, dict):
                    _undo_reconcile_inventory(snapshot)
            except Exception as e:
                print(f"Error undoing reconcile {rec_id}: {e}")
                import traceback
                traceback.print_exc()
                flash(f"Warning: Error restoring inventory: {e}", "warning")

    audit_log(
        action="reconcile_delete",
        entity_type="ReconcileRecord",
        entity_id=rec.id,
        message="Reconcile deleted (inventory recalculated)",
        details={
            "item_id": item_id,
            "event_date": rec.event_date.strftime("%Y-%m-%d") if rec.event_date else None,
            "starting_units": rec.starting_units,
            "sales_units": rec.sales_units,
            "actual_units": rec.actual_units,
            "missing_units": rec.missing_units,
            "source_prepped_lot_ids": rec.source_prepped_lot_ids,
            "applied_lot_units": rec.applied_lot_units,
        },
    )

    db.session.delete(rec)
    db.session.commit()
    flash("Reconcile deleted and inventory restored.", "success")
    return redirect(f"/items/{item_id}/reconcile")

# ============================================================
# ROLE MANAGEMENT (ADMIN ONLY)
# ============================================================
@app.get("/admin/roles")
def roles_page():
    guard = require_admin()
    if guard:
        return guard
    
    roles = Role.query.order_by(Role.name).all()
    return render_template("roles.html", roles=roles)

@app.get("/admin/roles/new")
def new_role_page():
    guard = require_admin()
    if guard:
        return guard
    
    role = None
    return render_template("role_form.html", role=role)

@app.get("/admin/roles/<int:role_id>/edit")
def edit_role_page(role_id):
    guard = require_admin()
    if guard:
        return guard
    
    role = Role.query.get(role_id)
    if not role:
        return "Role not found", 404
    
    return render_template("role_form.html", role=role)

@app.post("/admin/roles/create")
def create_role():
    guard = require_admin()
    if guard:
        return guard
    
    try:
        name = (request.form.get("name") or "").strip()
        if not name:
            flash("Role name required", "error")
            return redirect("/admin/roles/new")
        
        if Role.query.filter_by(name=name).first():
            flash("Role name already exists", "error")
            return redirect("/admin/roles/new")
        
        # Collect permissions - first try JSON, then fall back to form data
        permissions = {}
        permissions_json = request.form.get("permissions", "")
        
        if permissions_json:
            try:
                permissions = json.loads(permissions_json)
                if not isinstance(permissions, dict):
                    permissions = {}
            except Exception as e:
                print(f"DEBUG: Failed to parse JSON permissions: {e}, falling back to form data")
                permissions = {}
        
        # If we don't have permissions yet, collect from form data
        if not permissions:
            for key in request.form.keys():
                if key.startswith('can_'):
                    # Checkbox values are typically 'on' if checked, absent if not
                    permissions[key] = request.form.get(key) in ('on', 'true', '1', 'yes')
        
        print(f"DEBUG: Creating role '{name}' with {len([p for p in permissions.values() if p])} permissions: {permissions}")
        
        role = Role(name=name, is_admin=False, permissions=permissions)
        db.session.add(role)
        db.session.commit()
        
        audit_log("create", "Role", role.id, f"Created role '{name}'", {"permissions": permissions})
        
        flash(f"Role '{name}' created successfully with {len([p for p in permissions.values() if p])} permissions", "success")
        return redirect("/admin/roles")
    except Exception as e:
        print(f"ERROR creating role: {str(e)}")
        flash(f"Error creating role: {str(e)}", "error")
        return redirect("/admin/roles/new")

@app.post("/admin/roles/<int:role_id>/update")
def update_role(role_id):
    guard = require_admin()
    if guard:
        return guard
    
    try:
        role = Role.query.get(role_id)
        if not role:
            flash("Role not found", "error")
            return redirect("/admin/roles")
        
        if role.is_admin:
            flash("Cannot modify admin role", "error")
            return redirect("/admin/roles")
        
        name = (request.form.get("name") or "").strip()
        if not name:
            flash("Role name required", "error")
            return redirect(f"/admin/roles/{role_id}/edit")
        
        # Check for duplicate name (different from current role)
        existing = Role.query.filter_by(name=name).first()
        if existing and existing.id != role_id:
            flash("Role name already exists", "error")
            return redirect(f"/admin/roles/{role_id}/edit")
        
        old_name = role.name
        role.name = name
        
        # Collect permissions - first try JSON, then fall back to form data
        permissions = {}
        permissions_json = request.form.get("permissions", "")
        
        if permissions_json:
            try:
                permissions = json.loads(permissions_json)
                if not isinstance(permissions, dict):
                    permissions = {}
            except Exception as e:
                print(f"DEBUG: Failed to parse JSON permissions: {e}, falling back to form data")
                permissions = {}
        
        # If we don't have permissions yet, collect from form data
        if not permissions:
            for key in request.form.keys():
                if key.startswith('can_'):
                    # Checkbox values are typically 'on' if checked, absent if not
                    permissions[key] = request.form.get(key) in ('on', 'true', '1', 'yes')
        
        print(f"DEBUG: Updating role '{old_name}' to '{name}' with {len([p for p in permissions.values() if p])} permissions: {permissions}")
        
        role.permissions = permissions
        
        db.session.commit()
        
        audit_log("update", "Role", role.id, f"Updated role '{old_name}' to '{name}'", {"permissions": permissions})
        
        flash(f"Role '{name}' updated successfully with {len([p for p in permissions.values() if p])} permissions", "success")
        return redirect("/admin/roles")
    except Exception as e:
        print(f"ERROR updating role: {str(e)}")
        flash(f"Error updating role: {str(e)}", "error")
        return redirect(f"/admin/roles/{role_id}/edit")

@app.post("/admin/roles/<int:role_id>/delete")
def delete_role(role_id):
    guard = require_admin()
    if guard:
        return guard
    
    try:
        role = Role.query.get(role_id)
        if not role:
            flash("Role not found", "error")
            return redirect("/admin/roles")
        
        if role.is_admin:
            flash("Cannot delete admin role", "error")
            return redirect("/admin/roles")
        
        # Check if any users have this role
        user_count = User.query.filter_by(role_id=role_id).count()
        if user_count > 0:
            flash(f"{user_count} users have this role. Reassign them first.", "error")
            return redirect("/admin/roles")
        
        role_name = role.name
        db.session.delete(role)
        db.session.commit()
        
        audit_log("delete", "Role", role_id, f"Deleted role '{role_name}'")
        
        flash(f"Role '{role_name}' deleted successfully", "success")
        return redirect("/admin/roles")
    except Exception as e:
        flash(f"Error deleting role: {str(e)}", "error")
        return redirect("/admin/roles")

@app.get("/admin/roles/<int:role_id>/data")
def get_role_data(role_id):
    guard = require_admin()
    if guard:
        return guard
    
    try:
        role = Role.query.get(role_id)
        if not role:
            return jsonify({"error": "Role not found"}), 404
        
        return jsonify({
            "id": role.id,
            "name": role.name,
            "is_admin": role.is_admin,
            "permissions": role.permissions or {}
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500

# ============================================================
# AUDIT HISTORY PAGE (your filter/search kept + made stable)
# ============================================================
# ============================================================
# AUDIT HISTORY PAGE
# ============================================================
@app.get("/audit")
def audit_history():
    guard = require_view_access()
    if guard:
        return guard

    q = (request.args.get("q") or "").strip()
    user_q = (request.args.get("user") or "").strip()
    action = (request.args.get("action") or "").strip().lower()
    entity = (request.args.get("entity") or "").strip()
    page_q = (request.args.get("page") or "").strip()
    date_from = (request.args.get("from") or "").strip()
    date_to = (request.args.get("to") or "").strip()

    query = AuditLog.query

    if q:
        like = f"%{q}%"
        query = query.filter(
            (AuditLog.message.ilike(like)) |
            (AuditLog.details.ilike(like)) |
            (AuditLog.entity_type.ilike(like)) |
            (func.cast(AuditLog.entity_id, db.String).ilike(like))
        )

    if user_q:
        like = f"%{user_q}%"
        query = query.filter(AuditLog.actor_name.ilike(like))

    if action:
        query = query.filter(AuditLog.action == action)

    if entity:
        query = query.filter(AuditLog.entity_type == entity)

    if page_q:
        like = f"%{page_q}%"
        query = query.filter(
            (AuditLog.page.ilike(like)) |
            (AuditLog.page_title.ilike(like))
        )

    # date filters treat input as local dates
    if date_from:
        try:
            d = datetime.strptime(date_from, "%Y-%m-%d")
            query = query.filter(AuditLog.created_at >= d)
        except Exception:
            pass

    if date_to:
        try:
            d = datetime.strptime(date_to, "%Y-%m-%d") + timedelta(days=1)
            query = query.filter(AuditLog.created_at < d)
        except Exception:
            pass

    logs = query.order_by(AuditLog.created_at.desc(), AuditLog.id.desc()).limit(500).all()

    actions = [r[0] for r in db.session.query(AuditLog.action).distinct().order_by(AuditLog.action.asc()).all()]
    entities = [r[0] for r in db.session.query(AuditLog.entity_type).distinct().order_by(AuditLog.entity_type.asc()).all()]

    return render_template(
        "audit.html",
        logs=logs,
        q=q,
        user_q=user_q,
        action=action,
        entity=entity,
        page_q=page_q,
        date_from=date_from,
        date_to=date_to,
        actions=actions,
        entities=entities,
    )


# ============================================================
# SETTINGS
# ============================================================

@app.get("/settings")
def settings_page():
    guard = require_inventory_edit()
    if guard:
        return guard
    categories = ItemSetting.query.filter_by(setting_type="category").order_by(
        ItemSetting.display_order.asc(), ItemSetting.value.asc()).all()
    units = ItemSetting.query.filter_by(setting_type="unit").order_by(
        ItemSetting.display_order.asc(), ItemSetting.value.asc()).all()

    # How many items currently use each value — shown in the list so it's
    # obvious before you try to delete one, and used to drive the reassign flow.
    cat_counts = dict(db.session.query(Item.category, func.count(Item.id)).group_by(Item.category).all())
    unit_counts = dict(db.session.query(Item.unit, func.count(Item.id)).group_by(Item.unit).all())
    suppliers = Supplier.query.order_by(Supplier.name.asc()).all()
    # slug -> name for any custom Inventory Mode, so category badges show a
    # real name instead of a raw slug like "liquor_cases"
    mode_names = {m.slug: m.name for m in InventoryMode.query.all()}

    return render_template("settings.html", categories=categories, units=units,
                           cat_counts=cat_counts, unit_counts=unit_counts, suppliers=suppliers,
                           mode_names=mode_names,
                           business_name_setting=get_app_setting("business_name"))


@app.post("/settings/general/save")
def settings_save_general():
    guard = require_inventory_edit()
    if guard:
        return jsonify(error="Permission denied"), 403
    data = request.get_json() or {}
    name = (data.get("business_name") or "").strip()
    if not name:
        return jsonify(error="Business name can't be blank"), 400
    row = AppSetting.query.get("business_name")
    if row:
        row.value = name
    else:
        db.session.add(AppSetting(key="business_name", value=name))
    db.session.commit()
    return jsonify(success=True, business_name=name)


def _apply_setting_fields(row, data):
    """Apply all editable fields from a JSON payload onto an ItemSetting row."""
    row.description = (data.get("description") or "").strip() or None
    if row.setting_type == "category":
        mode = (data.get("inv_mode") or "").strip().lower()
        row.inv_mode = mode if get_mode_by_slug(mode) else None
        sm = (data.get("default_sales_mode") or "simple").strip().lower()
        row.default_sales_mode = sm if sm in ("simple", "packs_4") else "simple"
        row.has_reconcile = bool(data.get("has_reconcile"))
        row.has_locations = bool(data.get("has_locations"))
        row.has_cooler_stock = bool(data.get("has_cooler_stock"))
        # state / storage labels — store None when blank so defaults kick in
        def _lbl(key): return (data.get(key) or "").strip() or None
        row.state_label_raw       = _lbl("state_label_raw")
        row.state_label_prepped   = _lbl("state_label_prepped")
        row.storage_label_freezer = _lbl("storage_label_freezer")
        row.storage_label_cooler  = _lbl("storage_label_cooler")
        row.storage_label_out     = _lbl("storage_label_out")
        # appearance
        row.icon  = (data.get("icon") or "").strip() or None
        row.color = (data.get("color") or "").strip() or None
        # new-item defaults
        par_raw = data.get("default_par_level")
        try:
            row.default_par_level = int(par_raw) if par_raw not in (None, "") else None
        except (TypeError, ValueError):
            row.default_par_level = None
        supplier_raw = data.get("default_supplier_id")
        try:
            row.default_supplier_id = int(supplier_raw) if supplier_raw not in (None, "", 0) else None
        except (TypeError, ValueError):
            row.default_supplier_id = None
    elif row.setting_type == "unit":
        row.abbreviation = (data.get("abbreviation") or "").strip() or None


@app.post("/settings/item-options/add")
def settings_add_option():
    guard = require_inventory_edit()
    if guard:
        return jsonify(error="Permission denied"), 403
    data = request.get_json() or {}
    stype = (data.get("type") or "").strip().lower()
    value = (data.get("value") or "").strip()
    if stype not in ("category", "unit") or not value:
        return jsonify(error="Invalid input"), 400
    if ItemSetting.query.filter_by(setting_type=stype, value=value).first():
        return jsonify(error="Already exists"), 409
    max_order = db.session.query(db.func.max(ItemSetting.display_order)).filter_by(
        setting_type=stype).scalar() or 0
    row = ItemSetting(setting_type=stype, value=value, display_order=max_order + 1)
    _apply_setting_fields(row, data)
    db.session.add(row)
    db.session.commit()
    return jsonify(success=True, **row.to_dict())


@app.post("/settings/item-options/<int:opt_id>/edit")
def settings_edit_option(opt_id):
    guard = require_inventory_edit()
    if guard:
        return jsonify(error="Permission denied"), 403
    row = ItemSetting.query.get_or_404(opt_id)
    data = request.get_json() or {}
    value = (data.get("value") or "").strip()
    if not value:
        return jsonify(error="Value required"), 400
    clash = ItemSetting.query.filter_by(setting_type=row.setting_type, value=value).first()
    if clash and clash.id != opt_id:
        return jsonify(error="Already exists"), 409
    row.value = value
    _apply_setting_fields(row, data)
    db.session.commit()
    return jsonify(success=True, **row.to_dict())


@app.post("/settings/item-options/<int:opt_id>/move")
def settings_move_option(opt_id):
    """Swap this row's display_order with its immediate neighbor (up/down)
    so category/unit lists can be reordered without hand-editing numbers."""
    guard = require_inventory_edit()
    if guard:
        return jsonify(error="Permission denied"), 403
    row = ItemSetting.query.get_or_404(opt_id)
    direction = (request.get_json() or {}).get("direction")
    if direction not in ("up", "down"):
        return jsonify(error="Invalid direction"), 400

    siblings = ItemSetting.query.filter_by(setting_type=row.setting_type).order_by(
        ItemSetting.display_order.asc(), ItemSetting.value.asc()).all()
    idx = next((i for i, s in enumerate(siblings) if s.id == row.id), None)
    if idx is None:
        return jsonify(error="Not found"), 404

    swap_idx = idx - 1 if direction == "up" else idx + 1
    if swap_idx < 0 or swap_idx >= len(siblings):
        return jsonify(success=True)  # already at the edge — no-op

    other = siblings[swap_idx]
    row.display_order, other.display_order = other.display_order, row.display_order
    # Guard against ties (rows sharing a display_order from older data) —
    # ensure the swap actually changes relative order.
    if row.display_order == other.display_order:
        row.display_order, other.display_order = swap_idx, idx
    db.session.commit()
    return jsonify(success=True)


@app.post("/settings/item-options/<int:opt_id>/duplicate")
def settings_duplicate_option(opt_id):
    """Clone a category's (or unit's) full config — mode, reconcile/locations,
    labels, appearance, defaults, and for categories its Custom Field
    definitions too — under a new name. Setting up a near-identical category
    from scratch is tedious; this makes 'one like that but different' fast."""
    guard = require_inventory_edit()
    if guard:
        return jsonify(error="Permission denied"), 403
    row = ItemSetting.query.get_or_404(opt_id)

    data = request.get_json() or {}
    new_value = (data.get("value") or "").strip() or f"{row.value} Copy"
    if ItemSetting.query.filter_by(setting_type=row.setting_type, value=new_value).first():
        return jsonify(error=f'"{new_value}" already exists'), 409

    max_order = db.session.query(db.func.max(ItemSetting.display_order)).filter_by(
        setting_type=row.setting_type).scalar() or 0

    clone = ItemSetting(
        setting_type=row.setting_type, value=new_value, display_order=max_order + 1,
        description=row.description, inv_mode=row.inv_mode, default_sales_mode=row.default_sales_mode,
        has_reconcile=row.has_reconcile, has_locations=row.has_locations,
        state_label_raw=row.state_label_raw, state_label_prepped=row.state_label_prepped,
        storage_label_freezer=row.storage_label_freezer, storage_label_cooler=row.storage_label_cooler,
        storage_label_out=row.storage_label_out,
        icon=row.icon, color=row.color,
        default_par_level=row.default_par_level, default_supplier_id=row.default_supplier_id,
        abbreviation=row.abbreviation,
    )
    db.session.add(clone)
    db.session.flush()

    if row.setting_type == "category":
        for f in _get_cat_fields(row.value):
            db.session.add(CategoryField(
                category=new_value, field_key=f.field_key, label=f.label,
                field_type=f.field_type, unit_suffix=f.unit_suffix, formula=f.formula,
                display_order=f.display_order,
            ))

    db.session.commit()
    return jsonify(success=True, **clone.to_dict())


@app.get("/settings/categories.json")
def settings_categories_json():
    """Return all categories with their properties as JSON (used by item form)."""
    cats = ItemSetting.query.filter_by(setting_type="category").order_by(
        ItemSetting.display_order.asc(), ItemSetting.value.asc()).all()
    return jsonify([c.to_dict() for c in cats])


def _items_using_setting(row: "ItemSetting"):
    """Items currently referencing this category/unit value (a plain string
    field on Item — not a foreign key — so deleting the setting row silently
    orphans them unless we check first)."""
    if row.setting_type == "category":
        return Item.query.filter_by(category=row.value)
    if row.setting_type == "unit":
        return Item.query.filter_by(unit=row.value)
    return Item.query.filter_by(id=-1)  # never matches


@app.post("/settings/item-options/<int:opt_id>/delete")
def settings_delete_option(opt_id):
    guard = require_inventory_edit()
    if guard:
        return jsonify(error="Permission denied"), 403
    row = ItemSetting.query.get_or_404(opt_id)

    count = _items_using_setting(row).count()
    if count > 0:
        return jsonify(
            error=f'{count} item{"s" if count != 1 else ""} still {"use" if count != 1 else "uses"} "{row.value}". '
                  f'Reassign them to another {row.setting_type} first, then delete.',
            in_use=True, count=count
        ), 409

    db.session.delete(row)
    db.session.commit()
    return jsonify(success=True)


@app.post("/settings/item-options/<int:opt_id>/reassign-and-delete")
def settings_reassign_and_delete_option(opt_id):
    """Bulk-move every item off this category/unit onto another existing one,
    then delete the now-unused row. Lets Settings recover from the 'items
    are stuck on a deleted category' situation instead of dead-ending."""
    guard = require_inventory_edit()
    if guard:
        return jsonify(error="Permission denied"), 403
    row = ItemSetting.query.get_or_404(opt_id)

    data = request.get_json() or {}
    new_value = (data.get("new_value") or "").strip()
    if not new_value:
        return jsonify(error="Pick a replacement value"), 400
    if new_value == row.value:
        return jsonify(error="Pick a different value to reassign to"), 400

    target = ItemSetting.query.filter_by(setting_type=row.setting_type, value=new_value).first()
    if not target:
        return jsonify(error=f'"{new_value}" is not a known {row.setting_type}'), 400

    items = _items_using_setting(row).all()
    for item in items:
        if row.setting_type == "category":
            item.category = new_value
        else:
            item.unit = new_value

    db.session.delete(row)
    db.session.commit()
    return jsonify(success=True, reassigned=len(items))


# ============================================================
# CATEGORY CUSTOM FIELDS (Settings > Edit Category)
# ============================================================
_VALID_FIELD_TYPES = {"number", "currency", "text", "formula", "date", "checkbox"}

def _slugify_field_key(label: str) -> str:
    key = re.sub(r"[^a-z0-9]+", "_", label.strip().lower()).strip("_")
    return key or "field"

def _unique_field_key(category: str, label: str, exclude_id: int | None = None) -> str:
    base = _slugify_field_key(label)
    key = base
    n = 2
    while True:
        q = CategoryField.query.filter_by(category=category, field_key=key)
        if exclude_id is not None:
            q = q.filter(CategoryField.id != exclude_id)
        if not q.first():
            return key
        key = f"{base}_{n}"
        n += 1


@app.get("/settings/category-fields.json")
def settings_category_fields_json():
    """Return all custom fields grouped by category, e.g. {'Liquor': [...]}. Used by the item form."""
    fields = CategoryField.query.order_by(
        CategoryField.category.asc(), CategoryField.display_order.asc(), CategoryField.id.asc()).all()
    grouped: dict[str, list] = {}
    for f in fields:
        grouped.setdefault(f.category, []).append(f.to_dict())
    return jsonify(grouped)


@app.post("/settings/category-fields/add")
def settings_add_category_field():
    guard = require_inventory_edit()
    if guard:
        return jsonify(error="Permission denied"), 403

    data = request.get_json() or {}
    category = (data.get("category") or "").strip()
    label = (data.get("label") or "").strip()
    field_type = (data.get("field_type") or "").strip().lower()
    unit_suffix = (data.get("unit_suffix") or "").strip() or None
    formula = (data.get("formula") or "").strip() or None

    if not category or not label:
        return jsonify(error="Category and label are required"), 400
    if field_type not in _VALID_FIELD_TYPES:
        return jsonify(error="Invalid field type"), 400
    if field_type == "formula":
        if not formula:
            return jsonify(error="Formula is required for a formula field"), 400
        existing = _get_cat_fields(category)
        dummy_values = {f.field_key: 1.0 for f in existing if f.field_type in ("number", "currency")}
        try:
            evaluate_formula(formula, dummy_values)
        except FormulaError as e:
            return jsonify(error=f"Formula error: {e}"), 400
    else:
        formula = None

    max_order = db.session.query(db.func.max(CategoryField.display_order)).filter_by(
        category=category).scalar() or 0

    row = CategoryField(
        category=category,
        field_key=_unique_field_key(category, label),
        label=label,
        field_type=field_type,
        unit_suffix=unit_suffix,
        formula=formula,
        display_order=max_order + 1,
    )
    db.session.add(row)
    db.session.commit()
    return jsonify(success=True, **row.to_dict())


@app.post("/settings/category-fields/<int:field_id>/edit")
def settings_edit_category_field(field_id):
    guard = require_inventory_edit()
    if guard:
        return jsonify(error="Permission denied"), 403

    row = CategoryField.query.get_or_404(field_id)
    data = request.get_json() or {}
    label = (data.get("label") or "").strip()
    field_type = (data.get("field_type") or "").strip().lower()
    unit_suffix = (data.get("unit_suffix") or "").strip() or None
    formula = (data.get("formula") or "").strip() or None

    if not label:
        return jsonify(error="Label is required"), 400
    if field_type not in _VALID_FIELD_TYPES:
        return jsonify(error="Invalid field type"), 400
    if field_type == "formula":
        if not formula:
            return jsonify(error="Formula is required for a formula field"), 400
        existing = _get_cat_fields(row.category)
        dummy_values = {f.field_key: 1.0 for f in existing
                        if f.field_type in ("number", "currency") and f.id != row.id}
        try:
            evaluate_formula(formula, dummy_values)
        except FormulaError as e:
            return jsonify(error=f"Formula error: {e}"), 400
    else:
        formula = None

    row.label = label
    row.field_type = field_type
    row.unit_suffix = unit_suffix
    row.formula = formula
    db.session.commit()
    return jsonify(success=True, **row.to_dict())


@app.post("/settings/category-fields/<int:field_id>/delete")
def settings_delete_category_field(field_id):
    guard = require_inventory_edit()
    if guard:
        return jsonify(error="Permission denied"), 403

    row = CategoryField.query.get_or_404(field_id)
    ItemFieldValue.query.filter_by(category_field_id=row.id).delete()
    db.session.delete(row)
    db.session.commit()
    return jsonify(success=True)


# ============================================================
# INVENTORY MODES (Settings > Inventory Modes)
# ============================================================
def _unique_mode_slug(name: str, exclude_id: int | None = None) -> str:
    base = _slugify_field_key(name)
    slug = base
    n = 2
    while True:
        q = InventoryMode.query.filter_by(slug=slug)
        if exclude_id is not None:
            q = q.filter(InventoryMode.id != exclude_id)
        if not q.first():
            return slug
        slug = f"{base}_{n}"
        n += 1


def _resolve_on_hand_location_key(mode: "InventoryMode", locations_in: list) -> Optional[str]:
    """
    Match the admin's "On-Hand" radio pick (by position among non-blank submitted
    rows) against the freshly-synced mode.locations (same order via sort_order).
    Falls back to the last location if nothing was flagged.
    """
    non_blank = [l for l in (locations_in or []) if (l.get("label") or "").strip()]
    locs = list(mode.locations)  # ordered by sort_order via the relationship
    for i, l in enumerate(non_blank):
        if l.get("is_on_hand") and i < len(locs):
            return locs[i].key
    return locs[-1].key if locs else None


def _sync_mode_states_locations(mode: "InventoryMode", states_in: list, locations_in: list):
    """Diff-and-sync submitted state/location rows against existing ones.

    The Settings UI never sends back a `key` (it only knows labels), so rows
    are matched by key when present, else by case-insensitive label — this
    keeps keys stable across repeated saves as long as the label is
    unchanged. Without the label fallback, every save would treat every row
    as brand new and mint a fresh `_2`/`_3`/... suffixed key each time,
    silently orphaning any InventoryLot/ItemShelfLife/PrepBatch rows that
    reference the old key.
    """
    existing_states = {s.key: s for s in mode.states}
    existing_states_by_label = {s.label.strip().lower(): s for s in mode.states}
    seen_keys = set()
    for i, s in enumerate(states_in or []):
        label = (s.get("label") or "").strip()
        if not label:
            continue
        key = (s.get("key") or "").strip().lower()
        row = None
        if key and key in existing_states and existing_states[key].key not in seen_keys:
            row = existing_states[key]
        else:
            candidate = existing_states_by_label.get(label.lower())
            if candidate and candidate.key not in seen_keys:
                row = candidate
        if row:
            row.label = label
            row.sort_order = i
            row.is_sellable = bool(s.get("is_sellable"))
            seen_keys.add(row.key)
        else:
            new_key = _slugify_field_key(label)
            n = 2
            while new_key in existing_states or new_key in seen_keys:
                new_key = f"{_slugify_field_key(label)}_{n}"
                n += 1
            db.session.add(InventoryModeState(
                mode_id=mode.id, key=new_key, label=label, sort_order=i,
                is_sellable=bool(s.get("is_sellable"))))
            seen_keys.add(new_key)
    for key, row in existing_states.items():
        if key not in seen_keys:
            db.session.delete(row)

    existing_locs = {l.key: l for l in mode.locations}
    existing_locs_by_label = {l.label.strip().lower(): l for l in mode.locations}
    seen_loc_keys = set()
    for i, l in enumerate(locations_in or []):
        label = (l.get("label") or "").strip()
        if not label:
            continue
        key = (l.get("key") or "").strip().lower()
        row = None
        if key and key in existing_locs and existing_locs[key].key not in seen_loc_keys:
            row = existing_locs[key]
        else:
            candidate = existing_locs_by_label.get(label.lower())
            if candidate and candidate.key not in seen_loc_keys:
                row = candidate
        if row:
            row.label = label
            row.sort_order = i
            seen_loc_keys.add(row.key)
        else:
            new_key = _slugify_field_key(label)
            n = 2
            while new_key in existing_locs or new_key in seen_loc_keys:
                new_key = f"{_slugify_field_key(label)}_{n}"
                n += 1
            db.session.add(InventoryModeLocation(
                mode_id=mode.id, key=new_key, label=label, sort_order=i))
            seen_loc_keys.add(new_key)
    for key, row in existing_locs.items():
        if key not in seen_loc_keys:
            db.session.delete(row)


@app.get("/settings/inventory-modes.json")
def settings_inventory_modes_json():
    modes = InventoryMode.query.order_by(InventoryMode.display_order.asc(), InventoryMode.id.asc()).all()
    cat_counts = dict(db.session.query(ItemSetting.inv_mode, func.count(ItemSetting.id))
                       .filter_by(setting_type="category").group_by(ItemSetting.inv_mode).all())
    item_counts = dict(db.session.query(Item.prep_type, func.count(Item.id)).group_by(Item.prep_type).all())
    out = []
    for m in modes:
        d = m.to_dict()
        d["category_count"] = cat_counts.get(m.slug, 0)
        d["item_count"] = item_counts.get(m.slug, 0)
        out.append(d)
    return jsonify(out)


@app.post("/settings/inventory-modes/add")
def settings_add_inventory_mode():
    guard = require_inventory_edit()
    if guard:
        return jsonify(error="Permission denied"), 403

    data = request.get_json() or {}
    name = (data.get("name") or "").strip()
    engine = (data.get("engine") or "lot_tracking").strip().lower()
    if not name:
        return jsonify(error="Name is required"), 400
    if engine not in ("simple_count", "lot_tracking"):
        return jsonify(error="Invalid engine"), 400

    reconcile_style = (data.get("reconcile_style") or "unit_count").strip().lower()
    if reconcile_style not in ("unit_count", "box_quantity"):
        reconcile_style = "unit_count"

    default_sales_mode = (data.get("default_sales_mode") or "simple").strip().lower()
    if default_sales_mode not in ("simple", "packs_4"):
        default_sales_mode = "simple"

    max_order = db.session.query(db.func.max(InventoryMode.display_order)).scalar() or 0
    mode = InventoryMode(
        name=name, slug=_unique_mode_slug(name), engine=engine,
        description=(data.get("description") or "").strip() or None,
        reconcile_style=reconcile_style if engine == "lot_tracking" else None,
        on_hand_style=reconcile_style if engine == "lot_tracking" else None,
        default_sales_mode=default_sales_mode,
        default_has_reconcile=bool(data.get("default_has_reconcile")),
        default_has_locations=bool(data.get("default_has_locations")),
        sums_all_locations=bool(data.get("sums_all_locations")),
        display_order=max_order + 1,
    )
    db.session.add(mode)
    db.session.flush()

    if engine == "lot_tracking":
        locations_in = data.get("locations") or []
        _sync_mode_states_locations(mode, data.get("states") or [], locations_in)
        db.session.flush()
        db.session.expire(mode, ["states", "locations"])
        # on-hand state = the sellable one if marked, else the last state (matches legacy "prepped" convention)
        sellable = next((s.key for s in mode.states if s.is_sellable), None)
        mode.on_hand_state_key = sellable or (mode.states[-1].key if mode.states else None)
        mode.on_hand_location_key = _resolve_on_hand_location_key(mode, locations_in)

    db.session.commit()
    return jsonify(success=True, **mode.to_dict())


@app.post("/settings/inventory-modes/<int:mode_id>/edit")
def settings_edit_inventory_mode(mode_id):
    guard = require_inventory_edit()
    if guard:
        return jsonify(error="Permission denied"), 403

    mode = InventoryMode.query.get_or_404(mode_id)
    data = request.get_json() or {}
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify(error="Name is required"), 400

    reconcile_style = (data.get("reconcile_style") or "unit_count").strip().lower()
    if reconcile_style not in ("unit_count", "box_quantity"):
        reconcile_style = "unit_count"

    default_sales_mode = (data.get("default_sales_mode") or "simple").strip().lower()
    if default_sales_mode not in ("simple", "packs_4"):
        default_sales_mode = "simple"

    mode.name = name
    mode.description = (data.get("description") or "").strip() or None
    mode.default_sales_mode = default_sales_mode
    mode.default_has_reconcile = bool(data.get("default_has_reconcile"))
    mode.default_has_locations = bool(data.get("default_has_locations"))
    mode.sums_all_locations = bool(data.get("sums_all_locations"))
    if mode.engine == "lot_tracking":
        locations_in = data.get("locations") or []
        _sync_mode_states_locations(mode, data.get("states") or [], locations_in)
        mode.reconcile_style = reconcile_style
        mode.on_hand_style = reconcile_style
        db.session.flush()
        db.session.expire(mode, ["states", "locations"])
        sellable = next((s.key for s in mode.states if s.is_sellable), None)
        mode.on_hand_state_key = sellable or (mode.states[-1].key if mode.states else None)
        mode.on_hand_location_key = _resolve_on_hand_location_key(mode, locations_in)

    db.session.commit()
    return jsonify(success=True, **mode.to_dict())


@app.post("/settings/inventory-modes/<int:mode_id>/delete")
def settings_delete_inventory_mode(mode_id):
    guard = require_inventory_edit()
    if guard:
        return jsonify(error="Permission denied"), 403

    mode = InventoryMode.query.get_or_404(mode_id)

    in_use_category = ItemSetting.query.filter_by(setting_type="category", inv_mode=mode.slug).first()
    in_use_item = Item.query.filter_by(prep_type=mode.slug).first()
    if in_use_category or in_use_item:
        return jsonify(error="This mode is still assigned to a category or item — reassign those first."), 409

    db.session.delete(mode)
    db.session.commit()
    return jsonify(success=True)


# ============================================================
# UNIT CONVERSION (Settings > Unit Conversion)
# ============================================================
@app.get("/settings/unit-conversions.json")
def settings_unit_conversions_json():
    items = Item.query.order_by(Item.category.asc(), Item.name.asc()).all()
    out = []
    for item in items:
        cfg = item.unit_config
        out.append({
            "item_id": item.id,
            "item_name": item.name,
            "category": item.category,
            "receiving_unit": cfg.receiving_unit if cfg else None,
            "base_unit": cfg.base_unit if cfg else None,
            "conversion_type": cfg.conversion_type if cfg else "fixed",
            "fixed_ratio": cfg.fixed_ratio if cfg else None,
            "pack_units": [p.to_dict() for p in item.pack_units],
        })
    return jsonify(out)


@app.post("/settings/unit-conversions/<int:item_id>/save")
def settings_save_unit_conversion(item_id):
    guard = require_inventory_edit()
    if guard:
        return jsonify(error="Permission denied"), 403

    item = Item.query.get_or_404(item_id)
    data = request.get_json() or {}

    receiving_unit = (data.get("receiving_unit") or "").strip() or None
    base_unit = (data.get("base_unit") or "").strip() or None
    conversion_type = (data.get("conversion_type") or "fixed").strip().lower()
    if conversion_type not in ("fixed", "variable"):
        conversion_type = "fixed"

    fixed_ratio = None
    if conversion_type == "fixed":
        try:
            fixed_ratio = float(data.get("fixed_ratio")) if data.get("fixed_ratio") not in (None, "") else None
        except (TypeError, ValueError):
            return jsonify(error="Fixed ratio must be a number"), 400

    cfg = item.unit_config
    if not cfg:
        cfg = ItemUnitConfig(item_id=item.id)
        db.session.add(cfg)
    cfg.receiving_unit = receiving_unit
    cfg.base_unit = base_unit
    cfg.conversion_type = conversion_type
    cfg.fixed_ratio = fixed_ratio

    # Replace the pack-unit list wholesale (no cross-references to preserve).
    ItemPackUnit.query.filter_by(item_id=item.id).delete()
    for i, p in enumerate(data.get("pack_units") or []):
        name = (p.get("name") or "").strip()
        try:
            mult = float(p.get("base_units_per_pack"))
        except (TypeError, ValueError):
            continue
        if not name or mult <= 0:
            continue
        db.session.add(ItemPackUnit(item_id=item.id, name=name, base_units_per_pack=mult, sort_order=i))

    db.session.commit()
    return jsonify(success=True)


# ============================================================
# INIT DB + MIGRATE + SEED
# ============================================================
def create_database_tables():
    # Multiple server workers can race between create_all's existence check and CREATE TABLE.
    for attempt in range(len(db.metadata.tables) + 1):
        try:
            db.create_all()
            return
        except OperationalError as exc:
            if (attempt == len(db.metadata.tables)
                    or not isinstance(exc.orig, sqlite3.OperationalError)
                    or not re.fullmatch(r"(?:table|index) .+ already exists", str(exc.orig), re.IGNORECASE)):
                raise
            app.logger.warning("Concurrent database initialization detected; retrying.")


with app.app_context():
    create_database_tables()
    try:
        run_migrations()
    except Exception:
        pass
    try:
        seed_item_settings()
    except Exception:
        pass
    try:
        seed_inventory_modes()
    except Exception:
        pass
    try:
        seed_item_unit_configs()
    except Exception:
        pass

    # Create default Admin role if it doesn't exist
    if not Role.query.filter_by(name="Admin").first():
        admin_role = Role(
            name="Admin",
            is_admin=True,
            permissions={
                "can_view_items": True,
                "can_edit_items": True,
                "can_delete_items": True,
                "can_view_lots": True,
                "can_edit_lots": True,
                "can_delete_lots": True,
                "can_view_orders": True,
                "can_create_orders": True,
                "can_delete_orders": True,
                "can_view_beers": True,
                "can_edit_beers": True,
                "can_delete_beers": True,
                "can_view_users": True,
                "can_create_users": True,
                "can_delete_users": True,
                "can_view_suppliers": True,
                "can_edit_suppliers": True,
                "can_delete_suppliers": True,
                "can_view_audit": True,
                "can_reconcile": True,
            }
        )
        db.session.add(admin_role)
        db.session.commit()

    if User.query.count() == 0:
        # Get the Admin role
        admin_role = Role.query.filter_by(name="Admin").first()
        db.session.add(User(
            username="owner",
            first_name="Draft",
            last_name="Room",
            role="admin",
            role_id=admin_role.id if admin_role else None,
            is_active=True,
            password_hash=generate_password_hash("ChangeMe123"),
        ))
        db.session.commit()

    if Item.query.count() == 0:
        db.session.add_all([
            Item(name="Wings", category="Food", prep_type="wings", unit="lb", sales_mode="packs_4",
                 raw_freezer_days=120, raw_cooler_days=3,
                 prepped_cooler_days=4, prepped_out_days=1),
            Item(name="Chicken Breast", category="Food", prep_type="raw_protein", unit="lb",
                 raw_freezer_days=180, raw_cooler_days=3,
                 prepped_cooler_days=3),
            Item(name="Mozzarella Sticks", category="Food", prep_type="portion_pack", unit="case",
                 raw_freezer_days=365,
                 prepped_cooler_days=3),
        ])
        db.session.commit()

if __name__ == "__main__":
    import os

    # Local dev default
    host = "127.0.0.1"
    port = 5000

    # Railway/production will provide PORT (and we must bind to 0.0.0.0)
    if os.environ.get("PORT"):
        host = "0.0.0.0"
        port = int(os.environ["PORT"])

    app.run(host=host, port=port, debug=True)
