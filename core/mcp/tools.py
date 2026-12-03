"""
AI-connector tools, prompts and resources.

Read tools answer questions about the mesh. Action tools never transmit on
their own: they create an approval request (core.mcp.approvals) and wait for
a human. Plugins add tools by exposing ``MCP_TOOLS`` in their main module:

    MCP_TOOLS = [{
        "name": "cold_nodes",                      # [a-z0-9_], ≤ 40 chars
        "description": "Nodes that have gone quiet",
        "input_schema": {"type": "object", "properties": {...}},
        "handler": callable(args: dict, ctx: dict) -> JSON-able (sync or async),
        "scope": "read",                           # or "act" (always approved by a human)
    }]

A caller limited to the public tier gets the same privacy projection as the
public map, and no message or packet tools at all.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import logging
import math
import re
import sqlite3
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional

import core.globals as g
from core import access, events, privacy, store
from core.mcp import approvals
from core.mcp import settings as ai_settings

logger = logging.getLogger(__name__)

Handler = Callable[[Dict[str, Any], Dict[str, Any]], Any]
_TOOL_NAME = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")


class ToolError(Exception):
    """A tool failed in a way the model should see (returned with isError)."""


# ── helpers ───────────────────────────────────────────────────────────────

def _slots(ctx: Dict[str, Any]) -> Dict[str, Any]:
    user = ctx.get("user")
    reg = getattr(g, "NODE_REGISTRY", {}) or {}
    return {sid: s for sid, s in reg.items() if access.slot_allowed(user, sid)}


def _is_public(ctx: Dict[str, Any]) -> bool:
    return ctx.get("tier") in ("public", "friends")


def _ago(ts) -> Optional[str]:
    try:
        s = time.time() - float(ts)
    except (TypeError, ValueError):
        return None
    if s < 0:
        return "just now"
    if s < 90:
        return f"{int(s)} s ago"
    if s < 5400:
        return f"{int(s / 60)} min ago"
    if s < 172800:
        return f"{s / 3600:.1f} h ago"
    return f"{s / 86400:.1f} days ago"


def _name(n: Dict[str, Any]) -> Dict[str, str]:
    u = n.get("user") or {}
    return {"short": str(n.get("short_name") or u.get("shortName") or ""),
            "long": str(n.get("long_name") or u.get("longName") or "")}


def _metrics(n: Dict[str, Any]) -> Dict[str, Any]:
    dm = n.get("deviceMetrics") or {}
    out = {
        "battery": n.get("battery_level", dm.get("batteryLevel")),
        "voltage": n.get("voltage", dm.get("voltage")),
        "channel_util": n.get("channel_utilization", dm.get("channelUtilization")),
        "air_util_tx": n.get("air_util_tx", dm.get("airUtilTx")),
        "uptime_s": dm.get("uptimeSeconds"),
    }
    return {k: (round(v, 2) if isinstance(v, float) else v) for k, v in out.items() if v is not None}


def _all_nodes(ctx: Dict[str, Any]) -> List[Dict[str, Any]]:
    """[(slot_id, node_id, node)] across the caller's radios, freshest copy per node."""
    best: Dict[str, Dict[str, Any]] = {}
    for sid, slot in _slots(ctx).items():
        nodes = getattr(getattr(slot, "meshtastic_data", None), "nodes", {}) or {}
        for nid, n in list(nodes.items()):
            if not isinstance(n, dict):
                continue
            lh = privacy._last_heard(n)
            if nid not in best or lh > best[nid]["lh"]:
                best[nid] = {"slot": sid, "id": nid, "n": n, "lh": lh}
    return list(best.values())


def _find_node(ctx: Dict[str, Any], q: str) -> Dict[str, Any]:
    q = (q or "").strip()
    if not q:
        raise ToolError("Say which node (id like !a1b2c3d4, or its short or long name).")
    rows = _all_nodes(ctx)
    ql = q.lower().lstrip("!")
    for r in rows:
        if r["id"].lower().lstrip("!") == ql:
            return r
    exact = [r for r in rows if ql in (_name(r["n"])["short"].lower(), _name(r["n"])["long"].lower())]
    if len(exact) == 1:
        return exact[0]
    part = [r for r in rows if ql in _name(r["n"])["long"].lower() or ql in _name(r["n"])["short"].lower()]
    if len(part) == 1:
        return part[0]
    cands = (exact or part)[:8]
    if cands:
        raise ToolError("Several nodes match: " + ", ".join(f"{_name(c['n'])['long'] or _name(c['n'])['short']} ({c['id']})" for c in cands))
    raise ToolError(f"No node matches '{q}'.")


