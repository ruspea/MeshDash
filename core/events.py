"""
core.events — the event journal: notable things that happened on the mesh.

Feeds the AI connector ("what changed since yesterday?", live alerts), the
automation studio, and anything else that wants a plain-English history.

Sources
  * every received packet (pubsub "meshtastic.receive"), kept cheap:
      new node · node back after a long silence · low battery ·
      emergency words / alert bell in a text message
  * a 5-minute scan: node gone quiet · radio connected / lost · busy channel

Each event is de-duplicated per (kind, node) so a flapping node or a node
sitting at 9 % battery does not flood the journal.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import time
from typing import Any, Callable, Dict, List, Optional

import core.globals as g
from core import store

logger = logging.getLogger(__name__)

SEVERITIES = ("info", "notice", "warning", "critical")

_EMERGENCY = re.compile(r"\b(sos|mayday|emergency|help\s+me|need\s+help|injured|accident)\b", re.I)
_dedupe: Dict[str, float] = {}
_dedupe_lock = threading.Lock()
_listeners: List[Callable[[Dict[str, Any]], None]] = []
_last_heard: Dict[str, float] = {}
_known: set = set()
_new_node_window: List[float] = []
_started = False

# Silence a node must break (seconds) before "back" is recorded.
BACK_AFTER_S = 6 * 3600
# A node counts as "gone quiet" when last heard between these ages.
QUIET_AFTER_S = 6 * 3600
QUIET_FORGET_S = 3 * 86400
LOW_BATTERY = 15


def subscribe(fn: Callable[[Dict[str, Any]], None]) -> None:
    """Get every new event (called in whatever thread recorded it — keep it quick)."""
    if fn not in _listeners:
        _listeners.append(fn)


def unsubscribe(fn: Callable[[Dict[str, Any]], None]) -> None:
    if fn in _listeners:
        _listeners.remove(fn)


def _once(key: str, every_s: float) -> bool:
    now = time.time()
    with _dedupe_lock:
        if now - _dedupe.get(key, 0) < every_s:
            return False
        _dedupe[key] = now
        if len(_dedupe) > 20000:
            for k in list(_dedupe.keys())[:5000]:
                _dedupe.pop(k, None)
        return True


def record(kind: str, title: str, node_id: Optional[str] = None, slot_id: Optional[str] = None,
           severity: str = "info", detail: Any = None, dedupe_s: float = 0) -> Optional[Dict[str, Any]]:
    """Add an event. Returns the event, or None if de-duplicated."""
    if severity not in SEVERITIES:
        severity = "info"
    if dedupe_s and not _once(f"{kind}:{node_id or ''}:{slot_id or ''}", dedupe_s):
        return None
    if detail is not None and not isinstance(detail, str):
        detail = json.dumps(detail, default=str)[:2000]
    ev = {"ts": time.time(), "kind": kind, "slot_id": slot_id, "node_id": node_id,
          "severity": severity, "title": title[:200], "detail": detail}
    try:
        ev["id"] = store.execute_insert(
            "INSERT INTO events(ts, kind, slot_id, node_id, severity, title, detail) VALUES (?,?,?,?,?,?,?)",
            (ev["ts"], kind, slot_id, node_id, severity, ev["title"], detail))
    except Exception as e:
        logger.warning("event write failed: %s", e)
        return None
    for fn in list(_listeners):
        try:
            fn(ev)
        except Exception as e:
            logger.debug("event listener failed: %s", e)
    try:
        loop = getattr(g, "main_event_loop", None)
        # Pop-ups only for what needs a person right now; everything else is in the journal.
        if loop and (severity == "critical" or kind == "radio_down"):
            from core.broadcast import broadcast_data
            asyncio.run_coroutine_threadsafe(broadcast_data({"event": "mesh_event", "data": ev}), loop)
    except Exception:
        pass
    return ev


def recent(since: Optional[float] = None, kinds: Optional[List[str]] = None, node_id: Optional[str] = None,
           min_severity: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
    sql = "SELECT * FROM events WHERE 1=1"
    args: list = []
    if since:
        sql += " AND ts >= ?"
        args.append(float(since))
    if kinds:
        sql += " AND kind IN (%s)" % ",".join("?" * len(kinds))
        args.extend(kinds)
    if node_id:
        sql += " AND node_id = ?"
        args.append(node_id)
    if min_severity in SEVERITIES:
        allowed = SEVERITIES[SEVERITIES.index(min_severity):]
        sql += " AND severity IN (%s)" % ",".join("?" * len(allowed))
        args.extend(allowed)
    sql += " ORDER BY ts DESC LIMIT ?"
    args.append(max(1, min(int(limit), 1000)))
    return store.query(sql, tuple(args))


# ── Packet hook ───────────────────────────────────────────────────────────

def _node_label(node_id: str, slot_id: Optional[str] = None) -> str:
    try:
        reg = getattr(g, "NODE_REGISTRY", {}) or {}
        slot = reg.get(slot_id or "node_0")
        nodes = getattr(getattr(slot, "meshtastic_data", None), "nodes", {}) or {}
        n = nodes.get(node_id) or {}
        name = n.get("long_name") or (n.get("user") or {}).get("longName") or n.get("short_name")
        return f"{name} ({node_id})" if name else node_id
    except Exception:
        return node_id


def _slot_for_interface(interface) -> str:
    try:
        for sid, slot in (getattr(g, "NODE_REGISTRY", {}) or {}).items():
            cm = getattr(slot, "connection_manager", None)
            if cm is not None and getattr(cm, "interface", None) is interface:
                return sid
    except Exception:
        pass
    return "node_0"


def on_packet(packet: Dict[str, Any], interface=None) -> None:
    """pubsub hook — runs on the radio thread, so it only does cheap work."""
    try:
        nid = packet.get("fromId")
        if not nid or not isinstance(nid, str):
            return
        local = getattr(getattr(g, "meshtastic_data", None), "local_node_id", None)
        if nid == local:
            return
        slot = _slot_for_interface(interface)
        reg = getattr(g, "NODE_REGISTRY", {}) or {}
        cm = getattr(reg.get(slot), "connection_manager", None)
        if str(getattr(cm, "config", {}).get("MESHTASTIC_CONNECTION_TYPE", "")).upper() == "MQTT":
            return  # internet feed of other meshes: not our events
        now = time.time()
        prev = _last_heard.get(nid)
        _last_heard[nid] = now

        if nid not in _known:
            _known.add(nid)
            if prev is None and _started:
                # Throttle bursts (a busy mesh after a restart): at most 30 an hour.
                _new_node_window[:] = [t for t in _new_node_window if t > now - 3600]
                if len(_new_node_window) < 30:
                    _new_node_window.append(now)
                    record("node_new", f"New node heard: {_node_label(nid, slot)}", nid, slot, "notice",
                           {"snr": packet.get("rxSnr"), "hops": _hops(packet)}, dedupe_s=86400)
        elif prev is not None and now - prev > BACK_AFTER_S:
            hours = (now - prev) / 3600
            record("node_back", f"{_node_label(nid, slot)} is back after {hours:.0f} h of silence",
                   nid, slot, "info", {"silent_hours": round(hours, 1)}, dedupe_s=3600)

        dec = packet.get("decoded") or {}
        port = dec.get("portnum")
        if port == "TELEMETRY_APP":
            dm = (dec.get("telemetry") or {}).get("deviceMetrics") or {}
            bl = dm.get("batteryLevel")
            if isinstance(bl, (int, float)) and 0 < bl <= LOW_BATTERY:
                record("battery_low", f"{_node_label(nid, slot)} battery at {int(bl)} %", nid, slot,
                       "warning", {"battery": bl, "voltage": dm.get("voltage")}, dedupe_s=12 * 3600)
        elif port == "TEXT_MESSAGE_APP":
            text = dec.get("text") or ""
            if "\x07" in text or _EMERGENCY.search(text):
                record("emergency", f"Possible emergency from {_node_label(nid, slot)}: {text[:120]}",
                       nid, slot, "critical", {"text": text[:230], "to": packet.get("toId"),
                                               "channel": packet.get("channel", 0)}, dedupe_s=300)
    except Exception as e:
        logger.debug("event hook error: %s", e)


def _hops(packet: Dict[str, Any]) -> Optional[int]:
    try:
        hs, hl = packet.get("hopStart"), packet.get("hopLimit")
        if isinstance(hs, int) and isinstance(hl, int) and hs >= hl:
            return hs - hl
    except Exception:
        pass
    return None


# ── Periodic scan ─────────────────────────────────────────────────────────

_conn_state: Dict[str, str] = {}


def _scan_once() -> None:
    now = time.time()
    reg = getattr(g, "NODE_REGISTRY", {}) or {}
    for sid, slot in list(reg.items()):
        md = getattr(slot, "meshtastic_data", None)
        if md is None:
            continue
        state = str(getattr(md, "_connection_state", None) or getattr(md, "connection_status", "") or "")
        connected = "connected" in state.lower() and "dis" not in state.lower()
        prev = _conn_state.get(sid)
        cur = "up" if connected else "down"
        if prev is not None and prev != cur:
            label = getattr(slot, "label", sid)
            if cur == "down":
                record("radio_down", f"Radio '{label}' lost its connection", None, sid, "warning", {"state": state})
            else:
                record("radio_up", f"Radio '{label}' connected", None, sid, "info", {"state": state})
        _conn_state[sid] = cur

        cm = getattr(slot, "connection_manager", None)
        if str(getattr(cm, "config", {}).get("MESHTASTIC_CONNECTION_TYPE", "")).upper() == "MQTT":
            continue  # an internet feed of other people's meshes — not ours to watch
        nodes = getattr(md, "nodes", {}) or {}
        local = getattr(md, "local_node_id", None)
        for nid, n in list(nodes.items()):
            if not isinstance(n, dict):
                continue
            if nid not in _known:
                _known.add(nid)
            lh = n.get("lastHeard") or n.get("last_heard")
            try:
                lh = float(lh)
            except (TypeError, ValueError):
                continue
            if nid not in _last_heard or lh > _last_heard[nid]:
                _last_heard[nid] = lh
            if nid == local:
                dm = n.get("deviceMetrics") or {}
                cu = dm.get("channelUtilization")
                if isinstance(cu, (int, float)) and cu >= 40:
                    record("channel_busy", f"Channel is busy on '{getattr(slot, 'label', sid)}': {cu:.0f} % utilisation",
                           nid, sid, "warning", {"channel_utilization": cu}, dedupe_s=3 * 3600)
                continue
            age = now - lh
            role = str(n.get("role") or (n.get("user") or {}).get("role") or "").upper()
            # Only infrastructure and favourites are expected to be heard all the time.
            watched = role in ("ROUTER", "ROUTER_LATE", "REPEATER", "ROUTER_CLIENT") or n.get("isFavorite")
            if watched and QUIET_AFTER_S < age < QUIET_FORGET_S:
                record("node_quiet", f"{_node_label(nid, sid)} has been quiet for {age / 3600:.0f} h",
                       nid, sid, "warning", {"last_heard": lh, "role": role}, dedupe_s=QUIET_FORGET_S)


async def scanner() -> None:
    global _started
    await asyncio.sleep(20)
    first = True
    while True:
        try:
            await asyncio.to_thread(_scan_once)
        except Exception as e:
            logger.debug("event scan error: %s", e)
        if first:
            # Only now do we know which nodes already existed, so "new node"
            # events cannot fire for the whole mesh after a restart.
            _started = True
            first = False
        await asyncio.sleep(300)


def start(pub_module) -> None:
    """Hook the journal into the packet stream (called once at startup)."""
    try:
        pub_module.subscribe(on_packet, "meshtastic.receive")
    except Exception as e:
        logger.warning("event journal could not subscribe: %s", e)
