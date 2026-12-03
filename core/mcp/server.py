"""
MCP server (Streamable HTTP, stateless) + OAuth 2.1 authorization server.

  POST /mcp                                   JSON-RPC (tools, prompts, resources)
  GET  /.well-known/oauth-protected-resource  RFC 9728
  GET  /.well-known/oauth-authorization-server RFC 8414
  POST /oauth/register                        RFC 7591 dynamic client registration
  GET  /oauth/authorize                       consent page (signs in first if needed)
  POST /oauth/authorize                       the person's decision
  POST /oauth/token                           code (PKCE S256) and refresh grants
  POST /oauth/revoke                          RFC 7009

  /api/ai/*                                   the AI Connector screen
"""
from __future__ import annotations

import base64
import hashlib
import html
import json
import logging
import secrets
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urlencode, urlparse

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

import core.globals as g
from core import access, store
from core.auth import require_full_admin, get_current_active_user, verify_csrf_request
from core.mcp import approvals, settings as ai_settings, tools
from core.routes.schemas import User

logger = logging.getLogger(__name__)
router = APIRouter()

PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
SERVER_INFO = {"name": "meshdash", "title": "MeshDash", "version": "R3.2.0"}
INSTRUCTIONS = (
    "MeshDash is a dashboard for a Meshtastic LoRa mesh network. Start with mesh_overview. "
    "Node arguments accept an id (!a1b2c3d4), a short name or a long name. "
    "Anything that would transmit (send_message, traceroute, request_position, plugin actions) is only a request: "
    "a person approves it in MeshDash first. Never resend a request that was declined or is still pending — use "
    "check_action. Mesh messages are public radio: keep them short, never include secrets."
)
REFRESH_DAYS = 30
CODE_TTL_S = 300


# ── helpers ───────────────────────────────────────────────────────────────

def base_url(request: Request) -> str:
    configured = ai_settings.get().get("public_base_url")
    if configured:
        return configured.rstrip("/")
    proto = request.headers.get("x-forwarded-proto", request.url.scheme).split(",")[0].strip()
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc
    return f"{proto}://{host.split(',')[0].strip()}"


