"""
core.webauthn — passkeys, with no new dependencies.

Implements the server side of WebAuthn Level 2 for the two ceremonies:
registration (navigator.credentials.create) and authentication
(navigator.credentials.get). Attestation is "none": we trust the browser, as
every mainstream passkey deployment does, and verify every signature after.

Checks on every ceremony: ceremony type, one-time challenge (5 min), exact
origin, RP ID hash, user-present flag, signature (ES256 / RS256 / EdDSA) and
the signature counter (a counter that goes backwards means a cloned key).
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import struct
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, padding, rsa

CHALLENGE_TTL = 300


class WebAuthnError(Exception):
    pass


def b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64u(s: str) -> bytes:
    s = str(s or "")
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


# ── minimal CBOR decoder (RFC 8949 subset used by WebAuthn) ───────────────

def _cbor(data: bytes, i: int = 0) -> Tuple[Any, int]:
    if i >= len(data):
        raise WebAuthnError("truncated CBOR")
    ib = data[i]
    major, info = ib >> 5, ib & 0x1F
    i += 1
    if info < 24:
        val = info
    elif info == 24:
        val = data[i]; i += 1
    elif info == 25:
        val = struct.unpack(">H", data[i:i + 2])[0]; i += 2
    elif info == 26:
        if major == 7:
            return struct.unpack(">f", data[i:i + 4])[0], i + 4
        val = struct.unpack(">I", data[i:i + 4])[0]; i += 4
    elif info == 27:
        if major == 7:
            return struct.unpack(">d", data[i:i + 8])[0], i + 8
        val = struct.unpack(">Q", data[i:i + 8])[0]; i += 8
    else:
        raise WebAuthnError("indefinite-length CBOR not supported")
    if major == 0:
        return val, i
    if major == 1:
        return -1 - val, i
    if major == 2:
        return bytes(data[i:i + val]), i + val
    if major == 3:
        return data[i:i + val].decode("utf-8"), i + val
    if major == 4:
        out = []
        for _ in range(val):
            item, i = _cbor(data, i)
            out.append(item)
        return out, i
    if major == 5:
        m = {}
        for _ in range(val):
            k, i = _cbor(data, i)
            v, i = _cbor(data, i)
            m[k] = v
        return m, i
    if major == 6:
        return _cbor(data, i)  # ignore tag
    if major == 7:
        return {20: False, 21: True, 22: None}.get(val), i
    raise WebAuthnError("bad CBOR")


def cbor_decode(data: bytes) -> Any:
    v, _ = _cbor(data, 0)
    return v


def cbor_decode_prefix(data: bytes) -> Tuple[Any, int]:
    return _cbor(data, 0)


# ── COSE keys ─────────────────────────────────────────────────────────────

def _verify(cose: Dict[int, Any], sig: bytes, msg: bytes) -> None:
    kty, alg = cose.get(1), cose.get(3)
    try:
        if kty == 2 and alg == -7:  # EC2 P-256 / ES256
            if cose.get(-1) != 1:
                raise WebAuthnError("unsupported curve")
            pub = ec.EllipticCurvePublicNumbers(int.from_bytes(cose[-2], "big"), int.from_bytes(cose[-3], "big"),
                                                ec.SECP256R1()).public_key()
            pub.verify(sig, msg, ec.ECDSA(hashes.SHA256()))
        elif kty == 3 and alg == -257:  # RSA / RS256
            pub = rsa.RSAPublicNumbers(int.from_bytes(cose[-2], "big"), int.from_bytes(cose[-1], "big")).public_key()
            pub.verify(sig, msg, padding.PKCS1v15(), hashes.SHA256())
        elif kty == 1 and alg == -8:  # OKP Ed25519 / EdDSA
            ed25519.Ed25519PublicKey.from_public_bytes(cose[-2]).verify(sig, msg)
        else:
            raise WebAuthnError(f"unsupported key type {kty}/{alg}")
    except InvalidSignature:
        raise WebAuthnError("signature does not verify")


def _check_key(cose: Dict[int, Any]) -> None:
    kty, alg = cose.get(1), cose.get(3)
    if (kty, alg) not in ((2, -7), (3, -257), (1, -8)):
        raise WebAuthnError("passkey uses an unsupported algorithm")


# ── authenticator data ────────────────────────────────────────────────────

def parse_auth_data(ad: bytes) -> Dict[str, Any]:
    if len(ad) < 37:
        raise WebAuthnError("authenticator data too short")
    out: Dict[str, Any] = {"rp_id_hash": ad[:32], "flags": ad[32], "sign_count": struct.unpack(">I", ad[33:37])[0]}
    if out["flags"] & 0x40:  # AT: attested credential data
        if len(ad) < 55:
            raise WebAuthnError("attested data too short")
        cred_len = struct.unpack(">H", ad[53:55])[0]
        cred_id = ad[55:55 + cred_len]
        key, used = cbor_decode_prefix(ad[55 + cred_len:])
        out.update({"aaguid": ad[37:53], "credential_id": cred_id, "public_key": ad[55 + cred_len:55 + cred_len + used],
                    "cose": key})
    return out


# ── challenges ────────────────────────────────────────────────────────────

_challenges: Dict[str, Tuple[bytes, float, Dict[str, Any]]] = {}
_clock = threading.Lock()


def new_challenge(meta: Optional[Dict[str, Any]] = None) -> Tuple[str, bytes]:
    cid = secrets.token_urlsafe(16)
    ch = secrets.token_bytes(32)
    with _clock:
        now = time.time()
        for k in [k for k, v in _challenges.items() if v[1] < now]:
            _challenges.pop(k, None)
        if len(_challenges) > 2000:
            raise WebAuthnError("too many sign-in attempts in progress — try again shortly")
        _challenges[cid] = (ch, now + CHALLENGE_TTL, meta or {})
    return cid, ch


def take_challenge(cid: str) -> Tuple[bytes, Dict[str, Any]]:
    with _clock:
        v = _challenges.pop(cid or "", None)
    if not v or v[1] < time.time():
        raise WebAuthnError("this sign-in request expired — try again")
    return v[0], v[2]


def _client_data(raw_b64: str, ctype: str, challenge: bytes, origin: str) -> bytes:
    raw = unb64u(raw_b64)
    try:
        cd = json.loads(raw.decode("utf-8"))
    except Exception:
        raise WebAuthnError("bad client data")
    if cd.get("type") != ctype:
        raise WebAuthnError("wrong ceremony type")
    if not secrets.compare_digest(unb64u(cd.get("challenge", "")), challenge):
        raise WebAuthnError("challenge mismatch")
    if cd.get("origin") != origin:
        raise WebAuthnError(f"origin mismatch ({cd.get('origin')} ≠ {origin})")
    if cd.get("crossOrigin"):
        raise WebAuthnError("cross-origin ceremony refused")
    return raw


# ── ceremonies ────────────────────────────────────────────────────────────

def registration_options(rp_id: str, username: str, existing_ids: List[str], meta: Dict[str, Any]) -> Dict[str, Any]:
    cid, ch = new_challenge({**meta, "username": username, "rp_id": rp_id})
    return {
        "challengeId": cid,
        "publicKey": {
            "challenge": b64u(ch),
            "rp": {"id": rp_id, "name": "MeshDash"},
            "user": {"id": b64u(hashlib.sha256(("md:" + username).encode()).digest()[:16]),
                     "name": username, "displayName": username},
            "pubKeyCredParams": [{"type": "public-key", "alg": -7}, {"type": "public-key", "alg": -8},
                                 {"type": "public-key", "alg": -257}],
            "timeout": 120000,
            "attestation": "none",
            "authenticatorSelection": {"residentKey": "preferred", "requireResidentKey": False,
                                       "userVerification": "preferred"},
            "excludeCredentials": [{"type": "public-key", "id": i} for i in existing_ids],
        },
    }


def verify_registration(cred: Dict[str, Any], challenge: bytes, origin: str, rp_id: str) -> Dict[str, Any]:
    resp = cred.get("response") or {}
    _client_data(resp.get("clientDataJSON", ""), "webauthn.create", challenge, origin)
    att = cbor_decode(unb64u(resp.get("attestationObject", "")))
    if not isinstance(att, dict) or "authData" not in att:
        raise WebAuthnError("bad attestation object")
    ad = parse_auth_data(att["authData"])
    if not secrets.compare_digest(ad["rp_id_hash"], hashlib.sha256(rp_id.encode()).digest()):
        raise WebAuthnError("passkey is for a different site")
    if not ad["flags"] & 0x01:
        raise WebAuthnError("user presence not confirmed")
    if "cose" not in ad:
        raise WebAuthnError("no credential in response")
    _check_key(ad["cose"])
    cred_id = b64u(ad["credential_id"])
    if cred.get("id") and cred["id"] != cred_id:
        raise WebAuthnError("credential id mismatch")
    return {"id": cred_id, "public_key": ad["public_key"], "sign_count": ad["sign_count"],
            "transports": resp.get("transports") or []}


def authentication_options(rp_id: str, meta: Dict[str, Any], allow_ids: Optional[List[str]] = None) -> Dict[str, Any]:
    cid, ch = new_challenge({**meta, "rp_id": rp_id})
    pk: Dict[str, Any] = {"challenge": b64u(ch), "rpId": rp_id, "timeout": 120000, "userVerification": "preferred"}
    if allow_ids:
        pk["allowCredentials"] = [{"type": "public-key", "id": i} for i in allow_ids]
    return {"challengeId": cid, "publicKey": pk}


def verify_authentication(cred: Dict[str, Any], stored: Dict[str, Any], challenge: bytes, origin: str,
                          rp_id: str) -> int:
    """Verify an assertion against the stored credential. Returns the new sign count."""
    resp = cred.get("response") or {}
    raw_cd = _client_data(resp.get("clientDataJSON", ""), "webauthn.get", challenge, origin)
    ad_raw = unb64u(resp.get("authenticatorData", ""))
    ad = parse_auth_data(ad_raw)
    if not secrets.compare_digest(ad["rp_id_hash"], hashlib.sha256(rp_id.encode()).digest()):
        raise WebAuthnError("passkey is for a different site")
    if not ad["flags"] & 0x01:
        raise WebAuthnError("user presence not confirmed")
    cose = cbor_decode(stored["public_key"])
    _verify(cose, unb64u(resp.get("signature", "")), ad_raw + hashlib.sha256(raw_cd).digest())
    old, new = int(stored.get("sign_count") or 0), ad["sign_count"]
    if old and new and new <= old:
        raise WebAuthnError("this passkey's counter went backwards — it may have been copied")
    return new
