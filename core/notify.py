"""
core.notify — tell the humans. One call reaches the open panel (live SSE
toast) and, when the Push Notifications plugin is running, every subscribed
phone/browser. Used for AI-connector approvals and critical mesh events.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, Optional

import core.globals as g

logger = logging.getLogger(__name__)


def _push_plugin():
    reg = getattr(g, "PLUGIN_REGISTRY", {}) or {}
    entry = reg.get("push_notifications") or {}
    if entry.get("status") != "running":
        return None
    mod = entry.get("module")
    return mod if mod is not None and hasattr(mod, "_dispatch") else None


def notify(title: str, body: str, url: str = "/", tag: Optional[str] = None,
           event: str = "md_notice", data: Optional[Dict[str, Any]] = None, push: bool = True) -> None:
    """Fire-and-forget. Safe from any thread."""
    loop = getattr(g, "main_event_loop", None)
    payload = {"title": title, "body": body, "url": url, "tag": tag or event, **(data or {})}
    if loop is not None:
        try:
            from core.broadcast import broadcast_data
            asyncio.run_coroutine_threadsafe(broadcast_data({"event": event, "data": payload}), loop)
        except Exception as e:
            logger.debug("notify SSE failed: %s", e)
    if not push:
        return
    mod = _push_plugin()
    if mod is None:
        return
    try:
        cfg = dict(getattr(mod, "_config", {}) or {})
        if not cfg.get("enabled", True):
            return
    except Exception:
        pass

    def _send():
        try:
            mod._dispatch({"title": title, "body": body, "url": url, "tag": tag or event,
                           "badge": "/static/icons/favicon.ico", "packet_type": event})
        except Exception as e:
            logger.debug("push dispatch failed: %s", e)
    if loop is not None:
        loop.call_soon_threadsafe(lambda: loop.run_in_executor(None, _send))
    else:
        _send()
