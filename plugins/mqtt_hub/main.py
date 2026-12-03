"""
MQTT Hub — an MQTT server inside MeshDash, and bridges to other servers.

Broker   MQTT 3.1.1 over TCP (asyncio, no extra dependency): username/password,
         QoS 0/1 (QoS 2 handled with the full four-step handshake), retained
         messages, last-will, keep-alive, + and # wildcards, client limits.

Bridges  each bridge links this broker to an upstream server (paho-mqtt):
         direction both/up/down · which topics travel each way · up to 8
         topic-renaming rules · filters by topic, channel, node and message
         type · optional hop-limit clamp · honours "OK to MQTT".
         Loop protection: a (sender, packet id) seen recently is never
         forwarded again, whichever way it came.

Privacy  Meshtastic packets carry the sender's "OK to MQTT" choice inside the
         encrypted payload. The hub decrypts what it can (the public default
         key and any channel keys you add) and never forwards a packet whose
         owner said no. Packets it cannot decrypt stay encrypted and are only
         forwarded if you allow that.

Every forwarded or dropped message is kept in a short live log with the
reason, so "why didn't that arrive?" has an answer.
"""
from __future__ import annotations

import asyncio
import base64
import fnmatch
import json
import logging
import os
import re
import secrets
import socket
import struct
import threading
import time
from collections import OrderedDict, deque
from typing import Any, Callable, Dict, List, Optional, Tuple

from fastapi import APIRouter, Body, HTTPException

PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(PLUGIN_DIR, "config.json")
logger = logging.getLogger("plugin.mqtt_hub")
plugin_router = APIRouter()

MAX_PACKET = 256 * 1024
MAX_CLIENTS = 64
MAX_SUBS = 100
MAX_RETAINED = 2000

DEFAULT_CONFIG: Dict[str, Any] = {
    "broker": {"enabled": False, "bind": "0.0.0.0", "port": 1883, "username": "meshdash",
               "password": "", "allow_anonymous": False},
    "bridges": [],
    "channel_keys": {},          # channel name -> base64 PSK, for reading "OK to MQTT"
    "forward_undecryptable": True,
}


# ── config ────────────────────────────────────────────────────────────────

_cfg_lock = threading.RLock()


def load_cfg() -> Dict[str, Any]:
    with _cfg_lock:
        cfg = json.loads(json.dumps(DEFAULT_CONFIG))
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                raw = json.load(f)
            for k, v in raw.items():
                if k == "broker" and isinstance(v, dict):
                    cfg["broker"].update(v)
                elif k in cfg:
                    cfg[k] = v
        except FileNotFoundError:
            pass
        except Exception as e:
            logger.error("config unreadable: %s", e)
        if not cfg["broker"].get("password"):
            cfg["broker"]["password"] = secrets.token_urlsafe(12)
            save_cfg(cfg)
        return cfg


def save_cfg(cfg: Dict[str, Any]) -> None:
    with _cfg_lock:
        tmp = CONFIG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
        os.replace(tmp, CONFIG_PATH)
        try:
            os.chmod(CONFIG_PATH, 0o600)
        except OSError:
            pass


# ── MQTT wire helpers ─────────────────────────────────────────────────────

