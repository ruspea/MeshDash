"""
Coverage — who your radio hears directly, a phone walk test, and where a
repeater would help.

1. Coverage map (passive). Every packet a radio hears with no hops used is a
   measurement: that sender, at its position at that moment, reached us at
   this SNR. Folded into cells and links, this shows real range per radio.

2. Walk test. Open walk.html on a phone and carry a node. The phone records
   where you are; MeshDash records every packet it hears from that node.
   Matched by time, each packet becomes a dot on the map coloured by signal,
   and stretches where nothing got through show up as grey gaps.

3. Repeater sites. Terrain heights (Open-Meteo, ~90 m resolution) on a grid
   over your area, then for promising high points a real line-of-sight test
   to every node that is poorly served today: earth curvature (k = 4/3) and
   60 % first-Fresnel-zone clearance at your band. Sites that can also see
   your gateway rank higher, and picks are greedy so each one covers new
   nodes rather than the same ones again.
"""
from __future__ import annotations

import asyncio
import bisect
import json
import logging
import math
import os
import secrets
import sqlite3
import threading
import time
from collections import defaultdict
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Body, HTTPException

PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(PLUGIN_DIR, "coverage.db")
logger = logging.getLogger("plugin.coverage")
plugin_router = APIRouter()
_ctx: Dict[str, Any] = {}
_dbl = threading.local()
R_EARTH = 6371000.0
K_FACTOR = 4.0 / 3.0


def _db() -> sqlite3.Connection:
    c = getattr(_dbl, "c", None)
    if c is None:
        c = sqlite3.connect(DB_PATH, timeout=15, check_same_thread=False)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        _dbl.c = c
    return c


def _init_db():
    _db().executescript("""
    CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, node TEXT, label TEXT, slot TEXT, started REAL, ended REAL);
    CREATE TABLE IF NOT EXISTS track (session TEXT, ts REAL, lat REAL, lon REAL, acc REAL);
    CREATE INDEX IF NOT EXISTS ix_track ON track(session, ts);
    CREATE TABLE IF NOT EXISTS samples (session TEXT, ts REAL, snr REAL, rssi REAL, hops INTEGER, slot TEXT, kind TEXT);
    CREATE INDEX IF NOT EXISTS ix_samples ON samples(session, ts);
    CREATE TABLE IF NOT EXISTS elev (k TEXT PRIMARY KEY, m REAL);
    CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
    """)
    _db().commit()


# ── geometry ──────────────────────────────────────────────────────────────

def hav(a, b, c, d) -> float:
    p1, p2 = math.radians(a), math.radians(c)
    x = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(d - b) / 2) ** 2
    return 2 * R_EARTH * math.asin(min(1.0, math.sqrt(x)))


def _rf_slots() -> Dict[str, Any]:
    out = {}
    for sid, s in (_ctx.get("node_registry") or {}).items():
        cm = getattr(s, "connection_manager", None)
        ctype = str(getattr(cm, "config", {}).get("MESHTASTIC_CONNECTION_TYPE", "")).upper() if cm else ""
        if ctype != "MQTT":
            out[sid] = s
    return out


def _nodes(slot) -> Dict[str, Dict[str, Any]]:
    return dict(getattr(getattr(slot, "meshtastic_data", None), "nodes", {}) or {})


def _ll(n: Dict[str, Any]) -> Optional[Tuple[float, float]]:
    pos = n.get("position") or {}
    lat, lon = n.get("latitude") or pos.get("latitude"), n.get("longitude") or pos.get("longitude")
    try:
        lat, lon = float(lat), float(lon)
    except (TypeError, ValueError):
        return None
    return (lat, lon) if (abs(lat) > 1e-4 or abs(lon) > 1e-4) else None


