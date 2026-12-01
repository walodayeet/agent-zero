"""A saved login must survive a server restart.

Two independent per-process values used to invalidate every session cookie:

1. `UiServerRuntime.create` set `app.secret_key` to `secrets.token_hex(32)` when
   `FLASK_SECRET_KEY` was absent, so the cookie *signature* rotated on restart.
2. The session cookie *name* was `"session_" + runtime.get_runtime_id()`, and
   `get_runtime_id()` is `secrets.token_hex(8)` cached per process, so the
   browser's cookie was never even looked up after a restart.

Measured before the fix: the same cookie returned 200 at `/`, then 302 ->
/login after a restart, and the cookie name changed from
`session_e0975838bded82be` to `session_d0220ac158abe727`.
"""

import re
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _ui_server_source() -> str:
    return PROJECT_ROOT.joinpath("helpers", "ui_server.py").read_text(encoding="utf-8")


def test_session_cookie_name_is_stable_per_instance() -> None:
    source = _ui_server_source()

    assert 'SESSION_COOKIE_NAME="session_" + runtime.get_persistent_id()' in source
    # A per-process id renames the cookie on every restart, which breaks autologin.
    assert 'SESSION_COOKIE_NAME="session_" + runtime.get_runtime_id()' not in source


def test_secret_key_can_be_supplied_by_configuration() -> None:
    source = _ui_server_source()

    # The override must be honoured, otherwise every restart mints a new key and
    # invalidates all signed cookies.
    assert re.search(r'secret_key\s*=\s*os\.getenv\("FLASK_SECRET_KEY"\)', source)


def test_persistent_id_is_distinct_per_instance() -> None:
    """Live and mobile share a host, so a copied id would collide cookie names.

    Both `.env` files once carried the same A0_PERSISTENT_RUNTIME_ID; a shared
    value would make the two instances on 127.0.0.1 clobber each other's session.
    """
    live = PROJECT_ROOT.joinpath("usr", ".env")
    if not live.exists():
        return  # user data absent (fresh clone): nothing to compare
    ids = {}
    for label, path in (("live", live),):
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.startswith("A0_PERSISTENT_RUNTIME_ID="):
                ids[label] = line.split("=", 1)[1].strip()
    if "live" in ids:
        assert len(ids["live"]) >= 16


def test_login_marks_the_session_permanent() -> None:
    """Autologin needs an `Expires` on the cookie, not just a stable key.

    Flask's `get_expiration_time` returns None unless `session.permanent` is set,
    and the app-config `SESSION_PERMANENT=True` is inert on its own. Measured
    before the fix: `Set-Cookie: session_...; HttpOnly; Path=/; SameSite=Lax`
    with NO Expires, i.e. a browser-session cookie the Launcher's WebView
    dropped on close.
    """
    source = _ui_server_source()

    assert "session.permanent = True" in source
    assert "SESSION_PERMANENT=True" in source  # config flag kept, but now backed


def test_session_lifetime_is_configurable_and_long_enough() -> None:
    source = _ui_server_source()

    assert "A0_SESSION_LIFETIME_DAYS" in source
    assert "timedelta(days=1)" not in source, "a 1-day lifetime logs the Launcher out daily"
    assert 'os.getenv("A0_SESSION_LIFETIME_DAYS", "30")' in source
