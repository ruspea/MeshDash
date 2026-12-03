import asyncio
import json
import logging
import os
import socket
import time
import uuid
from collections import deque
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException
from pubsub import pub

try:
    from meshtastic.protobuf import (
        mesh_pb2, config_pb2, channel_pb2, portnums_pb2
    )
except ImportError:
    from meshtastic import (
        mesh_pb2, config_pb2, channel_pb2, portnums_pb2
    )

module_config_pb2 = None
try:
    from meshtastic.protobuf import module_config_pb2
except ImportError:
    try:
        from meshtastic import module_config_pb2
    except ImportError:
        pass  # Handled at build time — module config sections sent as empty frames

# Detect which field name FromRadio uses for module config.
# Older meshtastic-python (pre-2.3) used camelCase "moduleConfig";
# newer versions use snake_case "module_config" per protobuf3 Python conventions.
_FROMRADIO_MODULE_CONFIG_FIELD: str = "module_config"
try:
    _fr_test = mesh_pb2.FromRadio()
    if not hasattr(_fr_test, "module_config") and hasattr(_fr_test, "moduleConfig"):
        _FROMRADIO_MODULE_CONFIG_FIELD = "moduleConfig"
except Exception:
    pass

PLUGIN_DIR  = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(PLUGIN_DIR, "config.json")

START1     = 0x94
START2     = 0xC3
MAX_PACKET = 512 * 1024

plugin_router = APIRouter()
logger        = logging.getLogger("plugin.tcp_proxy")

DEFAULTS = {
    "enabled":                  True,
    "port":                     4403,
    "bind_host":                "0.0.0.0",
    "slot_id":                  "node_0",
    "max_clients":              8,
    "max_clients_per_ip":       4,     # per-IP connection cap (DoS protection)
    "client_rate_limit_per_min": 240,   # max frames/min per client before drops
    "allow_nets":               [],     # CIDR allowlist; empty = allow all
    "session_ttl_secs":         7200,  # how long to keep offline sessions (2h)
    "session_queue_max":        100,   # max queued messages per session
    "mdns_enabled":             True,  # announce _meshtastic._tcp for app discovery
    "mdns_name":                "MeshDash",
    # ── Multi-node broker ──────────────────────────────────────────────────
    "extra_port_base":          4404,  # first port for non-primary slot endpoints
    "all_feed_enabled":         True,  # serve the merged MD_ALL virtual mesh
    "all_feed_port":            4413,  # listener port for the MD_ALL endpoint
    "all_feed_broadcast_slot":  "",    # slot used for ^all broadcasts from MD_ALL ("" = primary)
    # ── Mesh taming (MQTT-scale filtering) ────────────────────────────────
    "max_nodes":                0,      # cap nodeDB by most-recently-heard; 0 = all
    "channel_allow":            [],     # channel indices clients may see; empty = all
    "channel_block":            [],     # channel indices never forwarded (sent DISABLED in handshake)
    "drop_portnums":            [],     # portnum names/numbers never forwarded to clients
    "nodeinfo_min_interval":    0,      # min secs between forwards per node; 0 = off
    "position_min_interval":    0,      # min secs between forwards per node; 0 = off
    "telemetry_min_interval":   0,      # min secs between forwards per node; 0 = off
}

_node_registry:   Dict[str, Any] = {}
_event_loop:      Optional[asyncio.AbstractEventLoop] = None
_plugin_watchdog: dict = {}
_plugin_id:       str  = "tcp_proxy"

_server:        Optional[asyncio.Server] = None
_server_task:   Any = None
_clients_lock:  Optional[asyncio.Lock] = None
_sessions_lock: Optional[asyncio.Lock] = None

# Broker endpoints: ep_id -> BrokerEndpoint (one per slot + optional MD_ALL)
_endpoints: Dict[str, Any] = {}

_debug_log: deque = deque(maxlen=500)

_stats = {
    "pkts_to_clients":   0,
    "pkts_from_clients": 0,
    "total_connections": 0,
    "peak_clients":      0,
    "msgs_replayed":     0,
    "pkts_filtered":     0,
}

# Track pending admin requests: packet_id -> client_cid
# Used to route admin responses back to the specific client that requested them
_admin_pending: Dict[int, str] = {}
# Timestamps for admin_pending entries so we can age them out
_admin_pending_ts: Dict[int, float] = {}

# Track packet IDs recently forwarded FROM clients TO the radio.
# Used to suppress echo-back: meshtastic-python pubsub delivers back packets
# we sent, which we must NOT re-broadcast to clients or they will see their
# own outbound packets reflected and may disconnect.
# Format: {packet_id: timestamp_sent}
_forwarded_packet_ids: Dict[int, float] = {}
_ECHO_SUPPRESS_TTL: float = 30.0  # seconds to keep IDs in the echo filter


# ══════════════════════════════════════════════════════════════════════════════
# Session — persists across reconnects, keyed by IP
# ══════════════════════════════════════════════════════════════════════════════

class Session:
    """
    Represents a named app instance that may connect and disconnect.
    Identity: IP address (primary), confirmed by from_num on first packet.
    """
    __slots__ = (
        "session_id", "ep_id", "ip", "from_node_id", "from_node_name",
        "first_seen", "last_seen", "last_connected", "last_disconnected",
        "total_connections", "total_pkts_rx", "total_pkts_tx",
        "msg_queue",     # deque of FromRadio proto bytes to replay on reconnect
        "msg_queue_max",
        "online",        # currently connected?
        "client_cid",    # cid of current ProxyClient if online
        "msgs_sent",     # list of outbound text messages (for display)
        "app_hint",      # guessed app type
    )

    def __init__(self, ep_id: str, ip: str, queue_max: int = 100):
        self.session_id        = str(uuid.uuid4())[:12]
        self.ep_id             = ep_id   # broker endpoint this session belongs to
        self.ip                = ip
        self.from_node_id      = None  # "!aabbccdd" — set on first outbound packet
        self.from_node_name    = None
        self.first_seen        = time.time()
        self.last_seen         = time.time()
        self.last_connected    = time.time()
        self.last_disconnected: Optional[float] = None
        self.total_connections = 1
        self.total_pkts_rx     = 0
        self.total_pkts_tx     = 0
        self.msg_queue         = deque(maxlen=queue_max)
        self.msg_queue_max     = queue_max
        self.online            = True
        self.client_cid        = None
        self.msgs_sent: List[dict] = []
        self.app_hint          = "unknown"

    def mark_connected(self, cid: str):
        self.online             = True
        self.client_cid         = cid
        self.last_connected     = time.time()
        self.last_seen          = time.time()
        self.total_connections += 1

    def mark_disconnected(self):
        self.online             = False
        self.client_cid         = None
        self.last_disconnected  = time.time()
        self.last_seen          = time.time()

    def enqueue(self, from_radio_bytes: bytes, label: str = ""):
        """Queue a FromRadio packet for replay when session reconnects."""
        self.msg_queue.append((time.time(), from_radio_bytes, label))

    def drain_queue(self) -> List[tuple]:
        """Pop all queued messages for replay, oldest first."""
        items = list(self.msg_queue)
        self.msg_queue.clear()
        return items

    def set_node_identity(self, from_num: int, md=None):
        if from_num and not self.from_node_id:
            self.from_node_id = "!{:08x}".format(from_num)
            if md:
                node = md.nodes.get(self.from_node_id, {})
                name = node.get("long_name") or node.get("short_name") or ""
                self.from_node_name = name or self.from_node_id

    def is_expired(self, ttl: float) -> bool:
        ref = self.last_disconnected or self.last_seen
        return not self.online and (time.time() - ref) > ttl

    def to_dict(self) -> dict:
        queued = len(self.msg_queue)
        return {
            "session_id":        self.session_id,
            "endpoint":          self.ep_id,
            "ip":                self.ip,
            "from_node_id":      self.from_node_id,
            "from_node_name":    self.from_node_name,
            "app_hint":          self.app_hint,
            "online":            self.online,
            "client_cid":        self.client_cid,
            "first_seen":        self.first_seen,
            "last_seen":         self.last_seen,
            "last_connected":    self.last_connected,
            "last_disconnected": self.last_disconnected,
            "total_connections": self.total_connections,
            "total_pkts_rx":     self.total_pkts_rx,
            "total_pkts_tx":     self.total_pkts_tx,
            "queued_messages":   queued,
            "msgs_sent":         list(self.msgs_sent[-20:]),
        }


# keyed by IP
_sessions: Dict[str, Session] = {}


def _get_or_create_session(ep, ip: str, cid: str) -> Session:
    """Sessions are keyed per-endpoint: the same phone connecting to two
    different node endpoints is two independent sessions."""
    cfg  = _load_config()
    qmax = cfg.get("session_queue_max", 100)
    key  = f"{ep.ep_id}|{ip}"
    if key in _sessions:
        s = _sessions[key]
        s.mark_connected(cid)
        _dbg("INFO", cid, "info", "SESSION RESUMED",
             f"ep={ep.ep_id} ip={ip} sid={s.session_id} queued={len(s.msg_queue)} "
             f"node={s.from_node_id or '?'} disconnected_ago="
             f"{int(time.time()-s.last_disconnected) if s.last_disconnected else '?'}s")
        return s
    s = Session(ep.ep_id, ip, queue_max=qmax)
    s.client_cid = cid
    _sessions[key] = s
    _dbg("INFO", cid, "info", "SESSION CREATED",
         f"ep={ep.ep_id} ip={ip} sid={s.session_id}")
    return s


def _expire_sessions():
    cfg     = _load_config()
    ttl     = cfg.get("session_ttl_secs", 7200)
    expired = [k for k, s in _sessions.items() if s.is_expired(ttl)]
    for k in expired:
        _dbg("INFO", "server", "info", "Session expired",
             f"key={k} sid={_sessions[k].session_id}")
        del _sessions[k]


# ══════════════════════════════════════════════════════════════════════════════
# Config
# ══════════════════════════════════════════════════════════════════════════════

def _load_config() -> dict:
    # mtime-cached: the mesh-taming filters call this per packet, and a huge
    # MQTT mesh would otherwise re-read config.json thousands of times a minute.
    global _cfg_cache, _cfg_mtime
    try:
        mtime = os.path.getmtime(CONFIG_PATH)
    except OSError:
        mtime = -1.0
    if _cfg_cache is not None and mtime == _cfg_mtime:
        return _cfg_cache
    cfg = DEFAULTS.copy()
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r") as f:
                cfg.update(json.load(f))
        except Exception:
            pass
    _cfg_cache, _cfg_mtime = cfg, mtime
    return cfg


_cfg_cache: Optional[dict] = None
_cfg_mtime: float          = -1.0


def _save_config(cfg: dict):
    global _cfg_cache, _cfg_mtime
    with open(CONFIG_PATH, "w") as f:
        json.dump(cfg, f, indent=2)
    try:
        _cfg_mtime = os.path.getmtime(CONFIG_PATH)
    except OSError:
        _cfg_mtime = -1.0
    _cfg_cache = cfg


# ══════════════════════════════════════════════════════════════════════════════
# Broker endpoints — one listener + mDNS service per slot, plus optional MD_ALL
# ══════════════════════════════════════════════════════════════════════════════

