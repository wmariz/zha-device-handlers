"""Shared constants, store, helper utilities, and shared clusters for Control4 ZHA quirks.

Shared clusters defined here (used by 2+ device files):
  C4DimmerManufCluster  — EP 1 manufacturer cluster (all devices)
  C4ConfigCluster       — EP 2 / EP 196 config cluster (dimmer, switch)

Shared QuirkBuilder v2 helper:
  strip_c4_endpoint()   — the replaces_endpoint()+removes(C4_CLUSTER_ID)
                          pair every device quirk repeats for its real
                          C4-proprietary endpoints (EP2/196/197/198)
"""

import asyncio
import json
import logging
import os
import struct
import sys
import threading
import time

# Make this directory importable by sibling modules regardless of load order.
_QUIRK_DIR = os.path.dirname(os.path.abspath(__file__))
if _QUIRK_DIR not in sys.path:
    sys.path.insert(0, _QUIRK_DIR)

from zigpy.profiles import zha
from zigpy.quirks import CustomCluster
from zigpy.zcl import foundation
from zigpy.zcl.foundation import Status as ZCLStatus
from zigpy.zcl.clusters.general import Basic, LevelControl, OnOff

from zhaquirks.const import (
    BUTTON,
    BUTTON_1, BUTTON_2, BUTTON_3, BUTTON_4,
    BUTTON_5, BUTTON_6,
    CLUSTER_ID,
    COMMAND,
    DEVICE_TYPE,
    DIM_DOWN,
    DIM_UP,
    DOUBLE_PRESS,
    ENDPOINT_ID,
    ENDPOINTS,
    INPUT_CLUSTERS,
    LONG_PRESS,
    LONG_RELEASE,
    MODELS_INFO,
    OUTPUT_CLUSTERS,
    PROFILE_ID,
    SHORT_PRESS,
    TRIPLE_PRESS,
    TURN_OFF,
    TURN_ON,
)

_LOGGER = logging.getLogger(__name__)

# The event loop only keeps weak references to tasks, so a fire-and-forget
# task with no other reference can be garbage-collected mid-run.
_BACKGROUND_TASKS: set[asyncio.Task] = set()


def c4_spawn(coro) -> asyncio.Task:
    """Schedule `coro` as a background task, keeping it alive until done."""
    task = asyncio.ensure_future(coro)
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)
    return task


def parse_c4_model(raw: str) -> str:
    """Model from a C4 attr 0x0007 string, e.g. "c4:control4_light:C4-APD120"."""
    parts = raw.split(":", 2)
    return parts[2] if len(parts) >= 3 else raw


# ---------------------------------------------------------------------------
# Profile / cluster IDs
# ---------------------------------------------------------------------------
C4_PROFILE_NETWORK  = 0xC25D
C4_PROFILE_BUTTON   = 0xC25C
C4_PROFILE_OUTLET   = 0xC25E   # EP 198 profile on LOZ-5S1-W
C4_PROFILES         = {C4_PROFILE_NETWORK, C4_PROFILE_BUTTON, C4_PROFILE_OUTLET}
C4_IEEE_PREFIX      = "00:0f:ff"
C4_MANUF_CLUSTER    = 0xFFFF
C4_CLUSTER_ID       = 0x0001   # C4 serial-over-ZigBee cluster (wire ID)
C4_CONFIG_CLUSTER_ID = 0xFC41  # ZHA-side virtual cluster for C4 config (avoids PowerConfiguration clash)
C4_BUTTON_CLUSTER_ID = 0xFC42  # ZHA-side virtual cluster for button events

# ---------------------------------------------------------------------------
# Transition times and defaults
# ---------------------------------------------------------------------------
# Fallback on/off ramp when the on_transition_time/off_transition_time
# Number config entities have never been set — see read_transition_tenths()
# below. ZCL transition times are whole tenths, so Control4's own 750 ms
# default rounds up to 8 tenths (800 ms).
C4_DEFAULT_TRANSITION_TENTHS = 8
C4_DEFAULT_ON_LEVEL = 191 # ~75 % of 254

# A move_to_level(_with_on_off) call ALWAYS carries a transition_time —
# even a plain dashboard brightness-slider drag with no explicit
# `transition:` still gets one, computed by zha's light platform from
# self._zha_config_transition (defaulting to _DEFAULT_MIN_TRANSITION_TIME
# = 0.1 s = 1 tenth — confirmed by reading zha/application/platforms/
# light/__init__.py directly). So transition_time alone can't tell "the
# user/automation explicitly asked for this transition" apart from "zha's
# own filler value" — only a call meaningfully ABOVE that filler is
# treated as an explicit override; anything at/near it falls back to
# read_transition_tenths() instead. 2 tenths (200 ms) sits above zha's
# 1-tenth filler with a small margin and comfortably below any sane
# configured transition time.
EXPLICIT_TRANSITION_THRESHOLD_TENTHS = 2

# Delay between consecutive provisioning commands (e.g. the KPZ-6B1's
# per-button "keypad unmanaged" push)
C4_PROVISION_DELAY = 0.05  # seconds

# ---------------------------------------------------------------------------
# C4 operational attribute IDs
# ---------------------------------------------------------------------------
C4_ATTR_DIM_LEVEL = 0x0000
C4_ATTR_MODEL     = 0x0007
C4_ATTR_FIRMWARE  = 0x0004
# Mesh settings the Control4 controller (HC1000 zserver2 'SSCP') keeps in every node,
# reverse-engineered 2026-11-30. The node stores the channel it expects the mesh on;
# after a channel change it must be rewritten, or the node goes back to the old one.
C4_ATTR_ANNOUNCE_WINDOW = 0x0001   # uint16, nodes report 10
C4_ATTR_MTORR_PERIOD    = 0x0002   # uint16, HC1000 zsvr.conf mtorr_refresh_period_ 300
C4_ATTR_CHANNEL         = 0x000C   # uint8, Zigbee channel the node expects
C4_DEFAULT_ANNOUNCE_WINDOW = 10
C4_DEFAULT_MTORR_PERIOD    = 300
C4_CHANNEL_CHECK_INTERVAL  = 6 * 3600   # s between proactive reads of 0x000C per node
C4_CHANNEL_WRITE_MIN       = 600        # s between rewrites of 0x000C per node