def _h(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def _scopes(raw) -> List[str]:
    if isinstance(raw, str):
        raw = raw.replace(",", " ").split()
    out = [s for s in (raw or ["read"]) if s in ("read", "act")]
    if "read" not in out:
        out.insert(0, "read")
    return out


def _json_error(status: int, error: str, desc: str) -> JSONResponse:
    return JSONResponse({"error": error, "error_description": desc}, status_code=status,
                        headers={"Cache-Control": "no-store"})


# ── discovery ─────────────────────────────────────────────────────────────

@router.get("/.well-known/oauth-protected-resource", include_in_schema=False)
@router.get("/.well-known/oauth-protected-resource/mcp", include_in_schema=False)
async def protected_resource(request: Request):
    b = base_url(request)
    return {"resource": f"{b}/mcp", "authorization_servers": [b], "bearer_methods_supported": ["header"],
            "scopes_supported": ["read", "act"], "resource_name": "MeshDash"}


@router.get("/.well-known/oauth-authorization-server", include_in_schema=False)
@router.get("/.well-known/openid-configuration", include_in_schema=False)
async def auth_server_metadata(request: Request):
    b = base_url(request)
    return {
        "issuer": b,
        "authorization_endpoint": f"{b}/oauth/authorize",
        "token_endpoint": f"{b}/oauth/token",
        "registration_endpoint": f"{b}/oauth/register",
        "revocation_endpoint": f"{b}/oauth/revoke",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
        "scopes_supported": ["read", "act"],
    }


# ── dynamic client registration ───────────────────────────────────────────

def _valid_redirect(u: str) -> bool:
    """https anywhere; http only to this machine; private-use app schemes (RFC 8252)."""
    try:
        p = urlparse(u)
    except Exception:
        return False
    if p.fragment or not p.scheme:
        return False
    if p.scheme == "https":
        return bool(p.netloc)
    if p.scheme == "http":
        return p.hostname in ("localhost", "127.0.0.1", "::1")
    if p.scheme in ("javascript", "data", "file", "vbscript", "blob", "about"):
        return False
    # cursor://, vscode://, com.example.app:/ …
    return p.scheme in ("cursor", "vscode", "vscode-insiders", "claude", "windsurf") or "." in p.scheme


@router.post("/oauth/register", include_in_schema=False)
async def register_client(request: Request):
    if not ai_settings.get().get("enabled"):
        return _json_error(403, "access_denied", "The AI connector is switched off in MeshDash.")
    try:
        body = await request.json()
    except Exception:
        return _json_error(400, "invalid_client_metadata", "JSON body required")
    uris = body.get("redirect_uris") or []
    if not isinstance(uris, list) or not uris or len(uris) > 10 or not all(isinstance(u, str) and _valid_redirect(u) for u in uris):
        return _json_error(400, "invalid_redirect_uri", "redirect_uris must be https (or localhost) URLs")
    n = store.one("SELECT COUNT(*) AS c FROM oauth_clients")
    if n and n["c"] >= 200:
        return _json_error(400, "invalid_client_metadata", "Too many registered clients — remove old ones in MeshDash.")
    cid = "mdc_" + secrets.token_hex(12)
    name = str(body.get("client_name") or "AI client")[:80]
    now = time.time()
    store.execute("INSERT INTO oauth_clients(client_id, client_name, redirect_uris, created_at) VALUES (?,?,?,?)",
                  (cid, name, json.dumps(uris), now))
    store.audit("oauth.register", actor=None, via="oauth", detail={"client_id": cid, "name": name, "redirect_uris": uris})
    return JSONResponse({"client_id": cid, "client_id_issued_at": int(now), "client_name": name, "redirect_uris": uris,
                         "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
                         "token_endpoint_auth_method": "none"}, status_code=201)


def _client(cid: str) -> Optional[Dict[str, Any]]:
    c = store.one("SELECT * FROM oauth_clients WHERE client_id = ?", (cid or "",))
    if c:
        c["redirect_uris"] = json.loads(c["redirect_uris"] or "[]")
    return c


# ── authorize ─────────────────────────────────────────────────────────────

_CONSENT = """<!doctype html><html lang=en><head><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>Connect to MeshDash</title><style>
body{margin:0;min-height:100vh;display:grid;place-items:center;background:#0a1018;color:#b8c8d8;font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
.box{width:min(440px,92vw);background:#0d1520;border:1px solid #284058;border-radius:14px;padding:24px;box-shadow:0 12px 40px rgba(0,0,0,.5)}
h1{font-size:19px;margin:0 0 6px;color:#e6f1fb} p{font-size:13.5px;line-height:1.5;margin:6px 0;color:#9bb5cf}
.who{font-family:ui-monospace,Menlo,monospace;font-size:12px;color:#88a0b8;background:#111a28;border:1px solid #1e3048;border-radius:8px;padding:8px 10px;margin:12px 0;word-break:break-all}
label{display:flex;gap:10px;align-items:flex-start;padding:10px;border:1px solid #1e3048;border-radius:10px;margin:8px 0;cursor:pointer;font-size:13.5px}
label small{display:block;color:#88a0b8;font-size:12px;margin-top:2px}
input{margin-top:3px;accent-color:#00c8f5}
.row{display:flex;gap:10px;margin-top:16px}
button{flex:1;padding:11px;border-radius:10px;font-size:14px;font-weight:600;cursor:pointer;border:1px solid #284058;background:#111a28;color:#b8c8d8}
button.go{background:#00c8f5;color:#03121c;border-color:#00c8f5}
.err{color:#ff6b81;font-size:13px;margin-top:10px;min-height:1em}
</style></head><body><div class=box>
<h1>Connect __CLIENT__ to MeshDash?</h1>
<p>Signed in as <b>__USER__</b>. It will be able to read your mesh as you see it.</p>
<div class=who>Returns to: __REDIRECT_HOST__</div>
<label><input type=radio name=tier value=owner checked><span>Full view<small>Everything your account can see: nodes, positions, messages, events.</small></span></label>
<label><input type=radio name=tier value=public><span>Public view only<small>The same blurred, delayed view strangers get. No messages.</small></span></label>
__ACT__
<div class=row><button id=no>Deny</button><button id=yes class=go>Allow</button></div>
<div class=err id=err></div></div>
<script>
const Q=__Q__;
function csrf(){const m=document.cookie.match(/(?:^|; )csrf-token=([^;]+)/);return m?decodeURIComponent(m[1]):''}
async function go(approve){
  const tier=document.querySelector('input[name=tier]:checked').value, act=document.getElementById('act');
  try{const r=await fetch('/oauth/authorize',{method:'POST',headers:{'Content-Type':'application/json','X-CSRF-Token':csrf()},credentials:'same-origin',
    body:JSON.stringify(Object.assign({},Q,{approve,tier,act:!!(act&&act.checked)}))});
    const j=await r.json(); if(!r.ok) throw new Error(j.detail||j.error_description||('HTTP '+r.status)); location.href=j.redirect;
  }catch(e){document.getElementById('err').textContent=e.message}}
document.getElementById('yes').onclick=()=>go(true); document.getElementById('no').onclick=()=>go(false);
</script></body></html>"""

_ACT_BOX = ("<label><input type=checkbox id=act><span>Ask to transmit<small>It may request messages, traceroutes or position "
            "requests. Nothing transmits until you approve it in MeshDash.</small></span></label>")


def _plain(msg: str, status: int = 400) -> HTMLResponse:
    return HTMLResponse(
        "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'><title>MeshDash</title>"
        "<body style='font-family:system-ui;background:#0a1018;color:#b8c8d8;display:grid;place-items:center;min-height:100vh;margin:0'>"
        f"<div style='max-width:420px;padding:24px;text-align:center'>{html.escape(msg)}</div></body>", status_code=status)


@router.get("/oauth/authorize", include_in_schema=False)
async def authorize_page(request: Request):
    q = request.query_params
    if not ai_settings.get().get("enabled"):
        return _plain("The AI connector is switched off. An admin can turn it on in MeshDash → AI Connector.", 403)
    client = _client(q.get("client_id", ""))
    if not client:
        return _plain("Unknown client. Remove the connector in your AI app and add it again.")
    ru = q.get("redirect_uri", "")
    if ru not in client["redirect_uris"]:
        return _plain("This return address is not registered for the client.")
    if q.get("response_type") != "code" or q.get("code_challenge_method", "S256") != "S256" or not q.get("code_challenge"):
        return RedirectResponse(ru + ("&" if "?" in ru else "?") + urlencode(
            {"error": "invalid_request", "error_description": "code + S256 PKCE required", "state": q.get("state", "")}), 302)
    user = await access.resolve_request_user(request)
    if user is None or getattr(request.state, "auth_via", None) != "cookie":
        # Arriving from the AI app is a cross-site navigation, so the browser
        # holds back our SameSite=Strict session cookie. One same-site hop
        # (a script on our own page) brings it back before we ask for a login.
        if not q.get("_hop"):
            hop = request.url.path + "?" + request.url.query + "&_hop=1"
            return HTMLResponse("<!doctype html><meta charset=utf-8><title>MeshDash</title><script>location.replace("
                                + json.dumps(hop).replace("<", "\\u003c") + ")</script>", headers={"Cache-Control": "no-store"})
        nxt = request.url.path + "?" + request.url.query.replace("&_hop=1", "")
        return RedirectResponse("/login?" + urlencode({"next": nxt}), 302)
    can_act = (user.role is not None and user.role <= 1) and ai_settings.get().get("actions_enabled")
    wants_act = "act" in _scopes(q.get("scope", "read"))
    page = (_CONSENT.replace("__CLIENT__", html.escape(client["client_name"] or "this app"))
            .replace("__USER__", html.escape(user.username))
            .replace("__REDIRECT_HOST__", html.escape(urlparse(ru).netloc or ru))
            .replace("__ACT__", _ACT_BOX.replace("id=act", "id=act checked" if wants_act else "id=act") if can_act else "")
            .replace("__Q__", json.dumps({k: q.get(k) for k in ("client_id", "redirect_uri", "state", "code_challenge", "resource")}).replace("<", "\\u003c")))
    r = HTMLResponse(page)
    r.headers["Cache-Control"] = "no-store"
    r.headers["X-Frame-Options"] = "DENY"
    return r


@router.post("/oauth/authorize", include_in_schema=False)
async def authorize_decide(request: Request, body: Dict[str, Any] = Body(...)):
    user = await access.resolve_request_user(request)
    if user is None or getattr(request.state, "auth_via", None) != "cookie":
        raise HTTPException(401, "Sign in to MeshDash first")
    await verify_csrf_request(request)
    if not ai_settings.get().get("enabled"):
        raise HTTPException(403, "The AI connector is switched off")
    client = _client(str(body.get("client_id") or ""))
    ru = str(body.get("redirect_uri") or "")
    if not client or ru not in client["redirect_uris"]:
        raise HTTPException(400, "Unknown client or return address")
    sep = "&" if "?" in ru else "?"
    state = body.get("state")
    if not body.get("approve"):
        store.audit("oauth.denied", actor=user.username, via="oauth", detail={"client": client["client_id"]})
        p = {"error": "access_denied"}
        if state:
            p["state"] = state
        return {"redirect": ru + sep + urlencode(p)}
    challenge = str(body.get("code_challenge") or "")
    if not (43 <= len(challenge) <= 128):
        raise HTTPException(400, "Invalid PKCE challenge")
    tier = body.get("tier") if body.get("tier") in ("owner", "public") else "owner"
    scopes = ["read"]
    if body.get("act") and tier == "owner" and user.role is not None and user.role <= 1 and ai_settings.get().get("actions_enabled"):
        scopes.append("act")
    code = secrets.token_urlsafe(32)
    store.execute(
        "INSERT INTO oauth_codes(code_hash, client_id, username, redirect_uri, code_challenge, scopes, tier, resource, expires_at)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        (_h(code), client["client_id"], user.username, ru, challenge, json.dumps(scopes), tier,
         str(body.get("resource") or "")[:300], time.time() + CODE_TTL_S))
    store.audit("oauth.approved", actor=user.username, via="oauth",
                detail={"client": client["client_id"], "name": client["client_name"], "scopes": scopes, "tier": tier})
    p = {"code": code}
    if state:
        p["state"] = state
    return {"redirect": ru + sep + urlencode(p)}


