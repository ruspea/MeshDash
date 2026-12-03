# Auto-extracted from meshtastic_dashboard.py
import core.globals as g
import asyncio
import base64
import json
import logging
import math
import secrets
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import jwt
from fastapi import Depends, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from passlib.context import CryptContext
from pydantic import BaseModel as PydanticBaseModel

from core.routes.schemas import User

logger = logging.getLogger(__name__)

ALGORITHM = "HS256"
CSRF_TOKEN_BYTES = 32
pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

try:
    import pyotp
    import qrcode
    _HAS_TOTP = True
except ImportError:
    _HAS_TOTP = False
    pyotp = None
    qrcode = None

try:
    from jwt import PyJWTError as JWTError
except ImportError:
    from jwt.exceptions import InvalidTokenError as JWTError

PYDANTIC_V2 = hasattr(PydanticBaseModel, "model_dump")


def verify_password(plain_password: str, hashed_password: str) -> bool:
    try:
        return pwd_context.verify(plain_password, hashed_password)
    except Exception:
        # Unknown/legacy/corrupt hash formats must fail closed, not 500 the login route
        return False


def get_password_hash(password: str) -> str:
    return pwd_context.hash(password)


def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    to_encode = data.copy()
    expire = datetime.now(timezone.utc) + (
        expires_delta if expires_delta else timedelta(minutes=g.AUTH_TOKEN_EXPIRE_MINUTES)
    )
    to_encode.update({"exp": expire, "iat": datetime.now(timezone.utc)})
    return jwt.encode(to_encode, g.AUTH_SECRET_KEY, algorithm=ALGORITHM)


def create_preauth_token(username: str) -> str:
    """Short-lived token for the MFA verification step (90 seconds)."""
    return jwt.encode(
        {"sub": username, "preauth": True, "exp": datetime.now(timezone.utc) + timedelta(seconds=90),
         "iat": datetime.now(timezone.utc)},
        g.AUTH_SECRET_KEY, algorithm=ALGORITHM,
    )


def verify_preauth_token(token: str) -> Optional[str]:
    """Validate a pre-auth token and return the username, or None."""
    try:
        payload = jwt.decode(token, g.AUTH_SECRET_KEY, algorithms=[ALGORITHM])
        if not payload.get("preauth"):
            return None
        return payload.get("sub")
    except JWTError:
        return None


def generate_backup_codes(count: int = 8) -> Tuple[List[str], str]:
    """Generate plaintext backup codes and return (plaintext_list, hashed_json)."""
    codes = [secrets.token_hex(4).upper() for _ in range(count)]
    hashed = [pwd_context.hash(c) for c in codes]
    return codes, json.dumps(hashed)


def verify_totp_code(secret: str, code: str) -> bool:
    """Validate a TOTP code with 1 window for clock drift (RFC 6238)."""
    if not _HAS_TOTP or not pyotp:
        return False
    totp = pyotp.TOTP(secret)
    return totp.verify(code, valid_window=1)


def verify_backup_code(stored_hashes_json: str, code: str) -> Tuple[bool, Optional[str]]:
    """Check a backup code against stored hashes. Returns (valid, updated_json_or_None)."""
    try:
        hashes = json.loads(stored_hashes_json)
    except (json.JSONDecodeError, TypeError):
        return False, None
    for i, h in enumerate(hashes):
        if pwd_context.verify(code.strip().upper(), h):
            hashes.pop(i)
            return True, json.dumps(hashes)
    return False, None


def ensure_serializable(obj: Any) -> Any:
    """Convert any object to JSON-serializable format, handling protobuf objects."""
    if obj is None:
        return None
    if isinstance(obj, PydanticBaseModel):
        return obj.model_dump(mode="json") if PYDANTIC_V2 else obj.dict()
    if hasattr(obj, "DESCRIPTOR") and hasattr(obj, "ListFields"):
        return {field.name: ensure_serializable(value) for field, value in obj.ListFields()}
    if isinstance(obj, dict):
        return {k: ensure_serializable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, deque, set)):
        return [ensure_serializable(item) for item in obj]
    if isinstance(obj, bytes):
        try:
            return obj.decode("utf-8")
        except Exception:
            return f"base64:{base64.b64encode(obj).decode('utf-8')}"
    if isinstance(obj, bool):  # bool is a subclass of int — check before int/float
        return obj
    if isinstance(obj, float):
        # NaN/Infinity are valid Python floats but NOT valid JSON (RFC 8259).
        # FastAPI's JSONResponse (allow_nan=False) 500s on them and plain
        # json.dumps emits a literal NaN token that breaks browser JSON.parse.
        # MQTT telemetry (e.g. a glitching BME sensor) delivers NaN floats, so
        # this is a real-world path — coerce to None instead of poisoning payloads.
        return obj if math.isfinite(obj) else None
    if isinstance(obj, int):
        return obj
    if isinstance(obj, str):
        return obj
    if isinstance(obj, (datetime,)):
        return str(obj)
    if hasattr(obj, "_pb"):
        return str(obj)
    try:
        return str(obj)
    except Exception:
        return None


