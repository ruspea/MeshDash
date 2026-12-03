"""
Sign-in and access routes added in R3.2.

  GET    /api/auth/methods                       what the login page should offer
  POST   /api/auth/passkey/register/options      add a passkey (signed in)
  POST   /api/auth/passkey/register/verify
  GET    /api/auth/passkeys                      my passkeys
  DELETE /api/auth/passkeys/{id}
  POST   /api/auth/passkey/login/options         sign in with a passkey (public)
  POST   /api/auth/passkey/login/verify
  GET    /api/auth/sso/start                     single sign-on (public)
  GET    /api/auth/sso/callback
  GET/PATCH /api/security/sso                    SSO settings (admin)
  POST   /api/security/sso/test
  GET    /api/security/scopes                    radios / plugins / channels for the limits editor
  PUT    /api/users/{username}/limits            per-user limits + expiry (admin)
  POST   /api/users/guest                        one-click guest pass (admin)
"""
from __future__ import annotations

import asyncio
import json
import logging
import secrets
import string
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

import jwt
from fastapi import APIRouter, Body, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

import core.globals as g
from core import access, sso, store, webauthn
from core.auth import (ALGORITHM, create_access_token, get_current_active_user, get_password_hash,
                       require_full_admin, verify_csrf_request)
from core.routes.schemas import User

logger = logging.getLogger(__name__)
router = APIRouter()


# ── helpers ───────────────────────────────────────────────────────────────

def _origin(request: Request):
    proto = request.headers.get("x-forwarded-proto", request.url.scheme).split(",")[0].strip()
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc).split(",")[0].strip()
    rp_id = host.split(":")[0] if not host.startswith("[") else host.split("]")[0][1:]
    return f"{proto}://{host}", rp_id


async def _issue_session(username: str, resp):
    await asyncio.to_thread(g.db_manager.record_login, username)
    resp.set_cookie("access_token", f"Bearer {create_access_token({'sub': username})}", httponly=True, samesite="strict",
                    secure=False)
    return resp


def _hop_home(msg: Optional[str] = None) -> HTMLResponse:
    """Finish a cross-site sign-in with a same-site navigation so the
    SameSite=Strict session cookie is sent on the next request."""
    target = "/" if not msg else "/login?error=" + msg.replace(" ", "+")
    return HTMLResponse("<!doctype html><meta charset=utf-8><title>MeshDash</title><script>location.replace("
                        + json.dumps(target).replace("<", "\\u003c") + ")</script>", headers={"Cache-Control": "no-store"})


async def _session_user(request: Request) -> User:
    user = await access.resolve_request_user(request)
    if user is None or getattr(request.state, "auth_via", None) != "cookie":
        raise HTTPException(401, "Sign in first")
    await verify_csrf_request(request)
    return user


# ── methods ───────────────────────────────────────────────────────────────

@router.get("/api/auth/methods")
async def auth_methods():
    s = sso.get()
    return {"password": True, "password_admins_only": not s.get("password_login", True) and s.get("enabled"),
            "passkey": True, "sso": {"enabled": bool(s.get("enabled")), "name": s.get("name") or "Single sign-on"}}


# ── passkeys ──────────────────────────────────────────────────────────────

@router.post("/api/auth/passkey/register/options")
async def passkey_register_options(request: Request):
    user = await _session_user(request)
    origin, rp_id = _origin(request)
    existing = [r["id"] for r in store.query("SELECT id FROM passkeys WHERE username = ?", (user.username,))]
    try:
        return webauthn.registration_options(rp_id, user.username, existing, {"origin": origin})
    except webauthn.WebAuthnError as e:
        raise HTTPException(429, str(e))


