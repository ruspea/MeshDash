"""
core.sso — sign in with your own identity provider (OpenID Connect).

Works with Authentik, Keycloak, Authelia, Google, Microsoft Entra, Okta, Zitadel,
Pocket ID… anything with a /.well-known/openid-configuration.

* Authorization code flow with PKCE (S256), state and nonce.
* The ID token is verified against the provider's JWKS (signature, issuer,
  audience, expiry, nonce) — never trusted as-is.
* Groups map to roles on every sign-in (removing someone from the admin
  group demotes them next time), and an optional allowed-groups list gates
  who may sign in at all.
* An SSO identity is bound to its provider subject: an IdP account can never
  take over an existing local account just by having the same username.
"""
from __future__ import annotations

import base64
import copy
import hashlib
import json
import logging
import os
import re
import secrets
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import httpx
import jwt

import core.globals as g

logger = logging.getLogger(__name__)

DEFAULTS: Dict[str, Any] = {
    "enabled": False,
    "name": "Single sign-on",
    "issuer": "",
    "client_id": "",
    "client_secret": "",
    "scopes": "openid profile email",
    "username_claim": "preferred_username",
    "groups_claim": "groups",
    "auto_create": True,
    "default_role": 2,           # spectator
    "operator_groups": [],
    "admin_groups": [],
    "allowed_groups": [],        # empty = anyone the provider lets through
    "password_login": True,      # False = only admins may still use passwords (break-glass)
}

_lock = threading.RLock()
_cache: Dict[str, Any] = {}
_disc: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_jwks: Dict[str, Any] = {}


def _path() -> str:
    data_dir = getattr(g, "DATA_DIR", None) or os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
    return os.path.join(data_dir, "sso.json")


def get(include_secret: bool = False) -> Dict[str, Any]:
    with _lock:
        if not _cache:
            raw: Dict[str, Any] = {}
            try:
                with open(_path(), "r", encoding="utf-8") as f:
                    raw = json.load(f)
            except FileNotFoundError:
                pass
            except Exception as e:
                logger.error("sso.json unreadable (%s) — SSO off", e)
                raw = {"enabled": False}
            s = copy.deepcopy(DEFAULTS)
            s.update({k: v for k, v in raw.items() if k in DEFAULTS})
            _cache.update(s)
        s = copy.deepcopy(_cache)
    if not include_secret:
        s["client_secret_set"] = bool(s.get("client_secret"))
        s["client_secret"] = ""
    return s


def _groups(v) -> List[str]:
    if isinstance(v, str):
        v = [x.strip() for x in v.split(",")]
    return [str(x)[:120] for x in (v or []) if str(x).strip()][:50]


def update(patch: Dict[str, Any]) -> Dict[str, Any]:
    with _lock:
        s = get(include_secret=True)
        for k in ("enabled", "auto_create", "password_login"):
            if k in patch:
                s[k] = bool(patch[k])
        for k in ("name", "client_id", "scopes", "username_claim", "groups_claim"):
            if k in patch:
                s[k] = str(patch[k] or "").strip()[:300]
        if "issuer" in patch:
            iss = str(patch["issuer"] or "").strip().rstrip("/")
            if iss and not iss.startswith("https://") and not iss.startswith("http://localhost") and not iss.startswith("http://127.0.0.1"):
                raise ValueError("Issuer must be an https:// URL")
            s["issuer"] = iss
        if patch.get("client_secret"):
            s["client_secret"] = str(patch["client_secret"])[:500]
        if "default_role" in patch:
            r = int(patch["default_role"])
            if r not in (1, 2):
                raise ValueError("New SSO users can be operators (1) or spectators (2); grant admin through admin_groups")
            s["default_role"] = r
        for k in ("operator_groups", "admin_groups", "allowed_groups"):
            if k in patch:
                s[k] = _groups(patch[k])
        if s["enabled"] and not (s["issuer"] and s["client_id"]):
            raise ValueError("Issuer and client ID are needed before SSO can be switched on")
        p = _path()
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(s, f, indent=2)
        os.replace(tmp, p)
        try:
            os.chmod(p, 0o600)
        except OSError:
            pass
        _cache.clear()
        _disc.clear()
        return get()


def discovery(issuer: str) -> Dict[str, Any]:
    hit = _disc.get(issuer)
    if hit and time.time() - hit[0] < 3600:
        return hit[1]
    r = httpx.get(issuer.rstrip("/") + "/.well-known/openid-configuration", timeout=10)
    r.raise_for_status()
    d = r.json()
    for k in ("authorization_endpoint", "token_endpoint", "jwks_uri", "issuer"):
        if not d.get(k):
            raise ValueError(f"provider discovery is missing {k}")
    _disc[issuer] = (time.time(), d)
    return d


