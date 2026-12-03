"""
core.privacy — the one set of rules for everything a stranger can see.

Every outward-facing surface goes through here: the public map, friends
links, share-map widgets, the community heartbeat, AI-connector tokens with a
public tier, and PUBLIC_MODE demo panels. Nothing public is ever built from
raw node data.

Design
------
* Allow-list projection. A public node is built field by field from an
  allow-list (`_public_node`). A field added to mesh data in the future stays
  private until someone adds it here on purpose.

* Blurring that cannot be worn down. Each node gets its own secret grid
  offset (HMAC of the node id with a per-panel secret), so cell edges differ
  per node and cannot be learned from other nodes. Hysteresis keeps a node in
  its current cell until it is clearly inside a new one, so GPS wobble near an
  edge never flips between two cells — the flip line is what lets a watcher
  narrow a fixed grid down over time.

* The node owner's choice wins. A node that reports a coarse position
  (precision_bits) is never shown more precisely than its owner allowed.

* Home zones. Circles around sensitive places: any node inside is hidden or
  shown only as an area, whatever its own setting.

* Time delay. Public positions and "last heard" can run N minutes behind, so
  a moving person cannot be followed live.

* Tiers. owner (signed in, no change) · friends (private link, looser) ·
  public (strangers).

* Heat mode. Coarse activity cells with a minimum count per cell (k-anonymity)
  instead of individual dots.
"""
from __future__ import annotations

import copy
import hashlib
import hmac
import json
import logging
import math
import os
import secrets
import sqlite3
import threading
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple

import core.globals as g

logger = logging.getLogger(__name__)

MODES = ("exact", "blurred", "area", "hidden")
_STRICTNESS = {m: i for i, m in enumerate(MODES)}
INFRA_ROLES = {"ROUTER", "ROUTER_LATE", "REPEATER", "ROUTER_CLIENT"}
M_PER_DEG = 111320.0

_DEFAULTS: Dict[str, Any] = {
    "enabled": True,              # rules on for every public surface
    "default_mode": "blurred",    # nodes without their own setting
    "infra_mode": "inherit",      # routers/repeaters: inherit | exact | blurred | area | hidden
    "blur_m": 1500,
    "area_m": 10000,
    "delay_min": 30,              # public tier
    "friends_delay_min": 0,
    "friends_relax": True,        # friends see one step more (blurred→exact, area→blurred)
    "time_round_min": 15,         # public "last heard" granularity
    "max_age_hours": 24,          # only nodes heard within this window appear publicly
    "show_long_names": False,
    "show_telemetry": False,      # battery/voltage for infrastructure nodes only
    "apply_to_community": True,   # community-map heartbeat uses the public view
    "node_policies": {},          # node_id -> mode
    "zones": [],                  # {id,name,lat,lon,radius_m,mode: hide|area}
    "links": [],                  # friends links {id,label,token_hash,created_at,expires_at,revoked}
    "public_map": {
        "enabled": False,
        "title": "Our Mesh",
        "mode": "markers",        # markers | heat | both
        "description": "",
    },
    "heat": {"cell_m": 2500, "k_min": 3},
}

_lock = threading.RLock()
_settings: Optional[Dict[str, Any]] = None
_cell_memory: Dict[Tuple[str, int], Tuple[int, int]] = {}
_cache: Dict[str, Tuple[float, Any]] = {}
_CACHE_S = 15.0


# ── Settings ──────────────────────────────────────────────────────────────

def _path() -> str:
    data_dir = getattr(g, "DATA_DIR", None) or os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
    return os.path.join(data_dir, "privacy.json")


def _merge(base: Dict[str, Any], over: Dict[str, Any]) -> Dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict) and k not in ("node_policies",):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def get_settings() -> Dict[str, Any]:
    global _settings
    with _lock:
        if _settings is None:
            raw: Dict[str, Any] = {}
            try:
                with open(_path(), "r", encoding="utf-8") as f:
                    raw = json.load(f)
            except FileNotFoundError:
                pass
            except Exception as e:
                logger.error("privacy.json unreadable (%s) — using strict defaults", e)
            s = _merge(_DEFAULTS, raw)
            if not s.get("secret"):
                s["secret"] = secrets.token_hex(32)
                _settings = s
                _write(s)
            _settings = s
        return _settings


