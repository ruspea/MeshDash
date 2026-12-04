"""
core.access — who is asking, and what may they reach.

One place answers both questions for every request:

* Identity. A request can be authenticated by
    - the session cookie (browser login),
    - an ``Authorization: Bearer <session JWT>`` header (setup wizard),
    - a personal API token or an OAuth access token
      (``Authorization: Bearer mdk_…`` or ``X-Api-Key: mdk_…``),
    - the panel's own internal service token (scheduler heartbeat self-calls).
  Expired guest accounts and revoked/expired tokens resolve to nobody.

* Reach. ``access_gate`` is deny-by-default: anything that is not on the
  explicit public list needs a signed-in user. Before R3.2 twenty-five GET
  routes answered strangers — including the channel keys — and
  ``POST /api/alert`` let anyone transmit on the mesh. Those are closed here,
  in one place, instead of route by route.

  On top of identity, per-user permissions can limit a user to some radios
  (slots), some plugins, and some channels. Token scopes cap what a token can
  do: ``read`` tokens are GET-only, ``act`` lets a token use operator actions,
  ``admin`` lets it use admin routes.

Public pages are served through the privacy engine (core.privacy), never
from the raw mesh data.
"""
from __future__ import annotations

import asyncio
import fnmatch
import hashlib
import json
import logging
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import jwt
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

import core.globals as g
from core import store
from core.routes.schemas import User

logger = logging.getLogger(__name__)

ALGORITHM = "HS256"
TOKEN_PREFIX = "mdk_"
INTERNAL_SUB = "__internal__"
C2_SUB = "__c2_bridge__"
VALID_SCOPES = ("read", "act", "admin")
VALID_TIERS = ("owner", "friends", "public")

# ── Paths strangers may reach ─────────────────────────────────────────────

_PUBLIC_EXACT = {
    "/login", "/logout", "/setup", "/favicon.ico", "/robots.txt",
    "/public", "/public/", "/mcp",
    "/api/map/carto-config.js",
    "/api/system/version-status",
    "/api/system/config/initial-setup",
    "/api/auth/methods",
    "/api/health",
}
_PUBLIC_PREFIXES = (
    "/static/",              # HTML/JS/CSS only — every data call is gated
    "/login/",               # TOTP steps use their own short-lived pre-auth token
    "/api/public/",          # privacy-filtered public map data
    "/p/",                   # friends links (token checked by the route)
    "/.well-known/",         # OAuth discovery for the AI connector
    "/oauth/",               # OAuth endpoints (authorize does its own login)
    "/api/auth/passkey/login",
    "/api/auth/sso/",
    "/api/map/tiles/",       # offline map tiles are not mesh data
)

# GET routes a PUBLIC_MODE (demo) anonymous viewer may still read; every one
# is passed through the privacy projector before it leaves the server.
_PUBLIC_MODE_GETS = {
    "/api/nodes", "/api/status", "/api/stats", "/api/channels",
    "/api/neighbors", "/api/connection/status", "/api/counts/totals",
}

_SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}

# Plugin id → list of public path globs relative to the plugin router prefix.
_plugin_public: Dict[str, Tuple[str, List[str]]] = {}


def register_plugin_public_paths(pid: str, router_prefix: str, patterns: List[str]) -> None:
    """Called by the plugin loader for manifests that declare "public_paths"."""
    clean = []
    for p in patterns or []:
        if isinstance(p, str) and p.startswith("/") and ".." not in p:
            clean.append(p)
    if clean:
        _plugin_public[pid] = (router_prefix.rstrip("/"), clean)
    else:
        _plugin_public.pop(pid, None)


_geo_pages: set = set()


def register_plugin_geolocation(static_prefix: str, pages: List[str]) -> None:
    """Pages a plugin declares (manifest "geolocation_pages") may ask for location."""
    for p in pages or []:
        if isinstance(p, str) and p.startswith("/") and ".." not in p:
            _geo_pages.add(static_prefix.rstrip("/") + p)


def geolocation_allowed(path: str) -> bool:
    return path in _geo_pages


def _plugin_public_match(path: str) -> bool:
    for prefix, patterns in _plugin_public.values():
        if path.startswith(prefix + "/"):
            rel = path[len(prefix):]
            if any(fnmatch.fnmatchcase(rel, pat) for pat in patterns):
                return True
    return False


