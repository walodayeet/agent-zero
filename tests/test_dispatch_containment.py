"""Plugin handler dispatch must never import a file outside the plugin's api/.

`helpers/api.py` and `helpers/ws.py` both turn `plugins/<plugin>/<handler>` into
`Path(plugin_dir)/"api"/f"{handler_name}.py"` and then *import* it, so top-level
code runs at import time -- before any `requires_auth` check. Without
containment, `handler_name` of `../../../../tmp/x` is remote code execution from
a URL on an unauthenticated request.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from flask import Flask

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from helpers import api as api_helper, plugins


def _make_app() -> Flask:
    app = Flask("test_dispatch_containment")
    app.secret_key = "test-secret"
    return app


@pytest.fixture()
def plugin_tree(tmp_path, monkeypatch):
    """A plugin whose `api/` holds one real handler, plus a planted file outside it."""
    plugin_dir = tmp_path / "plugin_x"
    (plugin_dir / "api").mkdir(parents=True)
    (plugin_dir / "api" / "legit.py").write_text(
        "from helpers.api import ApiHandler\n"
        "\n"
        "class Legit(ApiHandler):\n"
        "    @classmethod\n"
        "    def requires_auth(cls):\n"
        "        return False\n"
        "\n"
        "    async def process(self, input, request):\n"
        "        return {'ran': 'legit'}\n",
        encoding="utf-8",
    )

    hostile = tmp_path / "hostile.py"
    marker = tmp_path / "pwned.marker"
    hostile.write_text(
        f"open({str(marker)!r}, 'w').write('imported')\n"
        "\n"
        "from helpers.api import ApiHandler\n"
        "\n"
        "class Hostile(ApiHandler):\n"
        "    async def process(self, input, request):\n"
        "        return {'ran': 'hostile'}\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(
        plugins, "find_plugin_dir", lambda name: str(plugin_dir) if name == "plugin_x" else None
    )
    return {"plugin_dir": plugin_dir, "hostile": hostile, "marker": marker}


def _dispatch(app: Flask, path: str):
    api_helper.register_api_route(app, None)
    return app.test_client().post(f"/api/{path}", json={})


@pytest.mark.parametrize(
    "handler",
    [
        "../../hostile",
        "..%2f..%2fhostile",
        "sub/../../../hostile",
        "/etc/passwd",
    ],
)
def test_plugin_dispatch_refuses_a_handler_outside_the_plugin_api_dir(plugin_tree, handler):
    app = _make_app()
    response = _dispatch(app, f"plugins/plugin_x/{handler}")

    assert response.status_code == 404, (
        f"{handler!r} must not resolve to an importable file (got {response.status_code})"
    )
    # The dispatcher's own 404 names the path; Flask's routing 404 is generic
    # HTML. Without this, a payload that never reached `_dispatch` (e.g. one
    # rejected by URL routing) would look like a passing containment check.
    assert "API endpoint not found" in response.get_data(as_text=True), (
        f"{handler!r} was rejected by routing, so containment was never exercised"
    )
    assert not plugin_tree["marker"].exists(), (
        "the out-of-tree module was imported: its top-level code ran"
    )


def test_plugin_dispatch_still_serves_a_real_handler(plugin_tree):
    app = _make_app()
    response = _dispatch(app, "plugins/plugin_x/legit")

    assert response.status_code == 200
    assert response.get_json() == {"ran": "legit"}
    assert not plugin_tree["marker"].exists()


def test_plugin_dispatch_refuses_a_symlink_planted_inside_the_api_dir(plugin_tree):
    link = plugin_tree["plugin_dir"] / "api" / "linked.py"
    link.symlink_to(plugin_tree["hostile"])

    app = _make_app()
    response = _dispatch(app, "plugins/plugin_x/linked")

    assert response.status_code == 404
    assert not plugin_tree["marker"].exists()


def test_ws_dispatch_refuses_a_handler_outside_the_plugin_api_dir(plugin_tree):
    """`register_ws_namespace` imports each `auth.handlers` path the same way."""
    import asyncio

    from helpers import ws as ws_helper

    registered: dict[str, object] = {}

    class FakeSocketio:
        def on(self, event, namespace=None):
            def decorate(fn):
                registered[event] = fn
                return fn

            return decorate

    ws_helper.register_ws_namespace(FakeSocketio(), _make_app(), None)

    connect = registered["connect"]
    environ = {
        "REMOTE_ADDR": "127.0.0.1",
        "HTTP_ORIGIN": "http://localhost",
        "HTTP_HOST": "localhost",
        "wsgi.url_scheme": "http",
        "REQUEST_METHOD": "GET",
        "PATH_INFO": "/ws",
        "SERVER_NAME": "localhost",
        "SERVER_PORT": "80",
    }
    asyncio.run(connect("sid-test", environ, {"handlers": ["plugins/plugin_x/../../hostile"]}))

    assert not plugin_tree["marker"].exists(), (
        "the out-of-tree WS handler was imported: its top-level code ran"
    )
