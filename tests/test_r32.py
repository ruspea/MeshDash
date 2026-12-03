"""R3.2 unit tests: privacy engine, access/tokens, passkeys, automation engine,
MQTT hub inspection, solar model, coverage line of sight.

Run from the repo root:  python -m pytest -q tests/test_r32.py
Every test uses a throw-away data directory; nothing touches a real panel.
"""
import base64
import hashlib
import importlib.util
import json
import math
import os
import random
import struct
import sys
import time

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

import core.globals as g  # noqa: E402


def _load_plugin(pid):
    spec = importlib.util.spec_from_file_location(f"t_{pid}", os.path.join(REPO, "plugins", pid, "main.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(g, "DATA_DIR", str(tmp_path), raising=False)
    monkeypatch.setattr(g, "NODE_REGISTRY", {}, raising=False)
    from core import store, privacy
    store._conn = None
    privacy._settings = None
    privacy._cache.clear()
    privacy._cell_memory.clear()
    yield tmp_path
    if store._conn is not None:
        store._conn.close()
        store._conn = None
    privacy._settings = None


# ── privacy ───────────────────────────────────────────────────────────────

def _node(lat, lon, heard=None, role="CLIENT", pbits=None, long_name="Alice Home"):
    n = {"latitude": lat, "longitude": lon, "lastHeard": heard or time.time(), "short_name": "AH",
         "long_name": long_name, "role": role, "hw_model": "HELTEC_V3", "voltage": 3.9,
         "deviceMetrics": {"batteryLevel": 80, "voltage": 3.9}, "snr": 5.0,
         "user": {"publicKey": "secret-key"}, "position": {}}
    if pbits is not None:
        n["position"]["precisionBits"] = pbits
    return n


def test_privacy_allow_list_and_blur(data_dir):
    from core import privacy
    s = privacy.get_settings()
    p = privacy.project_node("!a1", _node(50.83, -1.07), "public", s, time.time(), None)
    assert set(p) <= {"id", "short_name", "role", "hw_model", "last_heard", "online", "hops_away", "position",
                      "infrastructure", "long_name", "battery"}
    assert "long_name" not in p and "secret-key" not in json.dumps(p)
    d = privacy.haversine_m(p["position"]["lat"], p["position"]["lon"], 50.83, -1.07)
    assert 0 < d <= p["position"]["accuracy_m"] + 5


def test_privacy_hysteresis_no_edge_flip(data_dir):
    from core import privacy
    secret = "x" * 64
    a = privacy.blur_point("!n", 50.8, -1.0, 1500, secret)
    random.seed(3)
    outs = {privacy.blur_point("!n", 50.8 + random.uniform(-0.002, 0.002), -1.0 + random.uniform(-0.002, 0.002), 1500, secret)
            for _ in range(200)}
    assert outs == {a}  # GPS wobble never moves the public point


def test_privacy_owner_precision_respected(data_dir):
    from core import privacy
    s = privacy.get_settings()
    privacy.set_node_policy("!p", "exact")
    s = privacy.get_settings()
    p = privacy.project_node("!p", _node(50.83, -1.07, pbits=13), "public", s, time.time(), None)
    assert p["position"]["accuracy_m"] >= 4000  # 13 bits ≈ 5.8 km cell; never shown sharper


def test_privacy_zone_and_hidden(data_dir):
    from core import privacy
    privacy.add_zone("Home", 50.83, -1.07, 400, "hide")
    s = privacy.get_settings()
    assert privacy.project_node("!z", _node(50.8301, -1.0701), "public", s, time.time(), None) is None
    privacy.set_node_policy("!h", "hidden")
    s = privacy.get_settings()
    assert privacy.project_node("!h", _node(51.5, -0.1), "public", s, time.time(), None) is None


def test_privacy_friends_links(data_dir):
    from core import privacy
    tok, rec = privacy.create_link("pals", 1)
    assert privacy.resolve_link(tok)["id"] == rec["id"]
    privacy.revoke_link(rec["id"])
    assert privacy.resolve_link(tok) is None
    assert privacy.resolve_link("nope") is None


def test_privacy_legacy_projection_fails_closed(data_dir):
    from core import privacy
    with pytest.raises(privacy.NotPublic):
        privacy.project_legacy("/api/messages/history", [], "public")
    ch = privacy.project_legacy("/api/channels", [{"index": 1, "name": "Club", "psk": "c2VjcmV0", "role": "2"}], "public")
    assert ch == [{"index": 1, "name": "Club", "role": "2"}]


# ── access & tokens ───────────────────────────────────────────────────────

def test_tokens_roundtrip(data_dir):
    from core import access
    plain, rec = access.create_token("russ", "ha", ["read"], "owner", 1)
    assert plain.startswith("mdk_") and rec["scopes"] == ["read"]
    got = access.lookup_token(plain)
    assert got and got["username"] == "russ"
    assert access.lookup_token(plain[:-1] + ("A" if plain[-1] != "A" else "B")) is None
    access.revoke_token(rec["id"])
    assert access.lookup_token(plain) is None


def test_permissions_and_message_filter():
    from core import access
    from core.routes.schemas import User
    p = access.parse_permissions({"slots": ["node_0"], "channels": {"node_0": [1, 9, "x"]}, "dms": False})
    assert p == {"slots": ["node_0"], "channels": {"node_0": [1]}, "dms": False}
    u = User(username="g", role=2, permissions=p)
    msgs = [{"to_id": "^all", "channel": 0}, {"to_id": "^all", "channel": 1}, {"to_id": "!abcd1234", "channel": 0}]
    assert access.filter_messages_for(u, "node_0", msgs) == [msgs[1]]
    assert not access.slot_allowed(u, "node_1") and access.slot_allowed(u, "node_0")


def test_public_paths():
    from core import access
    assert access.is_public_path("/login") and access.is_public_path("/api/public/map")
    assert not access.is_public_path("/api/nodes") and not access.is_public_path("/api/channels")
    access.register_plugin_public_paths("share_map", "/api/plugins/share_map", ["/w/*"])
    assert access.is_public_path("/api/plugins/share_map/w/abc")
    assert not access.is_public_path("/api/plugins/share_map/widgets")


# ── passkeys ──────────────────────────────────────────────────────────────

def _cbor(o):
    def hdr(m, n):
        if n < 24:
            return bytes([m << 5 | n])
        if n < 256:
            return bytes([m << 5 | 24, n])
        return bytes([m << 5 | 25]) + struct.pack(">H", n)
    if isinstance(o, int):
        return hdr(0, o) if o >= 0 else hdr(1, -1 - o)
    if isinstance(o, bytes):
        return hdr(2, len(o)) + o
    if isinstance(o, str):
        return hdr(3, len(o.encode())) + o.encode()
    if isinstance(o, dict):
        return hdr(5, len(o)) + b"".join(_cbor(k) + _cbor(v) for k, v in o.items())
    raise TypeError(o)


def test_webauthn_register_and_login():
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from core import webauthn as wa
    key = ec.generate_private_key(ec.SECP256R1())
    n = key.public_key().public_numbers()
    cose = _cbor({1: 2, 3: -7, -1: 1, -2: n.x.to_bytes(32, "big"), -3: n.y.to_bytes(32, "big")})
    rp, origin, cid = "mesh.example", "https://mesh.example", os.urandom(16)
    opts = wa.registration_options(rp, "russ", [], {"origin": origin})
    ch, meta = wa.take_challenge(opts["challengeId"])
    cd = json.dumps({"type": "webauthn.create", "challenge": opts["publicKey"]["challenge"], "origin": origin}).encode()
    ad = hashlib.sha256(rp.encode()).digest() + b"\x45" + struct.pack(">I", 0) + b"\0" * 16 + struct.pack(">H", 16) + cid + cose
    att = _cbor({"fmt": "none", "attStmt": {}, "authData": ad})
    reg = wa.verify_registration({"id": wa.b64u(cid), "response": {"clientDataJSON": wa.b64u(cd), "attestationObject": wa.b64u(att)}},
                                 ch, origin, rp)
    stored = {"public_key": reg["public_key"], "sign_count": 0}

    def assertion(count, origin_=origin):
        o = wa.authentication_options(rp, {"origin": origin})
        c, _ = wa.take_challenge(o["challengeId"])
        cdj = json.dumps({"type": "webauthn.get", "challenge": o["publicKey"]["challenge"], "origin": origin_}).encode()
        adj = hashlib.sha256(rp.encode()).digest() + b"\x05" + struct.pack(">I", count)
        sig = key.sign(adj + hashlib.sha256(cdj).digest(), ec.ECDSA(hashes.SHA256()))
        return c, {"id": wa.b64u(cid), "response": {"clientDataJSON": wa.b64u(cdj), "authenticatorData": wa.b64u(adj),
                                                    "signature": wa.b64u(sig)}}
    c, a = assertion(5)
    assert wa.verify_authentication(a, stored, c, origin, rp) == 5
    stored["sign_count"] = 5
    c, a = assertion(3)
    with pytest.raises(wa.WebAuthnError):
        wa.verify_authentication(a, stored, c, origin, rp)        # counter went backwards
    c, a = assertion(9, "https://evil.example")
    with pytest.raises(wa.WebAuthnError):
        wa.verify_authentication(a, stored, c, origin, rp)        # wrong origin


# ── automation engine ─────────────────────────────────────────────────────

@pytest.fixture()
def auto(tmp_path, monkeypatch):
    mod = _load_plugin("automations")
    monkeypatch.setattr(mod, "DB_PATH", str(tmp_path / "a.db"))
    monkeypatch.setattr(mod, "CONFIG_PATH", str(tmp_path / "a.json"))
    mod._dbl.__dict__.clear()
    mod._init_db()
    return mod


def test_automation_validation(auto):
    with pytest.raises(ValueError):
        auto.validate_rule({"name": "x", "trigger": {"type": "message", "match": "regex", "pattern": "(a+)+"},
                            "actions": [{"type": "reply", "text": "hi"}]})
    with pytest.raises(ValueError):
        auto.validate_rule({"name": "x", "trigger": {"type": "schedule", "cron": "0 9 * * *"},
                            "actions": [{"type": "reply", "text": "hi"}]})


def test_automation_message_and_cooldown(auto):
    r = auto.validate_rule({"name": "ping", "trigger": {"type": "message", "match": "exact", "pattern": "ping"},
                            "conditions": {"per_node_cooldown_s": 60}, "actions": [{"type": "reply", "text": "pong {from_name} {snr}"}]})
    r["id"] = "r1"
    st = auto.State()
    ev = {"type": "message", "node": "!a", "from": "!a", "node_name": "Al", "is_dm": True, "channel": 0, "text": "PING ",
          "ts": 1000.0, "snr": 4.5, "hops": 0}
    ctx = auto.evaluate(r, ev, st)
    steps = auto.plan_actions(r, ev, ctx)
    assert steps[0]["dest"] == "!a" and steps[0]["text"] == "pong Al 4.5"
    assert auto.evaluate(r, {**ev, "ts": 1030.0}, st) is None          # per-node cooldown
    assert auto.evaluate(r, {**ev, "ts": 1100.0}, st) is not None


def test_automation_telemetry_hysteresis(auto):
    r = auto.validate_rule({"name": "low", "trigger": {"type": "telemetry", "metric": "battery", "op": "<", "value": 20, "hysteresis": 5},
                            "actions": [{"type": "notify", "title": "t", "body": "b"}]})
    r["id"] = "t1"
    st = auto.State()
    fire = lambda v, t: auto.evaluate(r, {"type": "telemetry", "node": "!b", "metrics": {"battery": v}, "ts": t}, st)
    assert fire(30, 1) is None          # first reading only arms
    assert fire(15, 2) is not None      # crossed
    assert fire(12, 3) is None          # still low: no repeat
    assert fire(22, 4) is None          # not yet recovered past 25
    assert fire(26, 5) is None          # recovered
    assert fire(10, 6) is not None      # crossed again


def test_automation_zone(auto):
    r = auto.validate_rule({"name": "z", "trigger": {"type": "zone", "lat": 50.0, "lon": -1.0, "radius_m": 200, "on": "enter"},
                            "actions": [{"type": "log_event", "text": "{zone_action}"}]})
    r["id"] = "z1"
    st = auto.State()
    pos = lambda lat, t: auto.evaluate(r, {"type": "position", "node": "!c", "lat": lat, "lon": -1.0, "ts": t}, st)
    assert pos(50.01, 1) is None and pos(50.0, 2)["zone_action"] == "entered" and pos(50.01, 3) is None


def test_automation_message_byte_limit(auto):
    r = auto.validate_rule({"name": "m", "trigger": {"type": "message", "match": "any"}, "actions": [{"type": "reply", "text": "é" * 300}]})
    r["id"] = "m"
    ev = {"type": "message", "node": "!a", "from": "!a", "is_dm": False, "channel": 2, "text": "x", "ts": 1.0}
    s = auto.plan_actions(r, ev, auto.evaluate(r, ev, auto.State()))[0]
    assert len(s["text"].encode()) <= 200 and s["channel"] == 2 and s["dest"] == "^all"


# ── MQTT hub ──────────────────────────────────────────────────────────────

def test_mqtt_inspect_ok_to_mqtt():
    hub = _load_plugin("mqtt_hub")
    from Crypto.Cipher import AES
    from meshtastic.protobuf import mesh_pb2, mqtt_pb2, portnums_pb2
    d = mesh_pb2.Data(portnum=portnums_pb2.TEXT_MESSAGE_APP, payload=b"hi")
    d.bitfield = 0
    p = mesh_pb2.MeshPacket(id=7, hop_limit=6)
    setattr(p, "from", 0x11223344)
    p.encrypted = AES.new(hub._DEFAULT_PSK, AES.MODE_CTR, nonce=struct.pack("<QI", 7, 0x11223344), initial_value=0).encrypt(d.SerializeToString())
    e = mqtt_pb2.ServiceEnvelope(channel_id="LongFast")
    e.packet.CopyFrom(p)
    info = hub.inspect("msh/EU_868/2/e/LongFast/!11223344", e.SerializeToString(), {})
    assert info["decoded"] and info["ok_to_mqtt"] is False and info["port"] == "TEXT_MESSAGE_APP"
    assert hub.decide("t", info, {"respect_ok_to_mqtt": True}, True) == "owner said not OK to MQTT"
    assert hub.topic_matches("msh/+/2/#", "msh/EU/2/e/x") and not hub.valid_filter("a/#/b")


# ── solar & coverage ──────────────────────────────────────────────────────

def test_solar_model_recovers_and_forecasts():
    sol = _load_plugin("solar_health")
    random.seed(1)
    G = lambda h, c=1.0: max(0.0, 650 * math.sin(math.pi * ((h % 24) - 6) / 12)) * c if 6 <= h % 24 <= 18 else 0.0
    series, sun, v = [], {}, 3.9
    for i in range(12 * 24):
        h = 480000 + i
        sun[h] = G(h, random.uniform(.4, 1))
        series.append((h, v, 80))
        v = min(4.15, v + 0.00009 * sun[h] - 0.006)
    now = series[-1][0] + 1
    r = sol.analyse(series, sun, {now + i: G(now + i, 0.08) for i in range(168)}, now)
    assert r["solar"] and abs(r["model"]["a"] - 0.00009) / 0.00009 < 0.25 and r["flat_at"]


def test_coverage_line_of_sight():
    cov = _load_plugin("coverage")
    flat = cov.Terrain(50.0, -1.0, 50.1, -0.9, 10, [50.0] * 100)
    assert cov.los(flat, (50.0, -1.0, 80), (50.04, -0.95, 80), 868) == 1.0
    ridge = cov.Terrain(50.0, -1.0, 50.1, -0.9, 10, [400.0 if x == 5 else 50.0 for y in range(10) for x in range(10)])
    assert cov.los(ridge, (50.05, -0.99, 58), (50.05, -0.91, 58), 868) == 0.0