def _b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def start(redirect_uri: str) -> Tuple[str, Dict[str, Any]]:
    """Return (provider URL, state to keep in a short-lived signed cookie)."""
    s = get(include_secret=True)
    if not s["enabled"]:
        raise ValueError("SSO is switched off")
    d = discovery(s["issuer"])
    state, nonce, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(24), secrets.token_urlsafe(48)
    challenge = _b64u(hashlib.sha256(verifier.encode()).digest())
    from urllib.parse import urlencode
    url = d["authorization_endpoint"] + ("&" if "?" in d["authorization_endpoint"] else "?") + urlencode({
        "response_type": "code", "client_id": s["client_id"], "redirect_uri": redirect_uri,
        "scope": s["scopes"] or "openid", "state": state, "nonce": nonce,
        "code_challenge": challenge, "code_challenge_method": "S256"})
    return url, {"state": state, "nonce": nonce, "verifier": verifier, "redirect_uri": redirect_uri, "exp": int(time.time()) + 600}


def finish(code: str, keep: Dict[str, Any]) -> Dict[str, Any]:
    """Exchange the code, verify the ID token, return its claims."""
    s = get(include_secret=True)
    d = discovery(s["issuer"])
    data = {"grant_type": "authorization_code", "code": code, "redirect_uri": keep["redirect_uri"],
            "client_id": s["client_id"], "code_verifier": keep["verifier"]}
    auth = None
    methods = d.get("token_endpoint_auth_methods_supported") or ["client_secret_basic"]
    if s.get("client_secret"):
        if "client_secret_basic" in methods:
            auth = (s["client_id"], s["client_secret"])
        else:
            data["client_secret"] = s["client_secret"]
    r = httpx.post(d["token_endpoint"], data=data, auth=auth, timeout=15, headers={"Accept": "application/json"})
    if r.status_code != 200:
        raise ValueError(f"provider refused the code ({r.status_code}): {r.text[:200]}")
    tok = r.json()
    idt = tok.get("id_token")
    if not idt:
        raise ValueError("provider sent no ID token")
    jwks_client = _jwks.get(d["jwks_uri"])
    if jwks_client is None:
        jwks_client = jwt.PyJWKClient(d["jwks_uri"], cache_keys=True, lifespan=3600)
        _jwks[d["jwks_uri"]] = jwks_client
    key = jwks_client.get_signing_key_from_jwt(idt)
    claims = jwt.decode(idt, key.key, algorithms=["RS256", "RS384", "RS512", "ES256", "ES384", "EdDSA", "PS256"],
                        audience=s["client_id"], issuer=d["issuer"], leeway=60,
                        options={"require": ["exp", "iat", "sub", "iss", "aud"]})
    if not secrets.compare_digest(str(claims.get("nonce", "")), keep["nonce"]):
        raise ValueError("nonce mismatch")
    # Fill in groups/username from userinfo when the ID token is thin.
    if (s["groups_claim"] not in claims or s["username_claim"] not in claims) and d.get("userinfo_endpoint") and tok.get("access_token"):
        try:
            ui = httpx.get(d["userinfo_endpoint"], headers={"Authorization": "Bearer " + tok["access_token"]}, timeout=10)
            if ui.status_code == 200:
                info = ui.json()
                if info.get("sub") == claims.get("sub"):
                    for k, v in info.items():
                        claims.setdefault(k, v)
        except Exception as e:
            logger.debug("userinfo failed: %s", e)
    return claims


_USERNAME_OK = re.compile(r"[^A-Za-z0-9_.@+-]")


def map_identity(claims: Dict[str, Any]) -> Dict[str, Any]:
    """Decide username, role and whether this person may sign in."""
    s = get(include_secret=True)
    raw = claims.get(s["username_claim"]) or claims.get("preferred_username") or claims.get("email") or claims.get("sub")
    username = _USERNAME_OK.sub("_", str(raw or ""))[:64]
    if len(username) < 2:
        raise ValueError("the provider did not send a usable username")
    groups = claims.get(s["groups_claim"]) or []
    if isinstance(groups, str):
        groups = [groups]
    groups = [str(x) for x in groups]
    if s["allowed_groups"] and not set(groups) & set(s["allowed_groups"]):
        raise PermissionError("Your account is not in a group allowed to use this MeshDash")
    role = int(s["default_role"])
    if set(groups) & set(s["operator_groups"]):
        role = min(role, 1)
    if set(groups) & set(s["admin_groups"]):
        role = 0
    sub_tag = "oidc:" + hashlib.sha256(f"{s['issuer']}|{claims['sub']}".encode()).hexdigest()[:24]
    email = claims.get("email") if claims.get("email_verified", True) else None
    return {"username": username, "role": role, "auth_source": sub_tag, "email": email, "groups": groups}