def _write(s: Dict[str, Any]) -> None:
    p = _path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(s, f, indent=2)
    os.replace(tmp, p)
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass


def _clamp(v, lo, hi, default):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return default
    if math.isnan(v):
        return default
    return max(lo, min(hi, v))


def validate_patch(patch: Dict[str, Any]) -> Dict[str, Any]:
    """Keep only known keys with sane values. Raises ValueError on bad modes."""
    out: Dict[str, Any] = {}
    for key in ("enabled", "friends_relax", "show_long_names", "show_telemetry", "apply_to_community"):
        if key in patch:
            out[key] = bool(patch[key])
    if "default_mode" in patch:
        if patch["default_mode"] not in MODES:
            raise ValueError("default_mode must be one of " + ", ".join(MODES))
        out["default_mode"] = patch["default_mode"]
    if "infra_mode" in patch:
        if patch["infra_mode"] not in MODES + ("inherit",):
            raise ValueError("infra_mode must be inherit or a mode")
        out["infra_mode"] = patch["infra_mode"]
    if "blur_m" in patch:
        out["blur_m"] = int(_clamp(patch["blur_m"], 200, 20000, 1500))
    if "area_m" in patch:
        out["area_m"] = int(_clamp(patch["area_m"], 2000, 100000, 10000))
    if "delay_min" in patch:
        out["delay_min"] = int(_clamp(patch["delay_min"], 0, 1440, 30))
    if "friends_delay_min" in patch:
        out["friends_delay_min"] = int(_clamp(patch["friends_delay_min"], 0, 1440, 0))
    if "time_round_min" in patch:
        out["time_round_min"] = int(_clamp(patch["time_round_min"], 1, 1440, 15))
    if "max_age_hours" in patch:
        out["max_age_hours"] = int(_clamp(patch["max_age_hours"], 1, 24 * 30, 24))
    if isinstance(patch.get("public_map"), dict):
        pm = patch["public_map"]
        o: Dict[str, Any] = {}
        if "enabled" in pm:
            o["enabled"] = bool(pm["enabled"])
        if "title" in pm:
            o["title"] = str(pm["title"])[:80]
        if "description" in pm:
            o["description"] = str(pm["description"])[:400]
        if "mode" in pm:
            if pm["mode"] not in ("markers", "heat", "both"):
                raise ValueError("public_map.mode must be markers, heat or both")
            o["mode"] = pm["mode"]
        out["public_map"] = o
    if isinstance(patch.get("heat"), dict):
        h = patch["heat"]
        o = {}
        if "cell_m" in h:
            o["cell_m"] = int(_clamp(h["cell_m"], 500, 50000, 2500))
        if "k_min" in h:
            o["k_min"] = int(_clamp(h["k_min"], 2, 50, 3))
        out["heat"] = o
    return out


def update_settings(patch: Dict[str, Any]) -> Dict[str, Any]:
    clean = validate_patch(patch)
    with _lock:
        s = _merge(get_settings(), clean)
        _write(s)
        globals()["_settings"] = s
        _cache.clear()
        return s


def _mutate(fn) -> Dict[str, Any]:
    with _lock:
        s = copy.deepcopy(get_settings())
        fn(s)
        _write(s)
        globals()["_settings"] = s
        _cache.clear()
        return s


def set_node_policy(node_id: str, mode: Optional[str]) -> Dict[str, Any]:
    if mode is not None and mode not in MODES:
        raise ValueError("mode must be one of " + ", ".join(MODES))
    node_id = str(node_id)[:20]

    def _f(s):
        if mode is None:
            s["node_policies"].pop(node_id, None)
        else:
            s["node_policies"][node_id] = mode
    return _mutate(_f)


def add_zone(name: str, lat: float, lon: float, radius_m: float, mode: str = "hide") -> Dict[str, Any]:
    if mode not in ("hide", "area"):
        raise ValueError("zone mode must be hide or area")
    lat = _clamp(lat, -90, 90, None)
    lon = _clamp(lon, -180, 180, None)
    if lat is None or lon is None:
        raise ValueError("lat/lon required")
    zone = {"id": secrets.token_hex(4), "name": str(name or "Zone")[:60], "lat": lat, "lon": lon,
            "radius_m": int(_clamp(radius_m, 50, 50000, 500)), "mode": mode}

    def _f(s):
        s["zones"].append(zone)
    _mutate(_f)
    return zone