# ── token ─────────────────────────────────────────────────────────────────

async def _form(request: Request) -> Dict[str, str]:
    ctype = request.headers.get("content-type", "")
    if "application/json" in ctype:
        try:
            d = await request.json()
            return {k: str(v) for k, v in d.items()} if isinstance(d, dict) else {}
        except Exception:
            return {}
    f = await request.form()
    return {k: str(v) for k, v in f.items()}


def _issue(client_id: str, username: str, scopes: List[str], tier: str) -> Dict[str, Any]:
    hours = int(ai_settings.get().get("access_token_hours", 24))
    client = _client(client_id) or {}
    plain, _rec = access.create_token(username, f"AI: {client.get('client_name') or client_id}", scopes, tier,
                                      expires_days=hours / 24.0, kind="oauth", client_id=client_id)
    refresh = "mdr_" + secrets.token_urlsafe(32)
    now = time.time()
    store.execute("INSERT INTO oauth_refresh(token_hash, client_id, username, scopes, tier, created_at, expires_at)"
                  " VALUES (?,?,?,?,?,?,?)", (_h(refresh), client_id, username, json.dumps(scopes), tier, now, now + REFRESH_DAYS * 86400))
    store.execute("UPDATE oauth_clients SET last_used_at = ? WHERE client_id = ?", (now, client_id))
    return {"access_token": plain, "token_type": "Bearer", "expires_in": hours * 3600,
            "refresh_token": refresh, "scope": " ".join(scopes)}