def _enc_len(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n % 128
        n //= 128
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _str(s: str) -> bytes:
    b = s.encode("utf-8")
    return struct.pack(">H", len(b)) + b


def _packet(ptype: int, flags: int, body: bytes) -> bytes:
    return bytes([(ptype << 4) | flags]) + _enc_len(len(body)) + body


def topic_matches(flt: str, topic: str) -> bool:
    if topic.startswith("$") and not flt.startswith("$"):
        return False
    fp, tp = flt.split("/"), topic.split("/")
    for i, f in enumerate(fp):
        if f == "#":
            return True
        if i >= len(tp):
            return False
        if f != "+" and f != tp[i]:
            return False
    return len(fp) == len(tp)


def valid_filter(flt: str) -> bool:
    if not flt or len(flt) > 512 or "\x00" in flt:
        return False
    parts = flt.split("/")
    for i, p in enumerate(parts):
        if "#" in p and (p != "#" or i != len(parts) - 1):
            return False
        if "+" in p and p != "+":
            return False
    return True


def valid_topic(t: str) -> bool:
    return bool(t) and len(t) <= 512 and "+" not in t and "#" not in t and "\x00" not in t


class _Reader:
    def __init__(self, data: bytes):
        self.d, self.i = data, 0

    def u8(self) -> int:
        v = self.d[self.i]
        self.i += 1
        return v

    def u16(self) -> int:
        v = struct.unpack(">H", self.d[self.i:self.i + 2])[0]
        self.i += 2
        return v

    def bytes_(self) -> bytes:
        n = self.u16()
        v = self.d[self.i:self.i + n]
        if len(v) != n:
            raise ValueError("truncated")
        self.i += n
        return v

    def s(self) -> str:
        return self.bytes_().decode("utf-8")

    def rest(self) -> bytes:
        return self.d[self.i:]


# ── broker ────────────────────────────────────────────────────────────────

class Client:
    def __init__(self, broker: "Broker", reader, writer):
        self.b, self.r, self.w = broker, reader, writer
        self.id = ""
        self.user = ""
        self.subs: Dict[str, int] = {}
        self.will: Optional[Tuple[str, bytes, int, bool]] = None
        self.keepalive = 60
        self.pid = 0
        self.q2: set = set()
        self.peer = writer.get_extra_info("peername")
        self.since = time.time()
        self.msgs_in = self.msgs_out = 0
        self.alive = True

    def next_pid(self) -> int:
        self.pid = self.pid % 65535 + 1
        return self.pid

    def send(self, data: bytes) -> None:
        if not self.alive:
            return
        try:
            if self.w.transport.get_write_buffer_size() > 2 * 1024 * 1024:
                self.b.note("drop", "", f"client {self.id} too slow — message dropped")
                return
            self.w.write(data)
        except Exception:
            self.alive = False

    def deliver(self, topic: str, payload: bytes, qos: int, retain: bool = False) -> None:
        q = 1 if qos >= 1 else 0
        body = _str(topic)
        if q:
            body += struct.pack(">H", self.next_pid())
        self.send(_packet(3, (q << 1) | (1 if retain else 0), body + payload))
        self.msgs_out += 1


class Broker:
    def __init__(self, auth: Callable[[str, str], bool], allow_anonymous: bool = False):
        self.auth = auth
        self.allow_anonymous = allow_anonymous
        self.clients: Dict[str, Client] = {}
        self.retained: "OrderedDict[str, Tuple[bytes, int]]" = OrderedDict()
        self.internal: List[Tuple[str, Callable[[str, bytes, int, Optional[str]], None]]] = []
        self.server: Optional[asyncio.AbstractServer] = None
        self.port: Optional[int] = None
        self.stats = {"connections": 0, "rejected": 0, "published": 0}
        self.log: deque = deque(maxlen=50)

    def note(self, kind: str, client: str, msg: str) -> None:
        self.log.append({"ts": time.time(), "kind": kind, "client": client, "msg": msg})

    async def start(self, host: str, port: int) -> None:
        self.server = await asyncio.start_server(self._conn, host, port, limit=MAX_PACKET + 16)
        self.port = self.server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self.server:
            self.server.close()
            try:
                await asyncio.wait_for(self.server.wait_closed(), 3)
            except Exception:
                pass
        for c in list(self.clients.values()):
            c.alive = False
            try:
                c.w.close()
            except Exception:
                pass
        self.clients.clear()

    # internal (bridges): subscribe and publish without a socket
    def add_internal(self, flt: str, cb: Callable[[str, bytes, int, Optional[str]], None]) -> None:
        self.internal.append((flt, cb))

    def clear_internal(self) -> None:
        self.internal.clear()

    def publish(self, topic: str, payload: bytes, qos: int = 0, retain: bool = False, origin: Optional[str] = None) -> None:
        self.stats["published"] += 1
        if retain:
            if payload:
                self.retained[topic] = (payload, qos)
                self.retained.move_to_end(topic)
                while len(self.retained) > MAX_RETAINED:
                    self.retained.popitem(last=False)
            else:
                self.retained.pop(topic, None)
        for c in list(self.clients.values()):
            for flt, sq in c.subs.items():
                if topic_matches(flt, topic):
                    c.deliver(topic, payload, min(qos, sq))
                    break
        for flt, cb in list(self.internal):
            if topic_matches(flt, topic):
                try:
                    cb(topic, payload, qos, origin)
                except Exception as e:
                    logger.debug("internal subscriber failed: %s", e)

    async def _read_packet(self, r) -> Tuple[int, int, bytes]:
        h = await r.readexactly(1)
        mult, n = 1, 0
        for _ in range(4):
            b = (await r.readexactly(1))[0]
            n += (b & 0x7F) * mult
            if not b & 0x80:
                break
            mult *= 128
        else:
            raise ValueError("bad length")
        if n > MAX_PACKET:
            raise ValueError("packet too large")
        body = await r.readexactly(n) if n else b""
        return h[0] >> 4, h[0] & 0x0F, body

    async def _conn(self, reader, writer) -> None:
        c = Client(self, reader, writer)
        self.stats["connections"] += 1
        clean_exit = False
        try:
            ptype, flags, body = await asyncio.wait_for(self._read_packet(reader), 10)
            if ptype != 1:
                return
            if len(self.clients) >= MAX_CLIENTS:
                writer.write(_packet(2, 0, b"\x00\x03"))
                self.stats["rejected"] += 1
                return
            rd = _Reader(body)
            proto, level = rd.s(), rd.u8()
            if (proto, level) not in (("MQTT", 4), ("MQIsdp", 3)):
                writer.write(_packet(2, 0, b"\x00\x01"))
                return
            cf = rd.u8()
            c.keepalive = rd.u16()
            cid = rd.s()
            if cf & 0x04:
                wt, wm = rd.s(), rd.bytes_()
                c.will = (wt, wm, (cf >> 3) & 3, bool(cf & 0x20))
            user = rd.s() if cf & 0x80 else ""
            pw = rd.bytes_().decode("utf-8", "ignore") if cf & 0x40 else ""
            if not cid:
                if not cf & 0x02:
                    writer.write(_packet(2, 0, b"\x00\x02"))
                    return
                cid = "anon-" + secrets.token_hex(4)
            if len(cid) > 128:
                writer.write(_packet(2, 0, b"\x00\x02"))
                return
            if not ((not user and self.allow_anonymous) or (user and self.auth(user, pw))):
                writer.write(_packet(2, 0, b"\x00\x04"))
                self.stats["rejected"] += 1
                self.note("auth", cid, f"refused login for '{user or 'anonymous'}' from {c.peer[0] if c.peer else '?'}")
                await asyncio.sleep(0.5)
                return
            old = self.clients.get(cid)
            if old:
                old.alive = False
                try:
                    old.w.close()
                except Exception:
                    pass
            c.id, c.user = cid, user
            self.clients[cid] = c
            writer.write(_packet(2, 0, b"\x00\x00"))
            self.note("connect", cid, f"connected from {c.peer[0] if c.peer else '?'}")
            while c.alive:
                timeout = c.keepalive * 1.5 if c.keepalive else None
                ptype, flags, body = await asyncio.wait_for(self._read_packet(reader), timeout)
                if ptype == 3:
                    self._on_publish(c, flags, body)
                elif ptype == 4:      # PUBACK from client
                    pass
                elif ptype == 6:      # PUBREL
                    pid = struct.unpack(">H", body[:2])[0]
                    c.q2.discard(pid)
                    c.send(_packet(7, 0, struct.pack(">H", pid)))
                elif ptype == 8:
                    self._on_subscribe(c, body)
                elif ptype == 10:
                    self._on_unsubscribe(c, body)
                elif ptype == 12:
                    c.send(_packet(13, 0, b""))
                elif ptype == 14:
                    clean_exit = True
                    break
                else:
                    break
                await writer.drain()
        except (asyncio.IncompleteReadError, asyncio.TimeoutError, ConnectionError, ValueError, UnicodeDecodeError):
            pass
        except Exception as e:
            logger.debug("client error: %s", e)
        finally:
            c.alive = False
            if c.id and self.clients.get(c.id) is c:
                self.clients.pop(c.id, None)
                self.note("disconnect", c.id, "disconnected" if clean_exit else "connection lost")
                if c.will and not clean_exit:
                    wt, wm, wq, wr = c.will
                    if valid_topic(wt):
                        self.publish(wt, wm, wq, wr, origin="will")
            try:
                writer.close()
            except Exception:
                pass

    def _on_publish(self, c: Client, flags: int, body: bytes) -> None:
        qos, retain = (flags >> 1) & 3, bool(flags & 1)
        rd = _Reader(body)
        topic = rd.s()
        pid = rd.u16() if qos else None
        payload = rd.rest()
        if qos == 3 or not valid_topic(topic):
            c.alive = False
            return
        c.msgs_in += 1
        if qos == 1:
            c.send(_packet(4, 0, struct.pack(">H", pid)))
        elif qos == 2:
            c.send(_packet(5, 0, struct.pack(">H", pid)))
            if pid in c.q2:
                return  # duplicate delivery of an exactly-once message
            c.q2.add(pid)
        self.publish(topic, payload, qos, retain, origin="client:" + c.id)

    def _on_subscribe(self, c: Client, body: bytes) -> None:
        rd = _Reader(body)
        pid = rd.u16()
        codes = bytearray()
        new = []
        while rd.i < len(rd.d):
            flt, q = rd.s(), rd.u8() & 3
            if not valid_filter(flt) or (flt not in c.subs and len(c.subs) >= MAX_SUBS):
                codes.append(0x80)
                continue
            g = min(q, 1)
            c.subs[flt] = g
            codes.append(g)
            new.append(flt)
        c.send(_packet(9, 0, struct.pack(">H", pid) + bytes(codes)))
        for flt in new:
            for t, (pl, rq) in list(self.retained.items()):
                if topic_matches(flt, t):
                    c.deliver(t, pl, min(rq, c.subs[flt]), retain=True)

    def _on_unsubscribe(self, c: Client, body: bytes) -> None:
        rd = _Reader(body)
        pid = rd.u16()
        while rd.i < len(rd.d):
            c.subs.pop(rd.s(), None)
        c.send(_packet(11, 0, struct.pack(">H", pid)))


# ── Meshtastic envelope inspection ────────────────────────────────────────

try:
    from meshtastic.protobuf import mqtt_pb2, mesh_pb2, portnums_pb2
    _HAS_PB = True
except Exception:  # pragma: no cover
    _HAS_PB = False

try:
    from core.connections.mqtt import _aes_ctr_crypt, _expand_psk, _DEFAULT_PSK
except Exception:  # older panels: same algorithm, local copy
    _DEFAULT_PSK = bytes([0xD4, 0xF1, 0xBB, 0x3A, 0x20, 0x29, 0x07, 0x59, 0xF0, 0xBC, 0xFF, 0xAB, 0xCF, 0x4E, 0x69, 0x01])

    def _expand_psk(psk_b64):
        try:
            raw = base64.b64decode(psk_b64)
        except Exception:
            return None
        if len(raw) == 1 and raw[0]:
            k = bytearray(_DEFAULT_PSK)
            k[-1] = (k[-1] + raw[0] - 1) & 0xFF
            return bytes(k)
        return raw if len(raw) in (16, 32) else None

    def _aes_ctr_crypt(data, packet_id, from_node, key):
        try:
            from Crypto.Cipher import AES
            nonce = struct.pack("<QI", packet_id & 0xFFFFFFFFFFFFFFFF, from_node & 0xFFFFFFFF)
            return AES.new(key, AES.MODE_CTR, nonce=nonce, initial_value=0).encrypt(data)
        except Exception:
            return None


def inspect(topic: str, payload: bytes, channel_keys: Dict[str, str]) -> Dict[str, Any]:
    """What we can tell about a message. Never raises."""
    info: Dict[str, Any] = {"meshtastic": False}
    if not _HAS_PB or "/e/" not in topic and "/c/" not in topic:
        if "/json/" in topic:
            try:
                j = json.loads(payload)
                info.update({"meshtastic": True, "json": True, "from": f"!{int(j.get('from', 0)):08x}",
                             "id": j.get("id"), "port": j.get("type"), "channel": None})
            except Exception:
                pass
        return info
    try:
        env = mqtt_pb2.ServiceEnvelope()
        env.ParseFromString(payload)
        p = env.packet
        info.update({"meshtastic": True, "envelope": env, "from": f"!{getattr(p, 'from'):08x}", "id": p.id,
                     "channel": env.channel_id, "gateway": env.gateway_id, "hop_limit": p.hop_limit})
        data = None
        if p.HasField("decoded"):
            data = p.decoded
            info["encrypted"] = False
        elif p.encrypted:
            info["encrypted"] = True
            keys = []
            ck = channel_keys.get(env.channel_id)
            if ck:
                k = _expand_psk(ck)
                if k:
                    keys.append(k)
            keys.append(_DEFAULT_PSK)
            for k in keys:
                raw = _aes_ctr_crypt(bytes(p.encrypted), p.id, getattr(p, "from"), k)
                if not raw:
                    continue
                d = mesh_pb2.Data()
                try:
                    d.ParseFromString(raw)
                except Exception:
                    continue
                if d.portnum and d.portnum in portnums_pb2.PortNum.values():
                    data = d
                    break
        if data is not None:
            info["decoded"] = True
            info["port"] = portnums_pb2.PortNum.Name(data.portnum) if data.portnum in portnums_pb2.PortNum.values() else str(data.portnum)
            info["ok_to_mqtt"] = bool(data.bitfield & 1) if data.HasField("bitfield") else None
        else:
            info["decoded"] = False
    except Exception:
        pass
    return info


def rewrite(topic: str, rules: List[Dict[str, str]], reverse: bool = False) -> str:
    for r in rules or []:
        a, b = (r.get("to", ""), r.get("from", "")) if reverse else (r.get("from", ""), r.get("to", ""))
        if a and topic.startswith(a):
            return b + topic[len(a):]
    return topic


def clamp_hops(payload: bytes, info: Dict[str, Any], max_hops: Optional[int]) -> bytes:
    env = info.get("envelope")
    if env is None or max_hops is None or env.packet.hop_limit <= max_hops:
        return payload
    env.packet.hop_limit = int(max_hops)
    if env.packet.hop_start and env.packet.hop_start < env.packet.hop_limit:
        env.packet.hop_start = env.packet.hop_limit
    return env.SerializeToString()


def decide(topic: str, info: Dict[str, Any], f: Dict[str, Any], forward_undecryptable: bool) -> Optional[str]:
    """None = forward; otherwise the reason it is held back."""
    allow = f.get("topics_allow") or []
    deny = f.get("topics_deny") or []
    if allow and not any(fnmatch.fnmatchcase(topic, p) for p in allow):
        return "topic not in allow list"
    if any(fnmatch.fnmatchcase(topic, p) for p in deny):
        return "topic in deny list"
    if info.get("meshtastic"):
        ch = info.get("channel")
        if f.get("channels") and ch not in f["channels"]:
            return f"channel {ch} not bridged"
        nid = info.get("from")
        if f.get("nodes_deny") and nid in f["nodes_deny"]:
            return f"node {nid} blocked"
        if f.get("nodes_allow") and nid not in f["nodes_allow"]:
            return f"node {nid} not in allow list"
        if f.get("ports_deny") and info.get("port") in f["ports_deny"]:
            return f"{info.get('port')} blocked"
        if f.get("ports_allow") and info.get("decoded") and info.get("port") not in f["ports_allow"]:
            return f"{info.get('port')} not in allow list"
        if f.get("respect_ok_to_mqtt", True) and info.get("ok_to_mqtt") is False:
            return "owner said not OK to MQTT"
        if info.get("encrypted") and not info.get("decoded") and not forward_undecryptable:
            return "encrypted with a key we don't have"
    return None


# ── bridges ───────────────────────────────────────────────────────────────

class Seen:
    def __init__(self, ttl: float = 120):
        self.ttl = ttl
        self.d: "OrderedDict[Any, float]" = OrderedDict()
        self.lock = threading.Lock()

    def has(self, key) -> bool:
        with self.lock:
            t = self.d.get(key)
            return t is not None and t >= time.time() - self.ttl

    def check_and_add(self, key) -> bool:
        """True if already seen recently."""
        now = time.time()
        with self.lock:
            while self.d:
                k, t = next(iter(self.d.items()))
                if t < now - self.ttl:
                    self.d.popitem(last=False)
                else:
                    break
            if key in self.d:
                return True
            self.d[key] = now
            if len(self.d) > 50000:
                self.d.popitem(last=False)
            return False


class Bridge:
    def __init__(self, hub: "Hub", cfg: Dict[str, Any]):
        self.hub, self.cfg = hub, cfg
        self.id = cfg["id"]
        self.client = None
        self.connected = False
        self.error = ""
        self.stats = {"up": 0, "down": 0, "held": 0}

    def start(self) -> None:
        import paho.mqtt.client as mqtt
        c = self.cfg
        try:
            cl = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=c.get("client_id") or f"meshdash-{self.id}", clean_session=True)
        except AttributeError:  # paho < 2
            cl = mqtt.Client(client_id=c.get("client_id") or f"meshdash-{self.id}", clean_session=True)
        if c.get("username"):
            cl.username_pw_set(c["username"], c.get("password") or None)
        if c.get("tls"):
            cl.tls_set()
        cl.on_connect = self._on_connect
        cl.on_disconnect = self._on_disconnect
        cl.on_message = self._on_message
        cl.reconnect_delay_set(2, 60)
        self.client = cl
        try:
            cl.connect_async(c["host"], int(c.get("port") or 1883), keepalive=60)
            cl.loop_start()
        except Exception as e:
            self.error = str(e)
        if c.get("direction", "both") in ("both", "up"):
            for t in c.get("up_topics") or ["msh/#"]:
                self.hub.broker.add_internal(t, self._from_local)

    def stop(self) -> None:
        if self.client:
            try:
                self.client.loop_stop()
                self.client.disconnect()
            except Exception:
                pass
        self.connected = False

    def _on_connect(self, client, userdata, flags, rc, properties=None):
        code = getattr(rc, "value", rc)
        if code == 0:
            self.connected, self.error = True, ""
            if self.cfg.get("direction", "both") in ("both", "down"):
                for t in self.cfg.get("down_topics") or ["msh/#"]:
                    client.subscribe(t, qos=0)
        else:
            self.connected, self.error = False, f"server refused the connection ({rc})"

    def _on_disconnect(self, client, userdata, *args):
        self.connected = False

    def _from_local(self, topic: str, payload: bytes, qos: int, origin: Optional[str]) -> None:
        if origin == f"bridge:{self.id}":
            return  # came from this bridge — don't send it back
        self._forward("up", topic, payload)

    def _on_message(self, client, userdata, msg):
        self._forward("down", msg.topic, msg.payload)

    def _forward(self, direction: str, topic: str, payload: bytes) -> None:
        hub, c = self.hub, self.cfg
        info = inspect(topic, payload, hub.cfg.get("channel_keys") or {})
        why = decide(topic, info, c.get("filters") or {}, hub.cfg.get("forward_undecryptable", True))
        if why is None and info.get("from") and info.get("id"):
            key = (info["from"], info["id"])
            other = "down" if direction == "up" else "up"
            if hub.seen.check_and_add(key + (direction,)):
                why = "already forwarded (loop protection)"
            elif hub.seen.has(key + (other,)):
                why = "already crossed the other way (loop protection)"
        if why:
            self.stats["held"] += 1
            hub.traffic(self.id, direction, topic, info, payload, "held: " + why)
            return
        out_topic = rewrite(topic, c.get("rewrite") or [], reverse=(direction == "down"))
        body = clamp_hops(payload, info, c.get("max_hop_limit"))
        try:
            if direction == "up":
                if not self.connected:
                    hub.traffic(self.id, direction, topic, info, payload, "held: upstream not connected")
                    return
                self.client.publish(out_topic, body, qos=0)
            else:
                hub.loop.call_soon_threadsafe(hub.broker.publish, out_topic, body, 0, False, f"bridge:{self.id}")
            self.stats[direction] += 1
            hub.traffic(self.id, direction, out_topic, info, body, "forwarded")
        except Exception as e:
            hub.traffic(self.id, direction, topic, info, payload, "failed: " + str(e)[:80])