class BrokerEndpoint:
    """One servable 'virtual radio': a TCP listener bound to a slot (or the
    merged MD_ALL mesh) plus its own mDNS announcement."""
    __slots__ = ("ep_id", "kind", "slot_id", "label", "port", "server",
                 "mdns_info", "mdns_announced_id")

    def __init__(self, ep_id: str, kind: str, slot_id: str, label: str,
                 port: int):
        self.ep_id      = ep_id     # "node_0", "node_1", "all"
        self.kind      = kind     # "slot" | "all"
        self.slot_id   = slot_id  # owning slot (for "all": broadcast slot)
        self.label     = label    # mDNS instance name, e.g. "MD_HOMEBASE"
        self.port      = port
        self.server: Optional[asyncio.Server] = None
        self.mdns_info: Any = None
        self.mdns_announced_id: Optional[str] = None  # node ID in the TXT record

    def slot(self):
        return _node_registry.get(self.slot_id)

    def to_dict(self) -> dict:
        slot = self.slot()
        return {
            "endpoint":  self.ep_id,
            "kind":      self.kind,
            "slot_id":   self.slot_id,
            "label":     self.label,
            "port":      self.port,
            "listening": self.server is not None,
            "mdns":      self.mdns_info is not None,
            "radio_ready": (slot.connection_manager.is_ready.is_set()
                             if slot else False),
            "known_nodes": (len(slot.meshtastic_data.nodes)
                             if slot else 0),
        }


def _sanitize_label(raw: str) -> str:
    """mDNS instance names: keep it clean — alnum + dashes."""
    cleaned = "".join(c for c in str(raw or "") if c.isalnum() or c == "-")
    return cleaned[:24] or "node"


def _build_endpoints(cfg: dict) -> List[BrokerEndpoint]:
    """Derive the endpoint set from the live node registry.
    Primary slot keeps the legacy port + mdns_name; every additional slot
    gets extra_port_base+n; MD_ALL (if enabled) gets all_feed_port."""
    eps: List[BrokerEndpoint] = []
    primary_port = int(cfg.get("port", 4403))
    base         = int(cfg.get("extra_port_base", 4404))
    fallback_nm  = str(cfg.get("mdns_name", "MeshDash")) or "MeshDash"

    for i, (slot_id, slot) in enumerate(_node_registry.items()):
        label = getattr(slot, "label", None) or slot_id
        if i == 0:
            # Primary: keep the configured mDNS name so existing apps that
            # already know "MeshDash" keep finding it.
            name = fallback_nm
            port = primary_port
        else:
            name = f"MeshDash_{_sanitize_label(label)}"
            port = base + i - 1
        eps.append(BrokerEndpoint(slot_id, "slot", slot_id, name, port))

    if cfg.get("all_feed_enabled", True) and _node_registry:
        bslot = cfg.get("all_feed_broadcast_slot", "") or next(
            iter(_node_registry.keys()))
        if bslot not in _node_registry:
            bslot = next(iter(_node_registry.keys()))
        eps.append(BrokerEndpoint("all", "all", bslot, "MeshDash_ALL",
                                  int(cfg.get("all_feed_port", 4413))))
    return eps


# ══════════════════════════════════════════════════════════════════════════════
# mDNS announcement — spoof a Meshtastic node per endpoint so phone apps
# auto-discover every servable mesh. Mirrors firmware WiFiAPClient.cpp:
#   service _meshtastic._tcp on the API port, TXT records shortname + id
# ══════════════════════════════════════════════════════════════════════════════

_zeroconf: Any = None
_mdns_infos: List[Any] = []

def _mdns_local_ip() -> str:
    """Best-effort LAN IP for the mDNS A record (UDP trick, no traffic sent)."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
        finally:
            s.close()
    except Exception:
        return "127.0.0.1"


def _mdns_node_id(slot) -> str:
    """The real local node ID (e.g. !a4f5c2d1) if we have one, else a stable fake."""
    try:
        md = slot.meshtastic_data if slot else None
        nid = getattr(md, "local_node_id", None) if md else None
        if nid:
            return str(nid)
    except Exception:
        pass
    return "!0000dash"  # stable placeholder — apps only use it as a label


async def _start_mdns(cfg: dict, endpoints: List[BrokerEndpoint]):
    """Register one _meshtastic._tcp service per endpoint via zeroconf.
    Safe no-op if zeroconf isn't installed."""
    global _zeroconf, _mdns_infos
    if not cfg.get("mdns_enabled", True):
        return
    try:
        from zeroconf import Zeroconf, ServiceInfo
    except ImportError:
        logger.warning("mDNS: zeroconf not installed — discovery off "
                       "(pip install zeroconf into the panel venv)")
        _dbg("WARN", "server", "info", "mDNS off — zeroconf not installed")
        return

    await _stop_mdns()

    local_ip = _mdns_local_ip()
    try:
        _zeroconf = Zeroconf()
    except Exception as e:
        logger.warning("mDNS: Zeroconf() failed: %r", e)
        _dbg("WARN", "server", "info", f"mDNS Zeroconf() failed: {e!r}")
        return

    # Display naming (what phone apps show): the Apple app renders
    # "<shortname>_<last4 of id>" from the TXT records, falling back to the
    # instance name. The shortname is the only label the app gives us, so it
    # carries the slot identity: primary → "MeshDash_e924", extras →
    # "MeshDash_MQTTRadio_8498" (slot label + node id), merged feed →
    # "MeshDash_ALL" with NO id TXT.
    for ep in endpoints:
        if ep.kind == "all":
            shortname = "MeshDash_ALL"
            node_id   = None
            props     = {"shortname": shortname}
        else:
            shortname = ep.label
            node_id   = _mdns_node_id(ep.slot())
            props     = {"shortname": shortname}
            if node_id != "!0000dash":
                # Real ID known — publish it. While only the placeholder is
                # known (radio handshake still in flight) omit "id" so the
                # app shows plain "MeshDash" instead of "MeshDash_dash";
                # the watchdog re-announces with the real ID once it lands.
                props["id"] = node_id
        try:
            info = ServiceInfo(
                "_meshtastic._tcp.local.",
                f"{ep.label}._meshtastic._tcp.local.",
                addresses=[socket.inet_aton(local_ip)],
                port=ep.port,
                properties=props,
                server=f"{ep.label}.local.",
            )
            # Async API — the sync one blocks the event loop (EventLoopBlocked)
            await asyncio.wait_for(
                _zeroconf.async_register_service(info), timeout=15.0)
            ep.mdns_info = info
            ep.mdns_announced_id = node_id
            _mdns_infos.append(info)
            logger.info("mDNS: announcing %s.local as _meshtastic._tcp:%d "
                        "(shortname=%s id=%s)",
                        ep.label, ep.port, shortname, node_id)
            _dbg("INFO", "server", "info", "mDNS ANNOUNCING",
                 f"{ep.label}.local _meshtastic._tcp:{ep.port} ip={local_ip} "
                 f"shortname={shortname} id={node_id}")
        except Exception as e:
            # NonUniqueNameException etc — str(e) is often empty, so use repr
            logger.warning("mDNS: registration of %s failed: %r", ep.label, e)
            _dbg("WARN", "server", "info",
                 f"mDNS registration of {ep.label} failed: {e!r}")


async def _stop_mdns():
    """Unregister and close mDNS. Safe if never started."""
    global _zeroconf, _mdns_infos
    if _zeroconf is not None:
        for info in _mdns_infos:
            try:
                await asyncio.wait_for(
                    _zeroconf.async_unregister_service(info), timeout=5.0)
            except Exception:
                pass
        try:
            await asyncio.wait_for(_zeroconf.async_close(), timeout=5.0)
        except Exception:
            pass
    _zeroconf = None
    _mdns_infos = []
    for ep in _endpoints.values():
        ep.mdns_info = None


def _mdns_status() -> dict:
    return {
        "mdns_running": _zeroconf is not None,
        "mdns_services": [ep.label for ep in _endpoints.values()
                          if ep.mdns_info is not None],
    }


# ══════════════════════════════════════════════════════════════════════════════
# Access control helpers
# ══════════════════════════════════════════════════════════════════════════════

def _ip_allowed(peer_ip: str, allow_nets: List[str]) -> bool:
    """Empty allowlist = allow all. Otherwise peer must fall inside a CIDR."""
    if not allow_nets:
        return True
    try:
        import ipaddress
        addr = ipaddress.ip_address(peer_ip)
        for net in allow_nets:
            if addr in ipaddress.ip_network(str(net), strict=False):
                return True
    except Exception:
        pass
    return False


# ══════════════════════════════════════════════════════════════════════════════
# Logging
# ══════════════════════════════════════════════════════════════════════════════

def _dbg(level: str, cid: str, direction: str, msg: str, detail: str = ""):
    _debug_log.appendleft({
        "ts":        time.time(),
        "level":     level,
        "cid":       cid,
        "direction": direction,
        "msg":       msg,
        "detail":    detail,
    })
    fn = (logger.error   if level == "ERROR" else
          logger.warning  if level == "WARN"  else
          logger.debug)
    fn("[%s] %s %s %s", cid, direction, msg, detail[:120] if detail else "")


# ══════════════════════════════════════════════════════════════════════════════
# Wire framing
# ══════════════════════════════════════════════════════════════════════════════

def _frame(proto_bytes: bytes) -> bytes:
    length = len(proto_bytes)
    return bytes([START1, START2, (length >> 8) & 0xFF, length & 0xFF]) + proto_bytes


async def _write_frame(writer: asyncio.StreamWriter, proto_bytes: bytes,
                       client_cid: str, label: str,
                       pkts_tx_ref: Optional[list] = None):
    data = _frame(proto_bytes)
    writer.write(data)
    await asyncio.wait_for(writer.drain(), timeout=10.0)
    if pkts_tx_ref is not None:
        pkts_tx_ref[0] += 1
    _dbg("INFO", client_cid, "tx", label,
         f"len={len(proto_bytes)} hdr={data[:8].hex()}")


async def _read_frame(reader: asyncio.StreamReader,
                      cid: str, timeout: float = 120.0) -> Optional[bytes]:
    # Header scan: START1 (0x94) then START2 (0xC3). Mobile apps sometimes
    # prepend stray 0x94 bytes before a frame (issue #16), so after START1 we
    # keep waiting for START2 while skipping further START1s; any other byte
    # restarts the scan. Stray START2s outside a header are "wake" bytes.
    wake = 0
    want_start2 = False
    while True:
        b = await asyncio.wait_for(reader.read(1), timeout=timeout)
        if not b:
            return None
        c = b[0]
        if want_start2:
            if c == START2:
                if wake:
                    _dbg("INFO", cid, "rx", f"drained {wake} wake bytes")
                break  # full header received
            if c == START1:
                continue  # stray 0x94 — keep waiting for 0xC3
            _dbg("INFO", cid, "rx",
                 f"skip byte 0x{c:02x} after START1 — rescan")
            want_start2 = False
            continue
        if c == START2:
            wake += 1
            continue
        if c == START1:
            want_start2 = True
            continue
        _dbg("INFO", cid, "rx", f"skip byte 0x{c:02x}")

    lb     = await asyncio.wait_for(reader.readexactly(2), timeout=5.0)
    length = (lb[0] << 8) | lb[1]
    _dbg("INFO", cid, "rx", f"frame header OK len={length}")

    if length == 0:
        return b""
    if length > MAX_PACKET:
        _dbg("ERROR", cid, "rx", f"oversized frame {length} — drop")
        return None
    return await asyncio.wait_for(reader.readexactly(length), timeout=30.0)


