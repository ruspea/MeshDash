"""AI-connector settings (data/ai_connector.json)."""
from __future__ import annotations

import copy
import json
import logging
import os
import threading
from typing import Any, Dict

import core.globals as g

logger = logging.getLogger(__name__)

ACTIONS = ("send_message", "traceroute", "request_position")
APPROVAL_MODES = ("always", "auto", "off")   # always ask · run without asking · not allowed

DEFAULTS: Dict[str, Any] = {
    "enabled": False,              # the /mcp endpoint answers only when on
    "public_base_url": "",         # e.g. https://mesh.example.com (blank = from the request)
    "actions_enabled": False,      # master switch for anything that transmits
    "dry_run": False,              # approved actions are logged but never transmitted
    "approval": {"send_message": "always", "traceroute": "always", "request_position": "always"},
    "approval_timeout_s": 50,      # how long a tool call waits for a human
    "max_actions_per_hour": 10,
    "access_token_hours": 24,
}

_lock = threading.RLock()
_cache: Dict[str, Any] = {}


def _path() -> str:
    data_dir = getattr(g, "DATA_DIR", None) or os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "data")
    return os.path.join(data_dir, "ai_connector.json")


def get() -> Dict[str, Any]:
    with _lock:
        if not _cache:
            raw: Dict[str, Any] = {}
            try:
                with open(_path(), "r", encoding="utf-8") as f:
                    raw = json.load(f)
            except FileNotFoundError:
                pass
            except Exception as e:
                logger.error("ai_connector.json unreadable (%s) — connector stays off", e)
                raw = {"enabled": False}
            s = copy.deepcopy(DEFAULTS)
            for k, v in raw.items():
                if k == "approval" and isinstance(v, dict):
                    s["approval"].update({a: m for a, m in v.items() if a in ACTIONS and m in APPROVAL_MODES})
                elif k in DEFAULTS:
                    s[k] = v
            _cache.update(s)
        return copy.deepcopy(_cache)


def update(patch: Dict[str, Any]) -> Dict[str, Any]:
    with _lock:
        s = get()
        for k in ("enabled", "actions_enabled", "dry_run"):
            if k in patch:
                s[k] = bool(patch[k])
        if "public_base_url" in patch:
            u = str(patch["public_base_url"] or "").strip().rstrip("/")
            if u and not (u.startswith("https://") or u.startswith("http://localhost") or u.startswith("http://127.0.0.1")):
                raise ValueError("Public address must start with https://")
            s["public_base_url"] = u
        if isinstance(patch.get("approval"), dict):
            for a, m in patch["approval"].items():
                if a not in ACTIONS or m not in APPROVAL_MODES:
                    raise ValueError(f"approval.{a} must be one of {', '.join(APPROVAL_MODES)}")
                s["approval"][a] = m
        if "approval_timeout_s" in patch:
            s["approval_timeout_s"] = int(max(10, min(110, int(patch["approval_timeout_s"]))))
        if "max_actions_per_hour" in patch:
            s["max_actions_per_hour"] = int(max(1, min(120, int(patch["max_actions_per_hour"]))))
        if "access_token_hours" in patch:
            s["access_token_hours"] = int(max(1, min(24 * 30, int(patch["access_token_hours"]))))
        p = _path()
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(s, f, indent=2)
        os.replace(tmp, p)
        _cache.clear()
        _cache.update(s)
        return copy.deepcopy(s)
