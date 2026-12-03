"""
Solar Health — know which solar nodes will go flat, days before they do.

How it works
  1. History. Every 10 minutes the plugin folds new telemetry into hourly
     voltage/battery averages in its own database (kept 180 days — MeshDash
     itself prunes raw telemetry after a week).
  2. Sunshine. For each area with nodes it fetches hourly solar radiation
     from Open-Meteo: the last 14 days (what actually happened) and the next
     7 (the forecast).
  3. A model per node. For consecutive hours it fits
        voltage change per hour = a × sunshine (W/m²) + b
     ignoring hours when the battery is full (charging stops there). b is the
     node's own drain; a is how well its panel charges. A node is "solar"
     when sunshine clearly explains its charging.
  4. Forecast. Starting from the latest voltage it steps through the
     forecast hour by hour and reports when the battery would reach empty.
  5. Panel health. The same model, fitted week by week, shows whether a
     panel charges as well as it used to in similar sun. A steady drop means
     dirt, shade (growing trees, snow) or a failing panel or cable.

Battery chemistry is detected from the voltages it sees (Li-ion vs LiFePO4);
mains-powered nodes (battery 101 %) are left out.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import sqlite3
import threading
import time
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Body, HTTPException

PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(PLUGIN_DIR, "solar_health.db")
CONFIG_PATH = os.path.join(PLUGIN_DIR, "config.json")
logger = logging.getLogger("plugin.solar_health")
plugin_router = APIRouter()
_ctx: Dict[str, Any] = {}

DEFAULT_CONFIG = {
    "alerts": True,              # journal + push when a node is forecast to go flat
    "alert_scope": "watched",    # watched = solar nodes, routers/repeaters and favourites heard by your own radios; all; off
    "alert_hours": 72,
    "keep_days": 180,
    "fallback_location": None,   # {"lat":..,"lon":..} for nodes without a position
}
PROFILES = {
    "li-ion": {"full": 4.15, "empty": 3.45, "label": "Li-ion"},
    "lifepo4": {"full": 3.45, "empty": 3.0, "label": "LiFePO4"},
}

_dbl = threading.local()
_state: Dict[str, Any] = {"summary": [], "updated": 0, "weather_error": "", "busy": False}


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
    CREATE TABLE IF NOT EXISTS hourly (node TEXT, hour INTEGER, v REAL, vmin REAL, vmax REAL, bat REAL, n INTEGER,
        PRIMARY KEY (node, hour));
    CREATE TABLE IF NOT EXISTS weather (cell TEXT, hour INTEGER, ghi REAL, cloud REAL, fetched REAL, PRIMARY KEY (cell, hour));
    CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
    """)
    _db().commit()


def _cfg() -> Dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            cfg.update({k: v for k, v in json.load(f).items() if k in DEFAULT_CONFIG})
    except FileNotFoundError:
        pass
    except Exception as e:
        logger.warning("config unreadable: %s", e)
    return cfg


def _meta(k: str, default=None):
    r = _db().execute("SELECT v FROM meta WHERE k = ?", (k,)).fetchone()
    return json.loads(r[0]) if r else default


def _set_meta(k: str, v) -> None:
    _db().execute("INSERT OR REPLACE INTO meta(k, v) VALUES (?,?)", (k, json.dumps(v)))
    _db().commit()


# ── 1. history ────────────────────────────────────────────────────────────