# ══════════════════════════════════════════════════════════════════════════════
# Protobuf builders — config & module config
# ══════════════════════════════════════════════════════════════════════════════

def _build_my_info(interface) -> bytes:
    """Build FromRadio{my_info}."""
    fr = mesh_pb2.FromRadio()
    mi = mesh_pb2.MyNodeInfo()
    if interface and hasattr(interface, "myInfo") and interface.myInfo:
        mi.my_node_num = getattr(interface.myInfo, "my_node_num", 0)
    fr.my_info.CopyFrom(mi)
    return fr.SerializeToString()


def _build_metadata(interface, md_data) -> Optional[bytes]:
    """
    Build FromRadio{metadata}. Prefer live interface metadata, fall back to
    meshtastic_data dict, then emit a minimal valid struct.
    """
    try:
        fr   = mesh_pb2.FromRadio()
        meta = mesh_pb2.DeviceMetadata()

        # Best path: use metadata from the live interface if present
        if interface and hasattr(interface, "metadata") and interface.metadata:
            meta.CopyFrom(interface.metadata)
            fr.metadata.CopyFrom(meta)
            return fr.SerializeToString()

        # Fallback: reconstruct from meshtastic_data dict
        info = (md_data.local_node_info or {}) if md_data else {}
        fw   = (info.get("firmwareVersion") or info.get("firmware_version") or
                info.get("metadata", {}).get("firmwareVersion") or "2.5.0.0")
        meta.firmware_version = str(fw)

        hw_raw = (info.get("hwModel") or info.get("hw_model") or
                  info.get("user", {}).get("hwModel") or 0)
        hw = 0
        if isinstance(hw_raw, str):
            try:
                hw = mesh_pb2.HardwareModel.Value(hw_raw)
            except Exception:
                pass
        else:
            hw = int(hw_raw or 0)
        meta.hw_model = hw

        fr.metadata.CopyFrom(meta)
        return fr.SerializeToString()
    except Exception as e:
        logger.debug("metadata build: %s", e)
        return None


def _build_config_section(iface, section_name: str, md_data=None) -> bytes:
    """
    Build FromRadio{config{<section_name>}} using the real localConfig from
    the interface. Falls back to an empty section on any error so the
    handshake is never skipped.

    section_name must be one of:
      device, position, power, network, display, lora, bluetooth, security
    """
    fr  = mesh_pb2.FromRadio()
    cfg = config_pb2.Config()
    try:
        if (iface and hasattr(iface, "localNode") and iface.localNode and
                hasattr(iface.localNode, "localConfig") and
                iface.localNode.localConfig):
            sub = getattr(iface.localNode.localConfig, section_name, None)
            if sub is not None:
                getattr(cfg, section_name).CopyFrom(sub)
                logger.debug("config{%s}: from interface.localNode", section_name)
            else:
                logger.debug("config{%s}: field missing in localConfig", section_name)
        else:
            # Special fallback for lora from md_data dict
            if section_name == "lora" and md_data:
                _fill_lora_fallback(cfg, md_data)
            logger.debug("config{%s}: no localNode, using empty", section_name)
    except Exception as e:
        logger.debug("config{%s} build error: %s", section_name, e)
    fr.config.CopyFrom(cfg)
    return fr.SerializeToString()


def _fill_lora_fallback(cfg: config_pb2.Config, md_data):
    """Fill cfg.lora from meshtastic_data dict when localNode is unavailable."""
    try:
        info      = (md_data.local_node_info or {}) if md_data else {}
        lora_info = (info.get("loraConfig") or info.get("lora_config") or
                     info.get("config", {}).get("lora") or {})

        region_raw = lora_info.get("region") or info.get("region") or "EU_868"
        if isinstance(region_raw, str):
            try:
                cfg.lora.region = config_pb2.Config.LoRaConfig.RegionCode.Value(region_raw)
            except Exception:
                cfg.lora.region = 4  # EU_868
        else:
            cfg.lora.region = int(region_raw or 4)

        cfg.lora.use_preset = True
        preset_raw = (lora_info.get("modemPreset") or
                      lora_info.get("modem_preset") or "LONG_FAST")
        if isinstance(preset_raw, str):
            try:
                cfg.lora.modem_preset = (
                    config_pb2.Config.LoRaConfig.ModemPreset.Value(preset_raw))
            except Exception:
                cfg.lora.modem_preset = 0
        else:
            cfg.lora.modem_preset = int(preset_raw or 0)

        cfg.lora.hop_limit  = int(
            lora_info.get("hopLimit") or lora_info.get("hop_limit") or 3)
        cfg.lora.tx_enabled = bool(lora_info.get("txEnabled", True))
        cfg.lora.tx_power   = int(
            lora_info.get("txPower") or lora_info.get("tx_power") or 0)
    except Exception as e:
        logger.debug("lora fallback fill: %s", e)


def _build_session_key_config(iface) -> bytes:
    """
    Build FromRadio{config{sessionkey}}.
    The firmware sends this as a Config with the sessionkey oneof field populated.
    If sessionkey is not supported in the installed protobuf version (older
    meshtastic-python), we return an empty FromRadio frame and log a debug
    message rather than crashing — the handshake continues normally.
    """
    fr  = mesh_pb2.FromRadio()
    cfg = config_pb2.Config()
    try:
        # First check: does Config even have a sessionkey field?
        if not hasattr(cfg, "sessionkey"):
            logger.debug("config{sessionkey}: not supported in this protobuf version, skipping")
            return fr.SerializeToString()

        if (iface and hasattr(iface, "localNode") and iface.localNode and
                hasattr(iface.localNode, "localConfig") and
                iface.localNode.localConfig and
                hasattr(iface.localNode.localConfig, "sessionkey")):
            sk = iface.localNode.localConfig.sessionkey
            cfg.sessionkey.CopyFrom(sk)
        else:
            # Emit empty sessionkey config — valid protobuf, client sees the packet
            cfg.sessionkey.CopyFrom(config_pb2.Config.SessionkeyConfig())
        fr.config.CopyFrom(cfg)
    except AttributeError as e:
        # SessionkeyConfig class or sessionkey field doesn't exist on this version
        logger.debug("config{sessionkey}: AttributeError (%s), sending empty frame", e)
        return mesh_pb2.FromRadio().SerializeToString()
    except Exception as e:
        logger.debug("sessionkey config build: %s", e)
        return mesh_pb2.FromRadio().SerializeToString()
    return fr.SerializeToString()


def _build_module_config_section(iface, field_name: str) -> bytes:
    """
    Build FromRadio{moduleConfig{<field_name>}} using the real moduleConfig
    from the interface. Falls back to an empty section on any error.

    Handles both old meshtastic-python (camelCase FromRadio.moduleConfig field)
    and new versions (snake_case FromRadio.module_config field).
    If module_config_pb2 is unavailable entirely, returns an empty FromRadio frame
    so the handshake is never aborted.

    field_name must be one of:
      mqtt, serial, external_notification, store_forward, range_test,
      telemetry, canned_message, audio, remote_hardware, neighbor_info,
      ambient_lighting, detection_sensor, paxcounter
    """
    fr = mesh_pb2.FromRadio()

    # If module_config_pb2 is not available, emit a bare empty frame so the
    # client at least sees the right number of packets in the handshake.
    if module_config_pb2 is None:
        logger.debug("moduleConfig{%s}: module_config_pb2 unavailable, sending empty frame", field_name)
        return fr.SerializeToString()

    mc = module_config_pb2.ModuleConfig()
    try:
        if (iface and hasattr(iface, "localNode") and iface.localNode and
                hasattr(iface.localNode, "moduleConfig") and
                iface.localNode.moduleConfig):
            sub = getattr(iface.localNode.moduleConfig, field_name, None)
            if sub is not None:
                getattr(mc, field_name).CopyFrom(sub)
                logger.debug("moduleConfig{%s}: from interface.localNode", field_name)
            else:
                logger.debug("moduleConfig{%s}: field missing", field_name)
        else:
            logger.debug("moduleConfig{%s}: no localNode, using empty", field_name)
    except Exception as e:
        logger.debug("moduleConfig{%s} build error: %s", field_name, e)

    # Set the module_config field on FromRadio using the correct name for this
    # installed version of meshtastic-python.
    try:
        getattr(fr, _FROMRADIO_MODULE_CONFIG_FIELD).CopyFrom(mc)
    except AttributeError as e:
        # Neither field name worked — this version of the protobuf doesn't
        # support module configs at all. Return bare frame rather than crashing.
        logger.debug("moduleConfig{%s}: FromRadio has no module config field (%s), sending empty", field_name, e)
        return mesh_pb2.FromRadio().SerializeToString()
    except Exception as e:
        logger.debug("moduleConfig{%s}: unexpected error assigning field: %s", field_name, e)
        return mesh_pb2.FromRadio().SerializeToString()

    return fr.SerializeToString()


# ══════════════════════════════════════════════════════════════════════════════
# Protobuf builders — channels
# ══════════════════════════════════════════════════════════════════════════════

def _build_channel(index: int, is_primary: bool = False,
                   real_channel=None) -> bytes:
    """
    Build FromRadio{channel} packet.
    If real_channel is a Channel protobuf from localNode.channels, use it directly
    so actual PSK, name, and role are faithfully replicated.
    """
    fr = mesh_pb2.FromRadio()
    if real_channel is not None and hasattr(real_channel, "SerializeToString"):
        fr.channel.CopyFrom(real_channel)
    else:
        ch       = channel_pb2.Channel()
        ch.index = index
        ch.role  = (channel_pb2.Channel.Role.Value("PRIMARY") if is_primary
                    else channel_pb2.Channel.Role.Value("DISABLED"))
        if is_primary:
            cs      = channel_pb2.ChannelSettings()
            cs.name = "LongFast"
            ch.settings.CopyFrom(cs)
        fr.channel.CopyFrom(ch)
    return fr.SerializeToString()


# ══════════════════════════════════════════════════════════════════════════════
# Protobuf builders — node info
# ══════════════════════════════════════════════════════════════════════════════

