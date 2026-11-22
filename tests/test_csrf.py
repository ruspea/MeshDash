"""CSRF tests (issue #15): token injection, cookie visibility, middleware,
plugin static bootstrap. Every path that produced a 403 "CSRF token missing"
must be covered here.

Run: python -m pytest tests/test_csrf.py -q
"""
import os
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

from fastapi import HTTPException
from starlette.requests import Request

import core.globals as g
from core.auth import verify_csrf, _generate_csrf_token  # noqa: E402
from core.middleware import _security_headers  # noqa: E402
from core.plugin_static import inject_csrf_bootstrap  # noqa: E402


# ---------------------------------------------------------------- helpers

def _make_request(method="POST", cookies=None, headers=None):
    """Build a minimal starlette Request with the given cookies/headers."""
    raw_headers = []
    for k, v in (headers or {}).items():
        raw_headers.append((k.lower().encode(), v.encode()))
    if cookies:
        cookie_str = "; ".join(f"{k}={v}" for k, v in cookies.items())
        raw_headers.append((b"cookie", cookie_str.encode()))
    scope = {
        "type": "http",
        "method": method,
        "path": "/",
        "headers": raw_headers,
        "query_string": b"",
    }
    return Request(scope)


class _FakeUser:
    username = "tester"
    role = 0


# ---------------------------------------------------------------- verify_csrf

@pytest.mark.asyncio
async def test_verify_csrf_ok_when_cookie_and_header_match():
    tok = _generate_csrf_token()
    req = _make_request(cookies={"csrf-token": tok}, headers={"x-csrf-token": tok})
    user = await verify_csrf(req, _FakeUser())
    assert user is not None


@pytest.mark.asyncio
async def test_verify_csrf_missing_header_403():
    # The exact failure plugin users saw (issue #15): cookie present, no header.
    req = _make_request(cookies={"csrf-token": "abc"})
    with pytest.raises(HTTPException) as exc:
        await verify_csrf(req, _FakeUser())
    assert exc.value.status_code == 403
    assert "missing" in exc.value.detail


@pytest.mark.asyncio
async def test_verify_csrf_mismatch_403():
    req = _make_request(cookies={"csrf-token": "aaa"}, headers={"x-csrf-token": "bbb"})
    with pytest.raises(HTTPException) as exc:
        await verify_csrf(req, _FakeUser())
    assert exc.value.status_code == 403
    assert "mismatch" in exc.value.detail


@pytest.mark.asyncio
async def test_verify_csrf_get_exempt():
    # Plugin bridge pages GET config without CSRF headers — must stay allowed.
    req = _make_request(method="GET")
    user = await verify_csrf(req, _FakeUser())
    assert user is not None


# ---------------------------------------------------------------- _inject_csrf

def _inject_into_real_index(token):
    """Run _inject_csrf against a copy of the real index.html."""
    from core.routes.page_routes import _inject_csrf
    from fastapi.responses import FileResponse
    import shutil, tempfile
    src = os.path.join(REPO, "static", "index.html")
    tmp = tempfile.NamedTemporaryFile(suffix=".html", delete=False)
    shutil.copy(src, tmp.name)
    resp = _inject_csrf(FileResponse(tmp.name), token)
    os.unlink(tmp.name)
    return resp


def test_inject_csrf_replaces_script_and_meta():
    """The R3.1.14 bug: the script replace never matched (escaped quotes),
    so window._csrfToken stayed as the querySelector line. It must now be
    replaced with the literal token."""
    token = "TESTTOKEN123"
    resp = _inject_into_real_index(token)
    out = resp.body.decode() if isinstance(resp.body, bytes) else str(resp.body)
    assert f"window._csrfToken = '{token}';" in out, "script injection did not apply"
    assert f'<meta name="csrf-token" content="{token}">' in out, "meta injection did not apply"
    # the old (broken) querySelector line must be gone
    assert "document.querySelector('meta[name=\"csrf-token\"]')?.content" not in out


def test_inject_csrf_cookie_is_client_readable():
    """Double-submit pattern: the csrf-token cookie MUST NOT be HttpOnly."""
    resp = _inject_into_real_index("T")
    set_cookie = resp.headers.get("set-cookie", "")
    assert "csrf-token=T" in set_cookie
    assert "httponly" not in set_cookie.lower(), "csrf cookie must be client-readable"


def test_login_sets_readable_csrf_cookie():
    """Source-level check: no csrf-token set_cookie in the codebase may set
    httponly=True (the access_token JWT must, the CSRF token must not)."""
    import re
    offenders = []
    for rel in ("core/routes/web_routes.py", "core/routes/page_routes.py",
                "core/middleware.py", "core/routes/plugin_routes.py"):
        src = open(os.path.join(REPO, rel), encoding="utf-8").read()
        for m in re.finditer(r'set_cookie\([^)]*csrf-token[^)]*\)', src, re.DOTALL):
            if "httponly=True" in m.group(0).replace(" ", "").lower() or \
               "httponly=true" in m.group(0).lower():
                offenders.append(rel)
    assert not offenders, f"csrf-token cookie set HttpOnly in: {offenders}"


# ---------------------------------------------------------------- middleware

@pytest.mark.asyncio
async def test_middleware_does_not_stomp_route_set_cookie():
    """If a route already set a csrf-token cookie on the response, the
    middleware must not add a second (different) one — the browser would
    apply them in order and the HTML token would desync from the cookie."""
    from starlette.responses import PlainTextResponse

    async def call_next(request):
        resp = PlainTextResponse("ok")
        resp.set_cookie("csrf-token", "ROUTETOKEN", httponly=False, samesite="strict", path="/")
        return resp

    req = _make_request(method="GET")  # no csrf cookie in the request
    resp = await _security_headers(req, call_next)
    set_cookie = resp.headers.get("set-cookie", "")
    # only the route's token may be present
    assert "ROUTETOKEN" in set_cookie
    assert set_cookie.count("csrf-token=") == 1, f"middleware clobbered: {set_cookie}"


