"""
Privacy routes — admin control of the public view, and the public map itself.

Admin (signed-in admins):
  GET/PATCH  /api/privacy/settings
  PUT/DELETE /api/privacy/nodes/{node_id}       per-node mode
  POST       /api/privacy/zones                 home zones
  DELETE     /api/privacy/zones/{zone_id}
  GET/POST   /api/privacy/links                 friends links
  DELETE     /api/privacy/links/{link_id}
  GET        /api/privacy/preview?tier=public   side-by-side: true vs public
  GET        /api/privacy/checkup               where data leaves the panel

Public (no login — privacy-projected only):
  GET /public                 the public map page (when published)
  GET /p/{token}              a friends link
  GET /api/public/map         map data (?key=<friends token> for the friends tier)
"""
from __future__ import annotations

import asyncio
import html
import json
import os
import time
from collections import defaultdict, deque
from typing import Any, Dict, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse

import core.globals as g
from core import privacy, store
from core.auth import require_full_admin
from core.routes.schemas import User

router = APIRouter()

# ── tiny per-IP rate limit for the public endpoints ───────────────────────
_hits: Dict[str, deque] = defaultdict(deque)
_RL_WINDOW, _RL_MAX = 60.0, 90


def _client_ip(request: Request) -> str:
    return (request.headers.get("cf-connecting-ip")
            or (request.client.host if request.client else "?"))


def _rate_limited(request: Request) -> bool:
    ip = _client_ip(request)
    now = time.time()
    q = _hits[ip]
    while q and q[0] < now - _RL_WINDOW:
        q.popleft()
    if len(q) >= _RL_MAX:
        return True
    q.append(now)
    if len(_hits) > 5000:  # keep memory bounded
        for k in list(_hits.keys())[:1000]:
            _hits.pop(k, None)
    return False


def _settings_view() -> Dict[str, Any]:
    s = dict(privacy.get_settings())
    s.pop("secret", None)
    s["links"] = privacy.list_links()
    return s


# ── Admin ─────────────────────────────────────────────────────────────────

@router.get("/api/privacy/settings")
async def get_privacy_settings(user: User = Depends(require_full_admin)):
    return _settings_view()


@router.patch("/api/privacy/settings")
async def patch_privacy_settings(patch: Dict[str, Any] = Body(...), user: User = Depends(require_full_admin)):
    try:
        await asyncio.to_thread(privacy.update_settings, patch)
    except ValueError as e:
        raise HTTPException(400, str(e))
    store.audit("privacy.settings", actor=user.username, via="panel", detail=patch)
    return _settings_view()


@router.put("/api/privacy/nodes/{node_id}")
async def put_node_policy(node_id: str, body: Dict[str, Any] = Body(...), user: User = Depends(require_full_admin)):
    try:
        await asyncio.to_thread(privacy.set_node_policy, node_id, body.get("mode"))
    except ValueError as e:
        raise HTTPException(400, str(e))
    store.audit("privacy.node", actor=user.username, via="panel", detail={"node": node_id, "mode": body.get("mode")})
    return {"ok": True, "node_id": node_id, "mode": body.get("mode")}


@router.delete("/api/privacy/nodes/{node_id}")
async def delete_node_policy(node_id: str, user: User = Depends(require_full_admin)):
    await asyncio.to_thread(privacy.set_node_policy, node_id, None)
    return {"ok": True}


@router.post("/api/privacy/zones")
async def add_zone(body: Dict[str, Any] = Body(...), user: User = Depends(require_full_admin)):
    try:
        zone = await asyncio.to_thread(privacy.add_zone, body.get("name"), body.get("lat"), body.get("lon"),
                                       body.get("radius_m", 500), body.get("mode", "hide"))
    except ValueError as e:
        raise HTTPException(400, str(e))
    store.audit("privacy.zone.add", actor=user.username, via="panel", detail={"name": zone["name"], "radius_m": zone["radius_m"]})
    return zone


@router.delete("/api/privacy/zones/{zone_id}")
async def remove_zone(zone_id: str, user: User = Depends(require_full_admin)):
    ok = await asyncio.to_thread(privacy.remove_zone, zone_id)
    if not ok:
        raise HTTPException(404, "Zone not found")
    return {"ok": True}


@router.get("/api/privacy/links")
async def get_links(user: User = Depends(require_full_admin)):
    return privacy.list_links()


@router.post("/api/privacy/links")
async def create_link(request: Request, body: Dict[str, Any] = Body(...), user: User = Depends(require_full_admin)):
    exp = body.get("expires_days")
    try:
        exp = float(exp) if exp not in (None, "", 0, "0") else None
    except (TypeError, ValueError):
        raise HTTPException(400, "expires_days must be a number")
    tok, rec = await asyncio.to_thread(privacy.create_link, body.get("label"), exp)
    base = str(request.base_url).rstrip("/")
    store.audit("privacy.link.create", actor=user.username, via="panel", detail={"label": rec["label"], "expires_at": rec["expires_at"]})
    return {**rec, "url": f"{base}/p/{tok}", "token_shown_once": True}