@router.post("/api/auth/passkey/register/verify")
async def passkey_register_verify(request: Request, body: Dict[str, Any] = Body(...)):
    user = await _session_user(request)
    try:
        ch, meta = webauthn.take_challenge(body.get("challengeId"))
        if meta.get("username") != user.username:
            raise webauthn.WebAuthnError("this request belongs to another account")
        rec = webauthn.verify_registration(body.get("credential") or {}, ch, meta["origin"], meta["rp_id"])
    except webauthn.WebAuthnError as e:
        raise HTTPException(400, str(e))
    if store.one("SELECT id FROM passkeys WHERE id = ?", (rec["id"],)):
        raise HTTPException(409, "That passkey is already registered")
    name = str(body.get("name") or "Passkey")[:60]
    store.execute("INSERT INTO passkeys(id, username, public_key, sign_count, name, transports, created_at) VALUES (?,?,?,?,?,?,?)",
                  (rec["id"], user.username, rec["public_key"], rec["sign_count"], name, json.dumps(rec["transports"]), time.time()))
    store.audit("passkey.add", actor=user.username, via="panel", detail={"name": name})
    return {"ok": True, "id": rec["id"], "name": name}


@router.get("/api/auth/passkeys")
async def passkey_list(user: User = Depends(get_current_active_user)):
    return store.query("SELECT id, name, created_at, last_used_at FROM passkeys WHERE username = ? ORDER BY created_at",
                       (user.username,))


@router.delete("/api/auth/passkeys/{pk_id}")
async def passkey_delete(pk_id: str, request: Request):
    user = await _session_user(request)
    n = store.execute("DELETE FROM passkeys WHERE id = ? AND username = ?", (pk_id, user.username))
    if not n:
        raise HTTPException(404, "Passkey not found")
    store.audit("passkey.remove", actor=user.username, via="panel", detail={"id": pk_id[:12]})
    return {"ok": True}


@router.post("/api/auth/passkey/login/options")
async def passkey_login_options(request: Request, body: Dict[str, Any] = Body(default={})):
    origin, rp_id = _origin(request)
    allow = None
    uname = str((body or {}).get("username") or "").strip()
    if uname:
        allow = [r["id"] for r in store.query("SELECT id FROM passkeys WHERE username = ?", (uname,))] or None
    try:
        return webauthn.authentication_options(rp_id, {"origin": origin}, allow)
    except webauthn.WebAuthnError as e:
        raise HTTPException(429, str(e))


@router.post("/api/auth/passkey/login/verify")
async def passkey_login_verify(request: Request, body: Dict[str, Any] = Body(...)):
    cred = body.get("credential") or {}
    try:
        ch, meta = webauthn.take_challenge(body.get("challengeId"))
    except webauthn.WebAuthnError as e:
        raise HTTPException(400, str(e))
    stored = store.one("SELECT * FROM passkeys WHERE id = ?", (str(cred.get("id") or ""),))
    if not stored:
        raise HTTPException(400, "This passkey is not registered with MeshDash")
    try:
        new_count = webauthn.verify_authentication(cred, stored, ch, meta["origin"], meta["rp_id"])
    except webauthn.WebAuthnError as e:
        store.audit("passkey.login_failed", actor=stored["username"], via="passkey", detail={"why": str(e)}, ok=False)
        raise HTTPException(400, str(e))
    rec = await asyncio.to_thread(g.db_manager.get_user, stored["username"])
    if not rec or rec.get("disabled") or access.user_expired(rec):
        raise HTTPException(403, "This account is suspended or expired")
    store.execute("UPDATE passkeys SET sign_count = ?, last_used_at = ? WHERE id = ?", (new_count, time.time(), stored["id"]))
    store.audit("login.passkey", actor=rec["username"], via="passkey")
    return await _issue_session(rec["username"], JSONResponse({"ok": True, "redirect": "/"}))


# ── single sign-on ────────────────────────────────────────────────────────

_SSO_COOKIE = "md_sso"


@router.get("/api/auth/sso/start")
async def sso_start(request: Request):
    origin, _ = _origin(request)
    try:
        url, keep = await asyncio.to_thread(sso.start, origin + "/api/auth/sso/callback")
    except Exception as e:
        logger.warning("SSO start failed: %s", e)
        return _hop_home("Single sign-on is not available: " + str(e)[:120])
    resp = RedirectResponse(url, status_code=302)
    # Lax (not Strict): the provider sends the browser back with a top-level cross-site GET.
    resp.set_cookie(_SSO_COOKIE, jwt.encode(keep, g.AUTH_SECRET_KEY, algorithm=ALGORITHM), max_age=600,
                    httponly=True, samesite="lax", path="/api/auth/sso/")
    return resp