def remove_zone(zone_id: str) -> bool:
    found = {"v": False}

    def _f(s):
        before = len(s["zones"])
        s["zones"] = [z for z in s["zones"] if z.get("id") != zone_id]
        found["v"] = len(s["zones"]) != before
    _mutate(_f)
    return found["v"]


# ── Friends links ─────────────────────────────────────────────────────────

def _hash(tok: str) -> str:
    return hashlib.sha256(tok.encode()).hexdigest()


def create_link(label: str, expires_days: Optional[float] = None) -> Tuple[str, Dict[str, Any]]:
    tok = secrets.token_urlsafe(24)
    rec = {"id": secrets.token_hex(4), "label": str(label or "Friends")[:60], "token_hash": _hash(tok),
           "created_at": time.time(),
           "expires_at": (time.time() + float(expires_days) * 86400) if expires_days else None,
           "revoked": False, "views": 0}

    def _f(s):
        s["links"].append(rec)
    _mutate(_f)
    return tok, {k: v for k, v in rec.items() if k != "token_hash"}


def list_links() -> List[Dict[str, Any]]:
    now = time.time()
    out = []
    for r in get_settings().get("links", []):
        d = {k: v for k, v in r.items() if k != "token_hash"}
        d["active"] = (not r.get("revoked")) and not (r.get("expires_at") and r["expires_at"] < now)
        out.append(d)
    return out


def revoke_link(link_id: str) -> bool:
    found = {"v": False}

    def _f(s):
        for r in s["links"]:
            if r.get("id") == link_id:
                r["revoked"] = True
                found["v"] = True
    _mutate(_f)
    return found["v"]


def resolve_link(tok: Optional[str]) -> Optional[Dict[str, Any]]:
    if not tok or len(tok) > 100:
        return None
    h = _hash(tok)
    now = time.time()
    for r in get_settings().get("links", []):
        if hmac.compare_digest(r.get("token_hash", ""), h):
            if r.get("revoked") or (r.get("expires_at") and r["expires_at"] < now):
                return None
            return r
    return None


# ── Geometry ──────────────────────────────────────────────────────────────

def haversine_m(lat1, lon1, lat2, lon2) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 6371000 * math.asin(min(1.0, math.sqrt(a)))


def precision_m(precision_bits) -> Optional[float]:
    """Cell size a node's own position precision implies (None = full precision)."""
    try:
        b = int(precision_bits)
    except (TypeError, ValueError):
        return None
    if b <= 0 or b >= 32:
        return None
    return (2 ** (32 - b)) * 1e-7 * M_PER_DEG


def _offsets(node_id: str, size: int, secret: str) -> Tuple[float, float]:
    d = hmac.new(secret.encode(), f"{node_id}:{size}".encode(), hashlib.sha256).digest()
    return (int.from_bytes(d[0:4], "big") / 2 ** 32) * size, (int.from_bytes(d[4:8], "big") / 2 ** 32) * size


def blur_point(node_id: str, lat: float, lon: float, size_m: float, secret: str) -> Tuple[float, float]:
    """Snap to this node's own secret grid, with hysteresis. Returns cell centre."""
    size = int(max(50, size_m))
    lat_ref = round(lat * 2) / 2.0
    kx = M_PER_DEG * max(0.05, math.cos(math.radians(lat_ref)))
    x, y = lon * kx, lat * M_PER_DEG
    ox, oy = _offsets(node_id, size, secret)
    key = (node_id, size)
    prev = _cell_memory.get(key)
    if prev is not None:
        cx = (prev[0] + 0.5) * size - ox
        cy = (prev[1] + 0.5) * size - oy
        if abs(x - cx) <= size * 0.75 and abs(y - cy) <= size * 0.75:
            return cy / M_PER_DEG, cx / kx
    ix = math.floor((x + ox) / size)
    iy = math.floor((y + oy) / size)
    _cell_memory[key] = (ix, iy)
    cx = (ix + 0.5) * size - ox
    cy = (iy + 0.5) * size - oy
    return cy / M_PER_DEG, cx / kx


