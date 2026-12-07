"""Shared fixtures for the native PrionRead API tests.

They need a real Postgres: set PRIONREAD_TEST_DB to a scratch database URL
(e.g. postgresql://postgres@localhost:5546/postgres). Without it the tests
skip, so CI without a database stays green.

    client, ids = make_client(role="student")   # ids: {"admin":…, "student":…, "other":…}
"""
import os
import pathlib
import uuid

import pytest

DB_URL = os.environ.get("PRIONREAD_TEST_DB", "")
_SCHEMA = pathlib.Path(__file__).with_name("schema.sql").read_text()


def require_db():
    if not DB_URL:
        pytest.skip("PRIONREAD_TEST_DB not set")


def engine():
    from sqlalchemy import create_engine
    return create_engine(DB_URL, future=True)


def reset_db():
    """Fresh PrionRead tables with three users; returns their ids."""
    from sqlalchemy import text
    eng = engine()
    with eng.begin() as c:
        for t in ("notification_logs", "notification_rules", "bonus_credits", "bonus_allocations",
                  "evaluations", "article_summaries", "article_ratings", "user_articles"):
            c.execute(text(f"DROP TABLE IF EXISTS {t} CASCADE"))
        c.execute(text("DROP TABLE IF EXISTS articles CASCADE"))
        c.execute(text("DROP TABLE IF EXISTS users CASCADE"))
        raw = c.connection.cursor()
        raw.execute(_SCHEMA)
        ids = {k: str(uuid.uuid4()) for k in ("admin", "student", "other")}
        for k, role in (("admin", "admin"), ("student", "student"), ("other", "student")):
            c.execute(text("INSERT INTO users (id, name, email, password, role, year_started) "
                           "VALUES (:i, :n, :e, 'x', :r, 2024)"),
                      {"i": ids[k], "n": k.capitalize() + " User", "e": f"{k}@example.org", "r": role})
    eng.dispose()
    return ids


def make_client(role: str = "student", ids: dict | None = None):
    """Flask test client logged in as the 'admin' or 'student' user."""
    require_db()
    os.environ["PRIONREAD_NATIVE"] = "1"
    os.environ["DATABASE_URL"] = DB_URL
    from flask import Flask
    import importlib
    import database.config as dbc
    importlib.reload(dbc)                       # pick up DATABASE_URL
    import tools.prionread.native as native
    native.NATIVE = True
    import tools.prionread as pr
    from tools.prionread.native import register
    register()
    ids = ids or reset_db()
    app = Flask("prionread_native_test_" + uuid.uuid4().hex[:6])
    app.secret_key = "x"
    app.config["TESTING"] = True
    app.add_url_rule("/login", endpoint="auth.login", view_func=lambda: "login")
    app.add_url_rule("/", endpoint="home", view_func=lambda: "home")
    app.register_blueprint(pr.prionread_bp)
    client = app.test_client()
    with client.session_transaction() as s:
        s.update(logged_in=True, username=role, role="admin" if role == "admin" else "reader",
                 user_id=ids["admin" if role == "admin" else "student"], _chk=9e12)
    return client, ids