def is_public_path(path: str) -> bool:
    if path in _PUBLIC_EXACT:
        return True
    if path.startswith(_PUBLIC_PREFIXES):
        return True
    return _plugin_public_match(path)


# ── Tokens ────────────────────────────────────────────────────────────────

def hash_token(plain: str) -> str:
    return hashlib.sha256(plain.encode("utf-8")).hexdigest()


def _norm_scopes(scopes) -> List[str]:
    out = []
    for s in scopes or ["read"]:
        s = str(s).strip().lower()
        if s in VALID_SCOPES and s not in out:
            out.append(s)
    if "admin" in out and "act" not in out:
        out.append("act")
    return out or ["read"]


def create_token(username: str, name: str, scopes=None, tier: str = "owner",
                 expires_days: Optional[float] = None, kind: str = "pat",
                 client_id: Optional[str] = None) -> Tuple[str, Dict[str, Any]]:
    """Mint a token. Returns (plaintext, record). Only the hash is stored."""
    if tier not in VALID_TIERS:
        raise ValueError("invalid tier")
    plain = TOKEN_PREFIX + secrets.token_urlsafe(32)
    rec = {
        "id": secrets.token_hex(8),
        "name": (name or "token")[:80],
        "username": username,
        "token_hash": hash_token(plain),
        "prefix": plain[:10],
        "scopes": json.dumps(_norm_scopes(scopes)),
        "tier": tier,
        "kind": kind,
        "client_id": client_id,
        "created_at": time.time(),
        "expires_at": (time.time() + expires_days * 86400) if expires_days else None,
    }
    store.execute(
        "INSERT INTO api_tokens(id,name,username,token_hash,prefix,scopes,tier,kind,client_id,created_at,expires_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (rec["id"], rec["name"], rec["username"], rec["token_hash"], rec["prefix"], rec["scopes"],
         rec["tier"], rec["kind"], rec["client_id"], rec["created_at"], rec["expires_at"]),
    )
    return plain, _public_token(rec)


def _public_token(rec: Dict[str, Any]) -> Dict[str, Any]:
    out = {k: rec.get(k) for k in ("id", "name", "username", "prefix", "tier", "kind", "client_id",
                                   "created_at", "last_used_at", "expires_at", "revoked")}
    try:
        out["scopes"] = json.loads(rec.get("scopes") or "[]")
    except Exception:
        out["scopes"] = ["read"]
    out["revoked"] = bool(out.get("revoked"))
    return out


def list_tokens(username: Optional[str] = None, kind: Optional[str] = None) -> List[Dict[str, Any]]:
    sql = "SELECT * FROM api_tokens WHERE 1=1"
    args: list = []
    if username:
        sql += " AND username = ?"
        args.append(username)
    if kind:
        sql += " AND kind = ?"
        args.append(kind)
    sql += " ORDER BY created_at DESC"
    return [_public_token(r) for r in store.query(sql, tuple(args))]


def revoke_token(token_id: str, username: Optional[str] = None) -> bool:
    if username:
        n = store.execute("UPDATE api_tokens SET revoked = 1 WHERE id = ? AND username = ?", (token_id, username))
    else:
        n = store.execute("UPDATE api_tokens SET revoked = 1 WHERE id = ?", (token_id,))
    return n > 0


_last_used_writes: Dict[str, float] = {}


def lookup_token(plain: str) -> Optional[Dict[str, Any]]:
    if not plain or not plain.startswith(TOKEN_PREFIX) or len(plain) > 200:
        return None
    rec = store.one("SELECT * FROM api_tokens WHERE token_hash = ?", (hash_token(plain),))
    if not rec or rec.get("revoked"):
        return None
    if rec.get("expires_at") and rec["expires_at"] < time.time():
        return None
    # last_used_at at most once a minute per token
    now = time.time()
    if now - _last_used_writes.get(rec["id"], 0) > 60:
        _last_used_writes[rec["id"]] = now
        try:
            store.execute("UPDATE api_tokens SET last_used_at = ? WHERE id = ?", (now, rec["id"]))
        except Exception:
            pass
    return _public_token(rec)