# ── Node helpers ──────────────────────────────────────────────────────────

def _node_latlon(n: Dict[str, Any]) -> Tuple[Optional[float], Optional[float]]:
    lat = n.get("latitude")
    lon = n.get("longitude")
    pos = n.get("position") or {}
    if lat is None:
        lat = pos.get("latitude")
    if lon is None:
        lon = pos.get("longitude")
    try:
        lat, lon = float(lat), float(lon)
    except (TypeError, ValueError):
        return None, None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180) or (abs(lat) < 1e-6 and abs(lon) < 1e-6):
        return None, None
    return lat, lon


def _node_role(n: Dict[str, Any]) -> str:
    r = n.get("role") or (n.get("user") or {}).get("role") or ""
    return str(r).upper()


def _last_heard(n: Dict[str, Any]) -> float:
    for k in ("lastHeard", "last_heard"):
        v = n.get(k)
        if v:
            try:
                return float(v)
            except (TypeError, ValueError):
                pass
    return 0.0


def _mode_for(node_id: str, n: Dict[str, Any], tier: str, s: Dict[str, Any]) -> str:
    mode = s["node_policies"].get(node_id)
    if not mode:
        if _node_role(n) in INFRA_ROLES and s.get("infra_mode", "inherit") != "inherit":
            mode = s["infra_mode"]
        else:
            mode = s.get("default_mode", "blurred")
    if tier == "friends" and s.get("friends_relax", True):
        mode = {"blurred": "exact", "area": "blurred"}.get(mode, mode)
    return mode if mode in MODES else "blurred"


def _zone_mode(lat: float, lon: float, s: Dict[str, Any]) -> Optional[str]:
    strict = None
    for z in s.get("zones", []):
        try:
            if haversine_m(lat, lon, float(z["lat"]), float(z["lon"])) <= float(z["radius_m"]):
                m = "hidden" if z.get("mode") == "hide" else "area"
                if strict is None or _STRICTNESS[m] > _STRICTNESS[strict]:
                    strict = m
        except Exception:
            continue
    return strict


def _stricter(a: str, b: Optional[str]) -> str:
    if b is None:
        return a
    return a if _STRICTNESS[a] >= _STRICTNESS[b] else b


# ── Delay: positions as they were N minutes ago ───────────────────────────

def _delayed_positions(cutoff: float) -> Dict[str, Tuple[float, float, float, Optional[int]]]:
    """node_id -> (lat, lon, ts, precision_bits) from each radio's position history."""
    key = f"delayed:{int(cutoff // 60)}"
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < 60:
        return hit[1]
    out: Dict[str, Tuple[float, float, float, Optional[int]]] = {}
    for slot in list((getattr(g, "NODE_REGISTRY", {}) or {}).values()):
        dbm = getattr(slot, "db_manager", None)
        if dbm is None or getattr(dbm, "ephemeral", False):
            continue
        try:
            conn = sqlite3.connect(f"file:{dbm.db_path}?mode=ro", uri=True, timeout=10)
            try:
                rows = conn.execute(
                    "SELECT node_id, latitude, longitude, MAX(timestamp), precision_bits FROM positions "
                    "WHERE timestamp <= ? AND timestamp > ? AND latitude IS NOT NULL GROUP BY node_id",
                    (cutoff, cutoff - 30 * 86400),
                ).fetchall()
            finally:
                conn.close()
        except Exception as e:
            logger.debug("delayed positions unavailable for %s: %s", getattr(slot, "slot_id", "?"), e)
            continue
        for nid, lat, lon, ts, pb in rows:
            if nid and lat is not None and lon is not None:
                prev = out.get(nid)
                if prev is None or (ts or 0) > prev[2]:
                    out[nid] = (float(lat), float(lon), float(ts or 0), pb)
    _cache[key] = (time.time(), out)
    return out


# ── Projection ────────────────────────────────────────────────────────────

