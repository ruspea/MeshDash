"""
Automation Studio — every "when this happens, do that" rule in one place.

Triggers   message (any / contains / exact / starts with / regex, channel or DM)
           mesh event (new node, node back, node quiet, low battery, emergency,
                       radio up/down, busy channel — from MeshDash's event journal)
           telemetry threshold (battery, voltage, temperature, humidity,
                       channel use, airtime) with hysteresis
           geofence (enter / exit a circle)
           schedule (cron expression or every N minutes)
Conditions time window, cooldowns (rule and per node), node allow/deny, max hops, min SNR
Actions    reply · send message · webhook · push/panel notification · log to the journal

Safety, in this order, before anything is transmitted:
  1. Practice mode (default ON): rules run and are logged, nothing is sent.
  2. Never answer our own node, or a message tagged as automated (bitfield 0x04).
  3. Loop guard: at most N automated replies per node per 10 minutes, and a node
     that answers our automations within seconds, again and again, is treated as
     a bot for an hour (two bots can never ping-pong).
  4. Airtime guard: it learns this mesh's normal channel use for every hour of
     the week and holds transmissions back when the channel is busier than
     normal for that hour (or above a hard cap).
  5. Duty cycle: on EU 868/433 MHz the radio's own airtime report is checked
     against the legal 10 % per hour.
  6. An hourly cap across all rules.

Every rule can be replayed against the last N hours of real traffic before it
goes live ("what would have happened?"), without sending anything.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import secrets
import sqlite3
import threading
import time
from collections import defaultdict, deque
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Body, HTTPException

PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(PLUGIN_DIR, "automations.db")
CONFIG_PATH = os.path.join(PLUGIN_DIR, "config.json")

logger = logging.getLogger("plugin.automations")
plugin_router = APIRouter()

_ctx: Dict[str, Any] = {}
_queue: Optional[asyncio.Queue] = None
_loop: Optional[asyncio.AbstractEventLoop] = None
_lock = threading.RLock()

TRIGGERS = ("message", "mesh_event", "telemetry", "zone", "schedule")
ACTIONS = ("reply", "send_message", "webhook", "notify", "log_event")
TRANSMITS = ("reply", "send_message")
METRICS = ("battery", "voltage", "temperature", "humidity", "channel_util", "air_util_tx")
EVENT_KINDS = ("node_new", "node_back", "node_quiet", "battery_low", "emergency", "radio_down", "radio_up", "channel_busy")
MAX_RULES = 200

DEFAULT_CONFIG: Dict[str, Any] = {
    "armed": False,                 # False = practice mode: nothing is transmitted
    "max_tx_per_hour": 30,
    "loop_guard": {"max_replies_per_node_10min": 3, "bot_window_s": 20, "bot_strikes": 3},
    "ignore_bot_tagged": True,
    "airtime": {"hard_cap_pct": 25.0, "learn": True, "margin_pct": 8.0, "min_samples": 6},
    "duty_cycle_pct": "auto",       # auto = 10 on EU_868/EU_433, else off; or a number
}


# ── storage ───────────────────────────────────────────────────────────────

_dbl = threading.local()


def _db() -> sqlite3.Connection:
    c = getattr(_dbl, "c", None)
    if c is None:
        c = sqlite3.connect(DB_PATH, timeout=15, check_same_thread=False)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        _dbl.c = c
    return c


def _init_db() -> None:
    c = _db()
    c.executescript("""
    CREATE TABLE IF NOT EXISTS rules (
        id TEXT PRIMARY KEY, name TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 0,
        rule TEXT NOT NULL, created REAL, updated REAL, fires INTEGER DEFAULT 0, last_fired REAL, source TEXT);
    CREATE TABLE IF NOT EXISTS runs (
        id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, rule_id TEXT, rule_name TEXT,
        outcome TEXT NOT NULL, summary TEXT, detail TEXT);
    CREATE INDEX IF NOT EXISTS ix_runs_ts ON runs(ts);
    CREATE TABLE IF NOT EXISTS airtime (slot TEXT, how INTEGER, val REAL, ts REAL);
    CREATE INDEX IF NOT EXISTS ix_air ON airtime(slot, how, ts);
    """)
    c.commit()


def _cfg() -> Dict[str, Any]:
    with _lock:
        cfg = json.loads(json.dumps(DEFAULT_CONFIG))
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                raw = json.load(f)
            for k, v in raw.items():
                if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                    cfg[k].update(v)
                elif k in cfg:
                    cfg[k] = v
        except FileNotFoundError:
            pass
        except Exception as e:
            logger.error("config unreadable (%s) — practice mode", e)
            cfg["armed"] = False
        return cfg


def _save_cfg(cfg: Dict[str, Any]) -> None:
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
    os.replace(tmp, CONFIG_PATH)


def _rules(enabled_only: bool = False) -> List[Dict[str, Any]]:
    q = "SELECT * FROM rules" + (" WHERE enabled = 1" if enabled_only else "") + " ORDER BY created"
    out = []
    for r in _db().execute(q).fetchall():
        d = dict(r)
        try:
            d.update(json.loads(d.pop("rule")))
        except Exception:
            continue
        d["enabled"] = bool(d["enabled"])
        out.append(d)
    return out


def _log_run(rule: Dict[str, Any], outcome: str, summary: str, detail: Any = None) -> None:
    try:
        _db().execute("INSERT INTO runs(ts, rule_id, rule_name, outcome, summary, detail) VALUES (?,?,?,?,?,?)",
                      (time.time(), rule.get("id"), rule.get("name"), outcome, summary[:400],
                       json.dumps(detail, default=str)[:4000] if detail is not None else None))
        _db().execute("DELETE FROM runs WHERE id IN (SELECT id FROM runs ORDER BY id DESC LIMIT -1 OFFSET 5000)")
        _db().commit()
    except Exception as e:
        logger.warning("run log failed: %s", e)


# ── rule validation ───────────────────────────────────────────────────────

def _s(v, n=200) -> str:
    return str(v if v is not None else "")[:n]


def _num(v, lo, hi, default=None):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    if math.isnan(f):
        return default
    return max(lo, min(hi, f))


def _hhmm(v) -> Optional[str]:
    v = _s(v, 5)
    return v if re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", v) else None


def validate_rule(r: Dict[str, Any]) -> Dict[str, Any]:
    """Normalise a rule from the editor. Raises ValueError with a plain message."""
    if not isinstance(r, dict):
        raise ValueError("rule must be an object")
    name = _s(r.get("name") or "Untitled rule", 80).strip() or "Untitled rule"
    t = r.get("trigger") or {}
    tt = t.get("type")
    if tt not in TRIGGERS:
        raise ValueError("Pick a trigger")
    trig: Dict[str, Any] = {"type": tt}
    if tt == "message":
        trig["scope"] = t.get("scope") if t.get("scope") in ("any", "channel", "dm") else "any"
        trig["channels"] = sorted({int(c) for c in (t.get("channels") or []) if str(c).isdigit() and 0 <= int(c) <= 7})
        trig["match"] = t.get("match") if t.get("match") in ("any", "contains", "exact", "starts", "regex") else "contains"
        trig["pattern"] = _s(t.get("pattern"), 200)
        if trig["match"] != "any" and not trig["pattern"]:
            raise ValueError("Say what text to look for")
        if trig["match"] == "regex":
            try:
                re.compile(trig["pattern"])
            except re.error as e:
                raise ValueError(f"That pattern is not valid: {e}")
            if re.search(r"(\([^)]*[+*][^)]*\))[+*{]", trig["pattern"]):
                raise ValueError("That pattern could be very slow (nested repeats) — simplify it")
    elif tt == "mesh_event":
        kinds = [k for k in (t.get("kinds") or []) if k in EVENT_KINDS]
        if not kinds:
            raise ValueError("Pick at least one kind of event")
        trig["kinds"] = kinds
    elif tt == "telemetry":
        if t.get("metric") not in METRICS:
            raise ValueError("Pick a metric")
        if t.get("op") not in ("<", ">", "<=", ">="):
            raise ValueError("Pick below or above")
        val = _num(t.get("value"), -1e6, 1e6)
        if val is None:
            raise ValueError("Give a threshold value")
        trig.update({"metric": t["metric"], "op": t["op"], "value": val,
                     "hysteresis": _num(t.get("hysteresis"), 0, 1e6, abs(val) * 0.05 or 1)})
    elif tt == "zone":
        lat, lon = _num(t.get("lat"), -90, 90), _num(t.get("lon"), -180, 180)
        if lat is None or lon is None:
            raise ValueError("Pick the zone centre on the map")
        trig.update({"lat": lat, "lon": lon, "radius_m": _num(t.get("radius_m"), 20, 100000, 200),
                     "on": t.get("on") if t.get("on") in ("enter", "exit", "both") else "enter",
                     "label": _s(t.get("label") or "zone", 40)})
    elif tt == "schedule":
        cron = _s(t.get("cron"), 80).strip()
        every = _num(t.get("every_minutes"), 1, 10080)
        if cron:
            from croniter import croniter
            if not croniter.is_valid(cron):
                raise ValueError("That schedule is not a valid cron expression")
            trig["cron"] = cron
        elif every:
            trig["every_minutes"] = every
        else:
            raise ValueError("Give a schedule (cron) or a repeat interval")
    nodes = [n for n in (t.get("nodes") or []) if isinstance(n, str) and re.fullmatch(r"![0-9a-fA-F]{8}", n)]
    if nodes:
        trig["nodes"] = nodes[:100]

    c = r.get("conditions") or {}
    cond: Dict[str, Any] = {}
    tw = c.get("time_window") or {}
    if tw.get("start") or tw.get("end"):
        st, en = _hhmm(tw.get("start")), _hhmm(tw.get("end"))
        if not st or not en:
            raise ValueError("Time window needs start and end as HH:MM")
        days = sorted({int(d) for d in (tw.get("days") or range(7)) if str(d).isdigit() and 0 <= int(d) <= 6})
        cond["time_window"] = {"start": st, "end": en, "days": days or list(range(7))}
    for k, hi in (("cooldown_s", 7 * 86400), ("per_node_cooldown_s", 7 * 86400)):
        v = _num(c.get(k), 0, hi)
        if v:
            cond[k] = v
    if _num(c.get("max_hops"), 0, 7) is not None and c.get("max_hops") not in (None, ""):
        cond["max_hops"] = int(_num(c.get("max_hops"), 0, 7))
    if c.get("min_snr") not in (None, ""):
        cond["min_snr"] = _num(c.get("min_snr"), -30, 30)
    for k in ("deny_nodes",):
        lst = [n for n in (c.get(k) or []) if isinstance(n, str) and re.fullmatch(r"![0-9a-fA-F]{8}", n)]
        if lst:
            cond[k] = lst[:200]

    acts = []
    for a in (r.get("actions") or [])[:6]:
        at = a.get("type")
        if at not in ACTIONS:
            continue
        x: Dict[str, Any] = {"type": at}
        if at in ("reply", "send_message"):
            x["text"] = _s(a.get("text"), 400).strip()
            if not x["text"]:
                raise ValueError("A message action needs some text")
            if at == "reply":
                x["force_dm"] = bool(a.get("force_dm"))
            else:
                if a.get("to_node"):
                    if not re.fullmatch(r"![0-9a-fA-F]{8}|\{[a-z_]+\}", str(a["to_node"])):
                        raise ValueError("Send to: use a node id like !a1b2c3d4 or {from_id}")
                    x["to_node"] = a["to_node"]
                else:
                    x["channel"] = int(_num(a.get("channel"), 0, 7, 0))
        elif at == "webhook":
            url = _s(a.get("url"), 500).strip()
            if not re.match(r"^https?://", url):
                raise ValueError("Webhook address must start with http:// or https://")
            x.update({"url": url, "method": "GET" if a.get("method") == "GET" else "POST",
                      "body": _s(a.get("body"), 4000)})
        elif at == "notify":
            x.update({"title": _s(a.get("title") or "{rule}", 100), "body": _s(a.get("body") or "{summary}", 400)})
        elif at == "log_event":
            x.update({"text": _s(a.get("text") or "{summary}", 200),
                      "severity": a.get("severity") if a.get("severity") in ("info", "notice", "warning", "critical") else "notice"})
        acts.append(x)
    if not acts:
        raise ValueError("Add at least one action")
    if any(x["type"] == "reply" for x in acts) and tt != "message":
        raise ValueError("'Reply' only works with a message trigger — use 'Send message' instead")
    return {"name": name, "trigger": trig, "conditions": cond, "actions": acts,
            "slot": _s(r.get("slot") or "", 40) or None}


# ── events from packets ───────────────────────────────────────────────────

def _local_id(slot: str) -> Optional[str]:
    reg = _ctx.get("node_registry") or {}
    s = reg.get(slot)
    return getattr(getattr(s, "meshtastic_data", None), "local_node_id", None)


def _node_name(slot: str, nid: Optional[str]) -> str:
    if not nid:
        return ""
    reg = _ctx.get("node_registry") or {}
    s = reg.get(slot) or reg.get("node_0")
    n = (getattr(getattr(s, "meshtastic_data", None), "nodes", {}) or {}).get(nid) or {}
    u = n.get("user") or {}
    return n.get("long_name") or u.get("longName") or n.get("short_name") or nid


def _slot_for(interface) -> str:
    for sid, s in (_ctx.get("node_registry") or {}).items():
        cm = getattr(s, "connection_manager", None)
        if cm is not None and getattr(cm, "interface", None) is interface:
            return sid
    return "node_0"


def events_from_packet(p: Dict[str, Any], slot: str) -> List[Dict[str, Any]]:
    nid = p.get("fromId")
    if not isinstance(nid, str):
        return []
    dec = p.get("decoded") or {}
    port = dec.get("portnum")
    base = {"slot": slot, "node": nid, "node_name": _node_name(slot, nid), "ts": time.time(),
            "snr": p.get("rxSnr"), "hops": _hops(p)}
    if port == "TEXT_MESSAGE_APP":
        to = p.get("toId") or "^all"
        return [{**base, "type": "message", "from": nid, "to": to, "is_dm": to not in ("^all", None),
                 "channel": int(p.get("channel") or 0), "text": str(dec.get("text") or ""),
                 "bitfield": dec.get("bitfield")}]
    if port == "TELEMETRY_APP":
        tel = dec.get("telemetry") or {}
        dm, em = tel.get("deviceMetrics") or {}, tel.get("environmentMetrics") or {}
        m = {"battery": dm.get("batteryLevel"), "voltage": dm.get("voltage"),
             "channel_util": dm.get("channelUtilization"), "air_util_tx": dm.get("airUtilTx"),
             "temperature": em.get("temperature"), "humidity": em.get("relativeHumidity")}
        m = {k: v for k, v in m.items() if isinstance(v, (int, float))}
        return [{**base, "type": "telemetry", "metrics": m}] if m else []
    if port == "POSITION_APP":
        pos = dec.get("position") or {}
        lat, lon = pos.get("latitude"), pos.get("longitude")
        if lat is None and pos.get("latitudeI") is not None:
            lat, lon = pos["latitudeI"] / 1e7, pos.get("longitudeI", 0) / 1e7
        if isinstance(lat, (int, float)) and isinstance(lon, (int, float)) and (lat or lon):
            return [{**base, "type": "position", "lat": float(lat), "lon": float(lon)}]
    return []


def _hops(p) -> Optional[int]:
    hs, hl = p.get("hopStart"), p.get("hopLimit")
    if isinstance(hs, int) and isinstance(hl, int) and hs >= hl:
        return hs - hl
    return None


def _haversine(a, b, c, d) -> float:
    p1, p2 = math.radians(a), math.radians(c)
    x = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(d - b) / 2) ** 2
    return 2 * 6371000 * math.asin(min(1, math.sqrt(x)))


# ── evaluation (pure: the live engine and the replay share it) ────────────

class State:
    """Per-run memory: cooldowns, threshold/zone state, schedule bookkeeping."""

    def __init__(self):
        self.last_fire: Dict[str, float] = {}
        self.last_fire_node: Dict[Tuple[str, str], float] = {}
        self.flag: Dict[Tuple[str, str], bool] = {}
        self.inside: Dict[Tuple[str, str], bool] = {}
        self.sched: Dict[str, float] = {}


def _in_window(tw: Dict[str, Any], ts: float) -> bool:
    lt = datetime.fromtimestamp(ts)
    if lt.weekday() not in tw.get("days", range(7)):
        return False
    hm = lt.strftime("%H:%M")
    st, en = tw["start"], tw["end"]
    return st <= hm < en if st <= en else (hm >= st or hm < en)


def _cmp(v: float, op: str, x: float) -> bool:
    return {"<": v < x, ">": v > x, "<=": v <= x, ">=": v >= x}[op]


def evaluate(rule: Dict[str, Any], ev: Dict[str, Any], st: State) -> Optional[Dict[str, Any]]:
    """Return template context if the rule fires for this event, else None. Updates st."""
    t, c, rid = rule["trigger"], rule.get("conditions") or {}, rule["id"]
    ts = ev["ts"]
    node = ev.get("node") or ""
    if rule.get("slot") and ev.get("slot") and ev["slot"] != rule["slot"]:
        return None
    if t.get("nodes") and node not in t["nodes"]:
        return None
    ctx: Dict[str, Any] = {}
    tt = t["type"]
    if tt == "message":
        if ev["type"] != "message":
            return None
        if t["scope"] == "dm" and not ev["is_dm"]:
            return None
        if t["scope"] == "channel" and ev["is_dm"]:
            return None
        if t["scope"] == "channel" and t["channels"] and ev["channel"] not in t["channels"]:
            return None
        text, pat = ev["text"], t.get("pattern", "")
        m = t["match"]
        if m == "contains" and pat.lower() not in text.lower():
            return None
        if m == "exact" and text.strip().lower() != pat.strip().lower():
            return None
        if m == "starts" and not text.strip().lower().startswith(pat.strip().lower()):
            return None
        if m == "regex":
            mm = re.search(pat, text[:500], re.I)
            if not mm:
                return None
            for i, gval in enumerate(mm.groups()[:5], 1):
                ctx[f"match{i}"] = gval or ""
        ctx.update({"text": text, "channel": ev["channel"]})
    elif tt == "mesh_event":
        if ev["type"] != "mesh_event" or ev.get("kind") not in t["kinds"]:
            return None
        ctx.update({"event_title": ev.get("title", ""), "event_kind": ev.get("kind")})
    elif tt == "telemetry":
        if ev["type"] != "telemetry" or t["metric"] not in ev.get("metrics", {}):
            return None
        v = float(ev["metrics"][t["metric"]])
        key = (rid, node)
        hit = _cmp(v, t["op"], t["value"])
        was = st.flag.get(key)
        if hit:
            st.flag[key] = True
            if was is None or was:
                # First reading only arms the rule (no alert storm after a
                # restart); after that it fires once per crossing.
                return None
        else:
            back = (v > t["value"] + t["hysteresis"]) if t["op"] in ("<", "<=") else (v < t["value"] - t["hysteresis"])
            if back or was is None:
                st.flag[key] = False
            return None
        ctx.update({"value": round(v, 2), "metric": t["metric"]})
    elif tt == "zone":
        if ev["type"] != "position":
            return None
        d = _haversine(ev["lat"], ev["lon"], t["lat"], t["lon"])
        inside = d <= t["radius_m"]
        key = (rid, node)
        was = st.inside.get(key)
        st.inside[key] = inside
        if was is None or was == inside:
            return None
        if (inside and t["on"] == "exit") or (not inside and t["on"] == "enter"):
            return None
        ctx.update({"zone": t.get("label", "zone"), "zone_action": "entered" if inside else "left",
                    "distance_m": int(d), "lat": round(ev["lat"], 5), "lon": round(ev["lon"], 5)})
    elif tt == "schedule":
        if ev["type"] != "tick":
            return None
        last = st.sched.get(rid)
        if "cron" in t:
            from croniter import croniter
            due = croniter(t["cron"], datetime.fromtimestamp(ts)).get_prev(float)
            if last is None:
                st.sched[rid] = ts  # arm; do not fire for the past on start
                return None
            if due <= last:
                return None
        else:
            if last is None:
                st.sched[rid] = ts
                return None
            if ts - last < t["every_minutes"] * 60:
                return None
        st.sched[rid] = ts
    # conditions
    if c.get("time_window") and not _in_window(c["time_window"], ts):
        return None
    if c.get("deny_nodes") and node in c["deny_nodes"]:
        return None
    if c.get("max_hops") is not None and isinstance(ev.get("hops"), int) and ev["hops"] > c["max_hops"]:
        return None
    if c.get("min_snr") is not None and isinstance(ev.get("snr"), (int, float)) and ev["snr"] < c["min_snr"]:
        return None
    if c.get("cooldown_s") and ts - st.last_fire.get(rid, -1e18) < c["cooldown_s"]:
        return None
    if node and c.get("per_node_cooldown_s") and ts - st.last_fire_node.get((rid, node), -1e18) < c["per_node_cooldown_s"]:
        return None
    st.last_fire[rid] = ts
    if node:
        st.last_fire_node[(rid, node)] = ts
    lt = datetime.fromtimestamp(ts)
    ctx.update({"rule": rule["name"], "from_id": node, "from_name": ev.get("node_name") or node,
                "node_name": ev.get("node_name") or node, "snr": ev.get("snr"), "hops": ev.get("hops"),
                "time": lt.strftime("%H:%M"), "date": lt.strftime("%Y-%m-%d"), "weekday": lt.strftime("%A")})
    for k, v in (ev.get("metrics") or {}).items():
        ctx.setdefault(k, round(v, 2) if isinstance(v, float) else v)
    ctx["summary"] = _summary(rule, ev, ctx)
    return ctx


def _summary(rule, ev, ctx) -> str:
    tt = rule["trigger"]["type"]
    who = ctx.get("from_name") or ""
    if tt == "message":
        return f"{who}: {ctx.get('text', '')[:80]}"
    if tt == "mesh_event":
        return ctx.get("event_title", "")
    if tt == "telemetry":
        return f"{who} {ctx['metric']} = {ctx['value']}"
    if tt == "zone":
        return f"{who} {ctx['zone_action']} {ctx['zone']}"
    return f"schedule at {ctx.get('time')}"


class _Safe(dict):
    def __missing__(self, k):
        return "{" + k + "}"


def render(tpl: str, ctx: Dict[str, Any]) -> str:
    try:
        return str(tpl).format_map(_Safe({k: ("" if v is None else v) for k, v in ctx.items()}))[:1000]
    except Exception:
        return str(tpl)


def plan_actions(rule, ev, ctx) -> List[Dict[str, Any]]:
    """Turn a firing into concrete steps (what would be sent where)."""
    steps = []
    for a in rule["actions"]:
        at = a["type"]
        if at == "reply":
            text = render(a["text"], ctx)
            if ev.get("is_dm") or a.get("force_dm"):
                steps.append({"type": "send", "dest": ev.get("from") or ev.get("node"), "channel": 0, "text": text,
                              "where": "direct to " + (ctx.get("from_name") or "")})
            else:
                steps.append({"type": "send", "dest": "^all", "channel": ev.get("channel", 0), "text": text,
                              "where": f"channel {ev.get('channel', 0)}"})
        elif at == "send_message":
            text = render(a["text"], ctx)
            if a.get("to_node"):
                dest = render(a["to_node"], ctx)
                steps.append({"type": "send", "dest": dest, "channel": 0, "text": text, "where": "direct to " + dest})
            else:
                steps.append({"type": "send", "dest": "^all", "channel": a.get("channel", 0), "text": text,
                              "where": f"channel {a.get('channel', 0)}"})
        elif at == "webhook":
            steps.append({"type": "webhook", "url": a["url"], "method": a["method"], "body": render(a.get("body") or "", ctx)})
        elif at == "notify":
            steps.append({"type": "notify", "title": render(a["title"], ctx), "body": render(a["body"], ctx)})
        elif at == "log_event":
            steps.append({"type": "log_event", "text": render(a["text"], ctx), "severity": a["severity"]})
    for s in steps:
        if s["type"] == "send":
            raw = s["text"].encode("utf-8")
            if len(raw) > 200:
                s["text"] = raw[:197].decode("utf-8", "ignore") + "…"
    return steps


# ── safety ────────────────────────────────────────────────────────────────

_tx_times: deque = deque()
_replies: Dict[str, deque] = defaultdict(deque)
_last_auto_to: Dict[str, float] = {}
_bot_strikes: Dict[str, deque] = defaultdict(deque)
_bots: Dict[str, float] = {}


def _local_metrics(slot: str) -> Dict[str, Any]:
    reg = _ctx.get("node_registry") or {}
    md = getattr(reg.get(slot), "meshtastic_data", None)
    lid = getattr(md, "local_node_id", None)
    n = (getattr(md, "nodes", {}) or {}).get(lid) or {}
    dm = n.get("deviceMetrics") or {}
    region = None
    try:
        region = (getattr(md, "local_node_info", None) or {}).get("lora_region") or (getattr(md, "local_node_info", None) or {}).get("region")
    except Exception:
        pass
    return {"channel_util": dm.get("channelUtilization", n.get("channel_utilization")),
            "air_util_tx": dm.get("airUtilTx", n.get("air_util_tx")), "region": region}


def airtime_baseline(slot: str, ts: Optional[float] = None) -> Optional[float]:
    """90th percentile of channel use for this hour of the week over the last 4 weeks."""
    cfg = _cfg()["airtime"]
    lt = datetime.fromtimestamp(ts or time.time())
    how = lt.weekday() * 24 + lt.hour
    rows = [r[0] for r in _db().execute("SELECT val FROM airtime WHERE slot = ? AND how = ? AND ts > ?",
                                        (slot, how, time.time() - 28 * 86400)).fetchall()]
    if len(rows) < int(cfg.get("min_samples", 6)):
        return None
    rows.sort()
    return rows[min(len(rows) - 1, int(math.ceil(0.9 * len(rows))) - 1)]


def _duty_limit(region: Optional[str]) -> Optional[float]:
    d = _cfg().get("duty_cycle_pct", "auto")
    if d == "auto":
        return 10.0 if region and str(region).upper().startswith(("EU_868", "EU_433")) else None
    try:
        return float(d) or None
    except (TypeError, ValueError):
        return None


def tx_guard(slot: str, dest: str, ev: Dict[str, Any]) -> Optional[str]:
    """None if a transmission may go ahead, else the plain-English reason it is held."""
    cfg = _cfg()
    now = time.time()
    while _tx_times and _tx_times[0] < now - 3600:
        _tx_times.popleft()
    if len(_tx_times) >= int(cfg.get("max_tx_per_hour", 30)):
        return f"hourly limit reached ({cfg['max_tx_per_hour']} sends)"
    if dest and dest != "^all":
        if _bots.get(dest, 0) > now:
            return "that node looks like a bot answering our automations — paused for an hour"
        q = _replies[dest]
        while q and q[0] < now - 600:
            q.popleft()
        if len(q) >= int(cfg["loop_guard"].get("max_replies_per_node_10min", 3)):
            return "already replied to this node several times in the last 10 minutes"
    m = _local_metrics(slot)
    cu, at = m.get("channel_util"), m.get("air_util_tx")
    air = cfg["airtime"]
    if isinstance(cu, (int, float)):
        if cu >= float(air.get("hard_cap_pct", 25)):
            return f"channel busy ({cu:.0f} % in use, cap {air['hard_cap_pct']:.0f} %)"
        if air.get("learn", True):
            base = airtime_baseline(slot)
            if base is not None and cu > base + float(air.get("margin_pct", 8)):
                return f"channel busier than normal for this hour ({cu:.0f} % vs usual {base:.0f} %)"
    lim = _duty_limit(m.get("region"))
    if lim and isinstance(at, (int, float)) and at >= 0.8 * lim:
        return f"near the legal duty-cycle limit ({at:.1f} % of {lim:.0f} %)"
    return None


def _note_incoming(ev: Dict[str, Any]) -> None:
    """Spot nodes that answer our automations within seconds, again and again."""
    if ev.get("type") != "message":
        return
    nid = ev.get("from")
    t0 = _last_auto_to.get(nid)
    cfg = _cfg()["loop_guard"]
    if t0 and ev["ts"] - t0 <= float(cfg.get("bot_window_s", 20)):
        q = _bot_strikes[nid]
        q.append(ev["ts"])
        while q and q[0] < ev["ts"] - 300:
            q.popleft()
        if len(q) >= int(cfg.get("bot_strikes", 3)):
            _bots[nid] = ev["ts"] + 3600
            q.clear()
            try:
                from core import events as core_events
                core_events.record("automation_loop", f"Automations paused for {ev.get('node_name') or nid}: it answers like a bot",
                                   nid, ev.get("slot"), "notice", dedupe_s=3600)
            except Exception:
                pass


# ── execution ─────────────────────────────────────────────────────────────

async def _send(slot: str, dest: str, channel: int, text: str) -> Optional[int]:
    reg = _ctx.get("node_registry") or {}
    cm = getattr(reg.get(slot) or reg.get("node_0"), "connection_manager", None)
    if cm is None or not hasattr(cm, "sendText"):
        raise RuntimeError("radio not available")
    pkt = await cm.sendText(text, destinationId=dest, channelIndex=int(channel), wantAck=dest != "^all")
    if pkt is None:
        raise RuntimeError("radio did not accept the message")
    return getattr(pkt, "id", None)


async def _webhook(step: Dict[str, Any]) -> str:
    import httpx
    async with httpx.AsyncClient(timeout=10, follow_redirects=False) as c:
        if step["method"] == "GET":
            r = await c.get(step["url"])
        else:
            body = step.get("body") or ""
            try:
                r = await c.post(step["url"], json=json.loads(body))
            except (ValueError, TypeError):
                r = await c.post(step["url"], content=body.encode(), headers={"Content-Type": "text/plain"})
    return f"HTTP {r.status_code}"


async def run_rule(rule: Dict[str, Any], ev: Dict[str, Any], ctx: Dict[str, Any]) -> None:
    cfg = _cfg()
    steps = plan_actions(rule, ev, ctx)
    armed = bool(cfg.get("armed"))
    slot = rule.get("slot") or ev.get("slot") or "node_0"
    results = []
    outcome = "fired" if armed else "simulated"
    for s in steps:
        try:
            if s["type"] == "send":
                if not armed:
                    results.append({**s, "result": "practice mode — not sent"})
                    continue
                why = tx_guard(slot, s["dest"], ev)
                if why:
                    results.append({**s, "result": "held: " + why})
                    outcome = "held"
                    continue
                pid = await _send(slot, s["dest"], s["channel"], s["text"])
                now = time.time()
                _tx_times.append(now)
                if s["dest"] != "^all":
                    _replies[s["dest"]].append(now)
                    _last_auto_to[s["dest"]] = now
                results.append({**s, "result": f"sent (packet {pid})"})
            elif s["type"] == "webhook":
                results.append({**s, "result": (await _webhook(s)) if armed else "practice mode — not called"})
            elif s["type"] == "notify":
                if armed:
                    from core.notify import notify
                    notify(s["title"], s["body"], url="/plugin/automations/index.html", tag="automation-" + rule["id"],
                           event="md_notice")
                results.append({**s, "result": "notified" if armed else "practice mode — not shown"})
            elif s["type"] == "log_event":
                if armed:
                    from core import events as core_events
                    core_events.record("automation", s["text"], ev.get("node"), slot, s["severity"])
                results.append({**s, "result": "logged" if armed else "practice mode — not logged"})
        except Exception as e:
            results.append({**s, "result": "failed: " + str(e)[:150]})
            outcome = "failed"
    _log_run(rule, outcome, ctx.get("summary", ""), results)
    try:
        _db().execute("UPDATE rules SET fires = fires + 1, last_fired = ? WHERE id = ?", (time.time(), rule["id"]))
        _db().commit()
    except Exception:
        pass


# ── live engine ───────────────────────────────────────────────────────────

_state = State()


_rule_cache: Dict[str, Any] = {"t": 0.0, "rules": []}


async def _enabled_rules() -> List[Dict[str, Any]]:
    if time.time() - _rule_cache["t"] > 5:
        _rule_cache["rules"] = await asyncio.to_thread(_rules, True)
        _rule_cache["t"] = time.time()
    return _rule_cache["rules"]


def _invalidate():
    _rule_cache["t"] = 0.0


async def _process(ev: Dict[str, Any]) -> None:
    if ev.get("type") == "message":
        if ev.get("from") == _local_id(ev.get("slot") or "node_0"):
            return
        if _cfg().get("ignore_bot_tagged", True) and isinstance(ev.get("bitfield"), int) and ev["bitfield"] & 0x04:
            return
        _note_incoming(ev)
    for rule in await _enabled_rules():
        try:
            ctx = evaluate(rule, ev, _state)
        except Exception as e:
            logger.debug("rule %s failed to evaluate: %s", rule.get("id"), e)
            continue
        if ctx is not None:
            await run_rule(rule, ev, ctx)


async def _worker() -> None:
    last_tick = 0.0
    last_air = 0.0
    while True:
        try:
            try:
                ev = await asyncio.wait_for(_queue.get(), timeout=15)
                await _process(ev)
            except asyncio.TimeoutError:
                pass
            now = time.time()
            if now - last_tick >= 30:
                last_tick = now
                await _process({"type": "tick", "ts": now})
                wd = _ctx.get("plugin_watchdog")
                if isinstance(wd, dict):
                    wd[_ctx.get("plugin_id", "automations")] = now
            if now - last_air >= 300 and _cfg()["airtime"].get("learn", True):
                last_air = now
                await asyncio.to_thread(_sample_airtime)
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error("automation worker error: %s", e)
            await asyncio.sleep(2)


def _sample_airtime() -> None:
    lt = datetime.now()
    how = lt.weekday() * 24 + lt.hour
    for sid in (_ctx.get("node_registry") or {}):
        cu = _local_metrics(sid).get("channel_util")
        if isinstance(cu, (int, float)):
            _db().execute("INSERT INTO airtime(slot, how, val, ts) VALUES (?,?,?,?)", (sid, how, float(cu), time.time()))
    _db().execute("DELETE FROM airtime WHERE ts < ?", (time.time() - 35 * 86400,))
    _db().commit()


def _enqueue(ev: Dict[str, Any]) -> None:
    if _loop is None or _queue is None:
        return
    try:
        _loop.call_soon_threadsafe(_queue.put_nowait, ev)
    except Exception:
        pass


def _on_receive(packet, interface=None):
    try:
        slot = _slot_for(interface)
        for ev in events_from_packet(packet, slot):
            _enqueue(ev)
    except Exception as e:
        logger.debug("packet hook: %s", e)


def _on_core_event(e: Dict[str, Any]):
    if e.get("kind") in EVENT_KINDS:
        _enqueue({"type": "mesh_event", "kind": e["kind"], "title": e.get("title", ""), "node": e.get("node_id"),
                  "node_name": _node_name(e.get("slot_id") or "node_0", e.get("node_id")),
                  "slot": e.get("slot_id"), "severity": e.get("severity"), "ts": e.get("ts", time.time())})


# ── replay ("what would have happened?") ──────────────────────────────────

def _slot_db_path(slot: str) -> Optional[str]:
    s = (_ctx.get("node_registry") or {}).get(slot)
    dbm = getattr(s, "db_manager", None)
    if dbm is None or getattr(dbm, "ephemeral", False):
        return None
    return dbm.db_path


def replay(rule: Dict[str, Any], hours: float, slot: str = "node_0", limit: int = 200) -> Dict[str, Any]:
    since = time.time() - hours * 3600
    path = _slot_db_path(rule.get("slot") or slot)
    evs: List[Dict[str, Any]] = []
    tt = rule["trigger"]["type"]
    local = _local_id(slot)
    if path:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=15)
        try:
            if tt == "message":
                for f, to, ch, text, ts, snr in con.execute(
                        "SELECT from_id, to_id, channel, text, timestamp, rx_snr FROM messages WHERE timestamp >= ? ORDER BY timestamp LIMIT 20000", (since,)):
                    if f == local or text is None:
                        continue
                    evs.append({"type": "message", "slot": slot, "node": f, "from": f, "to": to or "^all",
                                "is_dm": (to or "^all") != "^all", "channel": int(ch or 0), "text": text, "ts": ts,
                                "snr": snr, "node_name": _node_name(slot, f)})
            elif tt == "telemetry":
                for nid, ts, bl, v, cu, at, tmp, hum in con.execute(
                        "SELECT node_id, timestamp, battery_level, voltage, channel_utilization, air_util_tx, temperature, relative_humidity "
                        "FROM telemetry WHERE timestamp >= ? ORDER BY timestamp LIMIT 50000", (since,)):
                    m = {"battery": bl, "voltage": v, "channel_util": cu, "air_util_tx": at, "temperature": tmp, "humidity": hum}
                    m = {k: x for k, x in m.items() if isinstance(x, (int, float))}
                    if m:
                        evs.append({"type": "telemetry", "slot": slot, "node": nid, "metrics": m, "ts": ts,
                                    "node_name": _node_name(slot, nid)})
            elif tt == "zone":
                for nid, ts, lat, lon in con.execute(
                        "SELECT node_id, timestamp, latitude, longitude FROM positions WHERE timestamp >= ? AND latitude IS NOT NULL ORDER BY timestamp LIMIT 50000", (since,)):
                    evs.append({"type": "position", "slot": slot, "node": nid, "lat": lat, "lon": lon, "ts": ts,
                                "node_name": _node_name(slot, nid)})
        finally:
            con.close()
    if tt == "mesh_event":
        try:
            from core import events as core_events
            for e in reversed(core_events.recent(since=since, kinds=rule["trigger"]["kinds"], limit=1000)):
                evs.append({"type": "mesh_event", "kind": e["kind"], "title": e["title"], "node": e.get("node_id"),
                            "slot": e.get("slot_id"), "ts": e["ts"], "node_name": _node_name(slot, e.get("node_id"))})
        except Exception:
            pass
    if tt == "schedule":
        t = since
        step = 60.0
        while t <= time.time() and len(evs) < 20000:
            evs.append({"type": "tick", "ts": t})
            t += step
    st = State()
    if tt == "schedule":
        st.sched[rule["id"]] = since
    hits = []
    for ev in evs:
        try:
            ctx = evaluate(rule, ev, st)
        except Exception:
            ctx = None
        if ctx is not None:
            hits.append({"ts": ev["ts"], "summary": ctx["summary"],
                         "steps": [{k: v for k, v in s.items() if k in ("type", "where", "text", "title", "body", "url")}
                                   for s in plan_actions(rule, ev, ctx)]})
    sends = sum(1 for h in hits for s in h["steps"] if s["type"] == "send")
    return {"hours": hours, "events_checked": len(evs), "would_fire": len(hits), "would_send": sends,
            "hits": hits[-limit:][::-1]}


# ── templates & import ────────────────────────────────────────────────────

TEMPLATES = [
    {"key": "ping", "title": "Answer 'ping'", "description": "Reply 'pong' with signal details when someone sends ping.",
     "rule": {"name": "Answer ping", "trigger": {"type": "message", "scope": "any", "match": "exact", "pattern": "ping"},
              "conditions": {"per_node_cooldown_s": 60},
              "actions": [{"type": "reply", "text": "pong — heard you at SNR {snr} dB, {hops} hop(s) away"}]}},
    {"key": "welcome", "title": "Welcome new nodes", "description": "Send a friendly direct message to nodes heard for the first time.",
     "rule": {"name": "Welcome new nodes", "trigger": {"type": "mesh_event", "kinds": ["node_new"]},
              "conditions": {"time_window": {"start": "08:00", "end": "21:00", "days": [0, 1, 2, 3, 4, 5, 6]}},
              "actions": [{"type": "send_message", "to_node": "{from_id}", "text": "Welcome to the mesh, {from_name}! Send 'ping' to test your signal."}]}},
    {"key": "battery", "title": "Low battery alert", "description": "Push alert to your phone when a node's battery drops below 20 %.",
     "rule": {"name": "Low battery", "trigger": {"type": "telemetry", "metric": "battery", "op": "<", "value": 20, "hysteresis": 5},
              "actions": [{"type": "notify", "title": "Low battery", "body": "{from_name} is at {value} %"}]}},
    {"key": "sos", "title": "Emergency escalation", "description": "Possible emergency → push alert and a webhook (e.g. Home Assistant).",
     "rule": {"name": "Emergency escalation", "trigger": {"type": "mesh_event", "kinds": ["emergency"]},
              "actions": [{"type": "notify", "title": "Possible emergency", "body": "{event_title}"},
                          {"type": "webhook", "url": "http://homeassistant.local:8123/api/webhook/meshdash-sos", "method": "POST",
                           "body": "{\"node\": \"{from_id}\", \"name\": \"{from_name}\", \"what\": \"{event_title}\"}"}]}},
    {"key": "quiet", "title": "Router went quiet", "description": "Tell me when a router or favourite node goes silent.",
     "rule": {"name": "Router went quiet", "trigger": {"type": "mesh_event", "kinds": ["node_quiet"]},
              "actions": [{"type": "notify", "title": "Node quiet", "body": "{event_title}"}]}},
    {"key": "checkin", "title": "Daily check-in", "description": "Broadcast a short net check-in every morning.",
     "rule": {"name": "Morning check-in", "trigger": {"type": "schedule", "cron": "0 9 * * *"},
              "actions": [{"type": "send_message", "channel": 0, "text": "Good morning mesh — {weekday} check-in. Reply 'ping' to test."}]}},
    {"key": "arrive", "title": "Arrived home", "description": "Notify when a tracker enters a zone.",
     "rule": {"name": "Arrived", "trigger": {"type": "zone", "lat": 51.5, "lon": -0.12, "radius_m": 300, "on": "enter", "label": "home"},
              "actions": [{"type": "notify", "title": "Arrived", "body": "{from_name} {zone_action} {zone}"}]}},
]


def _insert_rule(rule: Dict[str, Any], enabled: bool, source: Optional[str] = None) -> str:
    rid = secrets.token_hex(5)
    now = time.time()
    body = {k: rule[k] for k in ("trigger", "conditions", "actions", "slot")}
    _db().execute("INSERT INTO rules(id, name, enabled, rule, created, updated, source) VALUES (?,?,?,?,?,?,?)",
                  (rid, rule["name"], 1 if enabled else 0, json.dumps(body), now, now, source))
    _db().commit()
    return rid


def import_auto_reply() -> int:
    path = os.path.join(os.path.dirname(PLUGIN_DIR), "auto_reply", "auto_reply.db")
    if not os.path.exists(path):
        return 0
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    n = 0
    try:
        rows = con.execute("SELECT * FROM auto_reply_rules WHERE parent_id IS NULL").fetchall()
    finally:
        con.close()
    existing = {r["name"] for r in _rules()}
    for r in rows:
        d = dict(r)
        name = ("Auto-Reply: " + (d.get("label") or d.get("trigger_phrase") or "rule"))[:80]
        if name in existing or not d.get("trigger_phrase") or not d.get("response_message"):
            continue
        mt = {"exact": "exact", "regex": "regex"}.get(d.get("match_type"), "contains")
        try:
            chans = json.loads(d.get("scope_channels") or "[]") or []
        except Exception:
            chans = []
        scope = "any"
        if d.get("scope_listen_dm") == 1 and d.get("scope_listen_channel") == 0:
            scope = "dm"
        elif d.get("scope_listen_dm") == 0 and d.get("scope_listen_channel") == 1:
            scope = "channel"
        try:
            rule = validate_rule({"name": name, "trigger": {"type": "message", "scope": scope, "channels": chans, "match": mt,
                                                            "pattern": d["trigger_phrase"]},
                                  "conditions": {"per_node_cooldown_s": d.get("cooldown_seconds") or 60},
                                  "actions": [{"type": "reply", "text": d["response_message"]}]})
        except ValueError:
            continue
        _insert_rule(rule, False, "auto_reply")
        n += 1
    return n


# ── API ───────────────────────────────────────────────────────────────────

@plugin_router.get("/config")
async def get_config():
    cfg = _cfg()
    m = _local_metrics("node_0")
    return {**cfg, "now": {"channel_util": m.get("channel_util"), "air_util_tx": m.get("air_util_tx"), "region": m.get("region"),
                           "baseline": await asyncio.to_thread(airtime_baseline, "node_0"),
                           "duty_limit": _duty_limit(m.get("region"))}}


@plugin_router.patch("/config")
async def patch_config(body: Dict[str, Any] = Body(...)):
    cfg = _cfg()
    if "armed" in body:
        cfg["armed"] = bool(body["armed"])
    if "max_tx_per_hour" in body:
        cfg["max_tx_per_hour"] = int(_num(body["max_tx_per_hour"], 1, 600, 30))
    if "ignore_bot_tagged" in body:
        cfg["ignore_bot_tagged"] = bool(body["ignore_bot_tagged"])
    if isinstance(body.get("airtime"), dict):
        a = body["airtime"]
        if "hard_cap_pct" in a:
            cfg["airtime"]["hard_cap_pct"] = _num(a["hard_cap_pct"], 5, 100, 25)
        if "margin_pct" in a:
            cfg["airtime"]["margin_pct"] = _num(a["margin_pct"], 0, 50, 8)
        if "learn" in a:
            cfg["airtime"]["learn"] = bool(a["learn"])
    if isinstance(body.get("loop_guard"), dict):
        lg = body["loop_guard"]
        if "max_replies_per_node_10min" in lg:
            cfg["loop_guard"]["max_replies_per_node_10min"] = int(_num(lg["max_replies_per_node_10min"], 1, 50, 3))
    if "duty_cycle_pct" in body:
        v = body["duty_cycle_pct"]
        cfg["duty_cycle_pct"] = "auto" if v in ("auto", None, "") else _num(v, 0, 100, 10)
    await asyncio.to_thread(_save_cfg, cfg)
    return await get_config()


@plugin_router.get("/rules")
async def list_rules():
    return await asyncio.to_thread(_rules)


@plugin_router.post("/rules")
async def create_rule(body: Dict[str, Any] = Body(...)):
    if len(await asyncio.to_thread(_rules)) >= MAX_RULES:
        raise HTTPException(400, f"At most {MAX_RULES} rules")
    try:
        rule = validate_rule(body)
    except ValueError as e:
        raise HTTPException(400, str(e))
    rid = await asyncio.to_thread(_insert_rule, rule, bool(body.get("enabled")))
    _invalidate()
    return {"id": rid, **rule, "enabled": bool(body.get("enabled"))}


@plugin_router.put("/rules/{rid}")
async def update_rule(rid: str, body: Dict[str, Any] = Body(...)):
    try:
        rule = validate_rule(body)
    except ValueError as e:
        raise HTTPException(400, str(e))
    body_json = json.dumps({k: rule[k] for k in ("trigger", "conditions", "actions", "slot")})
    n = _db().execute("UPDATE rules SET name = ?, rule = ?, enabled = ?, updated = ? WHERE id = ?",
                      (rule["name"], body_json, 1 if body.get("enabled") else 0, time.time(), rid)).rowcount
    _db().commit()
    if not n:
        raise HTTPException(404, "Rule not found")
    _invalidate()
    for k in [k for k in _state.last_fire if k == rid]:
        _state.last_fire.pop(k, None)
    return {"id": rid, **rule, "enabled": bool(body.get("enabled"))}


@plugin_router.post("/rules/{rid}/toggle")
async def toggle_rule(rid: str, body: Dict[str, Any] = Body(default={})):
    n = _db().execute("UPDATE rules SET enabled = ?, updated = ? WHERE id = ?",
                      (1 if body.get("enabled") else 0, time.time(), rid)).rowcount
    _db().commit()
    if not n:
        raise HTTPException(404, "Rule not found")
    _invalidate()
    return {"ok": True}


@plugin_router.delete("/rules/{rid}")
async def delete_rule(rid: str):
    n = _db().execute("DELETE FROM rules WHERE id = ?", (rid,)).rowcount
    _db().commit()
    if not n:
        raise HTTPException(404, "Rule not found")
    _invalidate()
    return {"ok": True}


@plugin_router.post("/test")
async def test_rule(body: Dict[str, Any] = Body(...)):
    """Replay a (possibly unsaved) rule over past traffic. Never sends anything."""
    try:
        rule = validate_rule(body.get("rule") or {})
    except ValueError as e:
        raise HTTPException(400, str(e))
    rule["id"] = (body.get("rule") or {}).get("id") or "test"
    hours = float(_num(body.get("hours"), 1, 24 * 7, 24))
    return await asyncio.to_thread(replay, rule, hours, body.get("slot") or "node_0")


@plugin_router.get("/runs")
async def runs(limit: int = 100, rule_id: Optional[str] = None):
    q, a = "SELECT * FROM runs", []
    if rule_id:
        q += " WHERE rule_id = ?"
        a.append(rule_id)
    q += " ORDER BY id DESC LIMIT ?"
    a.append(max(1, min(limit, 500)))
    out = []
    for r in _db().execute(q, a).fetchall():
        d = dict(r)
        try:
            d["detail"] = json.loads(d["detail"]) if d.get("detail") else None
        except Exception:
            pass
        out.append(d)
    return out


@plugin_router.get("/templates")
async def templates():
    return TEMPLATES


@plugin_router.get("/airtime")
async def airtime(slot: str = "node_0"):
    def _b():
        rows = _db().execute("SELECT how, val FROM airtime WHERE slot = ? AND ts > ?", (slot, time.time() - 28 * 86400)).fetchall()
        by: Dict[int, List[float]] = defaultdict(list)
        for how, v in rows:
            by[how].append(v)
        out = []
        for h in range(168):
            vals = sorted(by.get(h, []))
            out.append({"how": h, "n": len(vals), "median": vals[len(vals) // 2] if vals else None,
                        "p90": vals[min(len(vals) - 1, int(math.ceil(0.9 * len(vals))) - 1)] if vals else None})
        return out
    return await asyncio.to_thread(_b)


@plugin_router.post("/import/auto_reply")
async def import_ar():
    n = await asyncio.to_thread(import_auto_reply)
    _invalidate()
    return {"imported": n, "note": "Imported rules start switched off so nothing replies twice. Turn them on here, then switch the old Auto-Reply rule off."}


# ── AI connector tools ────────────────────────────────────────────────────

def _mcp_list(args, ctx):
    return [{"id": r["id"], "name": r["name"], "enabled": r["enabled"], "trigger": r["trigger"]["type"],
             "actions": [a["type"] for a in r["actions"]], "fires": r.get("fires"), "last_fired": r.get("last_fired")}
            for r in _rules()]


def _mcp_runs(args, ctx):
    hours = float(_num(args.get("hours"), 1, 24 * 7, 24))
    rows = _db().execute("SELECT ts, rule_name, outcome, summary FROM runs WHERE ts > ? ORDER BY id DESC LIMIT 100",
                         (time.time() - hours * 3600,)).fetchall()
    return {"practice_mode": not _cfg().get("armed"), "runs": [dict(r) for r in rows]}


MCP_TOOLS = [
    {"name": "list_automations", "description": "The automation rules set up in MeshDash, whether they are on, and how often they fired.",
     "input_schema": {"type": "object", "properties": {}}, "handler": _mcp_list, "scope": "read"},
    {"name": "automation_activity", "description": "What the automations did recently (fired, held back by the airtime guard, simulated in practice mode).",
     "input_schema": {"type": "object", "properties": {"hours": {"type": "number", "default": 24}}}, "handler": _mcp_runs, "scope": "read"},
]


# ── lifecycle ─────────────────────────────────────────────────────────────

def init_plugin(context: Dict[str, Any]) -> None:
    global _queue, _loop
    _ctx.clear()
    _ctx.update(context)
    _init_db()
    if not os.path.exists(CONFIG_PATH):
        _save_cfg(DEFAULT_CONFIG)
    _loop = context.get("event_loop")
    if _loop is None:
        logger.warning("no event loop — automations cannot run")
        return
    _queue = asyncio.Queue(maxsize=2000)
    try:
        from pubsub import pub
        import core.globals as cg
        old = getattr(cg, "_automations_handler", None)
        if old is not None:
            try:
                pub.unsubscribe(old, "meshtastic.receive")
            except Exception:
                pass
        pub.subscribe(_on_receive, "meshtastic.receive")
        cg._automations_handler = _on_receive
    except Exception as e:
        logger.error("could not subscribe to packets: %s", e)
    try:
        from core import events as core_events
        core_events.subscribe(_on_core_event)
    except Exception:
        logger.info("MeshDash event journal not available (needs R3.2) — mesh-event triggers disabled")
    asyncio.run_coroutine_threadsafe(_worker(), _loop)
    logger.info("Automation Studio ready (%s)", "ARMED" if _cfg().get("armed") else "practice mode")