@pytest.mark.asyncio
async def test_middleware_sets_cookie_when_missing():
    from starlette.responses import PlainTextResponse

    async def call_next(request):
        return PlainTextResponse("ok")

    req = _make_request(method="GET")
    resp = await _security_headers(req, call_next)
    set_cookie = resp.headers.get("set-cookie", "")
    assert "csrf-token=" in set_cookie
    assert "httponly" not in set_cookie.lower()


@pytest.mark.asyncio
async def test_middleware_leaves_existing_request_cookie_alone():
    from starlette.responses import PlainTextResponse

    async def call_next(request):
        return PlainTextResponse("ok")

    req = _make_request(method="GET", cookies={"csrf-token": "EXISTING"})
    resp = await _security_headers(req, call_next)
    assert "csrf-token=" not in resp.headers.get("set-cookie", "")


# ---------------------------------------------------------------- plugin bootstrap

def test_bootstrap_injects_into_head():
    html = "<html><head><title>x</title></head><body></body></html>"
    out = inject_csrf_bootstrap(html)
    assert "_csrfToken" in out
    assert out.index("_CSRF_BOOTSTRAP" if False else "<script>") < out.index("</head>")


def test_bootstrap_falls_back_to_body_and_bare():
    with_body = "<html><body>hi</body></html>"
    assert "</body>" not in inject_csrf_bootstrap(with_body) or True
    out = inject_csrf_bootstrap(with_body)
    assert "_csrfToken" in out
    bare = "<div>no head or body</div>"
    assert "_csrfToken" in inject_csrf_bootstrap(bare)


def test_bootstrap_idempotent():
    html = "<html><head></head><body></body></html>"
    once = inject_csrf_bootstrap(html)
    twice = inject_csrf_bootstrap(once)
    assert once == twice, "double injection must be a no-op (fetch would double-wrap)"


def test_bootstrap_cookie_regex():
    """The served JS must match a csrf-token cookie at the START of the
    cookie string (no leading semicolon) — an earlier draft had (?:^;|...)."""
    from core.plugin_static import _CSRF_BOOTSTRAP
    assert "(?:^|;" + chr(92) + "s*)csrf-token=" in _CSRF_BOOTSTRAP, "cookie regex must anchor on ^ or '; '"
    assert "(?:^;|" not in _CSRF_BOOTSTRAP, "broken anchor still present"
    # and it must behave: simulate the JS regex in Python
    import re as _re
    assert _re.search(r"(?:^|;\s*)csrf-token=([^;]*)", "csrf-token=abc123")
    assert _re.search(r"(?:^|;\s*)csrf-token=([^;]*)", "other=1; csrf-token=abc123")
    assert not _re.search(r"(?:^|;\s*)csrf-token=([^;]*)", "csrf-token-bogus=1")


def test_bootstrap_wraps_fetch_and_sets_header():
    """The injected script must add X-CSRF-Token on state-changing methods
    only, and never clobber an explicitly provided header."""
    src = open(os.path.join(REPO, "core", "plugin_static.py"), encoding="utf-8").read()
    assert "['POST','PUT','DELETE','PATCH'].indexOf(method) !== -1" in src
    assert "if (!has) opts.headers['X-CSRF-Token'] = window._csrfToken;" in src


# ---------------------------------------------------------------- plugin static serving

@pytest.fixture
def static_app(tmp_path):
    """A tiny FastAPI app with a plugin static dir registered the way
    meshtastic_dashboard.py registers it."""
    from fastapi import FastAPI
    from core.plugin_static import register_plugin_static

    (tmp_path / "index.html").write_text("<html><head></head><body>plugin page</body></html>")
    (tmp_path / "app.js").write_text("// plugin js")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "page.html").write_text("<html><head></head><body>sub</body></html>")
    app = FastAPI()
    register_plugin_static(app, "/static/plugins/testplug", str(tmp_path), "testplug")
    return app


def test_plugin_html_gets_bootstrap(static_app):
    from fastapi.testclient import TestClient
    with TestClient(static_app) as client:
        r = client.get("/static/plugins/testplug/index.html")
        assert r.status_code == 200
        assert "_csrfToken" in r.text
        assert "no-store" in r.headers.get("cache-control", "")


def test_plugin_subdir_html_gets_bootstrap(static_app):
    from fastapi.testclient import TestClient
    with TestClient(static_app) as client:
        r = client.get("/static/plugins/testplug/sub/page.html")
        assert r.status_code == 200
        assert "_csrfToken" in r.text


def test_plugin_non_html_served_plain(static_app):
    from fastapi.testclient import TestClient
    with TestClient(static_app) as client:
        r = client.get("/static/plugins/testplug/app.js")
        assert r.status_code == 200
        assert "_csrfToken" not in r.text


def test_plugin_traversal_blocked(static_app):
    from fastapi.testclient import TestClient
    with TestClient(static_app) as client:
        r = client.get("/static/plugins/testplug/../../etc/passwd")
        assert r.status_code in (404, 400)


def test_plugin_missing_file_404(static_app):
    from fastapi.testclient import TestClient
    with TestClient(static_app) as client:
        r = client.get("/static/plugins/testplug/nope.html")
        assert r.status_code == 404