# ---------------------------------------------------------------------------
# C4 endpoint interview defaults (injected instead of Simple_Desc_req)
# ---------------------------------------------------------------------------
C4_ENDPOINT_DEFAULTS = {
    2: {
        "profile_id":  C4_PROFILE_NETWORK,
        "device_type": 0x0000,
        "in_clusters": [C4_CLUSTER_ID],
        "out_clusters": [],
    },
    196: {
        "profile_id":  C4_PROFILE_NETWORK,
        "device_type": 0x0000,
        "in_clusters": [C4_CLUSTER_ID],
        "out_clusters": [],
    },
    197: {
        "profile_id":  C4_PROFILE_BUTTON,
        "device_type": 0x0000,
        "in_clusters": [C4_CLUSTER_ID],
        "out_clusters": [],
    },
}

# ---------------------------------------------------------------------------
# Button / event maps
# ---------------------------------------------------------------------------

# Button IDs from c4.dmx.bp / c4.dmx.cc captures. Still used as-is by
# C4SwitchButtonCluster/C4DualOutletButtonCluster (different physical
# devices) — do not repurpose for the dimmer, see APD120_BUTTON_MAP below.
DIMMER_BUTTON_MAP = {
    0x00: "top",
    0x01: "top",     # ON  button
    0x05: "bottom",  # OFF button
}

# CONFIRMED from two clean, isolated real HA debug log captures on an
# LDZ-101: the c4.dm.* protocol (this device's actual button protocol —
# see c4_button_cluster.py's _handle_dm_b_code / the c4.dm.cc handling in
# _handle_state_announcement) uses a plain two-button id scheme (0=top,
# 1=bottom), NOT DIMMER_BUTTON_MAP's older c4.dmx.*-era on/off-button
# scheme (0x00 AND 0x01 both "top", 0x05 "bottom"). Reusing
# DIMMER_BUTTON_MAP for c4.dm.* ids routed every press from BOTH physical
# buttons to "top" (id 1 wrongly resolved to "top" instead of "bottom",
# and id 5 — needed for DIMMER_BUTTON_MAP's "bottom" — never appears in
# this protocol at all), so "bottom" never fired. Used only by
# C4DimmerButtonCluster.
APD120_BUTTON_MAP = {
    0x00: "top",
    0x01: "bottom",
}

# Virtual endpoint IDs for the dimmer's per-button binary_sensor entities (ZHA-side
# only) — keyed by name, not by the raw button id, since DIMMER_BUTTON_MAP
# maps two different ids (0x00, 0x01) onto the same "top" button.
DIMMER_BUTTON_EVENT_EP_MAP = {
    "top": 198,
    "bottom": 199,
}

DIMMER_EVENT_MAP = {
    # c4.dmx.bp fires immediately on physical press-down, before the device
    # knows whether it'll resolve into a short click (cc), a multi-click
    # (cc with a higher count), or a hold (hc/he) — was unmapped, which sent
    # every single button-down through as a useless "unknown_bp" zha_event.
    # Named "press" (not SHORT_PRESS) to keep it distinct from "cc"=1, which
    # already fires SHORT_PRESS after release once the click is resolved —
    # using the same name for both would double-fire SHORT_PRESS per click.
    "bp": "press",
    "hc": LONG_PRESS,
    "he": LONG_RELEASE,
    "cc": "click_count",
}

# C4-KPZ-6B1: 6-button keypad, 0-indexed
KPZ6B1_BUTTON_MAP = {
    0x00: BUTTON_1,
    0x01: BUTTON_2,
    0x02: BUTTON_3,
    0x03: BUTTON_4,
    0x04: BUTTON_5,
    0x05: BUTTON_6,
}

# Virtual endpoint IDs for KPZ-6B1 per-button binary_sensor (press/release)
# and RGB light (on-color) entities.
KPZ6B1_BUTTON_EP_MAP: dict[int, int] = {
    btn_id: 200 + btn_id for btn_id in KPZ6B1_BUTTON_MAP
}
KPZ6B1_LED_EP_MAP: dict[int, int] = {
    btn_id: 210 + btn_id for btn_id in KPZ6B1_BUTTON_MAP
}

# CONFIRMED from a real HC300 controller log: the KPZ-6B1 uses its own
# c4.kp.* namespace family for button presses — bb=press-begin (fires the
# instant a button goes down, before the device knows if it'll resolve to
# a click or a hold), bc=click (sent on release of a quick press),
# cc=click count (sent later, once the multi-click window closes —
# ignored, see C4ButtonCluster.CLICK_AT_RELEASE), bh=hold (fires while
# held), be=hold-end (release after a hold). Deliberately a SEPARATE map
# from DIMMER_EVENT_MAP: "bb"
# means something different here (press-begin) than it does for the
# SR260 (a complete short press) — sharing one map across every
# C4ButtonCluster subclass would silently misfire once a second device
# reused a letter code with different semantics.
KEYPAD_EVENT_MAP = {
    "bb": "press",
    "bc": SHORT_PRESS,
    "bh": LONG_PRESS,
    "be": LONG_RELEASE,
}

# LOZ-5S1-W: outlet index → endpoint id
OUTLET_EP_MAP = {0x00: 1, 0x01: 11}

_INVALID_MODELS = {"", "unknown", "unk_model", "none", "None"}

# ---------------------------------------------------------------------------
# IEEE → model persistence store
# ---------------------------------------------------------------------------
_C4_STORE_PATH = "/config/.storage/c4_quirk_data.json"


def _load_json_dict(path: str, value_type: type) -> dict:
    """Read a {str: value_type} JSON file; anything else yields {}.

    Read at import time: an unreadable, badly encoded or wrongly shaped file
    must never keep the quirks from loading.
    """
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:  # ValueError: bad JSON or bad encoding
        _LOGGER.warning("C4: ignoring unreadable %s (%s)", path, exc)
        return {}
    if not isinstance(data, dict):
        _LOGGER.warning("C4: ignoring %s: not a JSON object", path)
        return {}
    return {k: v for k, v in data.items() if isinstance(v, value_type)}