def all_nodes() -> Dict[str, Dict[str, Any]]:
    """Every node across every radio, most recently heard copy wins."""
    merged: Dict[str, Dict[str, Any]] = {}
    for slot in list((getattr(g, "NODE_REGISTRY", {}) or {}).values()):
        md = getattr(slot, "meshtastic_data", None)
        nodes = getattr(md, "nodes", None) or {}
        for nid, n in list(nodes.items()):
            if not isinstance(n, dict):
                continue
            if nid not in merged or _last_heard(n) > _last_heard(merged[nid]):
                merged[nid] = n
    if not merged and getattr(g, "meshtastic_data", None) is not None:
        merged = dict(getattr(g.meshtastic_data, "nodes", {}) or {})
    return merged


def project_node(node_id: str, n: Dict[str, Any], tier: str, s: Dict[str, Any], now: float,
                 delayed: Optional[Dict[str, Tuple]] = None) -> Optional[Dict[str, Any]]:
    """Public view of one node, or None if it must not appear at all."""
    if tier == "owner":
        raise ValueError("owner tier is not projected")
    delay_min = s["friends_delay_min"] if tier == "friends" else s["delay_min"]
    cutoff = now - delay_min * 60
    heard = _last_heard(n)
    if delay_min and heard > cutoff:
        heard = cutoff  # strangers see the mesh as it was delay_min ago
    if heard and heard < now - s["max_age_hours"] * 3600:
        return None
    mode = _mode_for(node_id, n, tier, s)
    if mode == "hidden":
        return None

    # Position as of the delay cutoff
    if delay_min and delayed is not None:
        d = delayed.get(node_id)
        if d:
            lat, lon, _ts, pbits = d
        else:
            lat, lon = _node_latlon(n)
            pbits = (n.get("position") or {}).get("precisionBits")
            pos_t = (n.get("position") or {}).get("time") or n.get("position_time") or 0
            try:
                pos_t = float(pos_t)
            except (TypeError, ValueError):
                pos_t = 0.0
            if lat is not None and (not pos_t or pos_t > cutoff):
                lat = lon = None  # no position old enough to show yet
    else:
        lat, lon = _node_latlon(n)
        pbits = (n.get("position") or {}).get("precisionBits")

    position = None
    if lat is not None and lon is not None:
        zmode = _zone_mode(lat, lon, s)
        mode = _stricter(mode, zmode)
        if mode == "hidden":
            return None
        own = precision_m(pbits)
        if mode == "exact":
            size = own
        elif mode == "blurred":
            size = max(float(s["blur_m"]), own or 0.0)
        else:  # area
            size = max(float(s["area_m"]), own or 0.0)
        if size:
            plat, plon = blur_point(node_id, lat, lon, size, s["secret"])
            acc = int(size * 0.7071)
        else:
            plat, plon, acc = round(lat, 5), round(lon, 5), 0
        position = {"lat": round(plat, 5), "lon": round(plon, 5), "accuracy_m": acc, "mode": mode}

    rnd = max(60, int(s["time_round_min"]) * 60) if tier == "public" else 60
    heard_r = int(heard // rnd * rnd) if heard else None
    user = n.get("user") or {}
    out: Dict[str, Any] = {
        "id": node_id,
        "short_name": str(n.get("short_name") or user.get("shortName") or "")[:8],
        "role": _node_role(n) or None,
        "hw_model": n.get("hw_model") or user.get("hwModel"),
        "last_heard": heard_r,
        "online": bool(heard and heard >= now - 2 * 3600),
        "hops_away": n.get("hopsAway") if isinstance(n.get("hopsAway"), int) else None,
        "position": position,
        "infrastructure": _node_role(n) in INFRA_ROLES,
    }
    if s.get("show_long_names") or tier == "friends":
        out["long_name"] = str(n.get("long_name") or user.get("longName") or "")[:40]
    if s.get("show_telemetry") and out["infrastructure"]:
        dm = n.get("deviceMetrics") or {}
        bl = n.get("battery_level", dm.get("batteryLevel"))
        if isinstance(bl, (int, float)):
            out["battery"] = int(bl)
    return out


def public_nodes(tier: str = "public") -> List[Dict[str, Any]]:
    if tier not in ("public", "friends"):
        raise ValueError("tier must be public or friends")
    key = f"nodes:{tier}"
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < _CACHE_S:
        return hit[1]
    s = get_settings()
    now = time.time()
    delay_min = s["friends_delay_min"] if tier == "friends" else s["delay_min"]
    delayed = _delayed_positions(now - delay_min * 60) if delay_min else None
    out = []
    for nid, n in all_nodes().items():
        try:
            p = project_node(nid, n, tier, s, now, delayed)
        except Exception as e:
            logger.debug("projection skipped %s: %s", nid, e)
            continue
        if p:
            out.append(p)
    out.sort(key=lambda d: d.get("last_heard") or 0, reverse=True)
    _cache[key] = (time.time(), out)
    return out


def heat_cells(tier: str = "public") -> List[Dict[str, Any]]:
    """Activity cells with at least k_min nodes. Hidden nodes and hide-zones excluded."""
    key = f"heat:{tier}"
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < _CACHE_S:
        return hit[1]
    s = get_settings()
    now = time.time()
    size = int(s["heat"]["cell_m"])
    k = int(s["heat"]["k_min"])
    ox, oy = _offsets("__heat__", size, s["secret"])
    cells: Dict[Tuple[int, int], List[Tuple[float, float]]] = {}
    for nid, n in all_nodes().items():
        heard = _last_heard(n)
        if heard and heard < now - s["max_age_hours"] * 3600:
            continue
        if _mode_for(nid, n, tier, s) == "hidden":
            continue
        lat, lon = _node_latlon(n)
        if lat is None:
            continue
        if _zone_mode(lat, lon, s) == "hidden":
            continue
        kx = M_PER_DEG * max(0.05, math.cos(math.radians(round(lat))))
        ix = math.floor((lon * kx + ox) / size)
        iy = math.floor((lat * M_PER_DEG + oy) / size)
        cells.setdefault((ix, iy), []).append((lat, lon))
    out = []
    for (ix, iy), pts in cells.items():
        if len(pts) < k:
            continue
        lat_c = ((iy + 0.5) * size - oy) / M_PER_DEG
        kx = M_PER_DEG * max(0.05, math.cos(math.radians(round(pts[0][0]))))
        lon_c = ((ix + 0.5) * size - ox) / kx
        out.append({"lat": round(lat_c, 5), "lon": round(lon_c, 5), "size_m": size, "count": len(pts)})
    _cache[key] = (time.time(), out)
    return out


def public_map_payload(tier: str = "public") -> Dict[str, Any]:
    s = get_settings()
    pm = s["public_map"]
    mode = pm.get("mode", "markers")
    payload: Dict[str, Any] = {
        "title": pm.get("title") or "Our Mesh",
        "description": pm.get("description") or "",
        "tier": tier,
        "mode": mode,
        "delay_min": s["friends_delay_min"] if tier == "friends" else s["delay_min"],
        "generated_at": int(time.time()),
    }
    payload["nodes"] = public_nodes(tier) if mode in ("markers", "both") else []
    payload["heat"] = heat_cells(tier) if mode in ("heat", "both") else []
    return payload


# ── Legacy endpoints in the public view ───────────────────────────────────

class NotPublic(Exception):
    pass


def compat_node(p: Dict[str, Any]) -> Dict[str, Any]:
    """A projected node in the old /api/nodes shape (for widgets and demo UIs)."""
    pos = p.get("position") or {}
    return {
        "node_id": p["id"], "short_name": p.get("short_name"), "long_name": p.get("long_name", ""),
        "hw_model": p.get("hw_model"), "role": p.get("role"),
        "latitude": pos.get("lat"), "longitude": pos.get("lon"),
        "position_accuracy_m": pos.get("accuracy_m"), "position_mode": pos.get("mode"),
        "lastHeard": p.get("last_heard"), "hopsAway": p.get("hops_away"),
        "battery_level": p.get("battery"),
    }


def project_legacy(path: str, data: Any, tier: str = "public") -> Any:
    """Turn an owner-view response into its public view. Unknown paths fail closed."""
    if path == "/api/nodes":
        return {p["id"]: compat_node(p) for p in public_nodes(tier)}
    if path == "/api/channels":
        if not isinstance(data, list):
            raise NotPublic(path)
        return [{"index": c.get("index"), "name": c.get("name", ""), "role": c.get("role")}
                for c in data if isinstance(c, dict)]
    if path == "/api/status":
        d = data if isinstance(data, dict) else {}
        li = d.get("local_node_info") or {}
        return {
            "api_status": d.get("api_status"),
            "connection_state": d.get("connection_state"),
            "is_system_ready": d.get("is_system_ready"),
            "local_node_info": {"node_id": li.get("node_id"), "short_name": li.get("short_name"),
                                "hardware_model_string": li.get("hardware_model_string")},
        }
    if path == "/api/connection/status":
        d = data if isinstance(data, dict) else {}
        return {k: d.get(k) for k in ("state", "connection_state", "connected", "transport") if k in d}
    if path in ("/api/stats", "/api/counts/totals"):
        if not isinstance(data, dict):
            raise NotPublic(path)
        return {k: v for k, v in data.items() if isinstance(v, (int, float)) and not isinstance(v, bool)}
    if path == "/api/neighbors":
        visible = {p["id"] for p in public_nodes(tier)}
        rows = data if isinstance(data, list) else []
        out = []
        for r in rows:
            if not isinstance(r, dict):
                continue
            a = r.get("node_id")
            b = r.get("neighbor_id")
            if a in visible and b in visible:
                out.append({"node_id": a, "neighbor_id": b, "snr": r.get("snr")})
        return out
    raise NotPublic(path)


def project_nodes_dict(nodes: Dict[str, Dict[str, Any]], tier: str = "public") -> Dict[str, Dict[str, Any]]:
    """Public view of a given node dict (share_map widgets, community heartbeat)."""
    s = get_settings()
    now = time.time()
    delay_min = s["friends_delay_min"] if tier == "friends" else s["delay_min"]
    delayed = _delayed_positions(now - delay_min * 60) if delay_min else None
    out = {}
    for nid, n in (nodes or {}).items():
        if not isinstance(n, dict):
            continue
        try:
            p = project_node(nid, n, tier, s, now, delayed)
        except Exception:
            continue
        if p:
            out[nid] = compat_node(p)
    return out


# ── Privacy check-up ──────────────────────────────────────────────────────

def checkup() -> List[Dict[str, Any]]:
    """Plain-English list of where mesh data leaves this panel, and how exposed it is."""
    s = get_settings()
    items: List[Dict[str, Any]] = []

    def add(level, title, detail):
        items.append({"level": level, "title": title, "detail": detail})

    cfg = getattr(g, "loaded_config", {}) or {}
    if getattr(g, "PUBLIC_MODE", False):
        add("warn", "Public mode is on",
            "Strangers can open this panel. They only get the public view, never messages, packets or keys.")
    if s["public_map"].get("enabled"):
        add("info", "Public map is published",
            f"Mode: {s['public_map'].get('mode')}. Positions run {s['delay_min']} min behind and are "
            f"{s['default_mode']} by default.")
    active = [l for l in list_links() if l["active"]]
    if active:
        add("info", f"{len(active)} friends link(s) active", "Friends see one step more detail. Revoke any you no longer need.")
    if str(cfg.get("COMMUNITY_API", "")).lower() in ("true", "1", "yes"):
        if s.get("apply_to_community") and s.get("enabled"):
            add("ok", "Community map uses the public view", "Node positions sent to meshdash.co.uk are blurred, delayed and zone-filtered.")
        else:
            add("warn", "Community map gets raw positions",
                "Turn on 'apply to community map' to send blurred, delayed positions instead.")
    if not s.get("zones"):
        add("tip", "No home zones yet", "Draw a zone around your home so nodes there never show publicly.")
    nodes = all_nodes()
    exact = [nid for nid, n in nodes.items() if _mode_for(nid, n, "public", s) == "exact"]
    if exact:
        add("info", f"{len(exact)} node(s) shown exactly", "These appear at their true position on public surfaces.")
    in_zones = 0
    for nid, n in nodes.items():
        lat, lon = _node_latlon(n)
        if lat is not None and _zone_mode(lat, lon, s):
            in_zones += 1
    if in_zones:
        add("ok", f"{in_zones} node(s) protected by home zones", "They are hidden or shown only as an area.")
    try:
        from core import store
        pub_tokens = store.query("SELECT COUNT(*) AS c FROM api_tokens WHERE revoked = 0 AND tier != 'owner'")
        if pub_tokens and pub_tokens[0]["c"]:
            add("info", f"{pub_tokens[0]['c']} API token(s) limited to the public view", "Those callers get the same blurred data.")
    except Exception:
        pass
    return items