def _build_node_info(node: dict) -> Optional[bytes]:
    try:
        fr       = mesh_pb2.FromRadio()
        ni       = mesh_pb2.NodeInfo()
        node_id  = node.get("node_id") or node.get("id") or ""
        node_num = node.get("node_num") or node.get("num") or 0

        if not node_num and isinstance(node_id, str) and node_id.startswith("!"):
            try:
                node_num = int(node_id[1:], 16)
            except Exception:
                pass
        if not node_num:
            return None

        ni.num = int(node_num)

        u            = mesh_pb2.User()
        u.id         = str(node_id)
        u.long_name  = str(node.get("long_name")  or node.get("longName")  or node_id)
        u.short_name = str(node.get("short_name") or node.get("shortName") or "???")
        hw           = node.get("hw_model") or node.get("hwModel") or 0
        if isinstance(hw, str):
            try:
                hw = mesh_pb2.HardwareModel.Value(hw)
            except Exception:
                hw = 0
        u.hw_model = int(hw)

        # Public key for PKI-based admin (critical for admin/traceroute auth)
        pk = node.get("public_key") or node.get("publicKey") or b""
        if isinstance(pk, str):
            import base64 as _b64
            try:
                pk = _b64.b64decode(pk)
            except Exception:
                pk = b""
        if pk:
            u.public_key = bytes(pk)

        ni.user.CopyFrom(u)

        lat = node.get("latitude")
        lon = node.get("longitude")
        alt = node.get("altitude")
        if lat is not None and lon is not None:
            pos             = mesh_pb2.Position()
            pos.latitude_i  = int(float(lat) * 1e7)
            pos.longitude_i = int(float(lon) * 1e7)
            if alt is not None:
                pos.altitude = int(float(alt))
            ni.position.CopyFrom(pos)

        bat = node.get("battery_level")
        snr = node.get("snr")
        if bat is not None:
            dm              = mesh_pb2.DeviceMetrics()
            dm.battery_level = int(float(bat))
            ni.device_metrics.CopyFrom(dm)
        if snr is not None:
            ni.snr = float(snr)

        lh = node.get("last_heard") or node.get("lastHeard")
        if lh:
            ni.last_heard = int(lh)

        # is_favorite / is_muted flags if present
        if node.get("isFavorite") or node.get("is_favorite"):
            ni.is_favorite = True

        fr.node_info.CopyFrom(ni)
        b = fr.SerializeToString()
        return b if b else None
    except Exception as e:
        logger.debug("node_info build: %s", e)
        return None


# ══════════════════════════════════════════════════════════════════════════════
# Protobuf builders — incoming mesh packets
# ══════════════════════════════════════════════════════════════════════════════

def _build_from_radio_frame(packet: dict) -> Optional[bytes]:
    """
    Build a framed FromRadio protobuf from an incoming radio event.

    Handles two cases:
    1. Mesh packets (packet dict with 'raw' MeshPacket or decoded fields)
       → wraps in FromRadio{packet}
    2. Non-packet FromRadio payloads delivered by meshtastic-python
       (e.g. mqttClientProxyMessage, queueStatus) where the library
       stores the raw FromRadio bytes directly in packet["raw_from_radio"]
       → re-frames those bytes directly
    """
    try:
        # Case 1: raw FromRadio protobuf bytes stored directly (mqtt proxy, etc.)
        raw_fr = packet.get("raw_from_radio")
        if raw_fr and isinstance(raw_fr, bytes) and len(raw_fr) > 0:
            return raw_fr  # already serialized FromRadio bytes

        # Case 2: full raw MeshPacket protobuf stored in packet["raw"]
        fr  = mesh_pb2.FromRadio()
        raw = packet.get("raw")
        if raw is not None and hasattr(raw, "SerializeToString"):
            fr.packet.CopyFrom(raw)
        else:
            mp       = mesh_pb2.MeshPacket()
            from_num = packet.get("from") or packet.get("fromId") or 0
            to_num   = packet.get("to")   or packet.get("toId")   or 0xFFFFFFFF

            if isinstance(from_num, str) and from_num.startswith("!"):
                from_num = int(from_num[1:], 16)
            if isinstance(to_num, str) and to_num.startswith("!"):
                to_num = int(to_num[1:], 16)

            setattr(mp, "from", int(from_num) if from_num else 0)
            mp.to      = int(to_num) if to_num else 0xFFFFFFFF
            mp.id      = int(packet.get("id", 0))
            mp.channel = int(packet.get("channel", 0))

            snr  = packet.get("rxSnr")
            rssi = packet.get("rxRssi")
            if snr  is not None: mp.rx_snr  = float(snr)
            if rssi is not None: mp.rx_rssi = int(rssi)

            hl = packet.get("hopLimit")
            hs = packet.get("hopStart")
            if hl is not None: mp.hop_limit = int(hl)
            if hs is not None: mp.hop_start = int(hs)

            decoded  = packet.get("decoded") or {}
            port_num = decoded.get("portnum", 0)
            if isinstance(port_num, str):
                try:
                    port_num = portnums_pb2.PortNum.Value(port_num)
                except Exception:
                    port_num = 0

            payload = decoded.get("payload") or b""
            if isinstance(payload, str):
                try:
                    import base64 as _b64
                    payload = _b64.b64decode(payload)
                except Exception:
                    payload = payload.encode("utf-8", errors="replace")

            data         = mesh_pb2.Data()
            data.portnum = port_num
            data.payload = bytes(payload)

            # Propagate want_response so traceroute/admin replies work correctly
            if decoded.get("wantResponse") or decoded.get("want_response"):
                data.want_response = True
            if decoded.get("requestId") or decoded.get("request_id"):
                data.request_id = int(
                    decoded.get("requestId") or decoded.get("request_id", 0))
            if decoded.get("replyId") or decoded.get("reply_id"):
                data.reply_id = int(
                    decoded.get("replyId") or decoded.get("reply_id", 0))

            mp.decoded.CopyFrom(data)
            fr.packet.CopyFrom(mp)

        b = fr.SerializeToString()
        return b if b else None
    except Exception as e:
        logger.debug("from_radio frame build: %s", e)
        return None


def _port_name(portnum: int) -> str:
    try:
        return portnums_pb2.PortNum.Name(portnum)
    except Exception:
        return str(portnum)


# ── Mesh taming (MQTT-scale filtering) ─────────────────────────────────────

_node_last_fwd: Dict[str, float] = {}   # "portnum:fromId" -> last forward ts


def _parse_channel_list(vals) -> set:
    """Channel indices from config (ints or numeric strings), 0-7 only."""
    out = set()
    for v in vals or []:
        try:
            ch = int(v)
        except (TypeError, ValueError):
            continue
        if 0 <= ch <= 7:
            out.add(ch)
    return out


def _parse_portnum_list(vals) -> set:
    """Portnums from config — names (NEIGHBORINFO_APP) or numbers."""
    out = set()
    for v in vals or []:
        try:
            out.add(int(v))
            continue
        except (TypeError, ValueError):
            pass
        try:
            out.add(portnums_pb2.PortNum.Value(str(v).upper()))
        except Exception:
            pass
    return out


def _throttle_interval(portnum: int, cfg: dict) -> int:
    """Min seconds between forwards per node for this portnum (0 = off)."""
    try:
        if portnum == portnums_pb2.PortNum.Value("NODEINFO_APP"):
            return int(cfg.get("nodeinfo_min_interval") or 0)
        if portnum == portnums_pb2.PortNum.Value("POSITION_APP"):
            return int(cfg.get("position_min_interval") or 0)
        if portnum == portnums_pb2.PortNum.Value("TELEMETRY_APP"):
            return int(cfg.get("telemetry_min_interval") or 0)
    except Exception:
        pass
    return 0


def _cap_nodes(nodes: List[dict], cfg: dict) -> List[dict]:
    """Cap the nodeDB by most-recently-heard. 0/unset = no cap."""
    cap = int(cfg.get("max_nodes") or 0)
    if cap <= 0 or len(nodes) <= cap:
        return nodes

    def _recency(n: dict) -> float:
        return (n.get("last_heard") or n.get("lastHeard") or
                n.get("last_seen") or 0)

    return sorted(nodes, key=_recency, reverse=True)[:cap]


def _filter_reason(packet: dict, portnum: int, from_id: str,
                   now: float) -> Optional[str]:
    """Return a drop reason for the mesh-taming filters, or None to forward."""
    cfg = _load_config()

    if portnum in _parse_portnum_list(cfg.get("drop_portnums")):
        return f"portnum {_port_name(portnum)} dropped"

    ch = packet.get("channel")
    if isinstance(ch, int) and ch >= 0:
        allow = _parse_channel_list(cfg.get("channel_allow"))
        block = _parse_channel_list(cfg.get("channel_block"))
        if allow and ch not in allow:
            return f"channel {ch} not in allow list"
        if ch in block:
            return f"channel {ch} blocked"

    interval = _throttle_interval(portnum, cfg)
    if interval > 0 and from_id:
        key = f"{portnum}:{from_id}"
        last = _node_last_fwd.get(key, 0.0)
        if now - last < interval:
            return f"throttled {_port_name(portnum)} (min {interval}s)"
        _node_last_fwd[key] = now
        if len(_node_last_fwd) > 4096:   # purge stale throttle entries
            cutoff = now - max(interval, 3600)
            for k in [k for k, ts in _node_last_fwd.items() if ts < cutoff]:
                del _node_last_fwd[k]

    return None


# ══════════════════════════════════════════════════════════════════════════════
# Active clients
# ══════════════════════════════════════════════════════════════════════════════

class ProxyClient:
    __slots__ = ("cid", "peer_ip", "peer_port", "writer", "ep",
                 "connected_at", "pkts_rx", "pkts_tx",
                 "last_activity", "handshake_done", "config_id",
                 "session", "rl_count", "rl_window")

    def __init__(self, writer, peer, ep=None):
        self.cid            = str(uuid.uuid4())[:8]
        self.peer_ip        = peer[0]
        self.peer_port      = peer[1]
        self.writer         = writer
        self.ep             = ep       # BrokerEndpoint this client connected to
        self.connected_at   = time.time()
        self.pkts_rx        = 0
        self.pkts_tx        = 0
        self.last_activity  = time.time()
        self.handshake_done = False
        self.config_id      = 0
        self.session: Optional[Session] = None
        self.rl_count       = 0     # rate-limit window counter
        self.rl_window      = 0.0   # rate-limit window start

    def to_dict(self):
        return {
            "cid":            self.cid,
            "endpoint":       self.ep.ep_id if self.ep else None,
            "ip":             self.peer_ip,
            "port":           self.peer_port,
            "connected_at":   self.connected_at,
            "connected_secs": int(time.time() - self.connected_at),
            "pkts_rx":        self.pkts_rx,
            "pkts_tx":        self.pkts_tx,
            "last_activity":  self.last_activity,
            "handshake_done": self.handshake_done,
            "config_id":      self.config_id,
            "session_id":     self.session.session_id if self.session else None,
            "node_id":        self.session.from_node_id if self.session else None,
            "node_name":      self.session.from_node_name if self.session else None,
        }


_active_clients: Dict[str, ProxyClient] = {}


# ══════════════════════════════════════════════════════════════════════════════
# Multi-slot routing helpers
# ══════════════════════════════════════════════════════════════════════════════

def _merged_nodes() -> List[dict]:
    """Union of every slot's nodeDB, deduped by node num — the MD_ALL mesh.
    Node nums are globally unique on the real mesh, so no remapping is needed:
    the same physical node seen by two slots is one entry."""
    seen: set = set()
    out: List[dict] = []
    for slot in _node_registry.values():
        md = getattr(slot, "meshtastic_data", None)
        if not md:
            continue
        for node in md.nodes.values():
            num = node.get("node_num") or node.get("num")
            if not num:
                nid = node.get("node_id") or node.get("id") or ""
                if isinstance(nid, str) and nid.startswith("!"):
                    try:
                        num = int(nid[1:], 16)
                    except Exception:
                        num = None
            if not num or num in seen:
                continue
            seen.add(num)
            out.append(node)
    return out