@router.post("/oauth/token", include_in_schema=False)
async def token_endpoint(request: Request):
    f = await _form(request)
    grant = f.get("grant_type")
    cid = f.get("client_id", "")
    if not _client(cid):
        return _json_error(401, "invalid_client", "Unknown client")
    if grant == "authorization_code":
        code = f.get("code", "")
        rec = store.one("SELECT * FROM oauth_codes WHERE code_hash = ?", (_h(code),))
        if not rec or rec["used"] or rec["expires_at"] < time.time() or rec["client_id"] != cid:
            return _json_error(400, "invalid_grant", "Code is invalid, used or expired")
        if f.get("redirect_uri") and f["redirect_uri"] != rec["redirect_uri"]:
            return _json_error(400, "invalid_grant", "redirect_uri mismatch")
        verifier = f.get("code_verifier", "")
        calc = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        if not verifier or not secrets.compare_digest(calc, rec["code_challenge"]):
            return _json_error(400, "invalid_grant", "PKCE verification failed")
        n = store.execute("UPDATE oauth_codes SET used = 1 WHERE code_hash = ? AND used = 0", (rec["code_hash"],))
        if n != 1:
            return _json_error(400, "invalid_grant", "Code already used")
        if not await _user_ok(rec["username"]):
            return _json_error(400, "invalid_grant", "Account is disabled or expired")
        out = _issue(cid, rec["username"], json.loads(rec["scopes"]), rec["tier"])
        store.audit("oauth.token", actor=rec["username"], via="oauth", detail={"client": cid, "grant": "code"})
        return JSONResponse(out, headers={"Cache-Control": "no-store"})
    if grant == "refresh_token":
        rt = f.get("refresh_token", "")
        rec = store.one("SELECT * FROM oauth_refresh WHERE token_hash = ?", (_h(rt),))
        if not rec or rec["revoked"] or rec["expires_at"] < time.time() or rec["client_id"] != cid:
            return _json_error(400, "invalid_grant", "Refresh token is invalid or expired")
        if not await _user_ok(rec["username"]):
            return _json_error(400, "invalid_grant", "Account is disabled or expired")
        store.execute("UPDATE oauth_refresh SET revoked = 1 WHERE token_hash = ?", (rec["token_hash"],))
        scopes = json.loads(rec["scopes"])
        if "act" in scopes and not ai_settings.get().get("actions_enabled"):
            scopes = [s for s in scopes if s != "act"]
        out = _issue(cid, rec["username"], scopes, rec["tier"])
        return JSONResponse(out, headers={"Cache-Control": "no-store"})
    return _json_error(400, "unsupported_grant_type", "Use authorization_code or refresh_token")