def ingest() -> int:
    """Fold new telemetry rows from every radio into hourly averages."""
    added = 0
    for sid, slot in (_ctx.get("node_registry") or {}).items():
        dbm = getattr(slot, "db_manager", None)
        if dbm is None or getattr(dbm, "ephemeral", False):
            continue
        last = float(_meta(f"last:{sid}", time.time() - 7 * 86400))
        try:
            con = sqlite3.connect(f"file:{dbm.db_path}?mode=ro", uri=True, timeout=15)
            rows = con.execute("SELECT node_id, timestamp, voltage, battery_level FROM telemetry "
                               "WHERE timestamp > ? AND voltage IS NOT NULL AND voltage > 0 ORDER BY timestamp LIMIT 200000",
                               (last,)).fetchall()
            con.close()
        except Exception as e:
            logger.debug("telemetry read failed on %s: %s", sid, e)
            continue
        if not rows:
            continue
        bins: Dict[Tuple[str, int], List[Tuple[float, Optional[float]]]] = defaultdict(list)
        for nid, ts, v, bat in rows:
            if nid and 2.0 < float(v) < 6.0:
                bins[(nid, int(ts // 3600))].append((float(v), bat))
        c = _db()
        for (nid, hour), vals in bins.items():
            old = c.execute("SELECT v, vmin, vmax, bat, n FROM hourly WHERE node = ? AND hour = ?", (nid, hour)).fetchone()
            vs = [x[0] for x in vals]
            bats = [x[1] for x in vals if isinstance(x[1], (int, float))]
            n, sv = len(vs), sum(vs)
            vmin, vmax = min(vs), max(vs)
            bat = (sum(bats) / len(bats)) if bats else None
            if old:
                n0 = old["n"] or 0
                sv += (old["v"] or 0) * n0
                n += n0
                vmin, vmax = min(vmin, old["vmin"]), max(vmax, old["vmax"])
                if bat is None:
                    bat = old["bat"]
            c.execute("INSERT OR REPLACE INTO hourly(node, hour, v, vmin, vmax, bat, n) VALUES (?,?,?,?,?,?,?)",
                      (nid, hour, sv / n, vmin, vmax, bat, n))
            added += 1
        c.commit()
        _set_meta(f"last:{sid}", max(r[1] for r in rows))
    _db().execute("DELETE FROM hourly WHERE hour < ?", (int((time.time() - _cfg()["keep_days"] * 86400) // 3600),))
    _db().commit()
    return added


# ── 2. sunshine ───────────────────────────────────────────────────────────

def _cell(lat: float, lon: float) -> str:
    return f"{round(lat, 1):.1f},{round(lon, 1):.1f}"


def fetch_weather(cell: str) -> None:
    import httpx
    lat, lon = (float(x) for x in cell.split(","))
    r = httpx.get("https://api.open-meteo.com/v1/forecast", timeout=20, params={
        "latitude": lat, "longitude": lon, "hourly": "shortwave_radiation,cloud_cover",
        "past_days": 14, "forecast_days": 7, "timezone": "UTC"})
    r.raise_for_status()
    h = r.json().get("hourly") or {}
    now = time.time()
    c = _db()
    for t, g, cl in zip(h.get("time", []), h.get("shortwave_radiation", []), h.get("cloud_cover", [])):
        if g is None:
            continue
        hour = int(datetime.strptime(t, "%Y-%m-%dT%H:%M").replace(tzinfo=timezone.utc).timestamp() // 3600)
        # Open-Meteo reports radiation as the mean of the PRECEDING hour.
        c.execute("INSERT OR REPLACE INTO weather(cell, hour, ghi, cloud, fetched) VALUES (?,?,?,?,?)",
                  (cell, hour - 1, float(g), cl, now))
    c.commit()


def _weather(cell: str, h0: int, h1: int) -> Dict[int, float]:
    return {r[0]: r[1] for r in _db().execute("SELECT hour, ghi FROM weather WHERE cell = ? AND hour BETWEEN ? AND ?",
                                              (cell, h0, h1)).fetchall()}


# ── 3–5. model, forecast, panel health ────────────────────────────────────

def fit(points: List[Tuple[float, float]]) -> Optional[Dict[str, float]]:
    """Least squares dv = a*g + b. points: [(g, dv)]."""
    n = len(points)
    if n < 24:
        return None
    sg = sum(p[0] for p in points)
    sd = sum(p[1] for p in points)
    mg, md = sg / n, sd / n
    sxx = sum((p[0] - mg) ** 2 for p in points)
    syy = sum((p[1] - md) ** 2 for p in points)
    sxy = sum((p[0] - mg) * (p[1] - md) for p in points)
    if sxx <= 0:
        return {"a": 0.0, "b": md, "r": 0.0, "n": n, "sunny": 0}
    a = sxy / sxx
    b = md - a * mg
    r = sxy / math.sqrt(sxx * syy) if syy > 0 else 0.0
    return {"a": a, "b": b, "r": r, "n": n, "sunny": sum(1 for p in points if p[0] > 100)}


def chemistry(vs: List[float]) -> str:
    if vs and max(vs) < 3.62 and min(vs) > 2.7:
        return "lifepo4"
    return "li-ion"


def analyse(series: List[Tuple[int, float, Optional[float]]], sun: Dict[int, float], forecast: Dict[int, float],
            now_hour: Optional[int] = None) -> Dict[str, Any]:
    """series: [(hour, v, bat)] sorted. Pure function — unit tested."""
    out: Dict[str, Any] = {"hours_of_data": len(series)}
    if len(series) < 12:
        out["status"] = "learning"
        return out
    bats = [b for _, _, b in series[-48:] if isinstance(b, (int, float))]
    if bats and sum(1 for b in bats if b > 100) > 0.8 * len(bats):
        out["status"] = "mains"
        return out
    vs = [v for _, v, _ in series]
    prof = PROFILES[chemistry(vs)]
    out["chemistry"] = prof["label"]
    out["v_now"] = round(series[-1][1], 3)
    out["v_empty"], out["v_full"] = prof["empty"], prof["full"]
    pts = []
    by_week: Dict[int, List[Tuple[float, float]]] = defaultdict(list)
    for (h1, v1, _), (h2, v2, _) in zip(series, series[1:]):
        if h2 - h1 != 1 or h1 not in sun:
            continue
        if v1 >= prof["full"] - 0.02 or v2 >= prof["full"] - 0.02:
            continue  # charger stops at full: those hours say nothing about the panel
        pts.append((sun[h1], v2 - v1))
        by_week[h1 // (24 * 7)].append((sun[h1], v2 - v1))
    m = fit(pts)
    recent = [(h2, v2 - v1) for (h1, v1, _), (h2, v2, _) in zip(series[-49:], series[-48:]) if h2 - h1 == 1]
    drain = (sum(d for _, d in recent) / len(recent)) if recent else None
    solar = bool(m and m["a"] > 0 and m["r"] > 0.35 and m["sunny"] >= 8 and m["a"] * 500 > abs(min(m["b"], 0)))
    out["solar"] = solar
    out["model"] = {k: (round(v, 6) if isinstance(v, float) else v) for k, v in (m or {}).items()}
    hour = now_hour if now_hour is not None else int(time.time() // 3600)
    v = series[-1][1]
    if solar:
        a, b = m["a"], m["b"]
        out["drain_v_per_h"] = round(b, 4)
        out["autonomy_days_no_sun"] = round((v - prof["empty"]) / -b / 24, 1) if b < 0 else None
        traj, flat_at, vmin = [], None, v
        for i, hh in enumerate(sorted(h for h in forecast if h >= hour)[:24 * 7]):
            v = min(prof["full"], v + a * forecast[hh] + b)
            vmin = min(vmin, v)
            traj.append((hh, round(v, 3)))
            if flat_at is None and v <= prof["empty"]:
                flat_at = hh
        out["forecast"] = traj
        out["forecast_min_v"] = round(vmin, 3)
        out["flat_at"] = flat_at * 3600 if flat_at is not None else None
        # panel health: week-by-week charging strength in comparable sun
        weeks = []
        for wk in sorted(by_week):
            wm = fit(by_week[wk]) if len(by_week[wk]) >= 24 else None
            if wm and wm["sunny"] >= 6 and wm["a"] > 0:
                weeks.append({"week": wk * 7 * 24 * 3600, "a": wm["a"]})
        out["weeks"] = [{"week": w["week"], "a": round(w["a"], 7)} for w in weeks]
        if len(weeks) >= 3:
            best = sorted(w["a"] for w in weeks[:-1])[-2:]
            ref = sum(best) / len(best)
            ratio = weeks[-1]["a"] / ref if ref > 0 else 1.0
            out["panel_ratio"] = round(ratio, 2)
            if ratio < 0.7:
                out["panel_note"] = f"Charging {round((1 - ratio) * 100)} % weaker than its best weeks in similar sun — check for dirt, shade, snow or a loose cable."
    else:
        out["drain_v_per_h"] = round(drain, 4) if drain is not None else None
        if drain is not None and drain < -0.0005:
            hrs = (v - prof["empty"]) / -drain
            out["flat_at"] = (hour + hrs) * 3600 if hrs > 0 else hour * 3600
        else:
            out["flat_at"] = None
    fa = out.get("flat_at")
    left = (fa - hour * 3600) / 3600 if fa else None
    out["hours_left"] = round(left, 1) if left is not None else None
    if v <= prof["empty"] or (left is not None and left <= 24):
        out["status"] = "critical"
    elif left is not None and left <= 72:
        out["status"] = "warning"
    elif left is not None and left <= 168:
        out["status"] = "watch"
    else:
        out["status"] = "ok"
    return out


# ── putting it together ───────────────────────────────────────────────────

_rf_heard: set = set()


def _nodes() -> Dict[str, Dict[str, Any]]:
    best: Dict[str, Dict[str, Any]] = {}
    rf: set = set()
    for sid, slot in (_ctx.get("node_registry") or {}).items():
        cm = getattr(slot, "connection_manager", None)
        is_mqtt = str(getattr(cm, "config", {}).get("MESHTASTIC_CONNECTION_TYPE", "")).upper() == "MQTT"
        for nid, n in list((getattr(getattr(slot, "meshtastic_data", None), "nodes", {}) or {}).items()):
            if isinstance(n, dict):
                best.setdefault(nid, n)
                if not is_mqtt:
                    rf.add(nid)
    _rf_heard.clear()
    _rf_heard.update(rf)
    return best


def _latlon(n: Dict[str, Any]) -> Optional[Tuple[float, float]]:
    pos = n.get("position") or {}
    lat, lon = n.get("latitude") or pos.get("latitude"), n.get("longitude") or pos.get("longitude")
    try:
        lat, lon = float(lat), float(lon)
    except (TypeError, ValueError):
        return None
    return (lat, lon) if (abs(lat) > 1e-4 or abs(lon) > 1e-4) else None


def refresh() -> List[Dict[str, Any]]:
    _state["busy"] = True
    try:
        ingest()
        nodes = _nodes()
        cfg = _cfg()
        fb = cfg.get("fallback_location")
        now_h = int(time.time() // 3600)
        node_ids = [r[0] for r in _db().execute("SELECT node FROM hourly WHERE hour > ? GROUP BY node HAVING COUNT(*) >= 12",
                                                (now_h - 14 * 24,)).fetchall()]
        cells: Dict[str, str] = {}
        for nid in node_ids:
            ll = _latlon(nodes.get(nid) or {}) or ((fb["lat"], fb["lon"]) if isinstance(fb, dict) and "lat" in fb else None)
            if ll:
                cells[nid] = _cell(*ll)
        alerts_new: List[str] = []
        err = ""
        for cell in sorted(set(cells.values()))[:25]:
            fetched = _db().execute("SELECT MAX(fetched) FROM weather WHERE cell = ?", (cell,)).fetchone()[0]
            if not fetched or time.time() - fetched > 3 * 3600:
                try:
                    fetch_weather(cell)
                except Exception as e:
                    err = f"weather unavailable: {e}"[:200]
        _state["weather_error"] = err
        out = []
        for nid in node_ids:
            series = [(r[0], r[1], r[2]) for r in _db().execute(
                "SELECT hour, v, bat FROM hourly WHERE node = ? ORDER BY hour", (nid,)).fetchall()]
            cell = cells.get(nid)
            sun = _weather(cell, now_h - 180 * 24, now_h) if cell else {}
            fc = _weather(cell, now_h, now_h + 24 * 8) if cell else {}
            res = analyse(series, sun, fc, now_h)
            n = nodes.get(nid) or {}
            u = n.get("user") or {}
            res.update({"id": nid, "name": n.get("long_name") or u.get("longName") or n.get("short_name") or nid,
                        "short": n.get("short_name") or u.get("shortName") or "", "has_weather": bool(sun),
                        "role": n.get("role") or u.get("role")})
            res["watched"] = _watched(res, n)
            out.append(res)
            _maybe_alert(res, cfg, alerts_new)
        rank = {"critical": 0, "warning": 1, "watch": 2, "ok": 3, "learning": 4, "mains": 5}
        out.sort(key=lambda r: (rank.get(r.get("status"), 9), r.get("hours_left") or 1e9))
        _state["summary"], _state["updated"] = out, time.time()
        if alerts_new:
            try:
                from core.notify import notify
                body = alerts_new[0] if len(alerts_new) == 1 else f"{len(alerts_new)} nodes may go flat soon: " + "; ".join(alerts_new[:4])
                notify("Battery forecast", body[:300], url="/plugin/solar_health/index.html", tag="solar-forecast", event="md_notice")
            except Exception:
                pass
        return out
    finally:
        _state["busy"] = False


_INFRA = ("ROUTER", "ROUTER_LATE", "REPEATER", "ROUTER_CLIENT", "CLIENT_BASE")


def _watched(res: Dict[str, Any], n: Dict[str, Any]) -> bool:
    """Nodes worth an alert: heard by our own radios, and solar / infrastructure / favourite.
    A handheld draining between charges is normal and never alerts."""
    if res["id"] not in _rf_heard:
        return False
    role = str(n.get("role") or (n.get("user") or {}).get("role") or "").upper()
    return bool(res.get("solar") or role in _INFRA or n.get("isFavorite"))


def _maybe_alert(res: Dict[str, Any], cfg: Dict[str, Any], alerts_new: List[str]) -> None:
    scope = cfg.get("alert_scope", "watched")
    if not cfg.get("alerts") or scope == "off" or res.get("status") not in ("critical", "warning"):
        return
    if scope == "watched" and not res.get("watched"):
        return
    left = res.get("hours_left")
    if left is None or left > float(cfg.get("alert_hours", 72)):
        return
    when = datetime.fromtimestamp(res["flat_at"]).strftime("%a %H:%M") if res.get("flat_at") else "soon"
    title = (f"{res['name']} will probably go flat around {when}" + (" (solar, cloudy days ahead)" if res.get("solar") else ""))
    try:
        from core import events as core_events
        ev = core_events.record("solar_flat_risk", title, res["id"], None,
                                "critical" if res["status"] == "critical" and res.get("solar") else "warning",
                                {"hours_left": left, "v_now": res.get("v_now")}, dedupe_s=24 * 3600)
        if ev:
            alerts_new.append(title)
    except Exception:
        pass


# ── API ───────────────────────────────────────────────────────────────────

@plugin_router.get("/summary")
async def summary(refresh_now: bool = False):
    if refresh_now or time.time() - _state["updated"] > 900:
        await asyncio.to_thread(refresh)
    return {"updated": _state["updated"], "weather_error": _state["weather_error"],
            "nodes": [{k: v for k, v in r.items() if k not in ("forecast", "weeks")} for r in _state["summary"]]}


@plugin_router.get("/node/{node_id}")
async def node_detail(node_id: str):
    r = next((x for x in _state["summary"] if x["id"] == node_id), None)
    if r is None:
        await asyncio.to_thread(refresh)
        r = next((x for x in _state["summary"] if x["id"] == node_id), None)
    if r is None:
        raise HTTPException(404, "No battery history for that node yet")
    now_h = int(time.time() // 3600)

    def _series():
        hist = [{"t": h * 3600, "v": round(v, 3), "bat": bat} for h, v, bat in _db().execute(
            "SELECT hour, v, bat FROM hourly WHERE node = ? AND hour > ? ORDER BY hour", (node_id, now_h - 14 * 24)).fetchall()]
        nodes = _nodes()
        ll = _latlon(nodes.get(node_id) or {})
        sun = []
        if ll:
            sun = [{"t": h * 3600, "g": g} for h, g in sorted(_weather(_cell(*ll), now_h - 14 * 24, now_h + 24 * 7).items())]
        return hist, sun
    hist, sun = await asyncio.to_thread(_series)
    return {**r, "history": hist, "sun": sun, "forecast": [{"t": h * 3600, "v": v} for h, v in r.get("forecast", [])]}


@plugin_router.post("/refresh")
async def do_refresh():
    if _state["busy"]:
        return {"busy": True}
    await asyncio.to_thread(refresh)
    return {"ok": True, "nodes": len(_state["summary"])}


@plugin_router.get("/config")
async def get_config():
    return _cfg()


@plugin_router.patch("/config")
async def patch_config(body: Dict[str, Any] = Body(...)):
    cfg = _cfg()
    if "alerts" in body:
        cfg["alerts"] = bool(body["alerts"])
    if body.get("alert_scope") in ("watched", "all", "off"):
        cfg["alert_scope"] = body["alert_scope"]
    if "alert_hours" in body:
        cfg["alert_hours"] = max(6, min(168, int(body["alert_hours"])))
    if "fallback_location" in body:
        fl = body["fallback_location"]
        if fl in (None, "", {}):
            cfg["fallback_location"] = None
        else:
            try:
                lat, lon = float(fl["lat"]), float(fl["lon"])
                assert -90 <= lat <= 90 and -180 <= lon <= 180
            except Exception:
                raise HTTPException(400, "fallback_location needs lat and lon")
            cfg["fallback_location"] = {"lat": lat, "lon": lon}
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
    return cfg


# ── AI connector tools ────────────────────────────────────────────────────

def _mcp_outlook(args, ctx):
    rows = _state["summary"] or refresh()
    return {"updated": _state["updated"], "nodes": [
        {"node": r["name"], "id": r["id"], "status": r.get("status"), "solar": r.get("solar"), "v_now": r.get("v_now"),
         "hours_left": r.get("hours_left"), "panel_note": r.get("panel_note")}
        for r in rows if r.get("status") not in ("learning", "mains")][:50]}


MCP_TOOLS = [{"name": "battery_outlook",
              "description": "Battery forecast for every battery node: which solar nodes will go flat and when (from the weather forecast), drain rates, and panels charging weaker than they used to.",
              "input_schema": {"type": "object", "properties": {}}, "handler": _mcp_outlook, "scope": "read"}]


# ── lifecycle ─────────────────────────────────────────────────────────────

async def _loop():
    await asyncio.sleep(30)
    last = 0.0
    while True:
        try:
            wd = _ctx.get("plugin_watchdog")
            if isinstance(wd, dict):
                wd[_ctx.get("plugin_id", "solar_health")] = time.time()
            if time.time() - last > 600:
                last = time.time()
                await asyncio.to_thread(refresh)
        except Exception as e:
            logger.warning("solar refresh failed: %s", e)
        await asyncio.sleep(30)


def init_plugin(context: Dict[str, Any]) -> None:
    _ctx.clear()
    _ctx.update(context)
    _init_db()
    loop = context.get("event_loop")
    if loop is not None:
        asyncio.run_coroutine_threadsafe(_loop(), loop)