@router.get("/api/auth/sso/callback")
async def sso_callback(request: Request, code: str = "", state: str = "", error: str = ""):
    raw = request.cookies.get(_SSO_COOKIE, "")
    try:
        keep = jwt.decode(raw, g.AUTH_SECRET_KEY, algorithms=[ALGORITHM])
    except Exception:
        return _hop_home("Sign-in took too long, please try again")
    if error:
        return _hop_home("The provider said: " + error[:80])
    if not code or not secrets.compare_digest(state, keep.get("state", "")):
        return _hop_home("Sign-in could not be verified")
    try:
        claims = await asyncio.to_thread(sso.finish, code, keep)
        ident = sso.map_identity(claims)
    except PermissionError as e:
        store.audit("login.sso_refused", via="sso", detail={"why": str(e)}, ok=False)
        return _hop_home(str(e))
    except Exception as e:
        logger.warning("SSO callback failed: %s", e)
        store.audit("login.sso_failed", via="sso", detail={"why": str(e)[:200]}, ok=False)
        return _hop_home("Sign-in failed: " + str(e)[:100])
    uname = ident["username"]
    rec = await asyncio.to_thread(g.db_manager.get_user, uname)
    if rec is None:
        if not sso.get().get("auto_create"):
            return _hop_home("No MeshDash account for " + uname + " — ask an admin to create one")
        rnd = secrets.token_urlsafe(32)  # never used: SSO users sign in through the provider
        await asyncio.to_thread(g.db_manager.create_user, uname, get_password_hash(rnd), ident["role"])
        await asyncio.to_thread(g.db_manager.set_user_identity, uname, ident["auth_source"], ident.get("email"))
        store.audit("user.sso_created", actor=uname, via="sso", detail={"role": ident["role"], "groups": ident["groups"][:10]})
    else:
        src = rec.get("auth_source") or "local"
        if src != ident["auth_source"]:
            store.audit("login.sso_collision", actor=uname, via="sso", detail={"existing": src[:12]}, ok=False)
            return _hop_home(f"The account '{uname}' already exists in MeshDash and is not linked to this provider")
        if rec.get("disabled") or access.user_expired(rec):
            return _hop_home("This account is suspended or expired")
        if int(rec.get("role") if rec.get("role") is not None else 2) != ident["role"]:
            await asyncio.to_thread(g.db_manager.update_user_role, uname, ident["role"])
    store.audit("login.sso", actor=uname, via="sso", detail={"role": ident["role"]})
    resp = _hop_home()
    resp.delete_cookie(_SSO_COOKIE, path="/api/auth/sso/")
    return await _issue_session(uname, resp)


@router.get("/api/security/sso")
async def sso_get(request: Request, user: User = Depends(require_full_admin)):
    origin, _ = _origin(request)
    return {**sso.get(), "redirect_uri": origin + "/api/auth/sso/callback"}


@router.patch("/api/security/sso")
async def sso_patch(request: Request, patch: Dict[str, Any] = Body(...), user: User = Depends(require_full_admin)):
    try:
        s = await asyncio.to_thread(sso.update, patch)
    except ValueError as e:
        raise HTTPException(400, str(e))
    store.audit("sso.settings", actor=user.username, via="panel", detail={k: v for k, v in patch.items() if k != "client_secret"})
    origin, _ = _origin(request)
    return {**s, "redirect_uri": origin + "/api/auth/sso/callback"}


@router.post("/api/security/sso/test")
async def sso_test(user: User = Depends(require_full_admin)):
    s = sso.get(include_secret=True)
    if not s.get("issuer"):
        raise HTTPException(400, "Set the issuer first")
    try:
        d = await asyncio.to_thread(sso.discovery, s["issuer"])
    except Exception as e:
        return {"ok": False, "error": str(e)[:300]}
    return {"ok": True, "issuer": d.get("issuer"), "authorization_endpoint": d.get("authorization_endpoint"),
            "supports_pkce": "S256" in (d.get("code_challenge_methods_supported") or ["S256"])}


# ── guests & limits ───────────────────────────────────────────────────────