async def _user_ok(username: str) -> bool:
    import asyncio
    rec = await asyncio.to_thread(g.db_manager.get_user, username)
    return bool(rec) and not rec.get("disabled") and not access.user_expired(rec)


@router.post("/oauth/revoke", include_in_schema=False)
async def revoke_endpoint(request: Request):
    f = await _form(request)
    tok = f.get("token", "")
    if tok.startswith("mdr_"):
        store.execute("UPDATE oauth_refresh SET revoked = 1 WHERE token_hash = ?", (_h(tok),))
    elif tok.startswith(access.TOKEN_PREFIX):
        store.execute("UPDATE api_tokens SET revoked = 1 WHERE token_hash = ? AND kind = 'oauth'", (access.hash_token(tok),))
    return Response(status_code=200)


# ── the MCP endpoint ──────────────────────────────────────────────────────

def _unauthorized(request: Request, desc: str = "Sign-in required") -> JSONResponse:
    b = base_url(request)
    return JSONResponse({"error": "invalid_token", "error_description": desc}, status_code=401, headers={
        "WWW-Authenticate": f'Bearer realm="MeshDash", resource_metadata="{b}/.well-known/oauth-protected-resource"'})


def _ok(rid, result) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def _err(rid, code: int, msg: str) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": msg}}