def internal_cookie_value(minutes: int = 10) -> str:
    """Session-cookie value for the panel's own HTTP self-calls (GET only)."""
    payload = {
        "sub": INTERNAL_SUB, "internal": True,
        "exp": datetime.now(timezone.utc) + timedelta(minutes=minutes),
        "iat": datetime.now(timezone.utc),
    }
    return "Bearer " + jwt.encode(payload, g.AUTH_SECRET_KEY, algorithm=ALGORITHM)


# ── Users: expiry + permissions ───────────────────────────────────────────

def parse_permissions(raw) -> Dict[str, Any]:
    """Normalise a stored permissions value. Missing keys mean 'no limit'."""
    if not raw:
        return {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            return {}
    if not isinstance(raw, dict):
        return {}
    out: Dict[str, Any] = {}
    if isinstance(raw.get("slots"), list):
        out["slots"] = [str(s) for s in raw["slots"]][:64]
    if isinstance(raw.get("plugins"), list):
        out["plugins"] = [str(s) for s in raw["plugins"]][:256]
    if isinstance(raw.get("channels"), dict):
        ch = {}
        for sid, idxs in raw["channels"].items():
            if isinstance(idxs, list):
                ch[str(sid)] = sorted({int(i) for i in idxs if str(i).lstrip("-").isdigit() and 0 <= int(i) <= 7})
        out["channels"] = ch
    if "dms" in raw:
        out["dms"] = bool(raw["dms"])
    return out


def user_expired(rec: Dict[str, Any]) -> bool:
    exp = rec.get("expires_at")
    try:
        return bool(exp) and float(exp) < time.time()
    except (TypeError, ValueError):
        return False


async def _db_user(username: str) -> Optional[Dict[str, Any]]:
    rec = await asyncio.to_thread(g.db_manager.get_user, username)
    if not rec or rec.get("disabled") or user_expired(rec):
        return None
    return rec


def _user_obj(rec: Dict[str, Any], role_cap: Optional[int] = None) -> User:
    role = rec.get("role")
    role = 1 if role is None else int(role)
    if role_cap is not None:
        role = max(role, role_cap)
    return User(
        username=rec["username"], disabled=False, role=role,
        permissions=parse_permissions(rec.get("permissions")),
        expires_at=rec.get("expires_at"),
    )


def _decode_session_jwt(raw: str) -> Optional[Dict[str, Any]]:
    try:
        payload = jwt.decode(raw, g.AUTH_SECRET_KEY, algorithms=[ALGORITHM])
    except Exception:
        return None
    if payload.get("preauth"):
        return None  # MFA pre-auth tokens are never a session
    return payload


async def resolve_request_user(request: Request) -> Optional[User]:
    """Identify the caller. Cached on request.state for the life of the request.

    Sets request.state.auth_via to one of: cookie, bearer_jwt, token, internal, c2.
    For tokens, request.state.token holds the token record (scopes, tier).
    """
    st = request.state
    if getattr(st, "md_resolved", False):
        return st.md_user
    st.md_resolved = True
    st.md_user = None
    st.auth_via = None
    st.token = None

    # 1) header token (API token / OAuth access token / session JWT)
    hdr = request.headers.get("authorization", "")
    api_key = request.headers.get("x-api-key", "").strip()
    bearer = hdr[7:].strip() if hdr[:7].lower() == "bearer " else ""
    candidate = api_key or bearer
    if candidate:
        if candidate.startswith(TOKEN_PREFIX):
            tok = await asyncio.to_thread(lookup_token, candidate)
            if tok:
                rec = await _db_user(tok["username"])
                if rec:
                    scopes = tok.get("scopes") or ["read"]
                    cap = 0 if "admin" in scopes else (1 if "act" in scopes else 2)
                    st.md_user = _user_obj(rec, role_cap=cap)
                    st.auth_via = "token"
                    st.token = tok
            return st.md_user
        if bearer and not api_key:
            payload = _decode_session_jwt(bearer)
            if payload and payload.get("sub") and not payload.get("internal"):
                rec = await _db_user(payload["sub"])
                if rec:
                    st.md_user = _user_obj(rec)
                    st.auth_via = "bearer_jwt"
            return st.md_user
        return None

    # 2) session cookie
    cookie = request.cookies.get("access_token", "")
    if cookie.startswith("Bearer "):
        payload = _decode_session_jwt(cookie[7:])
        if payload and payload.get("sub"):
            sub = payload["sub"]
            if sub == C2_SUB and payload.get("internal"):
                st.md_user = User(username=C2_SUB, disabled=False, role=1)
                st.auth_via = "c2"
            elif sub == INTERNAL_SUB and payload.get("internal"):
                st.md_user = User(username=INTERNAL_SUB, disabled=False, role=2)
                st.auth_via = "internal"
            else:
                rec = await _db_user(sub)
                if rec:
                    st.md_user = _user_obj(rec)
                    st.auth_via = "cookie"
    return st.md_user


def header_authenticated(request: Request) -> bool:
    """True when the caller authenticated with a header (no ambient cookie).
    Header credentials cannot be forged cross-site, so CSRF does not apply."""
    # "c2": the remote-access bridge's own server-minted cookie, sent only by the
    # panel's internal HTTP client — never by a browser, so nothing to forge.
    return getattr(request.state, "auth_via", None) in ("token", "bearer_jwt", "c2")


# ── Permission checks ─────────────────────────────────────────────────────

_SLOT_PATH = re.compile(r"^/(?:api/slots|sse)/([A-Za-z0-9_-]+)")
_PLUGIN_PATH = re.compile(r"^/(?:api/plugins|plugin|static/plugins)/([A-Za-z0-9_-]+)")


def slot_allowed(user: Optional[User], slot_id: Optional[str]) -> bool:
    if not user or not slot_id or slot_id == "all":
        return True
    slots = (user.permissions or {}).get("slots")
    return slots is None or slot_id in slots


def plugin_allowed(user: Optional[User], pid: Optional[str]) -> bool:
    if not user or not pid:
        return True
    plugins = (user.permissions or {}).get("plugins")
    return plugins is None or pid in plugins


def channel_allowed(user: Optional[User], slot_id: str, channel: Optional[int]) -> bool:
    if not user:
        return True
    chans = (user.permissions or {}).get("channels")
    if not chans or slot_id not in chans:
        return True
    try:
        return int(channel or 0) in chans[slot_id]
    except (TypeError, ValueError):
        return False


def dms_allowed(user: Optional[User]) -> bool:
    if not user:
        return True
    return (user.permissions or {}).get("dms", True)


def filter_messages_for(user: Optional[User], slot_id: str, messages: list) -> list:
    """Drop messages a channel-limited user may not read (history + SSE)."""
    perms = (user.permissions or {}) if user else {}
    if not perms.get("channels") and perms.get("dms", True):
        return messages
    out = []
    for m in messages:
        if not isinstance(m, dict):
            continue
        to_id = m.get("to_id") or m.get("toId") or m.get("to")
        is_dm = to_id not in (None, "^all", "!ffffffff", 4294967295)
        if is_dm:
            if dms_allowed(user):
                out.append(m)
            continue
        if channel_allowed(user, slot_id, m.get("channel")):
            out.append(m)
    return out


def sse_payload_allowed(user: Optional[User], slot_id: str, payload: Dict[str, Any]) -> bool:
    """Live-stream filter for channel/DM-limited users (text messages only)."""
    perms = (user.permissions or {}) if user else {}
    if not perms.get("channels") and perms.get("dms", True):
        return True
    if not isinstance(payload, dict) or payload.get("event") != "packet":
        return True
    try:
        d = json.loads(payload.get("data") or "{}")
    except Exception:
        return True
    if not isinstance(d, dict):
        return True
    dec = d.get("decoded") or {}
    if str(dec.get("portnum")) not in ("TEXT_MESSAGE_APP", "1"):
        return True
    sid = d.get("heard_by_slot") or slot_id
    msg = {"to_id": d.get("toId"), "channel": d.get("channel")}
    return bool(filter_messages_for(user, sid, [msg]))


def _query_slot(request: Request) -> Optional[str]:
    qp = request.query_params
    return qp.get("slot_id") or qp.get("slot")


# ── The gate ──────────────────────────────────────────────────────────────

def _deny(request: Request, status: int, detail: str) -> Response:
    wants_html = "text/html" in request.headers.get("accept", "")
    if status == 401 and request.method == "GET" and wants_html and not request.url.path.startswith(("/api/", "/sse")):
        return RedirectResponse("/login", status_code=302)
    return JSONResponse({"detail": detail}, status_code=status)


async def access_gate(request: Request, call_next):
    path = request.url.path
    method = request.method.upper()

    if method == "OPTIONS" or is_public_path(path):
        return await call_next(request)

    user = await resolve_request_user(request)

    if user is None:
        if path == "/api/status" and method in ("GET", "HEAD"):
            # Health checks (every Docker image ships one that polls this
            # without logging in) get liveness only — no node, channel or
            # position data.
            return await _health_only(request, call_next)
        if getattr(g, "PUBLIC_MODE", False):
            if not path.startswith(("/api/", "/sse")) and method in ("GET", "HEAD"):
                return await call_next(request)  # demo pages; their data calls are gated below
            if method == "GET" and path in _PUBLIC_MODE_GETS:
                request.state.viewer_tier = "public"
                return await _project_public(request, call_next, path)
        return _deny(request, 401, "Not authenticated")

    via = getattr(request.state, "auth_via", None)
    tok = getattr(request.state, "token", None)

    # Internal self-calls and read-only tokens never change anything.
    if via == "internal" and method not in _SAFE_METHODS:
        return _deny(request, 403, "Internal token is read-only")
    if tok:
        scopes = tok.get("scopes") or []
        if tok.get("tier") in ("public", "friends"):
            if method != "GET" or path not in _PUBLIC_MODE_GETS:
                return _deny(request, 403, f"This token only sees the {tok.get('tier')} view")
            request.state.viewer_tier = tok.get("tier")
            return await _project_public(request, call_next, path)
        if method not in _SAFE_METHODS and "act" not in scopes:
            return _deny(request, 403, "This token is read-only (scope: read)")

    # Per-user limits: radios and plugins.
    if user.permissions:
        if path == "/sse/all" and user.permissions.get("slots") is not None:
            return _deny(request, 403, "Your account is limited to some radios — open one radio at a time")
        m = _SLOT_PATH.match(path)
        slot = (m.group(1) if m else None) or _query_slot(request) or ("node_0" if path == "/sse" else None)
        if slot and not slot_allowed(user, slot):
            return _deny(request, 403, f"No access to radio '{slot}'")
        m = _PLUGIN_PATH.match(path)
        if m and not plugin_allowed(user, m.group(1)):
            return _deny(request, 403, f"No access to plugin '{m.group(1)}'")

    return await call_next(request)


async def _health_only(request: Request, call_next) -> Response:
    resp = await call_next(request)
    body = b""
    async for chunk in resp.body_iterator:
        body += chunk if isinstance(chunk, (bytes, bytearray)) else str(chunk).encode()
    try:
        d = json.loads(body or b"{}")
    except Exception:
        d = {}
    d = d if isinstance(d, dict) else {}
    return JSONResponse({k: d.get(k) for k in ("api_status", "connection_state", "is_system_ready")},
                        status_code=resp.status_code if resp.status_code < 500 else 503)


async def _project_public(request: Request, call_next, path: str) -> Response:
    """Run the route, then pass its JSON through the privacy projector."""
    resp = await call_next(request)
    if resp.status_code != 200:
        return resp
    body = b""
    async for chunk in resp.body_iterator:
        body += chunk if isinstance(chunk, (bytes, bytearray)) else str(chunk).encode()
    try:
        data = json.loads(body or b"null")
    except Exception:
        return JSONResponse({"detail": "Not available in the public view"}, status_code=403)
    try:
        from core import privacy
        tier = getattr(request.state, "viewer_tier", "public")
        data = await asyncio.to_thread(privacy.project_legacy, path, data, tier)
    except Exception as e:  # fail closed
        logger.error("public projection failed for %s: %s", path, e)
        return JSONResponse({"detail": "Not available in the public view"}, status_code=503)
    return JSONResponse(data)


# ── Plugin route dependency ───────────────────────────────────────────────

def plugin_route_guard(pid: str):
    """FastAPI dependency for every plugin route: plugin public paths pass,
    everything else needs a user (+ CSRF for cookie sessions) and the plugin
    must be in the user's allowed list."""
    async def _guard(request: Request):
        if _plugin_public_match(request.url.path):
            return None
        from core.auth import LoginRequired, verify_csrf_request
        user = await resolve_request_user(request)
        if user is None:
            raise LoginRequired()
        await verify_csrf_request(request)
        if not plugin_allowed(user, pid):
            raise HTTPException(403, f"No access to plugin '{pid}'")
        return user
    return _guard