class Hub:
    def __init__(self):
        # Config (and the broker password generated on first start) is loaded in
        # init_plugin/apply — never at import, so the password is per install.
        self.cfg: Dict[str, Any] = json.loads(json.dumps(DEFAULT_CONFIG))
        self.broker: Optional[Broker] = None
        self.bridges: Dict[str, Bridge] = {}
        self.seen = Seen()
        self.log: deque = deque(maxlen=500)
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.error = ""

    def traffic(self, bridge: str, direction: str, topic: str, info: Dict[str, Any], payload: bytes, action: str) -> None:
        self.log.append({"ts": time.time(), "bridge": bridge, "dir": direction, "topic": topic[:160],
                         "from": info.get("from"), "port": info.get("port"), "channel": info.get("channel"),
                         "size": len(payload), "action": action})

    def _auth(self, user: str, pw: str) -> bool:
        b = self.cfg["broker"]
        return secrets.compare_digest(user, b.get("username", "")) and secrets.compare_digest(pw, b.get("password", ""))

    async def apply(self) -> None:
        """(Re)start the broker and bridges from config."""
        await self.stop()
        self.cfg = load_cfg()
        b = self.cfg["broker"]
        self.error = ""
        if b.get("enabled"):
            self.broker = Broker(self._auth, bool(b.get("allow_anonymous")))
            try:
                await self.broker.start(b.get("bind") or "0.0.0.0", int(b.get("port") or 1883))
                logger.info("MQTT broker listening on %s:%s", b.get("bind"), self.broker.port)
            except OSError as e:
                self.error = f"could not listen on port {b.get('port')}: {e.strerror or e}"
                logger.error(self.error)
                self.broker = None
                return
            for bc in self.cfg.get("bridges") or []:
                if bc.get("enabled", True) and bc.get("host"):
                    br = Bridge(self, bc)
                    self.bridges[br.id] = br
                    await asyncio.to_thread(br.start)

    async def stop(self) -> None:
        for br in list(self.bridges.values()):
            await asyncio.to_thread(br.stop)
        self.bridges.clear()
        if self.broker:
            self.broker.clear_internal()
            await self.broker.stop()
            self.broker = None