def _route_slot(ep, mp):
    """Pick which slot's radio transmits a client's MeshPacket.
      ^all          → the endpoint's own slot (MD_ALL: configured broadcast slot)
      DM / admin    → the slot whose local node or nodeDB owns the destination
    Falls back to the endpoint's slot when the destination is unknown."""
    if ep is None or ep.kind == "slot":
        return ep.slot() if ep else None
    to_num = int(getattr(mp, "to", 0) or 0)
    if not to_num or to_num == 0xFFFFFFFF:
        return ep.slot()
    to_hex = "{:08x}".format(to_num)
    # 1. Is the destination one of our local nodes? (admin packets are
    #    addressed to the radio itself)
    for slot in _node_registry.values():
        md = getattr(slot, "meshtastic_data", None)
        if md and str(getattr(md, "local_node_id", "") or "").lstrip("!") == to_hex:
            return slot
    # 2. Which slot's nodeDB knows the destination node?
    for slot in _node_registry.values():
        md = getattr(slot, "meshtastic_data", None)
        if not md:
            continue
        for node in md.nodes.values():
            nid = str(node.get("node_id") or node.get("id") or "").lstrip("!")
            if nid == to_hex:
                return slot
    return ep.slot()


def _ep_wants(ep, slot_id) -> bool:
    """Does this endpoint carry traffic that originated on slot_id?
    MD_ALL carries everything; slot endpoints only their own slot."""
    if ep is None or slot_id is None:
        return True
    if ep.kind == "all":
        return True
    return ep.slot_id == slot_id


# ══════════════════════════════════════════════════════════════════════════════
# Handshake — exact match of firmware PhoneAPI STATE machine
# ══════════════════════════════════════════════════════════════════════════════

# Full LocalConfig section order — matches firmware STATE_SEND_CONFIG exactly
_CONFIG_SECTIONS = [
    "device", "position", "power", "network", "display",
    "lora", "bluetooth", "security",
]

# Full ModuleConfig section order — matches firmware STATE_SEND_MODULE_CONFIG exactly
# Names here are protobuf field names on the ModuleConfig message.
_MODULE_CONFIG_SECTIONS = [
    ("mqtt",                  "mqtt"),
    ("serial",                "serial"),
    ("ext_notification",      "external_notification"),  # log label, pb field name
    ("store_forward",         "store_forward"),
    ("range_test",            "range_test"),
    ("telemetry",             "telemetry"),
    ("canned_message",        "canned_message"),
    ("audio",                 "audio"),
    ("remote_hardware",       "remote_hardware"),
    ("neighbor_info",         "neighbor_info"),
    ("ambient_lighting",      "ambient_lighting"),
    ("detection_sensor",      "detection_sensor"),
    ("paxcounter",            "paxcounter"),
]


async def _send_handshake(writer: asyncio.StreamWriter,
                          config_id: int,
                          client: ProxyClient,
                          slot,
                          session: Session,
                          ep=None):
    tx    = [0]
    cid   = client.cid
    md    = slot.meshtastic_data if slot else None
    iface = slot.connection_manager.interface if slot else None
    if ep is not None and ep.kind == "all":
        nodes = _merged_nodes()   # MD_ALL: merged nodeDB across every slot
    else:
        nodes = list(md.nodes.values()) if md else []
    fcfg     = _load_config()
    nodes    = _cap_nodes(nodes, fcfg)
    allow_ch = _parse_channel_list(fcfg.get("channel_allow"))
    block_ch = _parse_channel_list(fcfg.get("channel_block"))

    _dbg("INFO", cid, "tx", "HANDSHAKE START",
         f"config_id={config_id} nodes={len(nodes)} queued={len(session.msg_queue)}")

    # ── 1. MyInfo ────────────────────────────────────────────────────────────
    await _write_frame(writer, _build_my_info(iface), cid,
                       "FromRadio{my_info}", tx)

    # ── 2. Device metadata ───────────────────────────────────────────────────
    b = _build_metadata(iface, md)
    if b:
        await _write_frame(writer, b, cid, "FromRadio{metadata}", tx)

    # ── 3. Channels (all 8 slots) ─────────────────────────────────────────────
    #    Firmware sends channels BEFORE LocalConfig sections.
    real_channels = None
    try:
        if iface and hasattr(iface, "localNode") and iface.localNode:
            real_channels = getattr(iface.localNode, "channels", None)
    except Exception:
        pass

    if real_channels and len(real_channels) > 0:
        ch_count = 0
        for ch_obj in real_channels:
            try:
                idx      = getattr(ch_obj, "index", ch_count)
                role_val = getattr(ch_obj, "role", 0)
                try:
                    role_name = channel_pb2.Channel.Role.Name(role_val)
                except Exception:
                    role_name = str(role_val)
                if idx in block_ch or (allow_ch and idx not in allow_ch):
                    b   = _build_channel(idx, is_primary=False)
                    lbl = f"FromRadio{{channel[{idx}] DISABLED (filtered)}}"
                else:
                    b   = _build_channel(idx, real_channel=ch_obj)
                    lbl = f"FromRadio{{channel[{idx}] {role_name}}}"
                await _write_frame(writer, b, cid, lbl, tx)
                ch_count += 1
            except Exception as e:
                logger.debug("channel build error ch=%d: %s", ch_count, e)
        # Pad to 8 if needed (firmware always sends exactly 8 channel slots)
        for i in range(ch_count, 8):
            b = _build_channel(i, is_primary=False)
            await _write_frame(writer, b, cid,
                               f"FromRadio{{channel[{i}] DISABLED (pad)}}", tx)
    else:
        logger.debug("No real channels from interface, using synthetic")
        for i in range(8):
            ok  = (i not in block_ch and (not allow_ch or i in allow_ch))
            b   = _build_channel(i, is_primary=(i == 0 and ok))
            lbl = f"FromRadio{{channel[{i}] {'PRIMARY' if i == 0 and ok else 'DISABLED'}}}"
            await _write_frame(writer, b, cid, lbl, tx)

    # ── 4. LocalConfig sections (8 sections) ──────────────────────────────────
    for section in _CONFIG_SECTIONS:
        b = _build_config_section(iface, section, md_data=md)
        await _write_frame(writer, b, cid, f"FromRadio{{config{{{section}}}}}", tx)

    # ── 5. SessionKey config ──────────────────────────────────────────────────
    #    Firmware sends this after security config.
    #    Required for state-changing admin ops (traceroute, remote config, etc.)
    b = _build_session_key_config(iface)
    await _write_frame(writer, b, cid, "FromRadio{config{sessionkey}}", tx)

    # ── 6. ModuleConfig sections (13 sections) ────────────────────────────────
    for label, field in _MODULE_CONFIG_SECTIONS:
        b = _build_module_config_section(iface, field)
        await _write_frame(writer, b, cid,
                           f"FromRadio{{moduleConfig{{{label}}}}}", tx)

    # ── 7. All node infos ────────────────────────────────────────────────────
    node_count = 0
    for node in nodes:
        b = _build_node_info(node)
        if b:
            await _write_frame(writer, b, cid,
                               f"FromRadio{{node_info {node.get('node_id', '?')}}}", tx)
            node_count += 1

    # ── 8. Replay queued messages for this session ───────────────────────────
    queued = session.drain_queue()
    if queued:
        _dbg("INFO", cid, "tx", f"REPLAYING {len(queued)} queued messages",
             f"for session {session.session_id}")
        for (ts, proto_bytes, label) in queued:
            age = int(time.time() - ts)
            await _write_frame(writer, proto_bytes, cid,
                               f"REPLAY[{age}s ago] {label}", tx)
            _stats["msgs_replayed"] += 1
            client.pkts_tx += 1

    # ── 9. ConfigComplete ────────────────────────────────────────────────────
    fr = mesh_pb2.FromRadio()
    fr.config_complete_id = config_id
    await _write_frame(writer, fr.SerializeToString(), cid,
                       f"FromRadio{{config_complete_id={config_id}}}", tx)

    client.pkts_tx       += tx[0]
    client.handshake_done = True
    client.config_id      = config_id
    session.total_pkts_tx += tx[0]

    _dbg("INFO", cid, "tx", "HANDSHAKE COMPLETE",
         f"nodes={node_count} replayed={len(queued)} config_id={config_id}")


# ══════════════════════════════════════════════════════════════════════════════
# Client handler
# ══════════════════════════════════════════════════════════════════════════════