@router.delete("/api/privacy/links/{link_id}")
async def revoke_link(link_id: str, user: User = Depends(require_full_admin)):
    ok = await asyncio.to_thread(privacy.revoke_link, link_id)
    if not ok:
        raise HTTPException(404, "Link not found")
    store.audit("privacy.link.revoke", actor=user.username, via="panel", detail={"id": link_id})
    return {"ok": True}


@router.get("/api/privacy/preview")
async def preview(tier: str = "public", user: User = Depends(require_full_admin)):
    if tier not in ("public", "friends"):
        raise HTTPException(400, "tier must be public or friends")

    def _build():
        truth = []
        for nid, n in privacy.all_nodes().items():
            lat, lon = privacy._node_latlon(n)
            if lat is None:
                continue
            truth.append({"id": nid, "short_name": n.get("short_name") or "", "lat": lat, "lon": lon,
                          "mode": privacy._mode_for(nid, n, tier, privacy.get_settings()),
                          "last_heard": privacy._last_heard(n)})
        return {"truth": truth, "public": privacy.public_nodes(tier), "heat": privacy.heat_cells(tier),
                "zones": privacy.get_settings().get("zones", [])}
    return await asyncio.to_thread(_build)


@router.get("/api/privacy/checkup")
async def checkup(user: User = Depends(require_full_admin)):
    return await asyncio.to_thread(privacy.checkup)


# ── Public ────────────────────────────────────────────────────────────────

@router.get("/api/health", include_in_schema=False)
async def health():
    """Liveness for container health checks. No login, no mesh data."""
    md = getattr(g, "meshtastic_data", None)
    return {"ok": True, "connection_state": getattr(md, "_connection_state", None)}


def _public_page(key: Optional[str], tier: str) -> HTMLResponse:
    path = os.path.join(g.STATIC_DIR, "public_map.html")
    try:
        with open(path, "r", encoding="utf-8") as f:
            page = f.read()
    except OSError:
        raise HTTPException(404, "Public map page missing")
    title = html.escape(privacy.get_settings()["public_map"].get("title") or "Our Mesh")
    page = page.replace("__MD_TITLE__", title)
    page = page.replace("__MD_BOOT__", json.dumps({"key": key, "tier": tier}).replace("<", "\\u003c"))
    r = HTMLResponse(page)
    r.headers["Cache-Control"] = "no-store"
    r.headers["Referrer-Policy"] = "no-referrer"  # never leak a friends link onwards
    return r


def _not_published() -> HTMLResponse:
    return HTMLResponse(
        "<!doctype html><meta charset=utf-8><title>Not published</title>"
        "<body style='font-family:system-ui;background:#0a1018;color:#9bb5cf;display:grid;place-items:center;height:100vh'>"
        "<div>This mesh map is not published.</div></body>", status_code=404)


@router.get("/public", include_in_schema=False)
@router.get("/public/", include_in_schema=False)
async def public_map_page(request: Request):
    if _rate_limited(request):
        return HTMLResponse("Too many requests", status_code=429)
    s = privacy.get_settings()
    if not (s.get("enabled") and s["public_map"].get("enabled")):
        return _not_published()
    return _public_page(None, "public")


@router.get("/p/{token}", include_in_schema=False)
async def friends_page(token: str, request: Request):
    if _rate_limited(request):
        return HTMLResponse("Too many requests", status_code=429)
    if not privacy.resolve_link(token):
        return HTMLResponse(
            "<!doctype html><meta charset=utf-8><title>Link expired</title>"
            "<body style='font-family:system-ui;background:#0a1018;color:#9bb5cf;display:grid;place-items:center;height:100vh'>"
            "<div>This link has expired or was revoked.</div></body>", status_code=404)
    return _public_page(token, "friends")


@router.get("/api/public/map")
async def public_map_data(request: Request, key: Optional[str] = None):
    if _rate_limited(request):
        raise HTTPException(429, "Too many requests")
    s = privacy.get_settings()
    if not s.get("enabled"):
        raise HTTPException(404, "Not published")
    tier = "public"
    if key:
        if not privacy.resolve_link(key):
            raise HTTPException(404, "This link has expired or was revoked")
        tier = "friends"
    elif not s["public_map"].get("enabled"):
        raise HTTPException(404, "Not published")
    data = await asyncio.to_thread(privacy.public_map_payload, tier)
    r = JSONResponse(data)
    r.headers["Cache-Control"] = "no-store"
    return r