HUB = Hub()
_ctx: Dict[str, Any] = {}


def _lan_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "this-panel"


# ── API ───────────────────────────────────────────────────────────────────

def _bridge_view(bc: Dict[str, Any]) -> Dict[str, Any]:
    out = {k: v for k, v in bc.items() if k != "password"}
    out["password_set"] = bool(bc.get("password"))
    live = HUB.bridges.get(bc.get("id"))
    out["status"] = {"connected": bool(live and live.connected), "error": live.error if live else "",
                     "stats": live.stats if live else {"up": 0, "down": 0, "held": 0}}
    return out


@plugin_router.get("/status")
async def status():
    cfg = HUB.cfg
    b = HUB.broker
    return {
        "broker": {**{k: v for k, v in cfg["broker"].items()}, "running": b is not None, "error": HUB.error,
                   "address": _lan_ip(), "clients": [{"id": c.id, "user": c.user, "peer": c.peer[0] if c.peer else None,
                                                      "since": c.since, "subs": list(c.subs), "in": c.msgs_in, "out": c.msgs_out}
                                                     for c in (b.clients.values() if b else [])],
                   "stats": b.stats if b else {}, "recent": list(b.log)[-20:] if b else []},
        "bridges": [_bridge_view(x) for x in cfg.get("bridges") or []],
        "channel_keys": sorted((cfg.get("channel_keys") or {}).keys()),
        "forward_undecryptable": cfg.get("forward_undecryptable", True),
    }