def _write_json_atomic(path: str, data: dict) -> None:
    """Write beside the file and swap, so a power cut never leaves half a file."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, path)


_C4_STORE_LOCK = threading.Lock()


def _load_store() -> dict:
    return _load_json_dict(_C4_STORE_PATH, str)


_C4_IEEE_MODEL_MAP: dict[str, str] = _load_store()


def _save_store(data: dict) -> None:
    # Runs in executor threads: serialize, and merge over the file because this
    # module may be imported more than once.
    with _C4_STORE_LOCK:
        _LOGGER.debug("C4: saving IEEE→model map to %s: %s", _C4_STORE_PATH, data)
        _write_json_atomic(_C4_STORE_PATH, {**_load_store(), **data})


def get_model_from_ieee(key: str) -> str | None:
    return _C4_IEEE_MODEL_MAP.get(key)


def set_model_for_ieee(key: str, value: str) -> None:
    # Called on every model-bearing keep-alive broadcast — only hit the
    # disk when the model actually changes.
    if _C4_IEEE_MODEL_MAP.get(key) == value:
        return
    _C4_IEEE_MODEL_MAP[key] = value
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        # Called from a sync context with no running loop — save synchronously.
        _save_store(dict(_C4_IEEE_MODEL_MAP))
        return
    loop.run_in_executor(None, _save_store, dict(_C4_IEEE_MODEL_MAP))


# ---------------------------------------------------------------------------
# Frame / command helpers
# ---------------------------------------------------------------------------

# Last C4-transport sequence number sent to each device (IEEE → int), so
# the counter resumes across HA restarts instead of starting over.
_C4_SEQ_STORE_PATH = "/config/.storage/c4_seq_state.json"
# Resume this far past the last saved number, in case the final save(s)
# before a shutdown never reached the disk.
_C4_SEQ_RESUME_MARGIN = 0x10
# Seed for a device with no saved number. Before sequence numbers were
# persisted, every HA session restarted at 0x0040 and rarely got far past
# it, so a device paired before this change has only ever seen low numbers
# — start well clear of them.
_C4_SEQ_SEED = 0x1000


def _load_seq_store() -> dict:
    return _load_json_dict(_C4_SEQ_STORE_PATH, int)


# Loaded at import so the first next_c4_seq() call per device doesn't do
# blocking file I/O on the event loop.
_C4_SAVED_SEQ: dict[str, int] = _load_seq_store()


_C4_SEQ_SAVE_LOCK = threading.Lock()


def _save_seq() -> None:
    # Runs in executor threads, so serialize; each save writes the CURRENT
    # in-memory values, so a save that runs late never writes back an older
    # number. Merged over the file because this module may be imported more
    # than once, each copy only knowing the devices it has sent to.
    with _C4_SEQ_SAVE_LOCK:
        data = _load_seq_store()
        data.update(_C4_SAVED_SEQ)
        _write_json_atomic(_C4_SEQ_STORE_PATH, data)


def next_c4_seq(device) -> int:
    """Return the next 16-bit C4-transport sequence number for `device`.

    The C4 ASCII protocol embeds a 4-hex-digit sequence number after the
    `0s`/`0g`/`0i` frame-type prefix (the device ACKs with `0r<seq> 000`).
    All cluster modules sharing the same physical device must draw
    sequences from the same counter.

    CONFIRMED on real hardware (two LOZ-5D1-W): the device silently drops
    — no ACK, no action — a frame whose sequence number it has already
    seen. The counter used to restart at 0x0040 on every HA restart, so
    the first few commands after a restart reused the previous session's
    numbers and were ignored (e.g. 0041/0042 dropped, 0043 accepted).
    The last number sent is now persisted per device and the counter
    resumes past it (_C4_SEQ_SEED for a device with no saved number).

    Counter is lazily attached as `device._c4_seq` so it lives for the
    device's lifetime and is shared across every cluster on it.
    """
    ieee = str(device.ieee)
    seq = getattr(device, '_c4_seq', None)
    if seq is None:
        last = _C4_SAVED_SEQ.get(ieee)
        seq = (
            (last + _C4_SEQ_RESUME_MARGIN) & 0xFFFF
            if isinstance(last, int) else _C4_SEQ_SEED
        )
    device._c4_seq = (seq + 1) & 0xFFFF
    _C4_SAVED_SEQ[ieee] = seq
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        _save_seq()
    else:
        loop.run_in_executor(None, _save_seq)
    return seq


def _build_c4_frame(seq_num, ascii_cmd: str) -> bytes:
    """Build a C4 serial-over-ZigBee APS payload (text command + CRLF).

    The APS header is generated automatically by device.request(); do NOT
    include it here.  seq_num is unused — zigpy manages the APS counter.

    Encoded as latin-1 so embedded 1-byte glyph codes in the 0x80–0xFF
    range (used as icon prefixes inside quoted args of `c4.ln.dm` /
    `c4.ln.sl` / `c4.ln.gi`-response) pass through unchanged.  Pure-ASCII
    commands encode identically to ASCII.
    """
    return (ascii_cmd + "\r\n").encode("latin-1")


# ---------------------------------------------------------------------------
# QuirkBuilder v2 helper
# ---------------------------------------------------------------------------

def strip_c4_endpoint(
    quirk_builder,
    endpoint_id: int,
    device_type: int = 0x0000,
    remove_cluster_id: int | None = None,
):
    """Force a real endpoint onto the ZHA profile and strip its one
    inert real-wire cluster, leaving the caller to .adds() whatever
    ZHA-side virtual cluster(s) replace it.

    Every C4 device's EP2/196/197 is a real endpoint injected by
    c4_hooks.py's Endpoint.initialize patch, since it never answers
    Simple_Desc_req on the wire — but its sole real cluster
    (C4_CLUSTER_ID / 0x0001, the default here) carries no useful ZCL
    schema, so every device quirk replaces it with a virtual cluster that
    actually exposes something to HA, and forces the endpoint's profile
    from the C4 proprietary profile to the standard ZHA profile (ZHA only
    builds entities for clusters under its own profile). This exact
    two-step (replaces_endpoint + removes(...)) was repeated identically
    across all five device quirks; centralized here after the fact once
    the pattern was confirmed identical everywhere.

    Some models' EP198 (and, defensively, other virtual per-button/LED
    endpoints on the same hardware family — see control4_dimmer.py's/
    control4_switch.py's own comments) turned out to be a REAL endpoint
    on the wire too, but with a Basic cluster instead of C4_CLUSTER_ID —
    pass remove_cluster_id=Basic.cluster_id for those instead of adding a
    second near-identical helper.
    """
    return (
        quirk_builder
        .replaces_endpoint(endpoint_id, profile_id=zha.PROFILE_ID, device_type=device_type)
        .removes(
            remove_cluster_id if remove_cluster_id is not None else C4_CLUSTER_ID,
            endpoint_id=endpoint_id,
        )
    )


async def _c4_send_controller_identity(
    device, source="unknown", zcl_seq=None, report=False,
):
    """Send the coordinator's identity (attrs 0x0008/0x0009/0x000A) on EP 2.

    report=False: ZCL Read Attributes Response (cmd 0x01), answering the
    device's own poll. report=True: Report Attributes (cmd 0x0A), whose
    records omit the status byte. APS payload (header added by
    device.request()), Read Attr Rsp form:
      08 [tsn] 01                   ZCL: global, server→client, Read Attr Rsp
      08 00 | 00 | 21 | 00 00       attr 0x0008 SUCCESS uint16 0x0000
      09 00 | 00 | f0 | [8 bytes]   attr 0x0009 SUCCESS EUI64  coordinator IEEE
      0a 00 | 00 | 20 | 02          attr 0x000A SUCCESS uint8  0x02
    """
    try:
        coordinator_ieee = device.application.state.node_info.ieee
    except AttributeError:
        coordinator_ieee = getattr(device.application, 'ieee', None)

    if coordinator_ieee is None:
        _LOGGER.error("C4 identity (%s): cannot determine coordinator IEEE", source)
        return False

    status = b"" if report else b"\x00"
    # ZCL frame control 0x08: global, server→client, default response enabled
    zcl_hdr = struct.pack('<BBB', 0x08, zcl_seq & 0xFF, 0x0A if report else 0x01)
    body  = struct.pack('<H', 0x0008) + status + struct.pack('<BH', 0x21, 0x0000)
    body += struct.pack('<H', 0x0009) + status + struct.pack('<B', 0xF0)
    body += coordinator_ieee.serialize()
    body += struct.pack('<H', 0x000A) + status + struct.pack('<BB', 0x20, 0x02)
    data = zcl_hdr + body

    _LOGGER.debug(
        "C4 identity (%s): %s to %s ep2→2 zcl_seq=0x%02x IEEE=%s data=%s",
        source, "Report Attr" if report else "Read Attr Rsp",
        device.ieee, zcl_seq, coordinator_ieee, data.hex(),
    )
    try:
        await device.request(
            profile=C4_PROFILE_NETWORK, cluster=C4_CLUSTER_ID,
            src_ep=2, dst_ep=2,
            sequence=device.get_sequence(), data=data, expect_reply=False,
        )
        _LOGGER.debug("C4 identity (%s): sent successfully", source)
        return True
    except Exception as e:
        # repr: a TimeoutError has an empty str()
        _LOGGER.error(
            "C4 identity (%s) to %s: failed — %r", source, device.ieee, e
        )
        return False


async def c4_resend_pairing(device) -> bool:
    """Send the controller identity + a Many-to-One Route Request on demand.

    Same handshake the quirk sends after a model announcement, for a device
    that lost its controller and went mute (it obeys commands but sends no
    button press and no 0r reply), so it never announces itself. Ignores the
    network-wide MTORR rate limit on purpose: it is a manual, one-off action.
    """
    _LOGGER.info("C4 %s: resend_pairing requested", device.ieee)
    identity = await _c4_send_controller_identity(
        device, "resend_pairing", zcl_seq=device.get_sequence(), report=True,
    )
    mtorr = await _send_many_to_one_route_request(device.application)
    _LOGGER.info(
        "C4 %s: resend_pairing done (identity %s, MTORR %s)", device.ieee,
        "sent" if identity else "FAILED", "sent" if mtorr else "FAILED",
    )
    return identity


def c4_network_channel(device) -> int | None:
    """Current Zigbee channel of the network the coordinator runs."""
    try:
        return int(device.application.state.network_info.channel)
    except Exception:  # noqa: BLE001
        return None


async def _c4_send_config_zcl(device, data: bytes, what: str) -> None:
    """Send a raw ZCL frame on the C4 config channel (profile 0xC25D, EP 2 to 2)."""
    try:
        await device.request(
            profile=C4_PROFILE_NETWORK, cluster=C4_CLUSTER_ID,
            src_ep=2, dst_ep=2,
            sequence=data[1], data=data, expect_reply=False,
        )
        _LOGGER.debug("C4 %s sent to %s: %s", what, device.ieee, data.hex())
    except Exception as e:  # noqa: BLE001
        _LOGGER.warning("C4 %s to %s failed: %s", what, device.ieee, e)


async def c4_read_channel(device) -> None:
    """Ask the node for the channel it has stored (answer: cmd 0x01, attr 0x000C)."""
    tsn = device.get_sequence() & 0xFF
    data = struct.pack("<BBBH", 0x00, tsn, 0x00, C4_ATTR_CHANNEL)
    await _c4_send_config_zcl(device, data, "channel read")


async def c4_write_channel(device, channel: int) -> None:
    """Store `channel` in the node (ZCL Write Attributes 0x000C uint8), like SSCP."""
    tsn = device.get_sequence() & 0xFF
    data = struct.pack("<BBBHBB", 0x00, tsn, 0x02, C4_ATTR_CHANNEL, 0x20, channel & 0xFF)
    await _c4_send_config_zcl(device, data, f"channel write ({channel})")


def c4_channel_check(device, stored: int | None = None) -> None:
    """Keep the node's stored channel (attr 0x000C) equal to the network channel.

    stored=None: called on any config message; reads 0x000C at most every
    C4_CHANNEL_CHECK_INTERVAL. stored=<n>: the node reported/answered its
    channel; rewrite it (at most every C4_CHANNEL_WRITE_MIN) if it differs.
    State lives on the device object (quirk modules can be imported twice).
    """
    channel = c4_network_channel(device)
    if channel is None:
        return
    now = time.monotonic()
    if stored is None:
        last = getattr(device, "_c4_channel_checked", None)
        if last is None or now - last >= C4_CHANNEL_CHECK_INTERVAL:
            device._c4_channel_checked = now
            c4_spawn(c4_read_channel(device))
        return
    device._c4_channel_checked = now
    device._c4_channel_stored = int(stored)
    if int(stored) == channel:
        return
    last_write = getattr(device, "_c4_channel_written", None)
    if last_write is not None and now - last_write < C4_CHANNEL_WRITE_MIN:
        return
    device._c4_channel_written = now
    # Re-read on the next config message after a minute, to confirm the write.
    device._c4_channel_checked = now - C4_CHANNEL_CHECK_INTERVAL + 60
    _LOGGER.warning(
        "C4 %s has channel %s stored but the network is on %s: rewriting it",
        device.ieee, stored, channel,
    )
    c4_spawn(c4_write_channel(device, channel))


async def c4_send_read_response(device, zcl_seq: int, requested: list) -> None:
    """Answer a node's Read Attributes with exactly the attributes it asked for.

    Identity (0x0008/9/A) as in _c4_send_controller_identity, the mesh settings
    the HC1000 answers with SSCP (0x0001, 0x0002, 0x000C), and
    UNSUPPORTED_ATTRIBUTE for anything else.
    """
    try:
        coordinator_ieee = device.application.state.node_info.ieee
    except AttributeError:
        coordinator_ieee = getattr(device.application, "ieee", None)
    channel = c4_network_channel(device)
    body = b""
    for attr in requested:
        rec = struct.pack("<H", attr)
        if attr == 0x0008:
            rec += struct.pack("<BBH", 0x00, 0x21, 0x0000)
        elif attr == 0x0009 and coordinator_ieee is not None:
            rec += struct.pack("<BB", 0x00, 0xF0) + coordinator_ieee.serialize()
        elif attr == 0x000A:
            rec += struct.pack("<BBB", 0x00, 0x20, 0x02)
        elif attr == C4_ATTR_CHANNEL and channel is not None:
            rec += struct.pack("<BBB", 0x00, 0x20, channel)
        elif attr == C4_ATTR_ANNOUNCE_WINDOW:
            rec += struct.pack("<BBH", 0x00, 0x21, C4_DEFAULT_ANNOUNCE_WINDOW)
        elif attr == C4_ATTR_MTORR_PERIOD:
            rec += struct.pack("<BBH", 0x00, 0x21, C4_DEFAULT_MTORR_PERIOD)
        else:
            rec += struct.pack("<B", 0x86)  # UNSUPPORTED_ATTRIBUTE
        body += rec
    data = struct.pack("<BBB", 0x08, zcl_seq & 0xFF, 0x01) + body
    await _c4_send_config_zcl(device, data, f"read response {[hex(a) for a in requested]}")


def _c4_requested_attrs(args) -> list | None:
    """Attribute ids of a Read Attributes request (parsed schema or raw bytes)."""
    try:
        if isinstance(args, (bytes, bytearray)):
            raw = bytes(args)
            return [struct.unpack_from("<H", raw, i)[0] for i in range(0, len(raw) - 1, 2)]
        ids = getattr(args, "attribute_ids", None)
        if ids is None and isinstance(args, (list, tuple)) and args:
            ids = args[0]
        return [int(a) for a in ids] if ids is not None else None
    except Exception:  # noqa: BLE001
        return None


async def _send_many_to_one_route_request(app) -> bool:
    """Broadcast a ZigBee NWK Many-to-One Route Request from the coordinator.

    Tries bellows (EZSP) then zigpy-znp (TI ZNP). Returns True if sent.
    """
    if hasattr(app, '_ezsp'):
        try:
            await app._ezsp.sendManyToOneRouteRequest(
                concentratorType=0xFFF9, radius=5,
            )
            _LOGGER.debug("Many-to-One Route Request sent via EZSP")
            return True
        except Exception as exc:
            _LOGGER.warning("EZSP sendManyToOneRouteRequest failed — %s", exc)

    if hasattr(app, '_znp'):
        try:
            import zigpy_znp.znp.commands as znp_c
            await app._znp.request(
                znp_c.ZDO.ExtRouteDisc.Req(Dst=0xFFFC, Options=0x08, Radius=5),
                RspSchema=znp_c.ZDO.ExtRouteDisc.Rsp,
            )
            _LOGGER.debug("Many-to-One Route Request sent via ZNP")
            return True
        except Exception as exc:
            _LOGGER.warning("ZNP ExtRouteDisc failed — %s", exc)

    if not hasattr(app, '_ezsp') and not hasattr(app, '_znp'):
        _LOGGER.warning(
            "_send_many_to_one_route_request: no supported radio backend "
            "found (tried EZSP, ZNP)"
        )
    return False


# Minimum time between MTORRs sent in response to C4 model announcements.
# Those arrive on every join/rejoin AND on periodic keep-alives from every
# C4 device, and each MTORR is a broadcast to the whole network.
C4_MTORR_MIN_INTERVAL = 600  # seconds
# Waits before each new attempt when the identity sent after a model
# announcement fails (seen on 2026-12-30, right after a power cut, while the
# mesh was still recovering). Without it the device stays mute until its next
# announcement.
C4_IDENTITY_RETRY_DELAYS = (15, 60, 300)  # seconds
# Stored on the (shared) application object, not in this module, which may
# be imported more than once.
_MTORR_LAST_ATTR = "_c4_last_mtorr"


async def _c4_rate_limited_mtorr(device) -> None:
    """Send an MTORR for `device`'s announcement, at most once per
    C4_MTORR_MIN_INTERVAL network-wide."""
    app = device.application
    now = time.monotonic()
    last = getattr(app, _MTORR_LAST_ATTR, None)
    if last is not None and now - last < C4_MTORR_MIN_INTERVAL:
        _LOGGER.debug(
            "C4 sniffer: MTORR skipped for %s (last one %.0fs ago, min %ds)",
            device.ieee, now - last, C4_MTORR_MIN_INTERVAL,
        )
        return
    # Claim the slot before awaiting, so announcements from several devices
    # arriving together don't each send one.
    object.__setattr__(app, _MTORR_LAST_ATTR, now)
    if await _send_many_to_one_route_request(app):
        _LOGGER.debug("C4 sniffer: MTORR sent for %s", device.ieee)
    else:
        # Let the next announcement retry instead of waiting out the interval.
        object.__setattr__(app, _MTORR_LAST_ATTR, last)
        _LOGGER.warning("C4 sniffer: MTORR failed for %s", device.ieee)


# ---------------------------------------------------------------------------
# Device / attribute state sync helpers
# ---------------------------------------------------------------------------

def read_transition_tenths(level_cluster, direction: str) -> int:
    """Read on_transition_time/off_transition_time (standard ZCL
    LevelControl attributes, 1/10-second units) from a device's own
    LevelControl cluster, falling back to C4_DEFAULT_TRANSITION_TENTHS
    if the attribute has never been set.

    Used by C4DimmerOnOff's on()/off() and by a move_to_level(_with_
    on_off) call without an explicit transition (e.g. a slider drag), on
    both the LDZ-101 and the LOZ-5D1-W's two outlets. The command's own
    transition_time argument is what the real device ramps against;
    these attributes are only cached locally (persisted by zigpy's
    appdb), never sent to the device.

    direction is "up" (on_transition_time) or "down"
    (off_transition_time).
    """
    if level_cluster is None:
        return C4_DEFAULT_TRANSITION_TENTHS
    attr_id = (
        LevelControl.AttributeDefs.on_transition_time.id if direction == "up"
        else LevelControl.AttributeDefs.off_transition_time.id
    )
    value = level_cluster.get(attr_id)
    return int(value) if value is not None else C4_DEFAULT_TRANSITION_TENTHS


def _c4_persist_device(device, source="unknown"):
    """Trigger zigpy DB persistence for a device after model/manufacturer update."""
    app = device.application

    if hasattr(app, 'device_updated'):
        try:
            app.device_updated(device)
            _LOGGER.debug(
                "C4 persist (%s): device_updated() succeeded for %s model=%r",
                source, device.ieee, device.model,
            )
            return
        except Exception as e:
            _LOGGER.debug("C4 persist (%s): device_updated() raised %s", source, e)

    try:
        app.listener_event("device_updated", device)
        _LOGGER.debug(
            "C4 persist (%s): listener_event(device_updated) fired for %s model=%r",
            source, device.ieee, device.model,
        )
        return
    except Exception as e:
        _LOGGER.debug(
            "C4 persist (%s): listener_event(device_updated) raised %s", source, e
        )

    if hasattr(app, '_dblistener') and hasattr(app._dblistener, 'device_updated'):
        try:
            app._dblistener.device_updated(device)
            _LOGGER.debug(
                "C4 persist (%s): _dblistener.device_updated() succeeded for %s model=%r",
                source, device.ieee, device.model,
            )
            return
        except Exception as e:
            _LOGGER.debug(
                "C4 persist (%s): _dblistener.device_updated() raised %s", source, e
            )

    _LOGGER.error(
        "C4 persist (%s): ALL persistence attempts failed for %s — "
        "model=%r will be lost on restart",
        source, device.ieee, device.model,
    )


def _sync_ep1_level(device, level_raw: int, source="unknown"):
    """Push a dim level value to EP 1 LevelControl + OnOff attribute caches.

    Fed by the device's live reports (c4.dm.t0c, c4.dmx.dim/ls, EP2/EP196),
    including every intermediate value while ramping, so HA shows the ramp
    as it progresses.

    Deliberately does NOT cache on_level: doing so latched onto the last
    small transient value just before an off-ramp reached 0%, so the light
    came back dimmer on every off/on cycle. on_level is cached from the
    command-time target instead (C4DimmerLevelControl.command(),
    control4_dimmer.py).
    """
    try:
        ep1 = device.endpoints.get(1)
        if ep1 is None:
            return
        level_cluster = ep1.in_clusters.get(LevelControl.cluster_id)
        onoff_cluster = ep1.in_clusters.get(OnOff.cluster_id)

        _LOGGER.debug("C4 sync (%s): level=%d", source, level_raw)
        if level_cluster is not None:
            level_cluster.update_attribute(
                LevelControl.AttributeDefs.current_level.id, level_raw
            )
        if onoff_cluster is not None:
            onoff_cluster.update_attribute(
                OnOff.AttributeDefs.on_off.id, level_raw > 0
            )
    except Exception:
        _LOGGER.error("C4 sync level (%s): failed", source, exc_info=True)


def _sync_ep1_onoff(device, is_on: bool, source="unknown"):
    """Push on/off state to EP 1 OnOff attribute cache (no level change)."""
    try:
        ep1 = device.endpoints.get(1)
        if ep1 is None:
            return
        onoff_cluster = ep1.in_clusters.get(OnOff.cluster_id)
        if onoff_cluster is not None:
            _LOGGER.debug("C4 sync (%s): on_off=%s", source, is_on)
            onoff_cluster.update_attribute(
                OnOff.AttributeDefs.on_off.id, is_on
            )
    except Exception:
        _LOGGER.error("C4 sync onoff (%s): failed", source, exc_info=True)


def _sync_ep1_model(device, model: str, source="unknown"):
    """Push model/manufacturer into the EP 1 Basic cluster attribute cache."""
    try:
        ep1 = device.endpoints.get(1)
        if ep1 is None:
            return
        basic = ep1.in_clusters.get(Basic.cluster_id)
        if basic is None:
            return
        basic._update_attribute(Basic.AttributeDefs.model.id, model)
        basic._update_attribute(Basic.AttributeDefs.manufacturer.id, "Control4")
        _LOGGER.debug("C4 sync (%s): basic model=%r", source, model)
    except Exception:
        _LOGGER.warning("C4 sync model (%s): failed", source, exc_info=True)


# ---------------------------------------------------------------------------
# Sniff model string from a ZCL Report Attributes payload
# ---------------------------------------------------------------------------

def _c4_sniff_model(device, inner: bytes) -> None:
    """Peek into a ZCL Report Attributes payload for attr 0x0007 (model string).

    Called from the broadcast intercept patch before any cluster routing.
    On success:
      - Caches the model in the IEEE→model store.
      - If device.model is not yet set, writes it and schedules DB persistence.
      - Schedules a coordinator identity (ReportAttributes) + MTORR handshake.
        This replaces the per-cluster bind() handshake: the handshake is now
        triggered reactively each time the device announces its model number,
        which happens on join, rejoin, and periodic keep-alive broadcasts.
        The identity goes out every time; the MTORR (a network-wide
        broadcast) is rate-limited — see _c4_rate_limited_mtorr().
    """
    try:
        hdr, remaining = foundation.ZCLHeader.deserialize(inner)
        if hdr.command_id != 0x0A:
            return
        while remaining:
            attr, remaining = foundation.Attribute.deserialize(remaining)
            if attr.attrid == C4_ATTR_MODEL and isinstance(attr.value.value, str):
                model = parse_c4_model(attr.value.value)
                if model and model not in _INVALID_MODELS:
                    _LOGGER.debug(
                        "C4 sniffer: caching ieee=%r -> model=%r",
                        device.ieee, model,
                    )
                    set_model_for_ieee(str(device.ieee), model)

                    # Send coordinator identity + MTORR in response to every
                    # model-bearing ReportAttributes from this device.
                    async def _send_handshake(dev=device, mod=model):
                        try:
                            for delay in (0, *C4_IDENTITY_RETRY_DELAYS):
                                if delay:
                                    await asyncio.sleep(delay)
                                sent = await _c4_send_controller_identity(
                                    dev,
                                    f"model_report_{mod}",
                                    zcl_seq=dev.get_sequence(),
                                    report=True,
                                )
                                # Right after the first attempt, even if it
                                # failed: the route discovery is what helps
                                # the next attempt get through.
                                if not delay:
                                    await _c4_rate_limited_mtorr(dev)
                                if sent:
                                    _LOGGER.debug(
                                        "C4 sniffer: identity sent for %s model=%r",
                                        dev.ieee, mod,
                                    )
                                    break
                        except Exception as e:
                            _LOGGER.warning(
                                "C4 sniffer: identity send failed for %s — %s",
                                dev.ieee, e,
                            )
                    c4_spawn(_send_handshake())

                if not device.model or device.model in _INVALID_MODELS:
                    device.model = model
                    device.manufacturer = "Control4"
                    _LOGGER.info(
                        "C4 sniffer: set device.model=%r manufacturer=%r on 0x%04X",
                        model, device.manufacturer, device.nwk,
                    )
                    _c4_persist_device(device, "sniffer_immediate")

                    async def _deferred_persist(dev=device):
                        await asyncio.sleep(5)
                        _LOGGER.debug(
                            "C4 sniffer: deferred persist for %s model=%r",
                            dev.ieee, dev.model,
                        )
                        _c4_persist_device(dev, "sniffer_deferred")
                    c4_spawn(_deferred_persist())
                else:
                    _LOGGER.debug(
                        "C4 sniffer: device.model already=%r on 0x%04X — not overwriting",
                        device.model, device.nwk,
                    )
                return
    except Exception:
        pass  # non-ZCL or malformed payload — ignore silently


# ---------------------------------------------------------------------------
# Shared clusters
# ---------------------------------------------------------------------------

class C4DimmerManufCluster(CustomCluster):
    """Manufacturer-specific cluster 0xFFFF on EP 1 (all C4 devices)."""

    cluster_id  = C4_MANUF_CLUSTER
    name        = "Control4 Manufacturer Specific"
    ep_attribute = "c4_dimmer_manuf"

    def handle_cluster_request(self, hdr, args, *, dst_addressing=None):
        _LOGGER.debug("C4 manuf: hdr=%s args=%s", hdr, args)
        super().handle_cluster_request(hdr, args, dst_addressing=dst_addressing)

    def _update_attribute(self, attrid, value):
        _LOGGER.debug("C4 manuf attr: 0x%04X = %s", attrid, value)
        super()._update_attribute(attrid, value)


class C4ConfigCluster(CustomCluster):
    """Config/identity cluster on C4 proprietary endpoints (EP 2, EP 196).

    Used by: C4-APD120 dimmer, C4-SW120 switch.
    The outlet variant (C4OutletConfigCluster) lives in control4_outlet.py.

    Uses a manufacturer-specific cluster ID (0xFC41) instead of the wire
    ID (0x0001) to prevent ZHA from assigning PowerConfigurationClusterHandler.
    """

    cluster_id   = C4_CONFIG_CLUSTER_ID
    name         = "Control4 Config"
    ep_attribute = "c4_config"
    _c4_custom_handler = True

    def _update_attribute(self, attrid, value):
        super()._update_attribute(attrid, value)

        if attrid == C4_ATTR_MODEL and isinstance(value, str):
            _LOGGER.debug(
                "C4 config model string: raw=%r ep=%s", value,
                self.endpoint.endpoint_id,
            )
            device = self.endpoint.device
            new_model = parse_c4_model(value)
            if not device.model or device.model in _INVALID_MODELS:
                device.model = new_model
                device.manufacturer = "Control4"
                _LOGGER.info(
                    "C4 config: set device.model=%r on %s",
                    device.model, device.ieee,
                )
                _c4_persist_device(device, "c4_config_attr")
            else:
                _LOGGER.debug(
                    "C4 config: device.model already=%r on %s — not overwriting",
                    device.model, device.ieee,
                )
            _sync_ep1_model(device, device.model, "c4_config_0007")

        elif attrid == C4_ATTR_FIRMWARE and isinstance(value, str):
            _LOGGER.info("C4 firmware: %s", value)

        elif attrid == C4_ATTR_CHANNEL and value is not None:
            _LOGGER.debug("C4 config: stored channel 0x000C = %s", value)
            c4_channel_check(self.endpoint.device, int(value))

        elif attrid == C4_ATTR_DIM_LEVEL:
            # NOT the dim level. Every C4 device sends 0x0000 = 2 in these
            # periodic status/announce reports, whether its load is on or
            # off (checked across all devices, 2026-09-19..10-03). Syncing it
            # into EP1 made lights flip to "on" in HA without turning on.
            # The real load state arrives through the c4.dm/c4.dmx text
            # reports handled in c4_button_cluster.py.
            _LOGGER.debug(
                "C4 config: attr 0x0000 = %r (ep %s) — status field, ignored",
                value, self.endpoint.endpoint_id,
            )

        else:
            _LOGGER.debug("C4 config: 0x%04X = %s", attrid, value)

    def handle_cluster_request(self, hdr, args, *, dst_addressing=None):
        _LOGGER.debug("C4 config request: hdr=%s", hdr)
        super().handle_cluster_request(hdr, args, dst_addressing=dst_addressing)

    def handle_message(self, hdr, args):
        # Intercept patch calls handle_message(None, raw_bytes). Use
        # self.deserialize() for full parsing (header + schema-aware body)
        # so super().handle_message() receives the structured args object
        # it expects (e.g. ReadAttributesResponse with .attribute_reports).
        raw_body = None
        if hdr is None and isinstance(args, (bytes, bytearray)) and len(args) >= 3:
            raw = bytes(args)
            try:
                hdr, args = self.deserialize(raw)
            except Exception as e:
                # Schema parse failed — recover header so we can still
                # dispatch based on command_id with raw body bytes.
                try:
                    hdr, raw_body = foundation.ZCLHeader.deserialize(raw)
                    args = raw_body
                except Exception as e2:
                    _LOGGER.warning(
                        "C4 config ep %s: failed to parse ZCL header: %s — raw=%s",
                        self.endpoint.endpoint_id, e2, raw.hex(),
                    )
                    return
                _LOGGER.debug(
                    "C4 config ep %s: schema deserialize failed (%s) — "
                    "falling back to raw body",
                    self.endpoint.endpoint_id, e,
                )
            else:
                # self.deserialize returns raw bytes for unknown commands.
                if isinstance(args, (bytes, bytearray)):
                    raw_body = args

        _LOGGER.debug(
            "C4 config handle_message: ep=%s cmd=0x%02x args=%s",
            self.endpoint.endpoint_id,
            hdr.command_id if hdr else -1,
            raw_body.hex() if isinstance(raw_body, (bytes, bytearray)) else repr(args),
        )

        # Keep the node's stored channel in sync (read at most every few hours).
        c4_channel_check(self.endpoint.device)

        # cmd 0x00: Read Attributes. The node asks for the controller identity
        # or for the mesh settings (channel etc.): answer exactly what was asked.
        # The old identity-only reply is kept when the request can't be parsed.
        if hdr.command_id == 0x00:
            requested = _c4_requested_attrs(raw_body if raw_body is not None else args)
            _LOGGER.debug(
                "C4 config: Read Attributes on ep %s tsn=0x%02x attrs=%s",
                self.endpoint.endpoint_id, hdr.tsn,
                [hex(a) for a in requested] if requested else requested,
            )
            if requested and not set(requested) <= {0x0008, 0x0009, 0x000A}:
                c4_spawn(c4_send_read_response(self.endpoint.device, hdr.tsn, requested))
            else:
                c4_spawn(
                    _c4_send_controller_identity(
                        self.endpoint.device,
                        source="read_attr_response",
                        zcl_seq=hdr.tsn,
                    )
                )
            return

        # cmd 0x01: Read Attributes Response — pass to super() so
        # zigpy's read_attributes() future resolves. Requires parsed args.
        if hdr.command_id == 0x01:
            if isinstance(args, (bytes, bytearray)):
                _LOGGER.debug(
                    "C4 config ep %s: cmd 0x01 with unparsed body — "
                    "cannot resolve read_attributes future",
                    self.endpoint.endpoint_id,
                )
                return
            # Answers to our own raw reads (no zigpy future waits for them).
            for rec in getattr(args, "status_records", None) or []:
                if rec.status == ZCLStatus.SUCCESS and rec.attrid == C4_ATTR_CHANNEL:
                    self._update_attribute(rec.attrid, rec.value.value)
            return super().handle_message(hdr, args)

        # cmd 0x0A: Report Attributes — parse and cache.
        if hdr.command_id == 0x0A:
            if isinstance(args, (bytes, bytearray)):
                # Schema parse failed earlier — fall back to manual parse.
                try:
                    remaining = args
                    while remaining:
                        attr, remaining = foundation.Attribute.deserialize(remaining)
                        _LOGGER.debug(
                            "C4 config report: ep=%s attr=0x%04x value=%r",
                            self.endpoint.endpoint_id, attr.attrid, attr.value.value,
                        )
                        self._update_attribute(attr.attrid, attr.value.value)
                except Exception as e:
                    _LOGGER.warning(
                        "C4 config: Report Attributes parse failed on ep %s: %s",
                        self.endpoint.endpoint_id, e,
                    )
                return
            return super().handle_message(hdr, args)

        # All other C4-proprietary commands — log and discard
        _LOGGER.debug(
            "C4 config ep %s: ignoring unhandled cmd=0x%02x args=%s",
            self.endpoint.endpoint_id, hdr.command_id,
            raw_body.hex() if isinstance(raw_body, (bytes, bytearray)) else repr(args),
        )