async def _handle_client(reader: asyncio.StreamReader,
                         writer: asyncio.StreamWriter,
                         ep=None):
    peer   = writer.get_extra_info("peername", ("?", 0))
    cfg    = _load_config()
    if ep is None:
        ep = _endpoints.get(cfg.get("slot_id", "node_0"))
    if ep is None:
        ep = next(iter(_endpoints.values()), None)
    if ep is None:
        # No broker endpoints built yet (e.g. registry empty at connect time)
        ep = BrokerEndpoint(cfg.get("slot_id", "node_0"), "slot",
                             cfg.get("slot_id", "node_0"),
                             str(cfg.get("mdns_name", "MeshDash")),
                             int(cfg.get("port", 4403)))
    client = ProxyClient(writer, peer, ep=ep)

    # ── Access control: CIDR allowlist ────────────────────────────────────────
    if not _ip_allowed(peer[0], cfg.get("allow_nets", [])):
        _dbg("WARN", client.cid, "info", "REJECTED — IP not in allow_nets",
             f"{peer[0]}:{peer[1]}")
        writer.close()
        return

    async with _clients_lock:
        # ── Global cap ────────────────────────────────────────────────────────
        if len(_active_clients) >= cfg.get("max_clients", 8):
            _dbg("WARN", client.cid, "info", "MAX_CLIENTS — rejecting",
                 f"{peer[0]}:{peer[1]}")
            writer.close()
            return
        # ── Per-IP cap (DoS protection) ────────────────────────────────────────
        per_ip = sum(1 for c in _active_clients.values() if c.peer_ip == peer[0])
        if per_ip >= cfg.get("max_clients_per_ip", 4):
            _dbg("WARN", client.cid, "info", "PER-IP CAP — rejecting",
                 f"{peer[0]} already has {per_ip} connections")
            writer.close()
            return
        _active_clients[client.cid] = client
        _stats["total_connections"] += 1
        if len(_active_clients) > _stats["peak_clients"]:
            _stats["peak_clients"] = len(_active_clients)

    # Attach session
    async with _sessions_lock:
        session = _get_or_create_session(ep, peer[0], client.cid)
    client.session = session

    _dbg("INFO", client.cid, "info", "CLIENT CONNECTED",
         f"ep={ep.ep_id} {peer[0]}:{peer[1]} active={len(_active_clients)} "
         f"session={session.session_id} returning={session.total_connections > 1}")

    # The slot this endpoint serves. For MD_ALL this is the broadcast slot —
    # used for handshake config/identity; outbound routing is per-packet.
    slot = ep.slot()

    try:
        # ── Wait for want_config_id, swallowing heartbeats / spurious frames
        config_id = 1
        _loop     = asyncio.get_event_loop()
        _deadline = _loop.time() + 30.0
        while True:
            remaining = _deadline - _loop.time()
            if remaining <= 0:
                _dbg("WARN", client.cid, "rx",
                     "timeout waiting for want_config_id — using 1")
                break
            try:
                _pre = await asyncio.wait_for(
                    _read_frame(reader, client.cid), timeout=remaining)
            except asyncio.TimeoutError:
                _dbg("WARN", client.cid, "rx",
                     "timeout waiting for want_config_id — using 1")
                break
            if _pre is None:
                _dbg("INFO", client.cid, "rx", "EOF during init")
                return
            if len(_pre) == 0:
                continue  # heartbeat
            _tr2 = mesh_pb2.ToRadio()
            try:
                _tr2.ParseFromString(_pre)
            except Exception as _pe:
                _dbg("WARN", client.cid, "rx", f"parse error during init: {_pe}")
                continue
            _f2 = [f.name for f, _ in _tr2.ListFields()]
            _dbg("INFO", client.cid, "rx",
                 f"pre-config frame: ToRadio{{{','.join(_f2)}}}",
                 f"want_config_id={_tr2.want_config_id}")
            if _tr2.want_config_id:
                config_id = _tr2.want_config_id
                break

        # ── Full handshake
        await _send_handshake(writer, config_id, client, slot, session, ep=ep)

        # ── Main receive loop
        while True:
            payload = await _read_frame(reader, client.cid)
            if payload is None:
                _dbg("INFO", client.cid, "rx", "EOF")
                break
            if len(payload) == 0:
                continue  # heartbeat

            client.pkts_rx        += 1
            session.total_pkts_rx += 1
            client.last_activity   = time.time()
            session.last_seen      = time.time()
            _stats["pkts_from_clients"] += 1

            # ── Per-client rate limit (DoS protection) ──────────────────────────
            rl_max = float(cfg.get("client_rate_limit_per_min", 240))
            now    = time.time()
            if now - client.rl_window >= 60.0:
                client.rl_window = now
                client.rl_count  = 0
            client.rl_count += 1
            if rl_max > 0 and client.rl_count > rl_max:
                _dbg("WARN", client.cid, "rx",
                     f"RATE LIMITED — {client.rl_count} frames this minute, dropping",
                     f"ip={client.peer_ip}")
                continue

            tr = mesh_pb2.ToRadio()
            try:
                tr.ParseFromString(payload)
            except Exception as e:
                _dbg("ERROR", client.cid, "rx", f"parse error: {e}",
                     payload[:32].hex())
                continue

            # Re-config request (app asking for fresh config)
            if tr.want_config_id:
                _dbg("INFO", client.cid, "rx", "RE-CONFIG REQUEST",
                     f"want_config_id={tr.want_config_id}")
                client.handshake_done = False
                await _send_handshake(writer, tr.want_config_id, client,
                                      slot, session, ep=ep)
                continue

            # Graceful disconnect
            try:
                if tr.HasField("disconnect") and tr.disconnect:
                    _dbg("INFO", client.cid, "rx", "CLIENT DISCONNECT")
                    break
            except Exception:
                pass

            if tr.HasField("packet"):
                mp       = tr.packet
                from_num = getattr(mp, "from", 0)
                from_id  = "!{:08x}".format(from_num) if from_num else "self"
                to_id    = ("^all" if mp.to == 0xFFFFFFFF
                            else "!{:08x}".format(mp.to))
                has_dec  = mp.HasField("decoded")
                port     = mp.decoded.portnum if has_dec else 0
                port_nm  = _port_name(port)
                text     = ""
                if port == 1 and has_dec:
                    try:
                        text = mp.decoded.payload.decode("utf-8", errors="replace")
                    except Exception:
                        pass

                # Identify session by from_num on first packet
                if from_num and not session.from_node_id:
                    md = slot.meshtastic_data if slot else None
                    session.set_node_identity(from_num, md)
                    _dbg("INFO", client.cid, "info", "SESSION IDENTITY CONFIRMED",
                         f"node={session.from_node_id} name={session.from_node_name}")

                detail = f"from={from_id} to={to_id} port={port_nm} ch={mp.channel}"
                if text:
                    detail += f" text={text[:80]}"

                _dbg("INFO", client.cid, "rx", "ToRadio{packet}", detail)

                if text:
                    session.msgs_sent.append({
                        "ts": time.time(), "to": to_id,
                        "text": text, "port": port_nm,
                    })
                    if len(session.msgs_sent) > 100:
                        session.msgs_sent.pop(0)

                # Detect app type from traffic patterns
                if port == 6 and session.app_hint == "unknown":
                    session.app_hint = "Meshtastic App (admin)"
                elif port == 70 and session.app_hint == "unknown":
                    session.app_hint = "Meshtastic App (traceroute)"
                elif port == 1 and session.app_hint in (
                        "unknown", "Meshtastic App (admin)"):
                    session.app_hint = "Meshtastic App"

                # Forward to radio. MD_ALL clients route per-packet:
                # DMs go out via the slot that owns the destination node.
                tx_slot = _route_slot(ep, mp)
                if tx_slot and tx_slot.connection_manager.interface:
                    iface = tx_slot.connection_manager.interface
                    if hasattr(iface, "_sendToRadio"):
                        fwd_tr = tr

                        if port == 6:
                            # ADMIN_APP: clear 'from' field so the radio does not
                            # reject the packet as an echo of a packet we sent,
                            # and track the packet ID so we can route the response
                            # back to this specific client only.
                            try:
                                fwd_mp = mesh_pb2.MeshPacket()
                                fwd_mp.CopyFrom(mp)
                                setattr(fwd_mp, "from", 0)
                                fwd_tr = mesh_pb2.ToRadio()
                                fwd_tr.packet.CopyFrom(fwd_mp)
                                _admin_pending[mp.id] = client.cid
                                _admin_pending_ts[mp.id] = time.time()
                            except Exception as _ae:
                                logger.debug("admin forward prep: %s", _ae)
                                fwd_tr = tr
                        # For TRACEROUTE_APP (port 70) and all other ports:
                        # forward as-is; responses will be broadcast to all clients.

                        # Record this packet ID for echo suppression.
                        # The meshtastic-python library may fire pubsub with this
                        # packet again after the radio processes it.
                        if mp.id:
                            _forwarded_packet_ids[mp.id] = time.time()

                        await asyncio.to_thread(iface._sendToRadio, fwd_tr)
                        client.pkts_tx        += 1
                        session.total_pkts_tx += 1
                        _dbg("INFO", client.cid, "tx", "forwarded to radio",
                             f"slot={getattr(tx_slot, 'slot_id', '?')} {detail}")
                    else:
                        _dbg("WARN", client.cid, "tx", "_sendToRadio unavailable")
                else:
                    _dbg("WARN", client.cid, "tx",
                         f"radio not ready (slot "
                         f"{getattr(tx_slot, 'slot_id', '?')}) — dropped")
            else:
                # Non-packet, non-config ToRadio frames.
                # We SELECTIVELY forward only fields the radio genuinely needs.
                # Heartbeats are proxy-level keepalives — do NOT forward them to
                # the radio. Forwarding heartbeats via _sendToRadio causes the
                # meshtastic-python interface to relay them on its own radio
                # connection, which can trigger unexpected radio responses that
                # propagate back as pubsub events and disconnect our client.
                fields = [f.name for f, _ in tr.ListFields()]
                field_str = ",".join(fields)

                # Fields that should be forwarded to the radio:
                _FORWARD_FIELDS = frozenset({
                    "mqtt_client_proxy_message",  # MQTT Client Proxy gateway traffic
                    "xmodem_packet",              # OTA firmware update chunks
                })

                should_forward = any(f in _FORWARD_FIELDS for f in fields)

                if should_forward:
                    tx_slot = ep.slot()
                    if tx_slot and tx_slot.connection_manager.interface:
                        iface = tx_slot.connection_manager.interface
                        if hasattr(iface, "_sendToRadio"):
                            await asyncio.to_thread(iface._sendToRadio, tr)
                            client.pkts_tx        += 1
                            session.total_pkts_tx += 1
                            _dbg("INFO", client.cid, "tx",
                                 f"forwarded ToRadio{{{field_str}}} to radio",
                                 f"len={len(payload)}")
                        else:
                            _dbg("WARN", client.cid, "rx",
                                 f"ToRadio{{{field_str}}} — _sendToRadio unavailable")
                    else:
                        _dbg("WARN", client.cid, "rx",
                             f"ToRadio{{{field_str}}} — radio not ready, dropped")
                else:
                    # Heartbeat, client_notification, or other proxy-consumed frames.
                    _dbg("INFO", client.cid, "rx",
                         f"ToRadio{{{field_str}}} consumed by proxy (not forwarded)")
                    
                    if "heartbeat" in fields:
                        # Echo a harmless QueueStatus packet to safely reset the app's timeout
                        fr_echo = mesh_pb2.FromRadio()
                        fr_echo.queueStatus.res = 0
                        await _write_frame(writer, fr_echo.SerializeToString(), client.cid, "heartbeat_echo")

    except asyncio.IncompleteReadError:
        _dbg("INFO", client.cid, "rx", "DISCONNECT — EOF")
    except asyncio.TimeoutError:
        _dbg("WARN", client.cid, "rx", "DISCONNECT — idle timeout")
    except Exception as e:
        _dbg("ERROR", client.cid, "rx", f"EXCEPTION: {type(e).__name__}: {e}")
        logger.warning("Client error [%s]: %s", client.cid, e)
    finally:
        async with _clients_lock:
            _active_clients.pop(client.cid, None)
        async with _sessions_lock:
            session.mark_disconnected()
            _expire_sessions()
        try:
            writer.close()
            await writer.wait_closed()
        except Exception:
            pass
        _dbg("INFO", client.cid, "info", "CLIENT REMOVED",
             f"active={len(_active_clients)} "
             f"session={session.session_id} "
             f"queued_for_replay={len(session.msg_queue)}")


# ══════════════════════════════════════════════════════════════════════════════
# Broadcast to all connected clients (incoming packets from the mesh)
# ══════════════════════════════════════════════════════════════════════════════

def _get_portnum(packet_dict: dict) -> int:
    """Return integer portnum from a packet dict."""
    decoded  = packet_dict.get("decoded") or {}
    port_raw = decoded.get("portnum", 0)
    if isinstance(port_raw, str):
        try:
            return portnums_pb2.PortNum.Value(port_raw)
        except Exception:
            return 0
    return int(port_raw or 0)


def _is_text_packet(packet_dict: dict) -> bool:
    return _get_portnum(packet_dict) in (1, 7)  # TEXT_MESSAGE_APP, TEXT_MESSAGE_COMPRESSED_APP


def _is_admin_response(packet_dict: dict) -> bool:
    return _get_portnum(packet_dict) == 6  # ADMIN_APP


def _get_reply_id(packet_dict: dict) -> Optional[int]:
    """
    Extract the reply_id (request_id) from an admin response packet so we can
    route it back to the correct client.
    Checks multiple locations: the raw protobuf decoded field, and the dict.
    """
    # Check raw protobuf
    raw = packet_dict.get("raw")
    if raw is not None and hasattr(raw, "decoded"):
        try:
            val = getattr(raw.decoded, "reply_id", None)
            if val:
                return int(val)
            val = getattr(raw.decoded, "request_id", None)
            if val:
                return int(val)
        except Exception:
            pass

    # Check decoded sub-dict
    decoded = packet_dict.get("decoded") or {}
    for key in ("replyId", "reply_id", "requestId", "request_id"):
        val = decoded.get(key)
        if val:
            try:
                return int(val)
            except Exception:
                pass

    # Check packet dict top-level
    for key in ("replyId", "reply_id"):
        val = packet_dict.get(key)
        if val:
            try:
                return int(val)
            except Exception:
                pass

    return None