class LoginRequired(HTTPException):
    """Raised by the auth dependencies when there is no valid session.

    An exception (not a returned RedirectResponse) so a route body can never
    run for an anonymous caller. The app's exception handler turns it into a
    redirect to /login for browser page loads and a 401 for everything else.
    """

    def __init__(self, detail: str = "Not authenticated"):
        super().__init__(status_code=401, detail=detail)


PUBLIC_USERNAME = "public"


async def _user_from_token(request: Request) -> Optional[User]:
    # One resolver for cookie sessions, header JWTs, API/OAuth tokens and the
    # internal service token — see core.access. Cached per request.
    from core.access import resolve_request_user
    return await resolve_request_user(request)


async def get_current_active_user(request: Request) -> User:
    user = await _user_from_token(request)
    if user is not None:
        return user
    if g.PUBLIC_MODE:
        # Public mode: anonymous viewers get a read-only identity.
        return User(username=PUBLIC_USERNAME, disabled=False, role=2)
    raise LoginRequired()


def _generate_csrf_token() -> str:
    return secrets.token_urlsafe(CSRF_TOKEN_BYTES)


async def verify_csrf_request(request: Request) -> None:
    """CSRF check on its own (double-submit cookie pattern).

    Exempt: safe methods, and callers that authenticated with a header
    (API token / bearer JWT) — a browser never attaches those cross-site,
    so there is no ambient credential to forge.
    """
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return
    from core.access import header_authenticated
    if header_authenticated(request):
        return
    cookie_token = request.cookies.get("csrf-token", "")
    header_token = request.headers.get("x-csrf-token", "")
    if not cookie_token or not header_token:
        raise HTTPException(status_code=403, detail="CSRF token missing")
    if not secrets.compare_digest(cookie_token, header_token):
        raise HTTPException(status_code=403, detail="CSRF token mismatch")


async def verify_csrf(request: Request, user: User = Depends(get_current_active_user)):
    """Validate CSRF token on state-changing requests (double-submit cookie pattern).
    GET requests are exempt — they don't change state and plugin bridge pages
    need to read config without CSRF headers."""
    await verify_csrf_request(request)
    return user


async def require_operator(request: Request, user: User = Depends(verify_csrf)) -> User:
    """Actions that transmit or change mesh state: operators and admins."""
    if user.username == PUBLIC_USERNAME or (user.role is not None and user.role >= 2
                                            and user.username != "__c2_bridge__"):
        raise HTTPException(status_code=403, detail="Operator login required")
    return user


async def require_admin(request: Request, user: User = Depends(verify_csrf)) -> User:
    """System-level actions (config, updates, restart, plugins, console).

    Logged-in operators and admins only: never the anonymous public-mode
    viewer, never a spectator account. An API token needs the "admin" scope.
    """
    if user.username == PUBLIC_USERNAME or (user.role is not None and user.role >= 2
                                            and user.username != "__c2_bridge__"):
        raise HTTPException(status_code=403, detail="Administrator login required")
    tok = getattr(request.state, "token", None)
    if tok and "admin" not in (tok.get("scopes") or []):
        raise HTTPException(status_code=403, detail="This token needs the 'admin' scope")
    return user


async def require_full_admin(request: Request, user: User = Depends(verify_csrf)) -> User:
    """Role 0 only (user management, security settings, AI connector setup)."""
    if user.role != 0 or user.username in (PUBLIC_USERNAME, "__c2_bridge__", "__internal__"):
        raise HTTPException(status_code=403, detail="Admin access required")
    tok = getattr(request.state, "token", None)
    if tok and "admin" not in (tok.get("scopes") or []):
        raise HTTPException(status_code=403, detail="This token needs the 'admin' scope")
    return user