def _gateway(slot) -> Optional[Tuple[float, float]]:
    md = getattr(slot, "meshtastic_data", None)
    lid = getattr(md, "local_node_id", None)
    ll = _ll((_nodes(slot)).get(lid) or {})
    if ll:
        return ll
    li = getattr(md, "local_node_info", None) or {}
    try:
        return (float(li["latitude"]), float(li["longitude"])) if li.get("latitude") else None
    except Exception:
        return None


# ── 1. passive coverage ───────────────────────────────────────────────────

def coverage(days: float = 7.0, cell_m: float = 500.0) -> Dict[str, Any]:
    since = time.time() - days * 86400
    radios, cells, links = [], {}, []
    for sid, slot in _rf_slots().items():
        dbm = getattr(slot, "db_manager", None)
        if dbm is None or getattr(dbm, "ephemeral", False):
            continue
        gw = _gateway(slot)
        nodes = _nodes(slot)
        local = getattr(getattr(slot, "meshtastic_data", None), "local_node_id", None)
        try:
            con = sqlite3.connect(f"file:{dbm.db_path}?mode=ro", uri=True, timeout=20)
            pk = con.execute("SELECT from_id, timestamp, rx_snr, rx_rssi FROM packets WHERE timestamp >= ? AND rx_snr IS NOT NULL "
                             "AND hop_start IS NOT NULL AND hop_limit IS NOT NULL AND hop_start = hop_limit LIMIT 300000",
                             (since,)).fetchall()
            pos_rows = con.execute("SELECT node_id, timestamp, latitude, longitude FROM positions WHERE timestamp >= ? AND latitude IS NOT NULL "
                                   "ORDER BY node_id, timestamp", (since - 86400,)).fetchall()
            con.close()
        except Exception as e:
            logger.debug("coverage query failed on %s: %s", sid, e)
            continue
        track: Dict[str, Tuple[List[float], List[Tuple[float, float]]]] = {}
        for nid, ts, lat, lon in pos_rows:
            t = track.setdefault(nid, ([], []))
            t[0].append(ts)
            t[1].append((lat, lon))
        per_node: Dict[str, List[float]] = defaultdict(list)
        where: Dict[str, Tuple[float, float]] = {}
        for nid, ts, snr, rssi in pk:
            if not nid or nid == local:
                continue
            ll = None
            t = track.get(nid)
            if t:
                i = bisect.bisect_right(t[0], ts) - 1
                if i >= 0 and ts - t[0][i] < 6 * 3600:
                    ll = t[1][i]
            if ll is None:
                ll = _ll(nodes.get(nid) or {})
            if ll is None:
                continue
            per_node[nid].append(snr)
            where[nid] = ll
            kx = 111320 * max(0.05, math.cos(math.radians(ll[0])))
            key = (sid, int(ll[0] * 111320 // cell_m), int(ll[1] * kx // cell_m))
            c = cells.setdefault(key, {"snr": [], "nodes": set(), "lat": 0.0, "lon": 0.0, "n": 0})
            c["snr"].append(snr)
            c["nodes"].add(nid)
            c["lat"] += ll[0]
            c["lon"] += ll[1]
            c["n"] += 1
        for nid, snrs in per_node.items():
            snrs.sort()
            ll = where[nid]
            n = nodes.get(nid) or {}
            links.append({"radio": sid, "node": nid, "name": n.get("short_name") or (n.get("user") or {}).get("shortName") or nid,
                          "lat": ll[0], "lon": ll[1], "packets": len(snrs), "snr_median": round(snrs[len(snrs) // 2], 1),
                          "snr_best": round(snrs[-1], 1), "distance_km": round(hav(gw[0], gw[1], *ll) / 1000, 2) if gw else None})
        radios.append({"radio": sid, "label": getattr(slot, "label", sid), "gateway": gw, "direct_nodes": len(per_node),
                       "packets": sum(len(v) for v in per_node.values()),
                       "farthest_km": max((l["distance_km"] or 0 for l in links if l["radio"] == sid), default=None)})
    out_cells = [{"radio": k[0], "lat": round(c["lat"] / c["n"], 5), "lon": round(c["lon"] / c["n"], 5), "nodes": len(c["nodes"]),
                  "packets": c["n"], "snr_median": round(sorted(c["snr"])[len(c["snr"]) // 2], 1), "snr_best": round(max(c["snr"]), 1)}
                 for k, c in cells.items()]
    return {"days": days, "cell_m": cell_m, "radios": radios, "cells": out_cells, "links": links}


# ── 2. walk test ──────────────────────────────────────────────────────────

_active: Dict[str, Tuple[str, str]] = {}   # node id -> (session id, slot)


def _on_receive(packet, interface=None):
    nid = packet.get("fromId")
    if not nid or nid not in _active:
        return
    sess, slot_want = _active[nid]
    slot = "node_0"
    for sid, s in (_ctx.get("node_registry") or {}).items():
        if getattr(getattr(s, "connection_manager", None), "interface", None) is interface:
            slot = sid
    hs, hl = packet.get("hopStart"), packet.get("hopLimit")
    hops = hs - hl if isinstance(hs, int) and isinstance(hl, int) and hs >= hl else None
    try:
        c = sqlite3.connect(DB_PATH, timeout=10)
        c.execute("INSERT INTO samples(session, ts, snr, rssi, hops, slot, kind) VALUES (?,?,?,?,?,?,?)",
                  (sess, time.time(), packet.get("rxSnr"), packet.get("rxRssi"), hops, slot,
                   str((packet.get("decoded") or {}).get("portnum") or "")))
        c.commit()
        c.close()
    except Exception as e:
        logger.debug("walk sample failed: %s", e)


def walk_result(sid: str) -> Dict[str, Any]:
    s = _db().execute("SELECT * FROM sessions WHERE id = ?", (sid,)).fetchone()
    if not s:
        raise KeyError(sid)
    tr = [dict(r) for r in _db().execute("SELECT ts, lat, lon, acc FROM track WHERE session = ? ORDER BY ts", (sid,)).fetchall()]
    sm = [dict(r) for r in _db().execute("SELECT ts, snr, rssi, hops, slot, kind FROM samples WHERE session = ? ORDER BY ts", (sid,)).fetchall()]
    tts = [t["ts"] for t in tr]
    heard = []
    for x in sm:
        i = bisect.bisect_left(tts, x["ts"])
        cand = [j for j in (i - 1, i) if 0 <= j < len(tr)]
        if not cand:
            continue
        j = min(cand, key=lambda k: abs(tts[k] - x["ts"]))
        if abs(tts[j] - x["ts"]) > 60:
            continue
        # interpolate between the two nearest fixes when we can
        lat, lon = tr[j]["lat"], tr[j]["lon"]
        if 0 < i < len(tr) and tts[i] != tts[i - 1]:
            f = (x["ts"] - tts[i - 1]) / (tts[i] - tts[i - 1])
            if 0 <= f <= 1:
                lat = tr[i - 1]["lat"] + f * (tr[i]["lat"] - tr[i - 1]["lat"])
                lon = tr[i - 1]["lon"] + f * (tr[i]["lon"] - tr[i - 1]["lon"])
        heard.append({**x, "lat": round(lat, 6), "lon": round(lon, 6)})
    # gaps: stretches of track with nothing heard for over 90 s
    gaps = []
    sts = [x["ts"] for x in sm]
    for t in tr:
        k = bisect.bisect_left(sts, t["ts"])
        near = min([abs(sts[q] - t["ts"]) for q in (k - 1, k) if 0 <= q < len(sts)] or [1e9])
        if near > 90:
            gaps.append({"lat": t["lat"], "lon": t["lon"], "ts": t["ts"]})
    dist = sum(hav(a["lat"], a["lon"], b["lat"], b["lon"]) for a, b in zip(tr, tr[1:]))
    return {"session": dict(s), "track": tr, "heard": heard, "gaps": gaps, "distance_m": round(dist),
            "summary": {"points": len(tr), "packets": len(sm), "placed": len(heard),
                        "best_snr": max((h["snr"] for h in heard if h["snr"] is not None), default=None),
                        "worst_snr": min((h["snr"] for h in heard if h["snr"] is not None), default=None)}}


# ── 3. repeater sites ─────────────────────────────────────────────────────

def elevations(points: List[Tuple[float, float]]) -> List[Optional[float]]:
    import httpx
    keys = [f"{lat:.4f},{lon:.4f}" for lat, lon in points]
    have = {r[0]: r[1] for r in _db().execute(
        "SELECT k, m FROM elev WHERE k IN (%s)" % ",".join("?" * len(keys)), keys).fetchall()} if keys else {}
    need = [i for i, k in enumerate(keys) if k not in have]
    for chunk in range(0, len(need), 100):
        idx = need[chunk:chunk + 100]
        r = httpx.get("https://api.open-meteo.com/v1/elevation", timeout=20, params={
            "latitude": ",".join(f"{points[i][0]:.4f}" for i in idx), "longitude": ",".join(f"{points[i][1]:.4f}" for i in idx)})
        r.raise_for_status()
        vals = r.json().get("elevation") or []
        for i, v in zip(idx, vals):
            if v is not None:
                have[keys[i]] = float(v)
                _db().execute("INSERT OR REPLACE INTO elev(k, m) VALUES (?,?)", (keys[i], float(v)))
        _db().commit()
        time.sleep(0.3)
    return [have.get(k) for k in keys]


class Terrain:
    def __init__(self, lat0, lon0, lat1, lon1, n, heights):
        self.lat0, self.lon0, self.lat1, self.lon1, self.n, self.h = lat0, lon0, lat1, lon1, n, heights

    def at(self, lat, lon) -> float:
        fy = (lat - self.lat0) / (self.lat1 - self.lat0) * (self.n - 1)
        fx = (lon - self.lon0) / (self.lon1 - self.lon0) * (self.n - 1)
        fy, fx = min(max(fy, 0), self.n - 1.0001), min(max(fx, 0), self.n - 1.0001)
        y0, x0 = int(fy), int(fx)
        dy, dx = fy - y0, fx - x0
        g = lambda y, x: self.h[y * self.n + x]
        return (g(y0, x0) * (1 - dx) * (1 - dy) + g(y0, x0 + 1) * dx * (1 - dy)
                + g(y0 + 1, x0) * (1 - dx) * dy + g(y0 + 1, x0 + 1) * dx * dy)


def los(t: Terrain, a: Tuple[float, float, float], b: Tuple[float, float, float], f_mhz: float, samples: int = 48) -> float:
    """1.0 = clear incl. 60 % Fresnel, 0.5 = line of sight but Fresnel obstructed, 0 = blocked.
    a, b = (lat, lon, antenna height above sea level)."""
    D = hav(a[0], a[1], b[0], b[1])
    if D < 50:
        return 1.0
    lam = 299.792458 / f_mhz
    worst = 1e9
    blocked = False
    for i in range(1, samples):
        f = i / samples
        lat, lon = a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f
        d1, d2 = D * f, D * (1 - f)
        bulge = d1 * d2 / (2 * K_FACTOR * R_EARTH)
        ray = a[2] + (b[2] - a[2]) * f
        ground = t.at(lat, lon) + bulge
        if ray <= ground:
            blocked = True
            break
        fres = math.sqrt(lam * d1 * d2 / D)
        worst = min(worst, (ray - ground) / (0.6 * fres) if fres > 0 else 1e9)
    if blocked:
        return 0.0
    return 1.0 if worst >= 1.0 else 0.5


_sites: Dict[str, Any] = {"status": "idle", "result": None, "error": "", "started": None}


def analyse_sites(mast_m: float = 6.0, max_range_km: float = 15.0, picks: int = 5) -> Dict[str, Any]:
    slots = _rf_slots()
    demand, gws = [], []
    now = time.time()
    for sid, slot in slots.items():
        gw = _gateway(slot)
        if gw:
            gws.append(gw)
        local = getattr(getattr(slot, "meshtastic_data", None), "local_node_id", None)
        for nid, n in _nodes(slot).items():
            ll = _ll(n)
            lh = n.get("lastHeard") or n.get("last_heard") or 0
            if not ll or nid == local or (lh and now - float(lh) > 7 * 86400):
                continue
            hops = n.get("hopsAway")
            snr = n.get("snr")
            w = 1.0 if (isinstance(hops, int) and hops >= 2) else 0.5 if hops == 1 else (0.3 if isinstance(snr, (int, float)) and snr < -10 else 0.0)
            if w > 0:
                demand.append({"id": nid, "name": n.get("short_name") or nid, "lat": ll[0], "lon": ll[1], "w": w})
    if not gws:
        raise ValueError("Your radio has no position yet — give it a fixed position so sites can be judged against it.")
    if not demand:
        raise ValueError("Every node with a position is already heard directly and clearly. Nothing to fill.")
    gw = gws[0]
    lats = [d["lat"] for d in demand] + [gw[0]]
    lons = [d["lon"] for d in demand] + [gw[1]]
    lat0, lat1, lon0, lon1 = min(lats), max(lats), min(lons), max(lons)
    pad = 0.02
    lat0, lat1, lon0, lon1 = lat0 - pad, lat1 + pad, lon0 - pad, lon1 + pad
    # keep the area sane: at most ~60 km across, centred on the gateway
    span_lat, span_lon = lat1 - lat0, lon1 - lon0
    max_lat = 60000 / 111320
    max_lon = 60000 / (111320 * max(0.1, math.cos(math.radians(gw[0]))))
    if span_lat > max_lat:
        lat0, lat1 = gw[0] - max_lat / 2, gw[0] + max_lat / 2
    if span_lon > max_lon:
        lon0, lon1 = gw[1] - max_lon / 2, gw[1] + max_lon / 2
    demand = [d for d in demand if lat0 <= d["lat"] <= lat1 and lon0 <= d["lon"] <= lon1]
    N = 24
    grid = [(lat0 + (lat1 - lat0) * y / (N - 1), lon0 + (lon1 - lon0) * x / (N - 1)) for y in range(N) for x in range(N)]
    hs = elevations(grid)
    if any(h is None for h in hs):
        raise ValueError("Terrain data unavailable right now — try again later.")
    t = Terrain(lat0, lon0, lat1, lon1, N, hs)
    region = ""
    try:
        import core.globals as cg
        region = str((getattr(cg.meshtastic_data, "local_node_info", None) or {}).get("lora_region") or "")
    except Exception:
        pass
    f_mhz = 868.0 if region.startswith("EU") else 433.0 if "433" in region else 915.0
    # candidates: locally prominent points and the highest ground
    cands = []
    for y in range(N):
        for x in range(N):
            h = hs[y * N + x]
            neigh = [hs[yy * N + xx] for yy in range(max(0, y - 2), min(N, y + 3)) for xx in range(max(0, x - 2), min(N, x + 3)) if (yy, xx) != (y, x)]
            prom = h - sum(neigh) / len(neigh)
            cands.append((prom, h, grid[y * N + x]))
    by_prom = sorted(cands, key=lambda c: -c[0])[:70]
    by_h = sorted(cands, key=lambda c: -c[1])[:30]
    seen, pool = set(), []
    for c in by_prom + by_h:
        k = (round(c[2][0], 4), round(c[2][1], 4))
        if k not in seen:
            seen.add(k)
            pool.append(c)
    gw_h = t.at(*gw) + mast_m
    remaining = {d["id"]: d for d in demand}
    for d in demand:
        d["h"] = t.at(d["lat"], d["lon"]) + 2.0
    picks_out = []
    scored = []
    for prom, h, (lat, lon) in pool:
        site = (lat, lon, h + mast_m)
        dgw = hav(lat, lon, gw[0], gw[1])
        back = los(t, site, (gw[0], gw[1], gw_h), f_mhz) if dgw <= max_range_km * 1000 * 1.5 else 0.0
        reach = []
        for d in demand:
            if hav(lat, lon, d["lat"], d["lon"]) > max_range_km * 1000:
                continue
            q = los(t, site, (d["lat"], d["lon"], d["h"]), f_mhz)
            if q > 0:
                reach.append((d["id"], q))
        scored.append({"lat": lat, "lon": lon, "elev": round(h), "prominence": round(prom), "backhaul": back, "reach": reach,
                       "gw_km": round(dgw / 1000, 1)})
    for _ in range(picks):
        best, best_s = None, 0.0
        for s in scored:
            gain = sum(remaining[i]["w"] * q for i, q in s["reach"] if i in remaining)
            score = gain * (1.0 if s["backhaul"] >= 1 else 0.7 if s["backhaul"] > 0 else 0.35)
            if score > best_s:
                best, best_s = s, score
        if not best:
            break
        served = [i for i, q in best["reach"] if i in remaining]
        picks_out.append({**{k: best[k] for k in ("lat", "lon", "elev", "prominence", "gw_km")},
                          "backhaul": "clear" if best["backhaul"] >= 1 else "marginal" if best["backhaul"] > 0 else "none",
                          "score": round(best_s, 2), "serves": [{"id": i, "name": remaining[i]["name"], "lat": remaining[i]["lat"],
                                                                 "lon": remaining[i]["lon"]} for i in served]})
        for i in served:
            remaining.pop(i, None)
        scored.remove(best)
    return {"gateway": {"lat": gw[0], "lon": gw[1]}, "band_mhz": f_mhz, "mast_m": mast_m, "max_range_km": max_range_km,
            "area": [lat0, lon0, lat1, lon1], "poorly_served": len(demand), "still_unserved": len(remaining),
            "sites": picks_out, "demand": [{k: d[k] for k in ("id", "name", "lat", "lon", "w")} for d in demand]}


def _run_sites(mast, rng):
    _sites.update({"status": "running", "error": "", "started": time.time()})
    try:
        _sites["result"] = analyse_sites(mast, rng)
        _sites["status"] = "done"
        try:
            _db().execute("INSERT OR REPLACE INTO meta(k, v) VALUES ('sites', ?)", (json.dumps(_sites["result"]),))
            _db().commit()
        except Exception:
            pass
    except Exception as e:
        _sites.update({"status": "error", "error": str(e)[:300]})


# ── API ───────────────────────────────────────────────────────────────────

@plugin_router.get("/coverage")
async def get_coverage(days: float = 7, cell_m: float = 500):
    return await asyncio.to_thread(coverage, max(0.1, min(days, 30)), max(100, min(cell_m, 5000)))


@plugin_router.post("/walk/start")
async def walk_start(body: Dict[str, Any] = Body(...)):
    node = str(body.get("node") or "").strip()
    if not node.startswith("!") or len(node) != 9:
        raise HTTPException(400, "Pick the node you are carrying")
    sid = secrets.token_hex(5)
    _db().execute("INSERT INTO sessions(id, node, label, slot, started) VALUES (?,?,?,?,?)",
                  (sid, node, str(body.get("label") or "Walk")[:60], str(body.get("slot") or "node_0"), time.time()))
    _db().commit()
    _active[node] = (sid, str(body.get("slot") or "node_0"))
    return {"session": sid}


@plugin_router.post("/walk/{sid}/track")
async def walk_track(sid: str, body: Dict[str, Any] = Body(...)):
    s = _db().execute("SELECT ended FROM sessions WHERE id = ?", (sid,)).fetchone()
    if not s:
        raise HTTPException(404, "No such walk")
    pts = []
    for p in (body.get("points") or [])[:200]:
        try:
            lat, lon, ts = float(p["lat"]), float(p["lon"]), float(p.get("ts") or time.time())
            if -90 <= lat <= 90 and -180 <= lon <= 180 and abs(ts - time.time()) < 3600:
                pts.append((sid, ts, lat, lon, float(p.get("acc") or 0)))
        except Exception:
            continue
    _db().executemany("INSERT INTO track(session, ts, lat, lon, acc) VALUES (?,?,?,?,?)", pts)
    _db().commit()
    n = _db().execute("SELECT COUNT(*) FROM samples WHERE session = ?", (sid,)).fetchone()[0]
    last = _db().execute("SELECT ts, snr FROM samples WHERE session = ? ORDER BY ts DESC LIMIT 1", (sid,)).fetchone()
    return {"stored": len(pts), "packets": n, "last": dict(last) if last else None}


@plugin_router.post("/walk/{sid}/stop")
async def walk_stop(sid: str):
    s = _db().execute("SELECT node FROM sessions WHERE id = ?", (sid,)).fetchone()
    if not s:
        raise HTTPException(404, "No such walk")
    _db().execute("UPDATE sessions SET ended = ? WHERE id = ?", (time.time(), sid))
    _db().commit()
    if _active.get(s["node"], ("",))[0] == sid:
        _active.pop(s["node"], None)
    return await asyncio.to_thread(walk_result, sid)


_last_ping: Dict[str, float] = {}


@plugin_router.post("/walk/{sid}/ping")
async def walk_ping(sid: str):
    """Ask the walking node to answer (a position request) — transmits once."""
    s = _db().execute("SELECT node, slot FROM sessions WHERE id = ? AND ended IS NULL", (sid,)).fetchone()
    if not s:
        raise HTTPException(404, "No active walk")
    if time.time() - _last_ping.get(sid, 0) < 30:
        raise HTTPException(429, "Wait 30 seconds between pings")
    slot = (_ctx.get("node_registry") or {}).get(s["slot"]) or (_ctx.get("node_registry") or {}).get("node_0")
    iface = getattr(getattr(slot, "connection_manager", None), "interface", None)
    if iface is None:
        raise HTTPException(503, "Radio not connected")
    _last_ping[sid] = time.time()
    await asyncio.to_thread(iface.sendPosition, destinationId=s["node"], wantResponse=True)
    return {"ok": True}


@plugin_router.get("/walk")
async def walk_list():
    rows = _db().execute("SELECT s.*, (SELECT COUNT(*) FROM samples x WHERE x.session = s.id) AS packets, "
                         "(SELECT COUNT(*) FROM track t WHERE t.session = s.id) AS points FROM sessions s ORDER BY started DESC LIMIT 50").fetchall()
    return [dict(r) for r in rows]


@plugin_router.get("/walk/{sid}")
async def walk_get(sid: str):
    try:
        return await asyncio.to_thread(walk_result, sid)
    except KeyError:
        raise HTTPException(404, "No such walk")


@plugin_router.delete("/walk/{sid}")
async def walk_delete(sid: str):
    for tbl in ("track", "samples"):
        _db().execute(f"DELETE FROM {tbl} WHERE session = ?", (sid,))
    _db().execute("DELETE FROM sessions WHERE id = ?", (sid,))
    _db().commit()
    for k, v in list(_active.items()):
        if v[0] == sid:
            _active.pop(k, None)
    return {"ok": True}


@plugin_router.get("/nodes")
async def node_choices():
    out = {}
    for sid, slot in _rf_slots().items():
        for nid, n in _nodes(slot).items():
            u = n.get("user") or {}
            out[nid] = {"id": nid, "name": n.get("long_name") or u.get("longName") or nid, "short": n.get("short_name") or u.get("shortName") or "",
                        "last_heard": n.get("lastHeard") or n.get("last_heard"), "slot": sid}
    return sorted(out.values(), key=lambda x: -(x["last_heard"] or 0))[:400]


@plugin_router.post("/sites/analyze")
async def sites_analyze(body: Dict[str, Any] = Body(default={})):
    if _sites["status"] == "running":
        return {"status": "running"}
    mast = max(1.0, min(float(body.get("mast_m") or 6), 50.0))
    rng = max(2.0, min(float(body.get("max_range_km") or 15), 60.0))
    threading.Thread(target=_run_sites, args=(mast, rng), daemon=True).start()
    return {"status": "running"}


@plugin_router.get("/sites")
async def sites_get():
    if _sites["result"] is None:
        r = _db().execute("SELECT v FROM meta WHERE k = 'sites'").fetchone()
        if r:
            _sites["result"] = json.loads(r[0])
    return _sites


# ── AI connector tools ────────────────────────────────────────────────────

def _mcp_coverage(args, ctx):
    c = coverage(float(args.get("days") or 7), 500)
    links = sorted(c["links"], key=lambda l: -(l["distance_km"] or 0))
    return {"radios": c["radios"], "farthest_direct": links[:10],
            "weakest_direct": sorted(c["links"], key=lambda l: l["snr_median"])[:10]}


def _mcp_sites(args, ctx):
    r = _sites.get("result")
    if not r:
        row = _db().execute("SELECT v FROM meta WHERE k = 'sites'").fetchone()
        r = json.loads(row[0]) if row else None
    if not r:
        return {"note": "No repeater-site analysis yet. Run one from the Coverage page."}
    return {"sites": [{k: s[k] for k in ("lat", "lon", "elev", "backhaul", "gw_km")} | {"would_serve": [x["name"] for x in s["serves"]]}
                      for s in r["sites"]], "poorly_served_now": r["poorly_served"], "still_unserved": r["still_unserved"]}


MCP_TOOLS = [
    {"name": "coverage_summary", "description": "Which nodes each radio hears directly (no hops), how far away and at what signal — the farthest and weakest direct links.",
     "input_schema": {"type": "object", "properties": {"days": {"type": "number", "default": 7}}}, "handler": _mcp_coverage, "scope": "read"},
    {"name": "repeater_sites", "description": "Suggested repeater sites from the last terrain analysis (line of sight, backhaul to the gateway, which nodes each would serve).",
     "input_schema": {"type": "object", "properties": {}}, "handler": _mcp_sites, "scope": "read"},
]


# ── lifecycle ─────────────────────────────────────────────────────────────

async def _heartbeat():
    while True:
        wd = _ctx.get("plugin_watchdog")
        if isinstance(wd, dict):
            wd[_ctx.get("plugin_id", "coverage")] = time.time()
        await asyncio.sleep(30)


def init_plugin(context: Dict[str, Any]) -> None:
    _ctx.clear()
    _ctx.update(context)
    _init_db()
    for r in _db().execute("SELECT id, node, slot FROM sessions WHERE ended IS NULL AND started > ?", (time.time() - 12 * 3600,)).fetchall():
        _active[r["node"]] = (r["id"], r["slot"] or "node_0")
    try:
        from pubsub import pub
        import core.globals as cg
        old = getattr(cg, "_coverage_handler", None)
        if old is not None:
            try:
                pub.unsubscribe(old, "meshtastic.receive")
            except Exception:
                pass
        pub.subscribe(_on_receive, "meshtastic.receive")
        cg._coverage_handler = _on_receive
    except Exception as e:
        logger.error("could not subscribe to packets: %s", e)
    loop = context.get("event_loop")
    if loop is not None:
        asyncio.run_coroutine_threadsafe(_heartbeat(), loop)
