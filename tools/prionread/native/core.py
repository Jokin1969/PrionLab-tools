"""Shared helpers for the native PrionRead API (see package docstring).

Conventions every module follows:
  * routes are declared on `prionread_bp` with the path the Node router had,
    prefixed by /api (the blueprint already carries /prionread);
  * `@pr_auth` / `@pr_admin` replace the Node `authenticate` / `requireAdmin`
    middlewares and put the PrionRead user dict in `flask.g.pr_user`
    (keys: id, name, email, role, photo_url, year_started, created_at);
  * raw SQL through `db_session()` + sqlalchemy `text()` with named params —
    never string interpolation of values;
  * responses use the SAME JSON keys and HTTP codes as the Node controller,
    errors as {"error": "<message>"};
  * dates: DATEONLY columns → 'YYYY-MM-DD', timestamps → ISO 8601 (as
    Sequelize's toJSON did); use `iso()` / `row_json()`.
"""
from __future__ import annotations

import datetime as _dt
import decimal
import logging
import uuid
from functools import wraps
from typing import Any, Optional

from flask import g, jsonify, session
from sqlalchemy import text as sql_text

from database.config import db

logger = logging.getLogger(__name__)

USER_COLS = "id, name, email, role, photo_url, year_started, created_at"
# Exactly the attributes of the Sequelize Article model (its toJSON()).
ARTICLE_COLS = ("id, title, authors, year, journal, doi, pubmed_id, abstract, tags, is_milestone, "
                "is_flagged, color_label, priority, dropbox_path, dropbox_link, pdf_pages, "
                "created_at, updated_at")


def db_session():
    return db.Session()


def jerr(message: str, status: int = 400):
    return jsonify({"error": message}), status


def iso(v: Any) -> Any:
    """JSON-safe value the way Sequelize serialised it."""
    if isinstance(v, _dt.datetime):
        if v.tzinfo is None:
            v = v.replace(tzinfo=_dt.timezone.utc)
        return v.astimezone(_dt.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    if isinstance(v, _dt.date):
        return v.isoformat()
    if isinstance(v, uuid.UUID):
        return str(v)
    if isinstance(v, decimal.Decimal):
        return float(v)
    return v


def row_json(row, drop: tuple = ()) -> Optional[dict]:
    """A SQLAlchemy row/mapping as a plain JSON-safe dict."""
    if row is None:
        return None
    m = row._mapping if hasattr(row, "_mapping") else row
    return {k: iso(v) for k, v in m.items() if k not in drop}


def is_uuid(value: Any) -> bool:
    try:
        uuid.UUID(str(value))
        return True
    except (ValueError, TypeError, AttributeError):
        return False


def new_id() -> str:
    return str(uuid.uuid4())


# ── Identity ────────────────────────────────────────────────────────────────

def _load_user(user_id: str) -> Optional[dict]:
    s = db_session()
    try:
        row = s.execute(sql_text(f"SELECT {USER_COLS} FROM users WHERE id = CAST(:id AS uuid)"),
                        {"id": user_id}).mappings().first()
        return row_json(row)
    finally:
        s.close()


def current_user() -> Optional[dict]:
    """The PrionRead user behind the PrionLab session, or None.

    PrionLab administrators are PrionRead administrators even if their row
    in `users` says 'student' (that row is auto-provisioned on first use)."""
    if getattr(g, "pr_user", None) is not None:
        return g.pr_user
    if not session.get("logged_in"):
        return None
    try:
        from tools.prionvault._helpers import _viewer_id
        uid = _viewer_id()
    except Exception:
        logger.debug("prionread: could not resolve the session user", exc_info=True)
        uid = None
    if not uid:
        return None
    user = _load_user(str(uid))
    if not user:
        return None
    if session.get("role") == "admin":
        user["role"] = "admin"
    g.pr_user = user
    return user


def pr_auth(f):
    @wraps(f)
    def wrapper(*a, **kw):
        if current_user() is None:
            return jerr("Authorization token required", 401)
        return f(*a, **kw)
    return wrapper


def pr_admin(f):
    @wraps(f)
    def wrapper(*a, **kw):
        user = current_user()
        if user is None:
            return jerr("Authorization token required", 401)
        if user.get("role") != "admin":
            return jerr("Admin access required", 403)
        return f(*a, **kw)
    return wrapper


def user_id() -> str:
    return g.pr_user["id"]