async def _broadcast(proto_bytes: bytes, packet_dict: dict, slot_id: str = None):
    """
    Deliver a FromRadio packet to connected clients.

    Routing rules:
      - Endpoint filter: slot endpoints only see traffic from their own slot;
        MD_ALL clients see everything.
      - Text messages   → matching connected clients + queue for their sessions
      - Admin responses → route to the specific client that made the request
                          (identified by reply_id matching an _admin_pending entry);
                          if no match found, broadcast to all (safe fallback)
      - Traceroute / all other packets → broadcast to matching clients
    """
    if not proto_bytes:
        return

    is_text  = _is_text_packet(packet_dict)
    is_admin = _is_admin_response(packet_dict)
    portnum  = _get_portnum(packet_dict)
    from_id  = (packet_dict.get("fromId") or
                "!{:08x}".format(packet_dict.get("from", 0)))

    # Queue text messages for offline sessions so they are replayed on reconnect
    if is_text:
        async with _sessions_lock:
            decoded   = packet_dict.get("decoded") or {}
            payload   = decoded.get("payload") or b""
            text_body = ""
            if isinstance(payload, bytes):
                try:
                    text_body = payload.decode("utf-8", errors="replace")
                except Exception:
                    pass
            label = f"TEXT from={from_id} text={text_body[:40]}"
            for key, s in _sessions.items():
                if s.online:
                    continue
                s_ep = _endpoints.get(s.ep_id)
                if not _ep_wants(s_ep, slot_id):
                    continue
                s.enqueue(proto_bytes, label)
                _dbg("INFO", "server", "info",
                     f"Queued for offline session {s.session_id}",
                     f"ep={s.ep_id} node={s.from_node_id or '?'} label={label[:60]}")

    if not _active_clients:
        return

    # For admin responses, try to route only to the requesting client
    target_cid = None
    if is_admin:
        reply_id = _get_reply_id(packet_dict)
        if reply_id and reply_id in _admin_pending:
            target_cid = _admin_pending.pop(reply_id)
            _admin_pending_ts.pop(reply_id, None)
            _dbg("INFO", target_cid or "?", "tx",
                 f"admin response routed → client {target_cid}",
                 f"reply_id={reply_id} port={_port_name(portnum)}")
        # If no match: fall through and broadcast (admin broadcast is safe)

    dead = []
    async with _clients_lock:
        clients = list(_active_clients.values())

    for c in clients:
        if not c.handshake_done:
            continue
        # Endpoint filter: only clients on endpoints carrying this slot
        if not _ep_wants(c.ep, slot_id):
            continue
        # Admin responses with a known target: skip other clients
        if target_cid and c.cid != target_cid:
            continue
        try:
            c.writer.write(_frame(proto_bytes))
            await asyncio.wait_for(c.writer.drain(), timeout=5.0)
            c.pkts_tx       += 1
            c.last_activity  = time.time()
            if c.session:
                c.session.total_pkts_tx += 1
                c.session.last_seen      = time.time()
            _stats["pkts_to_clients"] += 1
            _dbg("INFO", c.cid, "tx",
                 f"broadcast port={_port_name(portnum)} from={from_id}",
                 f"len={len(proto_bytes)} target={'routed' if target_cid else 'all'}")
        except Exception:
            dead.append(c.cid)

    if dead:
        async with _clients_lock:
            for cid in dead:
                _active_clients.pop(cid, None)


def _slot_for_interface(interface) -> Optional[str]:
    """Map a pubsub interface back to the slot_id whose connection owns it.
    Returns None for unknown interfaces (treated as 'no filter')."""
    if interface is None:
        return None
    for slot_id, slot in _node_registry.items():
        try:
            if slot.connection_manager.interface is interface:
                return slot_id
        except Exception:
            continue
    return None


def _on_receive(packet, interface=None):
    """
    pubsub callback — called for every packet the radio delivers.
    Schedules _broadcast on the plugin event loop (thread-safe).

    Filtering applied here to prevent the app from disconnecting:

    1. Echo suppression: packets we recently forwarded FROM a client TO the
       radio are tracked by ID. If they appear in pubsub, we drop them.

    2. ROUTING_APP self-ACK filter: when we forward an admin packet via
       iface._sendToRadio(), the radio generates a routing ACK (portnum=5)
       addressed from/to the local node. The app does NOT expect these because
       it never sent the original packet over LoRa — receiving an unexpected
       routing ACK causes it to disconnect. Drop all self-addressed ROUTING_APP.

    3. ADMIN_APP outbound echo filter: ADMIN_APP packets with no reply_id
       originating from the local node are forwarded requests, not responses.
       Drop them so the app doesn't see its own requests reflected back.
    """
    if not _event_loop:
        return

    now     = time.time()
    pkt_id  = packet.get("id", 0)
    portnum = _get_portnum(packet)

    # Which slot did this packet arrive on? (pubsub fires for every slot's
    # interface; the broker must not cross-wire slot endpoints)
    slot_id = _slot_for_interface(interface)

    # Get the originating slot's local node ID — used by the filters below
    slot     = (_node_registry.get(slot_id) if slot_id
                else next(iter(_node_registry.values()), None)) if _node_registry else None
    local_id = (slot.meshtastic_data.local_node_id
                if slot and slot.meshtastic_data else None)
    from_id  = packet.get("fromId") or ""
    to_id    = packet.get("toId")   or ""

    # ── Echo suppression ──────────────────────────────────────────────────────
    if pkt_id and pkt_id in _forwarded_packet_ids:
        logger.debug("_on_receive: suppressed echo pkt_id=%d port=%s",
                     pkt_id, _port_name(portnum))
        return

    # ── ROUTING_APP self-ACK filter ───────────────────────────────────────────
    # portnum 5 = ROUTING_APP. Self-addressed routing packets (from==local) are
    # ACKs/NAKs the radio generated for admin packets we proxied via _sendToRadio.
    # The app never sent those packets over LoRa so it does not expect these ACKs.
    # Forwarding them causes the app to disconnect immediately.
    if portnum == 5:  # ROUTING_APP
        if local_id and from_id and from_id == local_id:
            logger.debug("_on_receive: suppressed ROUTING_APP self-ACK from=%s to=%s",
                         from_id, to_id)
            return

    # ── Admin request echo filter ─────────────────────────────────────────────
    # ADMIN_APP (portnum 6) packets with no reply_id are outbound requests we
    # forwarded, not responses from the radio. Drop them.
    if portnum == 6:  # ADMIN_APP
        decoded  = packet.get("decoded") or {}
        reply_id = (decoded.get("replyId") or decoded.get("reply_id") or
                    decoded.get("requestId") or decoded.get("request_id"))
        if not reply_id and local_id and from_id and from_id == local_id:
            logger.debug("_on_receive: suppressed local ADMIN_APP request echo from=%s",
                         from_id)
            return

    # ── Purge stale echo suppression entries ──────────────────────────────────
    if len(_forwarded_packet_ids) > 50:
        cutoff = now - _ECHO_SUPPRESS_TTL
        stale  = [k for k, ts in list(_forwarded_packet_ids.items()) if ts < cutoff]
        for k in stale:
            del _forwarded_packet_ids[k]

    # ── Mesh taming filters (MQTT-scale) ─────────────────────────────────────
    reason = _filter_reason(packet, portnum, from_id, now)
    if reason:
        _stats["pkts_filtered"] += 1
        logger.debug("_on_receive: filtered %s from=%s ch=%s — %s",
                     _port_name(portnum), from_id, packet.get("channel"), reason)
        return

    proto_bytes = _build_from_radio_frame(packet)
    if proto_bytes:
        asyncio.run_coroutine_threadsafe(
            _broadcast(proto_bytes, packet, slot_id), _event_loop)



# ══════════════════════════════════════════════════════════════════════════════
# Server lifecycle
# ══════════════════════════════════════════════════════════════════════════════

async def _wrap_future(f):
    """Await a concurrent.futures.Future or asyncio.Task transparently."""
    if isinstance(f, asyncio.Future):
        return f
    return await asyncio.wrap_future(f)


async def _server_main():
    global _server
    cfg  = _load_config()
    host = cfg.get("bind_host", "0.0.0.0")

    # Build the endpoint set from the live registry and start one listener each
    endpoints = _build_endpoints(cfg)
    _endpoints.clear()
    _endpoints.update({ep.ep_id: ep for ep in endpoints})

    servers: List[asyncio.Server] = []
    try:
        for ep in endpoints:
            if not cfg.get("enabled", True):
                continue
            try:
                srv = await asyncio.start_server(
                    lambda r, w, _ep=ep: _handle_client(r, w, _ep), host, ep.port)
                ep.server = srv
                servers.append(srv)
                logger.info("TCP proxy [%s] listening on %s:%d (%s)",
                            ep.ep_id, host, ep.port, ep.label)
                _dbg("INFO", "server", "info", f"Listening [{ep.ep_id}]",
                     f"{host}:{ep.port} label={ep.label} kind={ep.kind}")
            except OSError as e:
                msg = (f"Bind failed {host}:{ep.port} ({ep.label}) — {e}. "
                       f"Use a different port if it's taken by the radio TCP server.")
                logger.error(msg)
                _dbg("ERROR", "server", "info", msg)
        if not servers:
            logger.error("TCP proxy: no listeners started (enabled=%s)",
                        cfg.get("enabled", True))
        _server = servers[0] if servers else None

        # Announce every endpoint as a Meshtastic node for app auto-discovery
        await _start_mdns(cfg, endpoints)

        if servers:
            await asyncio.gather(
                *(srv.serve_forever() for srv in servers))
    except asyncio.CancelledError:
        pass
    except Exception as e:
        logger.error("Server error: %s", e)
        _dbg("ERROR", "server", "info", f"Server error: {e}")
    finally:
        for ep in endpoints:
            try:
                if ep.server:
                    ep.server.close()
            except Exception:
                pass
            ep.server = None
        await _stop_mdns()
        _server = None


