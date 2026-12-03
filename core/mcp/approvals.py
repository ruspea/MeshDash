"""
Human-in-the-loop actions.

An AI (or any token) asks for something that would transmit — a message, a
traceroute, a position request. Unless policy says "auto", nothing goes on
the air until a person approves it in the panel or from a push notification.

The request is stored, the humans are told, and the tool call waits up to
`approval_timeout_s` for the answer. If nobody answers in time the request
stays open: approving it later still runs it, and the AI can ask for the
result with `check_action`.
"""
from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional

from core import store
from core.mcp import settings as ai_settings

logger = logging.getLogger(__name__)

Executor = Callable[[Dict[str, Any]], Awaitable[Dict[str, Any]]]
_executors: Dict[str, Executor] = {}
_policy_key: Dict[str, str] = {}   # action -> approval-setting key (core actions)
_running: Dict[str, asyncio.Lock] = {}

PENDING_TTL_S = 15 * 60


def register_action(name: str, executor: Executor, policy_key: Optional[str] = None) -> None:
    _executors[name] = executor
    if policy_key:
        _policy_key[name] = policy_key


def known_actions() -> List[str]:
    return sorted(_executors)


def _row(rec: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not rec:
        return None
    out = dict(rec)
    for k in ("params", "result"):
        try:
            out[k] = json.loads(out[k]) if out.get(k) else None
        except Exception:
            pass
    if out["status"] == "pending" and out["expires_at"] < time.time():
        out["status"] = "expired"
    return out


def get(approval_id: str) -> Optional[Dict[str, Any]]:
    return _row(store.one("SELECT * FROM approvals WHERE id = ?", (approval_id,)))


def list_recent(status: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
    if status == "pending":
        rows = store.query("SELECT * FROM approvals WHERE status = 'pending' AND expires_at > ? ORDER BY created_at DESC LIMIT ?",
                           (time.time(), limit))
    else:
        rows = store.query("SELECT * FROM approvals ORDER BY created_at DESC LIMIT ?", (limit,))
    return [_row(r) for r in rows]


def _actions_last_hour() -> int:
    r = store.one("SELECT COUNT(*) AS c FROM approvals WHERE status IN ('done','approved') AND decided_at > ?",
                  (time.time() - 3600,))
    return int(r["c"]) if r else 0


def policy_for(action: str) -> str:
    s = ai_settings.get()
    if not s.get("actions_enabled"):
        return "off"
    key = _policy_key.get(action)
    if key:
        return s["approval"].get(key, "always")
    return "always"  # plugin actions always need a human


async def request(action: str, params: Dict[str, Any], summary: str, requested_by: str, via: str) -> Dict[str, Any]:
    """Create (and maybe auto-run) an action. Returns the approval record."""
    if action not in _executors:
        raise ValueError(f"Unknown action '{action}'")
    mode = policy_for(action)
    if mode == "off":
        raise PermissionError("Actions are switched off in MeshDash (AI Connector → Actions).")
    s = ai_settings.get()
    if _actions_last_hour() >= int(s.get("max_actions_per_hour", 10)):
        raise PermissionError("Hourly action limit reached — try again later.")
    aid = secrets.token_hex(6)
    now = time.time()
    store.execute(
        "INSERT INTO approvals(id, created_at, expires_at, requested_by, via, action, params, summary, status)"
        " VALUES (?,?,?,?,?,?,?,?, 'pending')",
        (aid, now, now + PENDING_TTL_S, requested_by, via, action, json.dumps(params), summary[:500]))
    store.audit("action.requested", actor=requested_by, via=via, detail={"id": aid, "action": action, "summary": summary})
    if mode == "auto":
        return await decide(aid, True, "auto-approve policy", via="policy")
    try:
        from core.notify import notify
        notify("Approval needed", f"{requested_by} wants to: {summary}", url="/?view=ai", tag=f"approval-{aid}",
               event="approval_request", data={"id": aid, "action": action, "summary": summary, "requested_by": requested_by})
    except Exception as e:
        logger.debug("approval notify failed: %s", e)
    return get(aid)


async def decide(approval_id: str, approve: bool, decided_by: str, via: str = "panel") -> Dict[str, Any]:
    lock = _running.setdefault(approval_id, asyncio.Lock())
    async with lock:
        rec = get(approval_id)
        if not rec:
            raise KeyError("No such request")
        if rec["status"] != "pending":
            return rec
        now = time.time()
        if not approve:
            store.execute("UPDATE approvals SET status='rejected', decided_by=?, decided_at=? WHERE id=?",
                          (decided_by, now, approval_id))
            store.audit("action.rejected", actor=decided_by, via=via, detail={"id": approval_id, "action": rec["action"]})
            return get(approval_id)
        store.execute("UPDATE approvals SET status='approved', decided_by=?, decided_at=? WHERE id=?",
                      (decided_by, now, approval_id))
        s = ai_settings.get()
        try:
            if s.get("dry_run"):
                result = {"dry_run": True, "note": "Dry run is on: approved and logged, nothing transmitted."}
            else:
                result = await _executors[rec["action"]](rec["params"] or {})
            status = "done"
        except Exception as e:
            result = {"error": str(e)}
            status = "failed"
        store.execute("UPDATE approvals SET status=?, result=? WHERE id=?",
                      (status, json.dumps(result, default=str)[:4000], approval_id))
        store.audit("action." + status, actor=decided_by, via=via,
                    detail={"id": approval_id, "action": rec["action"], "result": result}, ok=(status == "done"))
    _running.pop(approval_id, None)
    return get(approval_id)


async def wait(approval_id: str, timeout_s: float) -> Dict[str, Any]:
    end = time.time() + timeout_s
    while True:
        rec = get(approval_id)
        if rec is None or rec["status"] not in ("pending", "approved"):
            return rec
        if time.time() >= end:
            return rec
        await asyncio.sleep(1.0)
