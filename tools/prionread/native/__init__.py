"""PrionRead served natively by this Flask app.

PrionRead used to be a separate Node/Express service (prionread/backend)
that this app proxied to. Its React UI is kept as it is; this package
re-implements the Node API in Python under the very same URLs
(/prionread/api/...), on the same Postgres tables, so the UI cannot tell
the difference and no data is migrated.

Switch: env PRIONREAD_NATIVE=1 → these routes are registered and the proxy
to the Node backend is not used any more. Without it nothing here is
registered and PrionRead keeps going through the proxy, exactly as before.

Identity: the PrionLab session (no separate PrionRead login/JWT). The
PrionRead user is the row of the shared `users` table that
core.auth._lookup_db_user_id() resolves for the logged-in PrionLab user.
"""
import os

NATIVE = os.environ.get("PRIONREAD_NATIVE", "").strip().lower() in ("1", "true", "yes", "on")


def register() -> None:
    """Import every native API module so its routes attach to prionread_bp."""
    from . import auth_api  # noqa: F401
    import importlib
    for name in ("student_api", "admin_users_api", "admin_articles_api", "articles_api",
                 "reports_api", "bonus_api", "notifications_api", "jc_api"):
        try:
            importlib.import_module(f"{__name__}.{name}")
        except ModuleNotFoundError as exc:
            if exc.name != f"{__name__}.{name}":
                raise