async def _watchdog_loop(context):
    wd  = context.get("plugin_watchdog")
    pid = context.get("plugin_id", _plugin_id)
    while True:
        await asyncio.sleep(60)
        if wd is not None:
            wd[pid] = time.time()
        async with _sessions_lock:
            _expire_sessions()
        # Purge stale admin_pending entries (those older than 120s that never
        # got a response — prevents unbounded growth)
        now = time.time()
        stale = [k for k, ts in list(_admin_pending_ts.items())
                 if now - ts > 120]
        for k in stale:
            _admin_pending.pop(k, None)
            _admin_pending_ts.pop(k, None)
        if stale:
            _dbg("INFO", "server", "info",
                 f"Purged {len(stale)} stale admin_pending entries")

        # Purge stale forwarded packet ID echo suppression entries
        cutoff = now - _ECHO_SUPPRESS_TTL
        stale_echo = [k for k, ts in list(_forwarded_packet_ids.items())
                      if ts < cutoff]
        for k in stale_echo:
            del _forwarded_packet_ids[k]

        # ── Broker upkeep ────────────────────────────────────────────────────
        # The endpoint set is derived from the slot registry, but slots can be
        # added/removed at runtime. If the registry no longer matches what we
        # built at startup, rebuild listeners + mDNS.
        cfg = _load_config()
        desired = {ep.ep_id: (ep.label, ep.port)
                   for ep in _build_endpoints(cfg)}
        current = {ep_id: (ep.label, ep.port)
                   for ep_id, ep in _endpoints.items()}
        if desired != current:
            _dbg("INFO", "server", "info",
                 "Slot registry changed — rebuilding broker endpoints",
                 f"have={sorted(current)} want={sorted(desired)}")
            await _restart_server()
            continue

        # mDNS: the initial announcement races the radio handshake, so slot
        # endpoints can go out with a placeholder node ID. Re-announce once
        # the real local node ID is known.
        for ep in _endpoints.values():
            if ep.kind != "slot":
                continue
            slot = ep.slot()
            nid = (getattr(slot.meshtastic_data, "local_node_id", None)
                   if slot and slot.meshtastic_data else None)
            if nid and ep.mdns_announced_id != str(nid):
                _dbg("INFO", "server", "info",
                     f"Re-announcing mDNS with real node ID ({ep.label})",
                     f"announced={ep.mdns_announced_id} actual={nid}")
                await _start_mdns(cfg, list(_endpoints.values()))
                break


async def _restart_server():
    global _server_task, _server
    # _server_task may be an asyncio.Task OR a concurrent.futures.Future
    # (run_coroutine_threadsafe returns the latter) — cancel both kinds.
    if _server_task is not None and not _server_task.done():
        _server_task.cancel()
        try:
            await asyncio.wait_for(asyncio.shield(_wrap_future(_server_task)),
                                   timeout=5.0)
        except Exception:
            pass
    async with _clients_lock:
        for c in list(_active_clients.values()):
            try:
                c.writer.close()
            except Exception:
                pass
        _active_clients.clear()
    _server_task = asyncio.create_task(_server_main())
    _dbg("INFO", "server", "info", "Server restarted")


def init_plugin(context: dict):
    global _node_registry, _event_loop, _plugin_watchdog, _plugin_id
    global _clients_lock, _sessions_lock, _server_task

    _node_registry   = context.get("node_registry") or {}
    _event_loop      = context.get("event_loop")
    _plugin_watchdog = context.get("plugin_watchdog") or {}
    _plugin_id       = context.get("plugin_id", "tcp_proxy")

    # Subscribe to the general receive topic — this catches ALL portnums
    # including ADMIN_APP, TRACEROUTE_APP, POSITION_APP, etc.
    try:
        pub.unsubscribe(_on_receive, "meshtastic.receive")
    except Exception:
        pass
    try:
        pub.subscribe(_on_receive, "meshtastic.receive")
    except Exception as e:
        logger.error("pub.subscribe(meshtastic.receive) failed: %s", e)

    # Belt-and-suspenders: also subscribe to key subtopics explicitly.
    # Pubsub hierarchy means meshtastic.receive catches all subtopics, but
    # explicit subscriptions protect against broken hierarchy implementations.
    _extra_topics = [
        "meshtastic.receive.data.ADMIN_APP",
        "meshtastic.receive.data.TRACEROUTE_APP",
        "meshtastic.receive.data.POSITION_APP",
        "meshtastic.receive.data.NODEINFO_APP",
        "meshtastic.receive.data.TELEMETRY_APP",
        "meshtastic.receive.data.ROUTING_APP",
        "meshtastic.receive.data.TEXT_MESSAGE_APP",
        "meshtastic.receive.mqttClientProxyMessage",  # MQTT Client Proxy responses from radio
    ]
    for topic in _extra_topics:
        try:
            pub.unsubscribe(_on_receive, topic)
        except Exception:
            pass
        try:
            pub.subscribe(_on_receive, topic)
        except Exception:
            pass  # Non-fatal if subtopic subscribe not supported

    if _event_loop:
        _clients_lock  = asyncio.Lock()
        _sessions_lock = asyncio.Lock()
        _server_task   = asyncio.run_coroutine_threadsafe(
            _server_main(), _event_loop)
        asyncio.run_coroutine_threadsafe(_watchdog_loop(context), _event_loop)

    cfg = _load_config()
    logger.info("TCP Proxy — port=%d slot=%s",
                cfg.get("port", 4403), cfg.get("slot_id", "node_0"))
    _dbg("INFO", "server", "info",
         f"Plugin init port={cfg.get('port', 4403)} "
         f"slot={cfg.get('slot_id', 'node_0')}")


# ══════════════════════════════════════════════════════════════════════════════
# API
# ══════════════════════════════════════════════════════════════════════════════

@plugin_router.get("/status")
async def get_status():
    cfg  = _load_config()
    slot = _node_registry.get(cfg.get("slot_id", "node_0"))
    return {
        "version":           "1.5.0",
        "enabled":           cfg.get("enabled", True),
        "port":              cfg.get("port", 4403),
        "bind_host":         cfg.get("bind_host", "0.0.0.0"),
        "slot_id":           cfg.get("slot_id", "node_0"),
        "max_clients":       cfg.get("max_clients", 8),
        "session_ttl_secs":  cfg.get("session_ttl_secs", 7200),
        "active_clients":    len(_active_clients),
        "active_sessions":   sum(1 for s in _sessions.values() if s.online),
        "total_sessions":    len(_sessions),
        "peak_clients":      _stats["peak_clients"],
        "total_connections": _stats["total_connections"],
        "pkts_to_clients":   _stats["pkts_to_clients"],
        "pkts_from_clients": _stats["pkts_from_clients"],
        "msgs_replayed":     _stats["msgs_replayed"],
        "pkts_filtered":     _stats["pkts_filtered"],
        "admin_pending":     len(_admin_pending),
        "radio_ready":       (slot.connection_manager.is_ready.is_set()
                              if slot else False),
        "known_nodes":       (len(slot.meshtastic_data.nodes)
                              if slot else 0),
        "server_running":    _server is not None,
        "available_slots":   list(_node_registry.keys()),
        "endpoints":         [ep.to_dict() for ep in _endpoints.values()],
        **_mdns_status(),
    }


@plugin_router.get("/config")
async def get_config():
    cfg = _load_config()
    cfg["available_slots"] = list(_node_registry.keys())
    return cfg


@plugin_router.post("/config")
async def post_config(body: dict):
    cfg     = _load_config()
    allowed = {"enabled", "port", "bind_host", "slot_id", "max_clients",
               "max_clients_per_ip", "client_rate_limit_per_min", "allow_nets",
               "session_ttl_secs", "session_queue_max",
               "mdns_enabled", "mdns_name",
               "max_nodes", "channel_allow", "channel_block", "drop_portnums",
               "nodeinfo_min_interval", "position_min_interval",
               "telemetry_min_interval"}
    update  = {k: v for k, v in body.items() if k in allowed}

    # ── Validation: reject nonsense before it kills the server ────────────────
    if "port" in update:
        try:
            p = int(update["port"])
            if not (1 <= p <= 65535):
                raise ValueError
            update["port"] = p
        except (TypeError, ValueError):
            raise HTTPException(400, "port must be an integer 1-65535")
    for k in ("max_clients", "max_clients_per_ip", "session_ttl_secs",
              "session_queue_max"):
        if k in update:
            try:
                update[k] = int(update[k])
                if update[k] < 0:
                    raise ValueError
            except (TypeError, ValueError):
                raise HTTPException(400, f"{k} must be a non-negative integer")
    if "allow_nets" in update:
        if not isinstance(update["allow_nets"], list):
            raise HTTPException(400, "allow_nets must be a list of CIDRs")
        import ipaddress
        for net in update["allow_nets"]:
            try:
                ipaddress.ip_network(str(net), strict=False)
            except Exception:
                raise HTTPException(400, f"allow_nets: invalid CIDR {net!r}")
    if "mdns_name" in update:
        nm = str(update["mdns_name"] or "").strip()
        if not nm or not all(c.isalnum() or c == "-" for c in nm):
            raise HTTPException(400, "mdns_name must be alphanumeric/dashes")
        update["mdns_name"] = nm
    for k in ("max_nodes", "nodeinfo_min_interval", "position_min_interval",
              "telemetry_min_interval"):
        if k in update:
            try:
                update[k] = int(update[k])
                if update[k] < 0:
                    raise ValueError
            except (TypeError, ValueError):
                raise HTTPException(400, f"{k} must be a non-negative integer")
    for k in ("channel_allow", "channel_block"):
        if k in update:
            if not isinstance(update[k], list):
                raise HTTPException(400, f"{k} must be a list of channel indices")
            try:
                update[k] = [int(v) for v in update[k]]
            except (TypeError, ValueError):
                raise HTTPException(400, f"{k} must contain integers")
            if any(not (0 <= v <= 7) for v in update[k]):
                raise HTTPException(400, f"{k} must contain integers 0-7")
    if "drop_portnums" in update:
        if not isinstance(update["drop_portnums"], list):
            raise HTTPException(400, "drop_portnums must be a list")
        update["drop_portnums"] = [str(v) for v in update["drop_portnums"]]

    cfg.update(update)
    _save_config(cfg)
    if _event_loop:
        asyncio.run_coroutine_threadsafe(_restart_server(), _event_loop)
    return {"status": "saved", "config": cfg}


@plugin_router.get("/clients")
async def list_clients():
    return {"clients": [c.to_dict() for c in _active_clients.values()],
            "count":   len(_active_clients)}


@plugin_router.get("/sessions")
async def list_sessions():
    return {
        "sessions": [s.to_dict() for s in sorted(
            _sessions.values(), key=lambda s: -s.last_seen)],
        "count": len(_sessions),
    }


@plugin_router.delete("/sessions/{session_id}")
async def delete_session(session_id: str):
    async with _sessions_lock:
        for key, s in list(_sessions.items()):
            if s.session_id == session_id:
                if s.online:
                    raise HTTPException(409,
                        "Session is currently active — kick client first")
                del _sessions[key]
                return {"status": "deleted", "session_id": session_id}
    raise HTTPException(404, "Session not found")


@plugin_router.post("/sessions/{session_id}/clear-queue")
async def clear_session_queue(session_id: str):
    async with _sessions_lock:
        for s in _sessions.values():
            if s.session_id == session_id:
                count = len(s.msg_queue)
                s.msg_queue.clear()
                return {"status": "cleared", "count": count}
    raise HTTPException(404, "Session not found")


@plugin_router.get("/debug")
async def debug_log(limit: int = 200):
    return {"log": list(_debug_log)[:limit], "count": len(_debug_log)}


@plugin_router.delete("/debug")
async def clear_debug():
    _debug_log.clear()
    return {"status": "cleared"}


@plugin_router.post("/clients/disconnect-all")
async def disconnect_all():
    count = 0
    async with _clients_lock:
        for c in list(_active_clients.values()):
            try:
                c.writer.close()
                count += 1
            except Exception:
                pass
        _active_clients.clear()
    return {"status": "disconnected", "count": count}