@plugin_router.patch("/broker")
async def patch_broker(body: Dict[str, Any] = Body(...)):
    cfg = load_cfg()
    b = cfg["broker"]
    if "enabled" in body:
        b["enabled"] = bool(body["enabled"])
    if "port" in body:
        p = int(body["port"])
        if not 1 <= p <= 65535:
            raise HTTPException(400, "port must be 1-65535")
        b["port"] = p
    if "bind" in body:
        b["bind"] = "127.0.0.1" if body["bind"] == "127.0.0.1" else "0.0.0.0"
    if "username" in body:
        u = str(body["username"]).strip()
        if not re.fullmatch(r"[A-Za-z0-9_.@-]{1,64}", u):
            raise HTTPException(400, "username: letters, numbers, . _ @ - only")
        b["username"] = u
    if body.get("regenerate_password"):
        b["password"] = secrets.token_urlsafe(12)
    elif body.get("password"):
        if len(str(body["password"])) < 8:
            raise HTTPException(400, "password must be at least 8 characters")
        b["password"] = str(body["password"])
    if "allow_anonymous" in body:
        b["allow_anonymous"] = bool(body["allow_anonymous"])
    if "forward_undecryptable" in body:
        cfg["forward_undecryptable"] = bool(body["forward_undecryptable"])
    save_cfg(cfg)
    await HUB.apply()
    return await status()


