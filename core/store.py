"""
core.store — the panel's own small SQLite store.

Lives at data/meshdash_core.db, separate from the per-radio mesh databases
(which are large, pruned on a timer, and per slot). It holds panel state that
is not mesh traffic:

  api_tokens        personal API tokens and OAuth access tokens (hashed)
  oauth_clients     AI-connector clients registered through OAuth
  oauth_codes       one-time authorization codes (PKCE)
  oauth_refresh     refresh tokens (hashed)
  passkeys          WebAuthn credentials
  audit_log         who did what through tokens / the AI connector
  approvals         actions waiting for a human to approve
  events            the event journal ("what happened on the mesh")

One connection guarded by a re-entrant lock: the volume is tiny, and one
connection keeps writes ordered and simple.
"""
import json
import logging
import os
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional

import core.globals as g

logger = logging.getLogger(__name__)

_lock = threading.RLock()
_conn: Optional[sqlite3.Connection] = None
_path: Optional[str] = None

_SCHEMA = [
    """CREATE TABLE IF NOT EXISTS api_tokens (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        username TEXT NOT NULL,
        token_hash TEXT NOT NULL UNIQUE,
        prefix TEXT NOT NULL,
        scopes TEXT NOT NULL DEFAULT '["read"]',
        tier TEXT NOT NULL DEFAULT 'owner',
        kind TEXT NOT NULL DEFAULT 'pat',
        client_id TEXT,
        created_at REAL NOT NULL,
        last_used_at REAL,
        expires_at REAL,
        revoked INTEGER NOT NULL DEFAULT 0
    )""",
    "CREATE INDEX IF NOT EXISTS ix_tokens_user ON api_tokens(username)",
    """CREATE TABLE IF NOT EXISTS oauth_clients (
        client_id TEXT PRIMARY KEY,
        client_name TEXT,
        redirect_uris TEXT NOT NULL,
        created_at REAL NOT NULL,
        last_used_at REAL
    )""",
    """CREATE TABLE IF NOT EXISTS oauth_codes (
        code_hash TEXT PRIMARY KEY,
        client_id TEXT NOT NULL,
        username TEXT NOT NULL,
        redirect_uri TEXT NOT NULL,
        code_challenge TEXT NOT NULL,
        scopes TEXT NOT NULL,
        tier TEXT NOT NULL,
        resource TEXT,
        expires_at REAL NOT NULL,
        used INTEGER NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS oauth_refresh (
        token_hash TEXT PRIMARY KEY,
        client_id TEXT NOT NULL,
        username TEXT NOT NULL,
        scopes TEXT NOT NULL,
        tier TEXT NOT NULL,
        created_at REAL NOT NULL,
        expires_at REAL NOT NULL,
        revoked INTEGER NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS passkeys (
        id TEXT PRIMARY KEY,
        username TEXT NOT NULL,
        public_key BLOB NOT NULL,
        sign_count INTEGER NOT NULL DEFAULT 0,
        name TEXT,
        transports TEXT,
        created_at REAL NOT NULL,
        last_used_at REAL
    )""",
    "CREATE INDEX IF NOT EXISTS ix_passkeys_user ON passkeys(username)",
    """CREATE TABLE IF NOT EXISTS audit_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts REAL NOT NULL,
        actor TEXT,
        via TEXT,
        action TEXT NOT NULL,
        detail TEXT,
        ok INTEGER NOT NULL DEFAULT 1
    )""",
    "CREATE INDEX IF NOT EXISTS ix_audit_ts ON audit_log(ts)",
    """CREATE TABLE IF NOT EXISTS approvals (
        id TEXT PRIMARY KEY,
        created_at REAL NOT NULL,
        expires_at REAL NOT NULL,
        requested_by TEXT,
        via TEXT,
        action TEXT NOT NULL,
        params TEXT NOT NULL,
        summary TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        decided_by TEXT,
        decided_at REAL,
        result TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS ix_approvals_status ON approvals(status)",
    """CREATE TABLE IF NOT EXISTS events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts REAL NOT NULL,
        kind TEXT NOT NULL,
        slot_id TEXT,
        node_id TEXT,
        severity TEXT NOT NULL DEFAULT 'info',
        title TEXT NOT NULL,
        detail TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS ix_events_ts ON events(ts)",
    "CREATE INDEX IF NOT EXISTS ix_events_kind ON events(kind, ts)",
]


def _db_path() -> str:
    data_dir = getattr(g, "DATA_DIR", None) or os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
    os.makedirs(data_dir, exist_ok=True)
    return os.path.join(data_dir, "meshdash_core.db")


def _connect() -> sqlite3.Connection:
    global _conn, _path
    if _conn is not None:
        return _conn
    _path = _db_path()
    conn = sqlite3.connect(_path, timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=30000")
    for stmt in _SCHEMA:
        conn.execute(stmt)
    conn.commit()
    try:
        os.chmod(_path, 0o600)
    except OSError:
        pass
    _conn = conn
    return conn


def execute(sql: str, params: tuple = ()) -> int:
    """Run a write. Returns rowcount (lastrowid for INSERT with AUTOINCREMENT via execute_insert)."""
    with _lock:
        conn = _connect()
        cur = conn.execute(sql, params)
        conn.commit()
        return cur.rowcount


def execute_insert(sql: str, params: tuple = ()) -> int:
    with _lock:
        conn = _connect()
        cur = conn.execute(sql, params)
        conn.commit()
        return cur.lastrowid


def query(sql: str, params: tuple = ()) -> List[Dict[str, Any]]:
    with _lock:
        conn = _connect()
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def one(sql: str, params: tuple = ()) -> Optional[Dict[str, Any]]:
    with _lock:
        conn = _connect()
        r = conn.execute(sql, params).fetchone()
        return dict(r) if r else None


# ── Audit log ─────────────────────────────────────────────────────────────

def audit(action: str, actor: Optional[str] = None, via: Optional[str] = None,
          detail: Any = None, ok: bool = True) -> None:
    """Record an audited action. Never raises: auditing must not break the action."""
    try:
        if detail is not None and not isinstance(detail, str):
            detail = json.dumps(detail, default=str)[:4000]
        execute_insert(
            "INSERT INTO audit_log(ts, actor, via, action, detail, ok) VALUES (?,?,?,?,?,?)",
            (time.time(), actor, via, action, detail, 1 if ok else 0),
        )
    except Exception as e:  # pragma: no cover - defensive
        logger.warning("audit write failed: %s", e)


def prune(max_age_days: int = 90) -> None:
    """Trim old audit and event rows and dead OAuth rows. Called from the hourly pruner."""
    cutoff = time.time() - max_age_days * 86400
    now = time.time()
    try:
        execute("DELETE FROM audit_log WHERE ts < ?", (cutoff,))
        execute("DELETE FROM events WHERE ts < ?", (cutoff,))
        execute("DELETE FROM oauth_codes WHERE expires_at < ?", (now - 3600,))
        execute("DELETE FROM oauth_refresh WHERE expires_at < ? OR revoked = 1", (now - 86400,))
        execute("DELETE FROM approvals WHERE created_at < ?", (cutoff,))
        execute("DELETE FROM api_tokens WHERE kind = 'oauth' AND expires_at IS NOT NULL AND expires_at < ?",
                (now - 86400,))
    except Exception as e:
        logger.warning("core store prune failed: %s", e)