def _slot_db_query(slot, sql: str, params: tuple) -> List[Dict[str, Any]]:
    dbm = getattr(slot, "db_manager", None)
    if dbm is None:
        return []
    if getattr(dbm, "ephemeral", False):
        return [dict(r) for r in dbm._execute(sql, params).fetchall()]
    conn = sqlite3.connect(f"file:{dbm.db_path}?mode=ro", uri=True, timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def _labels(ctx) -> Dict[str, str]:
    out = {}
    for r in _all_nodes(ctx):
        nm = _name(r["n"])
        out[r["id"]] = nm["long"] or nm["short"] or r["id"]
    return out


# ── read tools ────────────────────────────────────────────────────────────

async def t_mesh_overview(args, ctx):
    now = time.time()
    radios = []
    for sid, slot in _slots(ctx).items():
        md = getattr(slot, "meshtastic_data", None)
        nodes = list((getattr(md, "nodes", {}) or {}).values())
        lhs = [privacy._last_heard(n) for n in nodes if isinstance(n, dict)]
        local = getattr(md, "local_node_id", None)
        ln = (getattr(md, "nodes", {}) or {}).get(local) or {}
        r = {"radio": sid, "label": getattr(slot, "label", sid),
             "connection": str(getattr(md, "_connection_state", None) or getattr(md, "connection_status", "")),
             "nodes_known": len(nodes),
             "heard_last_hour": sum(1 for t in lhs if t > now - 3600),
             "heard_last_24h": sum(1 for t in lhs if t > now - 86400)}
        if not _is_public(ctx):
            r["local_node"] = {"id": local, **_name(ln), **_metrics(ln)}
        radios.append(r)
    ev = await asyncio.to_thread(events.recent, now - 86400, None, None, None, 500)
    sev: Dict[str, int] = {}
    for e in ev:
        sev[e["severity"]] = sev.get(e["severity"], 0) + 1
    out = {"time": time.strftime("%Y-%m-%d %H:%M %Z"), "radios": radios, "events_last_24h": sev}
    if not _is_public(ctx):
        out["latest_events"] = [{"when": _ago(e["ts"]), "severity": e["severity"], "what": e["title"]} for e in ev[:8]]
        out["pending_approvals"] = len(approvals.list_recent("pending"))
    return out


async def t_list_nodes(args, ctx):
    hours = float(args.get("heard_within_hours") or 24)
    q = str(args.get("query") or "").lower()
    role = str(args.get("role") or "").upper()
    limit = int(min(200, max(1, int(args.get("limit") or 50))))
    now = time.time()
    if _is_public(ctx):
        rows = [p for p in privacy.public_nodes(ctx["tier"])
                if (not q or q in (p.get("short_name") or "").lower() or q in (p.get("long_name") or "").lower())
                and (not role or (p.get("role") or "") == role)]
        return {"tier": ctx["tier"], "count": len(rows), "nodes": rows[:limit]}
    out = []
    for r in _all_nodes(ctx):
        n, lh = r["n"], r["lh"]
        if lh and lh < now - hours * 3600:
            continue
        nm = _name(n)
        rl = str(n.get("role") or (n.get("user") or {}).get("role") or "").upper()
        if q and q not in nm["short"].lower() and q not in nm["long"].lower() and q not in r["id"].lower():
            continue
        if role and rl != role:
            continue
        lat, _lon = privacy._node_latlon(n)
        out.append({"id": r["id"], "short": nm["short"], "long": nm["long"], "role": rl or None,
                    "hw": n.get("hw_model") or (n.get("user") or {}).get("hwModel"),
                    "last_heard": _ago(lh), "hops": n.get("hopsAway"), "snr": n.get("snr"),
                    "has_position": lat is not None, "radio": r["slot"], **_metrics(n)})
    out.sort(key=lambda d: (d.get("hops") if isinstance(d.get("hops"), int) else 99, d["short"]))
    return {"count": len(out), "shown": min(limit, len(out)), "nodes": out[:limit]}


async def t_get_node(args, ctx):
    if _is_public(ctx):
        pub = {p["id"]: p for p in privacy.public_nodes(ctx["tier"])}
        r = _find_node(ctx, args.get("node"))
        if r["id"] not in pub:
            raise ToolError("That node is not visible in the public view.")
        return pub[r["id"]]
    r = _find_node(ctx, args.get("node"))
    n = r["n"]
    lat, lon = privacy._node_latlon(n)
    out = {"id": r["id"], **_name(n), "role": n.get("role") or (n.get("user") or {}).get("role"),
           "hw": n.get("hw_model") or (n.get("user") or {}).get("hwModel"),
           "firmware": n.get("firmware_version"), "radio": r["slot"],
           "last_heard": _ago(r["lh"]), "hops_away": n.get("hopsAway"), "snr": n.get("snr"), "rssi": n.get("rssi"),
           "metrics": _metrics(n),
           "environment": {k: v for k, v in (n.get("environmentMetrics") or {}).items() if isinstance(v, (int, float))},
           "position": ({"lat": round(lat, 5), "lon": round(lon, 5),
                         "precision_bits": (n.get("position") or {}).get("precisionBits")} if lat is not None else None),
           "privacy_mode_public": privacy._mode_for(r["id"], n, "public", privacy.get_settings())}
    slot = _slots(ctx).get(r["slot"])

    def _extra():
        nb = _slot_db_query(slot, "SELECT neighbor_id, snr, timestamp FROM neighbors WHERE node_id = ? ORDER BY timestamp DESC LIMIT 20",
                            (r["id"],)) if slot else []
        tr = _slot_db_query(slot, "SELECT * FROM traceroutes WHERE to_id = ? OR from_id = ? ORDER BY timestamp DESC LIMIT 3",
                            (r["id"], r["id"])) if slot else []
        return nb, tr
    try:
        nb, tr = await asyncio.to_thread(_extra)
        labels = _labels(ctx)
        out["neighbors"] = [{"node": x["neighbor_id"], "name": labels.get(x["neighbor_id"]), "snr": x.get("snr")} for x in nb]
        out["recent_traceroutes"] = [{k: v for k, v in t.items() if k not in ("id",)} for t in tr]
    except Exception as e:
        out["neighbors_error"] = str(e)
    out["recent_events"] = [{"when": _ago(e["ts"]), "what": e["title"]}
                            for e in await asyncio.to_thread(events.recent, None, None, r["id"], None, 5)]
    return out


_METRIC_COLS = {"battery": "battery_level", "voltage": "voltage", "channel_util": "channel_utilization",
                "air_util_tx": "air_util_tx", "temperature": "temperature", "humidity": "relative_humidity",
                "pressure": "barometric_pressure"}


async def t_node_history(args, ctx):
    if _is_public(ctx):
        raise ToolError("History is not available in the public view.")
    r = _find_node(ctx, args.get("node"))
    metric = str(args.get("metric") or "battery")
    if metric not in _METRIC_COLS:
        raise ToolError("metric must be one of " + ", ".join(_METRIC_COLS))
    hours = float(min(24 * 14, max(1, float(args.get("hours") or 24))))
    col = _METRIC_COLS[metric]
    slot = _slots(ctx).get(r["slot"])
    rows = await asyncio.to_thread(_slot_db_query, slot,
                                   f"SELECT timestamp, {col} AS v FROM telemetry WHERE node_id = ? AND timestamp >= ? AND {col} IS NOT NULL ORDER BY timestamp",
                                   (r["id"], time.time() - hours * 3600))
    vals = [x["v"] for x in rows if isinstance(x["v"], (int, float))]
    if not vals:
        return {"node": r["id"], "metric": metric, "hours": hours, "samples": 0, "note": "No samples in that window."}
    step = max(1, len(rows) // 48)
    pts = [{"t": time.strftime("%m-%d %H:%M", time.localtime(x["timestamp"])), "v": round(x["v"], 3)} for x in rows[::step]]
    first, last = vals[0], vals[-1]
    hrs = max(1e-6, (rows[-1]["timestamp"] - rows[0]["timestamp"]) / 3600)
    return {"node": r["id"], "metric": metric, "hours": hours, "samples": len(vals),
            "min": round(min(vals), 3), "max": round(max(vals), 3), "avg": round(sum(vals) / len(vals), 3),
            "first": round(first, 3), "last": round(last, 3), "change_per_hour": round((last - first) / hrs, 4),
            "points": pts}


async def t_recent_messages(args, ctx):
    if _is_public(ctx):
        raise ToolError("Messages are never shared in the public view.")
    hours = float(min(24 * 7, max(0.1, float(args.get("hours") or 24))))
    limit = int(min(200, max(1, int(args.get("limit") or 30))))
    q = str(args.get("query") or "").strip()
    ch = args.get("channel")
    node_q = args.get("node")
    node_id = _find_node(ctx, node_q)["id"] if node_q else None
    user = ctx.get("user")
    labels = _labels(ctx)
    out = []
    for sid, slot in _slots(ctx).items():
        sql = "SELECT from_id, to_id, channel, text, timestamp, rx_snr FROM messages WHERE timestamp >= ?"
        p: list = [time.time() - hours * 3600]
        if ch is not None:
            sql += " AND channel = ? AND (to_id = '^all' OR to_id IS NULL)"
            p.append(int(ch))
        if node_id:
            sql += " AND (from_id = ? OR to_id = ?)"
            p += [node_id, node_id]
        if q:
            sql += " AND text LIKE ?"
            p.append(f"%{q}%")
        sql += " ORDER BY timestamp DESC LIMIT ?"
        p.append(limit)
        try:
            rows = await asyncio.to_thread(_slot_db_query, slot, sql, tuple(p))
        except Exception as e:
            logger.debug("messages query failed on %s: %s", sid, e)
            continue
        rows = access.filter_messages_for(user, sid, rows)
        for m in rows:
            dm = m.get("to_id") not in (None, "^all")
            out.append({"when": _ago(m["timestamp"]), "ts": m["timestamp"], "radio": sid,
                        "from": labels.get(m["from_id"], m["from_id"]),
                        "to": ("direct to " + labels.get(m["to_id"], m["to_id"])) if dm else f"channel {m.get('channel')}",
                        "text": m.get("text"), "snr": m.get("rx_snr")})
    out.sort(key=lambda d: d["ts"], reverse=True)
    for o in out:
        o.pop("ts", None)
    return {"hours": hours, "count": len(out[:limit]), "messages": out[:limit]}


async def t_get_events(args, ctx):
    hours = float(min(24 * 30, max(0.1, float(args.get("since_hours") or 24))))
    kinds = args.get("kinds") or None
    if kinds and not isinstance(kinds, list):
        kinds = [str(kinds)]
    node = _find_node(ctx, args.get("node"))["id"] if args.get("node") else None
    ev = await asyncio.to_thread(events.recent, time.time() - hours * 3600, kinds, node,
                                 args.get("min_severity"), int(args.get("limit") or 50))
    if _is_public(ctx):
        ev = [e for e in ev if e["kind"] in ("radio_up", "radio_down", "channel_busy")]
    allowed = set(_slots(ctx))
    return {"since_hours": hours, "events": [
        {"when": _ago(e["ts"]), "kind": e["kind"], "severity": e["severity"], "what": e["title"], "node": e["node_id"]}
        for e in ev if not e.get("slot_id") or e["slot_id"] in allowed]}


async def t_mesh_health(args, ctx):
    if _is_public(ctx):
        raise ToolError("The health report is not available in the public view.")
    now = time.time()
    findings = []
    for r in _all_nodes(ctx):
        n, lh = r["n"], r["lh"]
        if not lh or lh < now - 3 * 86400:
            continue
        nm = _name(n)
        label = f"{nm['long'] or nm['short']} ({r['id']})"
        m = _metrics(n)
        rl = str(n.get("role") or (n.get("user") or {}).get("role") or "").upper()
        infra = rl in privacy.INFRA_ROLES
        bat = m.get("battery")
        if isinstance(bat, (int, float)) and 0 < bat <= 20:
            findings.append({"severity": "warning" if bat > 10 else "critical", "node": label, "issue": f"battery {int(bat)} %"})
        cu = m.get("channel_util")
        if isinstance(cu, (int, float)) and cu >= 25:
            findings.append({"severity": "warning", "node": label, "issue": f"channel utilisation {cu:.0f} % (busy airwaves)"})
        at = m.get("air_util_tx")
        if isinstance(at, (int, float)) and at >= 8:
            findings.append({"severity": "notice", "node": label, "issue": f"transmits {at:.1f} % of the time (chatty)"})
        if infra and lh < now - 6 * 3600:
            findings.append({"severity": "warning", "node": label, "issue": f"{rl.lower()} quiet for {(now - lh) / 3600:.0f} h"})
        snr = n.get("snr")
        if isinstance(snr, (int, float)) and n.get("hopsAway") == 0 and snr < -12:
            findings.append({"severity": "notice", "node": label, "issue": f"weak direct link (SNR {snr:.1f} dB)"})
    rank = {"critical": 0, "warning": 1, "notice": 2}
    findings.sort(key=lambda f: rank.get(f["severity"], 3))
    return {"checked_nodes": len(_all_nodes(ctx)), "issues": len(findings), "findings": findings[:60]}


async def t_list_traceroutes(args, ctx):
    if _is_public(ctx):
        raise ToolError("Traceroutes are not available in the public view.")
    node = _find_node(ctx, args.get("node"))["id"] if args.get("node") else None
    limit = int(min(50, max(1, int(args.get("limit") or 10))))
    labels = _labels(ctx)
    out = []
    for sid, slot in _slots(ctx).items():
        sql = "SELECT * FROM traceroutes"
        p: tuple = ()
        if node:
            sql += " WHERE to_id = ? OR from_id = ?"
            p = (node, node)
        sql += " ORDER BY timestamp DESC LIMIT ?"
        p = p + (limit,)
        try:
            rows = await asyncio.to_thread(_slot_db_query, slot, sql, p)
        except Exception:
            continue
        for t in rows:
            t = {k: v for k, v in t.items() if k != "id"}
            t["when"] = _ago(t.get("timestamp"))
            for k in ("from_id", "to_id"):
                if t.get(k) in labels:
                    t[k.replace("_id", "_name")] = labels[t[k]]
            t["radio"] = sid
            out.append(t)
    return {"traceroutes": out[:limit]}


async def t_check_action(args, ctx):
    rec = approvals.get(str(args.get("id") or ""))
    if not rec:
        raise ToolError("No such request.")
    return _approval_view(rec)


def _approval_view(rec: Dict[str, Any]) -> Dict[str, Any]:
    msg = {
        "pending": "Waiting for a person to approve it in MeshDash.",
        "approved": "Approved — running now.",
        "done": "Done.",
        "failed": "Approved, but it failed.",
        "rejected": "A person declined it. Do not retry unless asked.",
        "expired": "Nobody approved it in time; it was not sent.",
    }.get(rec["status"], rec["status"])
    return {"id": rec["id"], "status": rec["status"], "action": rec["action"], "summary": rec["summary"],
            "explanation": msg, "decided_by": rec.get("decided_by"), "result": rec.get("result")}


# ── action tools (human-approved) ─────────────────────────────────────────

def _require_act(ctx):
    tok = ctx.get("token") or {}
    if "act" not in (tok.get("scopes") or []):
        raise ToolError("This connection is read-only. Reconnect with the 'act' permission to request actions.")
    if _is_public(ctx):
        raise ToolError("Actions are not available in the public view.")
    user = ctx.get("user")
    if user is None or (user.role or 1) > 1:
        raise ToolError("Your MeshDash account cannot transmit (operator or admin needed).")


async def _run_approval(action: str, params: Dict[str, Any], summary: str, ctx) -> Dict[str, Any]:
    try:
        rec = await approvals.request(action, params, summary, ctx["user"].username, ctx.get("via", "mcp"))
    except (PermissionError, ValueError) as e:
        raise ToolError(str(e))
    if rec["status"] == "pending":
        rec = await approvals.wait(rec["id"], ai_settings.get().get("approval_timeout_s", 50))
    view = _approval_view(rec)
    if rec["status"] == "pending":
        view["explanation"] = ("Still waiting for approval. A notification was sent. Call check_action with "
                               f"id '{rec['id']}' later to see the outcome — do not resend.")
    return view


def _pick_slot(ctx, slot_id: Optional[str]) -> str:
    slots = _slots(ctx)
    sid = slot_id or ("node_0" if "node_0" in slots else next(iter(slots), None))
    if not sid or sid not in slots:
        raise ToolError("No radio you are allowed to use.")
    return sid


async def t_send_message(args, ctx):
    _require_act(ctx)
    text = str(args.get("text") or "").strip()
    if not text:
        raise ToolError("text is required")
    if len(text.encode("utf-8")) > 200:
        raise ToolError("Too long for one mesh message (200 bytes max). Shorten it.")
    sid = _pick_slot(ctx, args.get("radio"))
    user = ctx["user"]
    if args.get("to_node"):
        target = _find_node(ctx, args["to_node"])
        if not access.dms_allowed(user):
            raise ToolError("Your account cannot send direct messages.")
        dest, ch = target["id"], 0
        where = f"direct message to {_name(target['n'])['long'] or target['id']}"
    else:
        ch = int(args.get("channel") or 0)
        if not 0 <= ch <= 7:
            raise ToolError("channel must be 0-7")
        if not access.channel_allowed(user, sid, ch):
            raise ToolError("Your account cannot use that channel.")
        dest, where = "^all", f"channel {ch}"
    summary = f'Send "{text}" as a {where}'
    return await _run_approval("send_message", {"text": text, "dest": dest, "channel": ch, "slot": sid}, summary, ctx)


async def t_traceroute(args, ctx):
    _require_act(ctx)
    target = _find_node(ctx, args.get("node"))
    sid = _pick_slot(ctx, args.get("radio") or target["slot"])
    summary = f"Run a traceroute to {_name(target['n'])['long'] or target['id']}"
    return await _run_approval("traceroute", {"node": target["id"], "slot": sid}, summary, ctx)


async def t_request_position(args, ctx):
    _require_act(ctx)
    target = _find_node(ctx, args.get("node"))
    sid = _pick_slot(ctx, args.get("radio") or target["slot"])
    summary = f"Ask {_name(target['n'])['long'] or target['id']} for its position"
    return await _run_approval("request_position", {"node": target["id"], "slot": sid}, summary, ctx)


# executors run only after approval
async def _x_send_message(p):
    slot = (getattr(g, "NODE_REGISTRY", {}) or {}).get(p["slot"])
    cm = getattr(slot, "connection_manager", None)
    if cm is None or not hasattr(cm, "sendText"):
        raise RuntimeError("Radio not available")
    pkt = await cm.sendText(p["text"], destinationId=p["dest"], channelIndex=int(p["channel"]), wantAck=p["dest"] != "^all")
    if pkt is None:
        raise RuntimeError("Radio did not accept the message (not connected?)")
    return {"sent": True, "packet_id": getattr(pkt, "id", None)}


async def _x_traceroute(p):
    from core.routes.node_routes import run_traceroute
    from core.routes.schemas import TracerouteRequest, User
    res = await run_traceroute(TracerouteRequest(node_id=p["node"], slot_id=p["slot"]), User(username="__ai__", role=1))
    return res if isinstance(res, dict) else {"result": res}


async def _x_request_position(p):
    slot = (getattr(g, "NODE_REGISTRY", {}) or {}).get(p["slot"])
    cm = getattr(slot, "connection_manager", None)
    iface = getattr(cm, "interface", None)
    if iface is None:
        raise RuntimeError("Radio not available")
    await asyncio.to_thread(iface.sendPosition, destinationId=p["node"], wantResponse=True)
    return {"requested": True, "note": "The node's reply (if any) will update its position within a minute."}


approvals.register_action("send_message", _x_send_message, "send_message")
approvals.register_action("traceroute", _x_traceroute, "traceroute")
approvals.register_action("request_position", _x_request_position, "request_position")


# ── registry ──────────────────────────────────────────────────────────────

def _obj(props: Dict[str, Any], required: Optional[List[str]] = None) -> Dict[str, Any]:
    s = {"type": "object", "properties": props, "additionalProperties": False}
    if required:
        s["required"] = required
    return s


CORE_TOOLS: List[Dict[str, Any]] = [
    {"name": "mesh_overview", "title": "Mesh overview", "scope": "read", "handler": t_mesh_overview,
     "description": "Start here. Radios, connection state, how many nodes were heard recently, the latest notable events and pending approvals.",
     "input_schema": _obj({})},
    {"name": "list_nodes", "title": "List nodes", "scope": "read", "handler": t_list_nodes,
     "description": "Nodes heard recently with role, hops, SNR, battery and channel use. Filter by name/id text or role (ROUTER, CLIENT, …).",
     "input_schema": _obj({"query": {"type": "string"}, "role": {"type": "string"},
                           "heard_within_hours": {"type": "number", "default": 24}, "limit": {"type": "integer", "default": 50}})},
    {"name": "get_node", "title": "Node details", "scope": "read", "handler": t_get_node,
     "description": "Everything about one node: identity, telemetry, position, neighbours, recent traceroutes and events. Accepts id, short or long name.",
     "input_schema": _obj({"node": {"type": "string"}}, ["node"])},
    {"name": "node_history", "title": "Node metric history", "scope": "read", "handler": t_node_history,
     "description": "A node's metric over time with min/max/average, trend per hour and up to 48 points. Metrics: battery, voltage, channel_util, air_util_tx, temperature, humidity, pressure.",
     "input_schema": _obj({"node": {"type": "string"}, "metric": {"type": "string", "enum": list(_METRIC_COLS)},
                           "hours": {"type": "number", "default": 24}}, ["node"])},
    {"name": "recent_messages", "title": "Recent messages", "scope": "read", "handler": t_recent_messages,
     "description": "Text messages heard on the mesh, newest first. Filter by channel number, node, or text.",
     "input_schema": _obj({"hours": {"type": "number", "default": 24}, "channel": {"type": "integer"}, "node": {"type": "string"},
                           "query": {"type": "string"}, "limit": {"type": "integer", "default": 30}})},
    {"name": "get_events", "title": "Event journal", "scope": "read", "handler": t_get_events,
     "description": "Notable events: new nodes, nodes back or gone quiet, low batteries, possible emergencies, radio connection changes, busy channel. Use it for 'what changed?'.",
     "input_schema": _obj({"since_hours": {"type": "number", "default": 24},
                           "kinds": {"type": "array", "items": {"type": "string"}},
                           "min_severity": {"type": "string", "enum": ["info", "notice", "warning", "critical"]},
                           "node": {"type": "string"}, "limit": {"type": "integer", "default": 50}})},
    {"name": "mesh_health", "title": "Mesh health check", "scope": "read", "handler": t_mesh_health,
     "description": "Ranked problems right now: low batteries, quiet routers, busy channels, chatty nodes, weak direct links.",
     "input_schema": _obj({})},
    {"name": "list_traceroutes", "title": "Recent traceroutes", "scope": "read", "handler": t_list_traceroutes,
     "description": "Stored traceroute results, optionally for one node.",
     "input_schema": _obj({"node": {"type": "string"}, "limit": {"type": "integer", "default": 10}})},
    {"name": "check_action", "title": "Check a requested action", "scope": "read", "handler": t_check_action,
     "description": "Status of an action you asked for earlier (pending, done, declined, expired).",
     "input_schema": _obj({"id": {"type": "string"}}, ["id"])},
    {"name": "send_message", "title": "Send a mesh message", "scope": "act", "handler": t_send_message,
     "description": "Ask to send a text message on a channel or directly to one node. A person must approve it in MeshDash before it transmits. Max 200 bytes. Never retry a declined request.",
     "input_schema": _obj({"text": {"type": "string"}, "channel": {"type": "integer", "default": 0},
                           "to_node": {"type": "string"}, "radio": {"type": "string"}}, ["text"])},
    {"name": "traceroute", "title": "Traceroute a node", "scope": "act", "handler": t_traceroute,
     "description": "Ask to run a traceroute to a node (transmits; needs approval unless the owner allows it automatically).",
     "input_schema": _obj({"node": {"type": "string"}, "radio": {"type": "string"}}, ["node"])},
    {"name": "request_position", "title": "Request a node's position", "scope": "act", "handler": t_request_position,
     "description": "Ask a node to send its position (transmits; needs approval unless the owner allows it automatically).",
     "input_schema": _obj({"node": {"type": "string"}, "radio": {"type": "string"}}, ["node"])},
]

_PUBLIC_OK = {"mesh_overview", "list_nodes", "get_node", "get_events"}


def _plugin_tools() -> List[Dict[str, Any]]:
    out = []
    reg = getattr(g, "PLUGIN_REGISTRY", {}) or {}
    for pid, entry in list(reg.items()):
        if entry.get("status") != "running":
            continue
        mod = entry.get("module")
        defs = getattr(mod, "MCP_TOOLS", None) if mod else None
        if not isinstance(defs, list):
            continue
        for d in defs:
            try:
                name = f"{pid}__{d['name']}"
                if not _TOOL_NAME.match(name) or not callable(d.get("handler")):
                    continue
                out.append({"name": name, "title": d.get("title") or d["name"].replace("_", " ").title(),
                            "description": f"[{entry.get('manifest', {}).get('name', pid)} plugin] " + str(d.get("description", ""))[:900],
                            "input_schema": d.get("input_schema") or _obj({}),
                            "scope": "act" if d.get("scope") == "act" else "read",
                            "handler": d["handler"], "plugin": pid})
            except Exception as e:
                logger.debug("bad MCP tool in %s: %s", pid, e)
    return out


def available_tools(ctx: Dict[str, Any]) -> List[Dict[str, Any]]:
    tools = CORE_TOOLS + _plugin_tools()
    scopes = (ctx.get("token") or {}).get("scopes") or ["read"]
    out = []
    for t in tools:
        if _is_public(ctx) and (t["name"] not in _PUBLIC_OK):
            continue
        if t["scope"] == "act" and "act" not in scopes:
            continue
        if t.get("plugin") and not access.plugin_allowed(ctx.get("user"), t["plugin"]):
            continue
        out.append(t)
    return out


def describe(t: Dict[str, Any]) -> Dict[str, Any]:
    ro = t["scope"] == "read"
    return {"name": t["name"], "title": t.get("title"), "description": t["description"],
            "inputSchema": t["input_schema"],
            "annotations": {"title": t.get("title"), "readOnlyHint": ro, "destructiveHint": False,
                            "idempotentHint": ro, "openWorldHint": not ro}}


async def call(name: str, args: Dict[str, Any], ctx: Dict[str, Any]) -> Any:
    t = next((x for x in available_tools(ctx) if x["name"] == name), None)
    if t is None:
        raise ToolError(f"Unknown or unavailable tool '{name}'.")
    if not isinstance(args, dict):
        raise ToolError("arguments must be an object")
    if t.get("plugin") and t["scope"] == "act":
        _require_act(ctx)
        action = f"plugin:{t['plugin']}:{t['name']}"
        handler = t["handler"]

        async def _exec(p, _h=handler):
            r = _h(p.get("args") or {}, {"via": "approved"})
            return await r if inspect.isawaitable(r) else r
        approvals.register_action(action, _exec)
        return await _run_approval(action, {"args": args}, f"{t['title']}: {json.dumps(args)[:200]}", ctx)
    res = t["handler"](args, ctx)
    if inspect.isawaitable(res):
        res = await res
    return res


# ── prompts & resources ───────────────────────────────────────────────────

PROMPTS = [
    {"name": "morning_report", "title": "Morning mesh report",
     "description": "A short, friendly report on how the mesh did overnight and what needs attention.",
     "arguments": []},
    {"name": "node_trouble", "title": "Why is this node unreachable?",
     "description": "Investigate one node: when it was last heard, its battery and links, and the likely cause.",
     "arguments": [{"name": "node", "description": "Node id or name", "required": True}]},
    {"name": "what_changed", "title": "What changed?",
     "description": "Everything notable since a given number of hours ago.",
     "arguments": [{"name": "hours", "description": "How far back (default 24)", "required": False}]},
]


def prompt_messages(name: str, args: Dict[str, Any]) -> List[Dict[str, Any]]:
    if name == "morning_report":
        text = ("Give me a morning report on my Meshtastic mesh. Use mesh_overview, then mesh_health and "
                "get_events for the last 12 hours. Lead with anything that needs action (low batteries, quiet routers, "
                "possible emergencies), then a one-paragraph summary of activity. Keep it under 200 words, plain English.")
    elif name == "node_trouble":
        node = str(args.get("node") or "").strip()
        if not node:
            raise ToolError("node is required")
        text = (f"The node '{node}' seems unreachable. Investigate with get_node, node_history (battery and voltage over "
                "48 hours), get_events for that node, and list_traceroutes. Explain the most likely cause in plain "
                "English and suggest what to check. Do not request any actions unless I ask.")
    elif name == "what_changed":
        h = args.get("hours") or 24
        text = (f"What changed on my mesh in the last {h} hours? Use get_events and mesh_overview. Group it into "
                "new nodes, nodes that went quiet or came back, battery issues, and anything unusual.")
    else:
        raise ToolError(f"Unknown prompt '{name}'")
    return [{"role": "user", "content": {"type": "text", "text": text}}]


RESOURCES = [
    {"uri": "meshdash://overview", "name": "Mesh overview", "mimeType": "application/json",
     "description": "Radios, node counts and the latest events."},
    {"uri": "meshdash://events/recent", "name": "Recent events", "mimeType": "application/json",
     "description": "The event journal for the last 24 hours."},
    {"uri": "meshdash://health", "name": "Mesh health", "mimeType": "application/json",
     "description": "Current problems, most serious first."},
]


async def read_resource(uri: str, ctx: Dict[str, Any]) -> Any:
    if uri == "meshdash://overview":
        return await t_mesh_overview({}, ctx)
    if uri == "meshdash://events/recent":
        return await t_get_events({"since_hours": 24, "limit": 200}, ctx)
    if uri == "meshdash://health":
        return await t_mesh_health({}, ctx)
    raise ToolError(f"Unknown resource '{uri}'")