@router.get("/api/security/scopes")
async def scopes(user: User = Depends(require_full_admin)):
    slots = []
    for sid, s in (getattr(g, "NODE_REGISTRY", {}) or {}).items():
        chans = []
        try:
            cm = getattr(getattr(s, "meshtastic_data", None), "channel_map", {}) or {}
            for idx, c in (cm.items() if isinstance(cm, dict) else []):
                name = c.get("name") if isinstance(c, dict) else str(c)
                chans.append({"index": int(idx), "name": name or ("Primary" if int(idx) == 0 else f"Channel {idx}")})
        except Exception:
            pass
        if not chans:
            chans = [{"index": i, "name": "Primary" if i == 0 else f"Channel {i}"} for i in range(8)]
        slots.append({"id": sid, "label": getattr(s, "label", sid), "channels": sorted(chans, key=lambda c: c["index"])})
    plugins = [{"id": pid, "name": (e.get("manifest") or {}).get("name", pid)}
               for pid, e in sorted((getattr(g, "PLUGIN_REGISTRY", {}) or {}).items())]
    return {"slots": slots, "plugins": plugins}


def _expiry(body: Dict[str, Any]) -> Optional[float]:
    if body.get("expires_at"):
        return float(body["expires_at"])
    days = body.get("expires_in_days")
    if days not in (None, "", 0, "0"):
        d = float(days)
        if not 0 < d <= 3650:
            raise HTTPException(400, "expiry must be between 0 and 3650 days")
        return time.time() + d * 86400
    return None


@router.put("/api/users/{username}/limits")
async def set_limits(username: str, request: Request, body: Dict[str, Any] = Body(...),
                     user: User = Depends(require_full_admin)):
    target = await asyncio.to_thread(g.db_manager.get_user, username)
    if not target:
        raise HTTPException(404, "User not found")
    if username == user.username and body.get("permissions"):
        raise HTTPException(400, "You cannot limit your own account")
    perms = access.parse_permissions(body.get("permissions"))
    exp = _expiry(body) if ("expires_at" in body or "expires_in_days" in body) else target.get("expires_at")
    if body.get("clear_expiry"):
        exp = None
    await asyncio.to_thread(g.db_manager.set_user_limits, username, json.dumps(perms) if perms else None, exp)
    store.audit("user.limits", actor=user.username, via="panel", detail={"user": username, "permissions": perms, "expires_at": exp})
    return {"ok": True, "username": username, "permissions": perms, "expires_at": exp}


_WORDS = ["river", "cedar", "falcon", "harbor", "meadow", "comet", "ember", "summit", "willow", "beacon", "atlas", "orbit"]


@router.post("/api/users/guest")
async def create_guest(request: Request, body: Dict[str, Any] = Body(default={}), user: User = Depends(require_full_admin)):
    days = float(body.get("days") or 1)
    if not 0 < days <= 365:
        raise HTTPException(400, "Guest passes last between a few hours and a year")
    role = int(body.get("role", 2))
    if role not in (1, 2):
        raise HTTPException(400, "Guests can be operators or spectators")
    base = str(body.get("name") or "").strip().lower()
    base = "".join(ch for ch in base if ch.isalnum() or ch in "-_")[:20] or "guest"
    uname = f"{base}-{secrets.choice(_WORDS)}{secrets.randbelow(90) + 10}"
    pw = "-".join(secrets.choice(_WORDS) for _ in range(3)) + str(secrets.randbelow(900) + 100)
    ok = await asyncio.to_thread(g.db_manager.create_user, uname, get_password_hash(pw), role)
    if not ok:
        raise HTTPException(409, "Could not create the guest — try again")
    perms = access.parse_permissions(body.get("permissions"))
    exp = time.time() + days * 86400
    await asyncio.to_thread(g.db_manager.set_user_limits, uname, json.dumps(perms) if perms else None, exp)
    await asyncio.to_thread(g.db_manager.set_user_identity, uname, "guest", None)
    store.audit("user.guest", actor=user.username, via="panel", detail={"user": uname, "days": days, "role": role})
    return {"username": uname, "password": pw, "expires_at": exp, "role": role, "permissions": perms}