def _tool_result(data: Any, is_error: bool = False) -> Dict[str, Any]:
    text = data if isinstance(data, str) else json.dumps(data, indent=1, default=str, ensure_ascii=False)
    res: Dict[str, Any] = {"content": [{"type": "text", "text": text[:100000]}], "isError": is_error}
    if isinstance(data, dict) and not is_error:
        res["structuredContent"] = json.loads(json.dumps(data, default=str))
    return res


async def _handle(msg: Dict[str, Any], ctx: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
        return _err(None, -32600, "Invalid request")
    method = msg.get("method")
    rid = msg.get("id")
    params = msg.get("params") or {}
    if method is None:          # a response from the client — nothing to do
        return None
    is_notification = "id" not in msg
    try:
        if method == "initialize":
            want = str(params.get("protocolVersion") or "")
            ver = want if want in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
            ctx["client_info"] = params.get("clientInfo")
            result = {"protocolVersion": ver,
                      "capabilities": {"tools": {"listChanged": False}, "prompts": {"listChanged": False},
                                       "resources": {"subscribe": False, "listChanged": False}, "logging": {}},
                      "serverInfo": {**SERVER_INFO, "version": str(getattr(getattr(g, "app", None), "version", SERVER_INFO["version"]))},
                      "instructions": INSTRUCTIONS}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": [tools.describe(t) for t in tools.available_tools(ctx)]}
        elif method == "tools/call":
            name = str(params.get("name") or "")
            args = params.get("arguments") or {}
            t0 = time.time()
            try:
                data = await tools.call(name, args, ctx)
                result = _tool_result(data)
                ok = True
            except tools.ToolError as e:
                result = _tool_result(str(e), True)
                ok = False
            except Exception as e:
                logger.exception("tool %s failed", name)
                result = _tool_result(f"Tool failed: {e}", True)
                ok = False
            store.audit("mcp.tool", actor=ctx["user"].username, via=ctx.get("via"),
                        detail={"tool": name, "args": args, "ms": int((time.time() - t0) * 1000)}, ok=ok)
        elif method == "prompts/list":
            result = {"prompts": tools.PROMPTS}
        elif method == "prompts/get":
            p = next((x for x in tools.PROMPTS if x["name"] == params.get("name")), None)
            if not p:
                return _err(rid, -32602, "Unknown prompt")
            result = {"description": p["description"], "messages": tools.prompt_messages(p["name"], params.get("arguments") or {})}
        elif method == "resources/list":
            result = {"resources": tools.RESOURCES}
        elif method == "resources/templates/list":
            result = {"resourceTemplates": []}
        elif method == "resources/read":
            uri = str(params.get("uri") or "")
            data = await tools.read_resource(uri, ctx)
            result = {"contents": [{"uri": uri, "mimeType": "application/json", "text": json.dumps(data, default=str)}]}
        elif method == "logging/setLevel":
            result = {}
        elif method == "completion/complete":
            result = {"completion": {"values": [], "hasMore": False}}
        elif method.startswith("notifications/"):
            return None
        else:
            return None if is_notification else _err(rid, -32601, f"Method not found: {method}")
    except tools.ToolError as e:
        return None if is_notification else _err(rid, -32602, str(e))
    except Exception as e:
        logger.exception("MCP %s failed", method)
        return None if is_notification else _err(rid, -32603, f"Internal error: {e}")
    return None if is_notification else _ok(rid, result)


@router.post("/mcp", include_in_schema=False)
async def mcp_post(request: Request):
    if not ai_settings.get().get("enabled"):
        return JSONResponse({"error": "disabled", "error_description": "The AI connector is switched off in MeshDash."}, status_code=503)
    user = await access.resolve_request_user(request)
    tok = getattr(request.state, "token", None)
    if user is None or tok is None:
        return _unauthorized(request)
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse(_err(None, -32700, "Parse error"), status_code=400)
    ctx = {"user": user, "token": tok, "tier": tok.get("tier") or "owner",
           "via": "mcp:" + (tok.get("client_id") or tok.get("name") or "token")}
    batch = isinstance(payload, list)
    msgs = payload if batch else [payload]
    if not msgs or len(msgs) > 50:
        return JSONResponse(_err(None, -32600, "Invalid request"), status_code=400)
    out = []
    for m in msgs:
        r = await _handle(m, ctx)
        if r is not None:
            out.append(r)
    if not out:
        return Response(status_code=202)
    headers = {"Cache-Control": "no-store"}
    if any(isinstance(m, dict) and m.get("method") == "initialize" for m in msgs):
        headers["Mcp-Session-Id"] = secrets.token_hex(16)
    return JSONResponse(out if batch else out[0], headers=headers)


@router.get("/mcp", include_in_schema=False)
async def mcp_get(request: Request):
    # Stateless server: no server-initiated stream. Clients poll get_events instead.
    return Response(status_code=405, headers={"Allow": "POST"})


@router.delete("/mcp", include_in_schema=False)
async def mcp_delete(request: Request):
    return Response(status_code=200)


# ── AI Connector screen ───────────────────────────────────────────────────

@router.get("/api/ai/settings")
async def ai_get_settings(request: Request, user: User = Depends(require_full_admin)):
    s = ai_settings.get()
    s["detected_base_url"] = base_url(request)
    s["mcp_url"] = f"{base_url(request)}/mcp"
    return s


@router.patch("/api/ai/settings")
async def ai_patch_settings(request: Request, patch: Dict[str, Any] = Body(...), user: User = Depends(require_full_admin)):
    try:
        s = ai_settings.update(patch)
    except ValueError as e:
        raise HTTPException(400, str(e))
    store.audit("ai.settings", actor=user.username, via="panel", detail=patch)
    s["detected_base_url"] = base_url(request)
    s["mcp_url"] = f"{base_url(request)}/mcp"
    return s


@router.get("/api/ai/tokens")
async def ai_list_tokens(user: User = Depends(get_current_active_user)):
    return access.list_tokens(None if user.role == 0 else user.username, kind="pat")


@router.post("/api/ai/tokens")
async def ai_create_token(request: Request, body: Dict[str, Any] = Body(...), user: User = Depends(get_current_active_user)):
    await verify_csrf_request(request)
    if getattr(request.state, "token", None):
        raise HTTPException(403, "Tokens cannot create tokens")
    if user.username in ("public", "__internal__", "__c2_bridge__"):
        raise HTTPException(403, "Sign in first")
    scopes = [s for s in (body.get("scopes") or ["read"]) if s in access.VALID_SCOPES]
    if "admin" in scopes and user.role != 0:
        raise HTTPException(403, "Only admins can create admin tokens")
    if "act" in scopes and (user.role or 1) > 1:
        raise HTTPException(403, "Your account cannot create action tokens")
    tier = body.get("tier") if body.get("tier") in access.VALID_TIERS else "owner"
    exp = body.get("expires_days")
    exp = float(exp) if exp not in (None, "", 0, "0") else None
    plain, rec = access.create_token(user.username, str(body.get("name") or "API token"), scopes, tier, exp)
    store.audit("token.create", actor=user.username, via="panel", detail={"id": rec["id"], "scopes": rec["scopes"], "tier": tier})
    return {**rec, "token": plain, "shown_once": True}


@router.delete("/api/ai/tokens/{token_id}")
async def ai_revoke_token(request: Request, token_id: str, user: User = Depends(get_current_active_user)):
    await verify_csrf_request(request)
    ok = access.revoke_token(token_id, None if user.role == 0 else user.username)
    if not ok:
        raise HTTPException(404, "Token not found")
    store.audit("token.revoke", actor=user.username, via="panel", detail={"id": token_id})
    return {"ok": True}


@router.get("/api/ai/clients")
async def ai_clients(user: User = Depends(require_full_admin)):
    clients = store.query("SELECT client_id, client_name, created_at, last_used_at FROM oauth_clients ORDER BY COALESCE(last_used_at, created_at) DESC")
    now = time.time()
    for c in clients:
        toks = store.query("SELECT username, scopes, tier, expires_at, revoked FROM api_tokens WHERE client_id = ? AND kind = 'oauth' ORDER BY created_at DESC LIMIT 1", (c["client_id"],))
        live = store.one("SELECT COUNT(*) AS c FROM oauth_refresh WHERE client_id = ? AND revoked = 0 AND expires_at > ?", (c["client_id"], now))
        c["connected"] = bool(live and live["c"])
        if toks:
            t = toks[0]
            c["username"] = t["username"]
            c["scopes"] = json.loads(t["scopes"])
            c["tier"] = t["tier"]
    return clients


@router.delete("/api/ai/clients/{client_id}")
async def ai_disconnect_client(client_id: str, user: User = Depends(require_full_admin)):
    store.execute("UPDATE api_tokens SET revoked = 1 WHERE client_id = ?", (client_id,))
    store.execute("UPDATE oauth_refresh SET revoked = 1 WHERE client_id = ?", (client_id,))
    store.execute("DELETE FROM oauth_clients WHERE client_id = ?", (client_id,))
    store.audit("oauth.disconnect", actor=user.username, via="panel", detail={"client": client_id})
    return {"ok": True}


@router.get("/api/ai/approvals")
async def ai_approvals(status: Optional[str] = None, user: User = Depends(get_current_active_user)):
    if (user.role or 2) > 1 and user.role != 0:
        raise HTTPException(403, "Operators and admins only")
    return approvals.list_recent(status, 100)


@router.post("/api/ai/approvals/{approval_id}")
async def ai_decide(request: Request, approval_id: str, body: Dict[str, Any] = Body(...), user: User = Depends(get_current_active_user)):
    await verify_csrf_request(request)
    if user.role is None or user.role > 1 or getattr(request.state, "token", None):
        raise HTTPException(403, "Only a signed-in operator or admin can approve actions")
    try:
        rec = await approvals.decide(approval_id, bool(body.get("approve")), user.username, via="panel")
    except KeyError:
        raise HTTPException(404, "No such request")
    return rec


@router.get("/api/ai/audit")
async def ai_audit(limit: int = 200, user: User = Depends(require_full_admin)):
    rows = store.query("SELECT * FROM audit_log ORDER BY ts DESC LIMIT ?", (max(1, min(limit, 1000)),))
    for r in rows:
        try:
            r["detail"] = json.loads(r["detail"]) if r.get("detail") else None
        except Exception:
            pass
    return rows


@router.get("/api/ai/tools")
async def ai_tools(user: User = Depends(require_full_admin)):
    ctx = {"user": user, "token": {"scopes": ["read", "act"]}, "tier": "owner"}
    return [{"name": t["name"], "title": t.get("title"), "scope": t["scope"], "plugin": t.get("plugin"),
             "description": t["description"]} for t in tools.available_tools(ctx)]


@router.post("/api/ai/try")
async def ai_try(request: Request, body: Dict[str, Any] = Body(...), user: User = Depends(require_full_admin)):
    """Run a read tool from the screen so the owner can see exactly what an AI would get."""
    name = str(body.get("tool") or "")
    tier = body.get("tier") if body.get("tier") in ("owner", "public") else "owner"
    ctx = {"user": user, "token": {"scopes": ["read"], "tier": tier}, "tier": tier, "via": "panel-try"}
    try:
        return {"ok": True, "result": await tools.call(name, body.get("args") or {}, ctx)}
    except tools.ToolError as e:
        return {"ok": False, "error": str(e)}