def _clean_bridge(x: Dict[str, Any], old: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    host = str(x.get("host") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9.\-:\[\]]{1,253}", host):
        raise HTTPException(400, "host looks wrong")
    out = {"id": (old or {}).get("id") or secrets.token_hex(4), "name": str(x.get("name") or host)[:60],
           "enabled": bool(x.get("enabled", True)), "host": host, "port": int(x.get("port") or 1883),
           "tls": bool(x.get("tls")), "username": str(x.get("username") or "")[:120],
           "password": x.get("password") if x.get("password") else (old or {}).get("password", ""),
           "client_id": str(x.get("client_id") or "")[:120],
           "direction": x.get("direction") if x.get("direction") in ("both", "up", "down") else "both"}
    topics = lambda v: [t for t in ([v] if isinstance(v, str) else (v or [])) if isinstance(t, str) and valid_filter(t.strip())][:20]
    out["up_topics"] = topics(x.get("up_topics")) or ["msh/#"]
    out["down_topics"] = topics(x.get("down_topics")) or ["msh/#"]
    rw = []
    for r in (x.get("rewrite") or [])[:8]:
        if isinstance(r, dict) and r.get("from") and isinstance(r.get("to"), str):
            rw.append({"from": str(r["from"])[:200], "to": str(r["to"])[:200]})
    out["rewrite"] = rw
    f = x.get("filters") or {}
    lst = lambda v: [str(i).strip() for i in (v if isinstance(v, list) else str(v or "").split(",")) if str(i).strip()][:100]
    out["filters"] = {"topics_allow": lst(f.get("topics_allow")), "topics_deny": lst(f.get("topics_deny")),
                      "channels": lst(f.get("channels")), "nodes_allow": lst(f.get("nodes_allow")),
                      "nodes_deny": lst(f.get("nodes_deny")), "ports_allow": lst(f.get("ports_allow")),
                      "ports_deny": lst(f.get("ports_deny")), "respect_ok_to_mqtt": bool(f.get("respect_ok_to_mqtt", True))}
    mh = x.get("max_hop_limit")
    out["max_hop_limit"] = int(mh) if str(mh).isdigit() and 0 <= int(mh) <= 7 else None
    return out


@plugin_router.post("/bridges")
async def add_bridge(body: Dict[str, Any] = Body(...)):
    cfg = load_cfg()
    if len(cfg.get("bridges") or []) >= 10:
        raise HTTPException(400, "At most 10 bridges")
    cfg.setdefault("bridges", []).append(_clean_bridge(body))
    save_cfg(cfg)
    await HUB.apply()
    return await status()


@plugin_router.put("/bridges/{bid}")
async def put_bridge(bid: str, body: Dict[str, Any] = Body(...)):
    cfg = load_cfg()
    for i, b in enumerate(cfg.get("bridges") or []):
        if b.get("id") == bid:
            cfg["bridges"][i] = _clean_bridge(body, b)
            save_cfg(cfg)
            await HUB.apply()
            return await status()
    raise HTTPException(404, "Bridge not found")


@plugin_router.delete("/bridges/{bid}")
async def delete_bridge(bid: str):
    cfg = load_cfg()
    before = len(cfg.get("bridges") or [])
    cfg["bridges"] = [b for b in cfg.get("bridges") or [] if b.get("id") != bid]
    if len(cfg["bridges"]) == before:
        raise HTTPException(404, "Bridge not found")
    save_cfg(cfg)
    await HUB.apply()
    return await status()


@plugin_router.put("/channel_keys")
async def put_keys(body: Dict[str, Any] = Body(...)):
    """{channel name: base64 key} — used only to read the 'OK to MQTT' flag."""
    cfg = load_cfg()
    keys = dict(cfg.get("channel_keys") or {}) if body.get("merge") else {}
    for name, k in (body.get("keys") or {}).items():
        if not k:
            continue
        if _expand_psk(str(k)) is None:
            raise HTTPException(400, f"key for '{name}' is not a valid channel key")
        keys[str(name)[:40]] = str(k)
    cfg["channel_keys"] = keys
    save_cfg(cfg)
    HUB.cfg = cfg
    return {"channels": sorted(keys)}


@plugin_router.get("/traffic")
async def traffic(limit: int = 200, bridge: Optional[str] = None):
    rows = [r for r in list(HUB.log) if not bridge or r["bridge"] == bridge]
    return rows[-max(1, min(limit, 500)):][::-1]


@plugin_router.get("/credentials")
async def credentials():
    b = load_cfg()["broker"]
    return {"username": b["username"], "password": b["password"], "port": b["port"], "address": _lan_ip()}


# ── AI connector tool ─────────────────────────────────────────────────────

def _mcp_status(args, ctx):
    b = HUB.broker
    return {"broker_running": b is not None, "clients": len(b.clients) if b else 0,
            "bridges": [{"name": br.cfg.get("name"), "connected": br.connected, "error": br.error, **br.stats}
                        for br in HUB.bridges.values()],
            "recently_held": [r for r in list(HUB.log)[-200:] if r["action"].startswith("held")][-10:]}


MCP_TOOLS = [{"name": "mqtt_status", "description": "MQTT Hub: is the broker running, who is connected, bridge health and why recent messages were held back.",
              "input_schema": {"type": "object", "properties": {}}, "handler": _mcp_status, "scope": "read"}]


# ── lifecycle ─────────────────────────────────────────────────────────────

async def _heartbeat():
    while True:
        wd = _ctx.get("plugin_watchdog")
        if isinstance(wd, dict):
            wd[_ctx.get("plugin_id", "mqtt_hub")] = time.time()
        await asyncio.sleep(30)


def init_plugin(context: Dict[str, Any]) -> None:
    _ctx.clear()
    _ctx.update(context)
    HUB.cfg = load_cfg()
    loop = context.get("event_loop")
    HUB.loop = loop
    if loop is None:
        logger.warning("no event loop — MQTT Hub cannot start")
        return
    try:
        import core.globals as cg
        prev = getattr(cg, "_mqtt_hub_instance", None)
        if prev is not None and prev is not HUB:
            asyncio.run_coroutine_threadsafe(prev.stop(), loop).result(10)
        cg._mqtt_hub_instance = HUB
    except Exception as e:
        logger.debug("previous hub cleanup: %s", e)
    asyncio.run_coroutine_threadsafe(HUB.apply(), loop)
    asyncio.run_coroutine_threadsafe(_heartbeat(), loop)
