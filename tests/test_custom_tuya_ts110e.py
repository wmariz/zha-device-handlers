"""Tests for the custom Tuya TS110E 2-gang dimmer quirk (custom_zha_quirks)."""

import importlib.util
from pathlib import Path
from unittest import mock

import pytest
from zigpy.zcl import ClusterType, foundation
from zigpy.zcl.clusters.general import LevelControl, OnOff

_PATH = Path(__file__).parent.parent / "custom_zha_quirks" / "tuya_ts110e_2gang.py"
_spec = importlib.util.spec_from_file_location("custom_tuya_ts110e_2gang", _PATH)
ts110e = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ts110e)  # registers the quirk

MIN_RAW = 0xFC03
MAX_RAW = 0xFC04
MIN_PCT = 0xEF10
MAX_PCT = 0xEF11


@pytest.fixture(autouse=True)
def _restore_on(monkeypatch):
    """Most tests cover the restore logic, so run them with it enabled."""
    monkeypatch.setattr(ts110e, "_RESTORE", True)
    monkeypatch.setattr(ts110e, "_CHECKS", False)


def _raw_device():
    """Unquirked TS110E as zigpy sees it (2 endpoints with OnOff + Level)."""
    import zigpy.device
    import zigpy.types as t

    app = mock.MagicMock()
    device = zigpy.device.Device(app, t.EUI64.convert("a4:c1:38:00:00:00:00:01"), 0x1234)
    device.manufacturer = "_TZ3210_3mpwqzuu"
    device.model = "TS110E"
    for ep_id in (1, 2):
        ep = device.add_endpoint(ep_id)
        ep.profile_id = 0x0104
        ep.device_type = 0x0101
        ep.add_input_cluster(OnOff.cluster_id)
        ep.add_input_cluster(LevelControl.cluster_id)
    return device


@pytest.fixture
def level(request):
    """Level cluster of channel 1 of a quirked TS110E.

    Uses the zha-quirks 2.x registry (the one HA 2026.11 runs) when it is
    installed, else the repo's zigpy_device_from_v2_quirk fixture.
    """
    try:
        from zha.quirks import DEVICE_REGISTRY

        device = DEVICE_REGISTRY.resolve(_raw_device())
    except ImportError:
        factory = request.getfixturevalue("zigpy_device_from_v2_quirk")
        device = factory(
            "_TZ3210_3mpwqzuu",
            "TS110E",
            endpoint_ids=[1, 2],
            cluster_ids={
                ep: {
                    OnOff.cluster_id: ClusterType.Server,
                    LevelControl.cluster_id: ClusterType.Server,
                }
                for ep in (1, 2)
            },
        )
    cluster = device.endpoints[1].level
    assert isinstance(cluster, ts110e.TS110ELevelControl)
    return cluster


def _device(values: dict[int, int], accept_writes: bool = True):
    """Fake device storage for 0xFC03/0xFC04 with read/write mocks."""

    async def read(attributes, manufacturer=None):
        return (
            [
                foundation.ReadAttributeRecord(
                    a, foundation.Status.SUCCESS, foundation.TypeValue(None, values[a])
                )
                for a in attributes
            ],
        )

    async def write(attributes, manufacturer=None):
        if not accept_writes:
            return [
                [
                    foundation.WriteAttributesStatusRecord(
                        foundation.Status.INVALID_VALUE, a.attrid
                    )
                    for a in attributes
                ]
            ]
        for a in attributes:
            values[a.attrid] = a.value.value
        return [[foundation.WriteAttributesStatusRecord(foundation.Status.SUCCESS)]]

    return read, write


async def test_rejected_write_keeps_real_value(level):
    """A write the device rejects must not change what HA shows."""
    store = {MIN_RAW: 515, MAX_RAW: 767}
    read, write = _device(store, accept_writes=False)
    with (
        mock.patch.object(level, "_read_attributes", mock.AsyncMock(side_effect=read)),
        mock.patch.object(level, "_write_attributes", mock.AsyncMock(side_effect=write)),
    ):
        await level.write_attributes({"min_brightness": 100})

    assert store[MIN_RAW] == 515
    assert level.get(MIN_RAW) == 515
    assert level.get(MIN_PCT) == 52  # 51.5 % rounded, not the requested 100


async def test_accepted_write_is_read_back(level):
    """An accepted write ends with the value read back from the device."""
    store = {MIN_RAW: 515, MAX_RAW: 767}
    read, write = _device(store)
    read_mock = mock.AsyncMock(side_effect=read)
    with (
        mock.patch.object(level, "_read_attributes", read_mock),
        mock.patch.object(level, "_write_attributes", mock.AsyncMock(side_effect=write)),
    ):
        await level.write_attributes({"min_brightness": 99, "max_brightness": 100})

    assert store == {MIN_RAW: 990, MAX_RAW: 1000}
    assert level.get(MIN_PCT) == 99
    assert level.get(MAX_PCT) == 100
    assert read_mock.await_count == 1  # the read-back


async def test_cached_read_of_virtual_goes_live(level):
    """Even an only_cache read refreshes the virtual % from the device."""
    # stale pairing-time cache
    level._update_attribute(MIN_RAW, 11)
    level._update_attribute(MAX_RAW, 1000)
    assert level.get(MIN_PCT) == 1

    store = {MIN_RAW: 515, MAX_RAW: 767}
    read, _ = _device(store)
    with mock.patch.object(level, "_read_attributes", mock.AsyncMock(side_effect=read)):
        success, failure = await level.read_attributes(
            ["min_brightness", "max_brightness"], allow_cache=True, only_cache=True
        )

    assert failure == {}
    assert success == {"min_brightness": 52, "max_brightness": 77}


async def test_virtual_read_falls_back_to_cache_when_offline(level):
    """If the device does not answer, the cached value is served."""
    level._update_attribute(MIN_RAW, 990)
    with mock.patch.object(
        level, "_read_attributes", mock.AsyncMock(side_effect=TimeoutError)
    ):
        success, failure = await level.read_attributes(["min_brightness"])

    assert failure == {}
    assert success == {"min_brightness": 99}


@pytest.mark.parametrize(
    ("command", "sent", "expected"),
    [
        ("move_to_level_with_on_off", 254, 253),
        ("move_to_level", 254, 253),
        ("move_to_level_with_on_off", 200, 200),
    ],
)
async def test_level_capped_at_253(level, command, sent, expected):
    """Level 254 is sent as 253 (the firmware does not turn on at 254)."""
    with (
        mock.patch.object(level, "request", mock.AsyncMock()) as request,
        mock.patch.object(level.endpoint.on_off, "request", mock.AsyncMock()),
    ):
        await getattr(level, command)(level=sent, transition_time=0)
        await getattr(level, command)(sent, 0)

    for call in request.await_args_list:
        assert expected in call.args or call.kwargs.get("level") == expected


@pytest.mark.parametrize("call_style", ["kwargs", "args"])
async def test_level_with_on_off_sends_plain_on(level, call_style):
    """move_to_level_with_on_off -> move_to_level + OnOff.on() (the firmware
    applies the level of the combined command but leaves the output off)."""
    order = []
    lvl_req = mock.AsyncMock(side_effect=lambda *a, **k: order.append(("level", a[1])))
    on_req = mock.AsyncMock(side_effect=lambda *a, **k: order.append(("onoff", a[1])))
    with (
        mock.patch.object(level, "request", lvl_req),
        mock.patch.object(level.endpoint.on_off, "request", on_req),
    ):
        if call_style == "kwargs":
            await level.move_to_level_with_on_off(level=254, transition_time=0)
        else:
            await level.move_to_level_with_on_off(254, 0)

    move_to_level = LevelControl.ServerCommandDefs.move_to_level.id
    on = OnOff.ServerCommandDefs.on.id
    assert order == [("level", move_to_level), ("onoff", on)]
    call = lvl_req.await_args
    assert 253 in call.args or call.kwargs.get("level") == 253


async def test_level_always_sent_before_on(level):
    """Turning on at the level the cache already holds still sends the level:
    the device can lose it (power cut) and on() would restore its own level
    (2026-12-09: the Box lit at full brightness in Romance stage 2)."""
    order = []
    lvl_req = mock.AsyncMock(side_effect=lambda *a, **k: order.append("level"))
    on_req = mock.AsyncMock(side_effect=lambda *a, **k: order.append("on"))
    with (
        mock.patch.object(level, "request", lvl_req),
        mock.patch.object(level.endpoint.on_off, "request", on_req),
    ):
        await level.move_to_level_with_on_off(level=3, transition_time=0)
        level._update_attribute(LevelControl.AttributeDefs.current_level.id, 0xFF)
        await level.move_to_level_with_on_off(level=3, transition_time=0)

    assert order == ["level", "on", "level", "on"]


async def test_level_with_on_off_zero_sends_plain_off(level):
    """Level 0 (turn off) -> OnOff.off() only: the combined command darkens
    the output but leaves on_off TRUE, so ZHA's refresh showed a ghost ON."""
    lvl_req = mock.AsyncMock()
    on_req = mock.AsyncMock()
    with (
        mock.patch.object(level, "request", lvl_req),
        mock.patch.object(level.endpoint.on_off, "request", on_req),
    ):
        await level.move_to_level_with_on_off(level=0, transition_time=0)

    lvl_req.assert_not_awaited()
    assert on_req.await_args.args[1] == OnOff.ServerCommandDefs.off.id


def _report(values: dict[int, int]):
    """Build a ZCL Report_Attributes header/args pair."""
    import zigpy.types as t

    hdr = foundation.ZCLHeader.general(
        tsn=1, command_id=foundation.GeneralCommand.Report_Attributes
    )
    args = foundation.GENERAL_COMMANDS[
        foundation.GeneralCommand.Report_Attributes
    ].schema(
        attribute_reports=[
            foundation.Attribute(a, foundation.TypeValue(t.uint16_t, v))
            for a, v in values.items()
        ]
    )
    return hdr, args


async def test_power_loss_report_restores_wanted(level):
    """After a power loss the device reports 515/767; the quirk restores."""
    import asyncio

    store = {MIN_RAW: 515, MAX_RAW: 767}
    read, write = _device(store)
    write_mock = mock.AsyncMock(side_effect=write)
    with (
        mock.patch.object(level, "_read_attributes", mock.AsyncMock(side_effect=read)),
        mock.patch.object(level, "_write_attributes", write_mock),
    ):
        await level.write_attributes({"max_brightness": 100, "min_brightness": 100})
        assert store == {MIN_RAW: 1000, MAX_RAW: 1000}
        assert level.get(0xEF20) == 1000 and level.get(0xEF21) == 1000

        # breaker cycled: the firmware forgets and reports its defaults
        store.update({MIN_RAW: 515, MAX_RAW: 767})
        write_mock.reset_mock()
        level._last_restore = 0.0
        with mock.patch.object(ts110e, "_RESTORE_STEP", 0):
            level.handle_cluster_general_request(*_report({MIN_RAW: 515, MAX_RAW: 767}))
            await asyncio.sleep(0)
            await level._restore_task

    assert store == {MIN_RAW: 1000, MAX_RAW: 1000}
    assert level.get(MIN_PCT) == 100 and level.get(MAX_PCT) == 100
    # one attribute per frame, max first (a single frame came back 767/767)
    frames = [[r.attrid for r in c.args[0]] for c in write_mock.await_args_list]
    assert frames == [[MAX_RAW], [MIN_RAW]]


async def test_report_equal_to_wanted_does_nothing(level):
    """A report matching the wanted values does not trigger a write."""
    store = {MIN_RAW: 100, MAX_RAW: 1000}
    read, write = _device(store)
    write_mock = mock.AsyncMock(side_effect=write)
    with (
        mock.patch.object(level, "_read_attributes", mock.AsyncMock(side_effect=read)),
        mock.patch.object(level, "_write_attributes", write_mock),
    ):
        await level.write_attributes({"min_brightness": 10, "max_brightness": 100})
        write_mock.reset_mock()
        level._last_restore = 0.0
        level.handle_cluster_general_request(*_report({MIN_RAW: 100, MAX_RAW: 1000}))

    assert level._restore_task is None or level._restore_task.done()
    write_mock.assert_not_awaited()


async def test_rejected_write_is_not_remembered(level):
    """A rejected write must not become the wanted value."""
    store = {MIN_RAW: 515, MAX_RAW: 767}
    read, write = _device(store, accept_writes=False)
    with (
        mock.patch.object(level, "_read_attributes", mock.AsyncMock(side_effect=read)),
        mock.patch.object(level, "_write_attributes", mock.AsyncMock(side_effect=write)),
    ):
        await level.write_attributes({"min_brightness": 100})
    assert level.get(0xEF20) is None


async def test_power_up_report_does_not_schedule_rereads(level):
    """2026-12-10: only spontaneous reports; no live re-reads after them."""
    import asyncio

    read_mock = mock.AsyncMock()
    level._update_attribute(0xEF20, 250)
    level._update_attribute(0xEF21, 500)
    with mock.patch.object(level, "_read_attributes", read_mock), mock.patch.object(
        level, "_write_attributes", mock.AsyncMock()
    ):
        level.handle_cluster_general_request(*_report({MIN_RAW: 250, MAX_RAW: 500}))
        await asyncio.sleep(0)
    read_mock.assert_not_awaited()
    assert not hasattr(level, "_recheck_task")


@pytest.mark.parametrize(
    ("ha_level", "device_level"),
    [(1, 51), (254, 253), (128, 153), (0, 0)],
)
async def test_level_mapped_into_min_max(level, ha_level, device_level):
    """With min 20 %/max 100 %, HA 1 -> device 20 % (51), 254 -> max (capped)."""
    level._update_attribute(MIN_RAW, 200)
    level._update_attribute(MAX_RAW, 1000)
    with (
        mock.patch.object(level, "request", mock.AsyncMock()) as request,
        mock.patch.object(level.endpoint.on_off, "request", mock.AsyncMock()),
    ):
        await level.move_to_level(level=ha_level, transition_time=0)
    call = request.await_args
    assert device_level in call.args or call.kwargs.get("level") == device_level


async def test_reported_level_mapped_back(level):
    """Device levels are shown in the HA scale; 255 keeps the last HA level."""
    level._update_attribute(MIN_RAW, 200)
    level._update_attribute(MAX_RAW, 1000)
    current = LevelControl.AttributeDefs.current_level.id
    level._update_attribute(current, 51)
    assert level.get(current) == 1
    level._update_attribute(current, 254)
    assert level.get(current) == 254
    with (
        mock.patch.object(level, "request", mock.AsyncMock()),
        mock.patch.object(level.endpoint.on_off, "request", mock.AsyncMock()),
    ):
        await level.move_to_level_with_on_off(level=51, transition_time=0)
    level._update_attribute(current, 255)
    assert level.get(current) == 51


async def test_no_mapping_without_range(level):
    """Without known min/max the level passes through unchanged."""
    with (
        mock.patch.object(level, "request", mock.AsyncMock()) as request,
        mock.patch.object(level.endpoint.on_off, "request", mock.AsyncMock()),
    ):
        await level.move_to_level(level=3, transition_time=0)
    call = request.await_args
    assert 3 in call.args or call.kwargs.get("level") == 3


async def test_on_off_read_served_from_commanded_state(level):
    """on_off reads never hit the device (it always answers TRUE); the
    cache follows the on/off commands."""
    on_off = level.endpoint.on_off
    ok = mock.Mock(status=foundation.Status.SUCCESS)
    with mock.patch.object(on_off, "request", mock.AsyncMock(return_value=ok)):
        await on_off.on()
        assert on_off.get(0) is True or on_off.get(0) == 1
        await on_off.off()
    assert not on_off.get(0)

    async def device_says_true(*a, **k):
        raise AssertionError("on_off must not be read from the device")

    with mock.patch.object(type(on_off).__mro__[2], "read_attributes", device_says_true):
        success, failure = await on_off.read_attributes(["on_off"], allow_cache=False)
    assert not success["on_off"] and not failure


async def test_level_zero_off_updates_on_off_cache(level):
    """light.turn_off with a transition (level 0) leaves on_off = False."""
    on_off = level.endpoint.on_off
    on_off._update_attribute(0, True)
    ok = mock.Mock(status=foundation.Status.SUCCESS)
    with (
        mock.patch.object(level, "request", mock.AsyncMock()),
        mock.patch.object(on_off, "request", mock.AsyncMock(return_value=ok)),
    ):
        await level.move_to_level_with_on_off(level=0, transition_time=0)
    assert not on_off.get(0)


async def test_current_level_read_served_from_last_ha_level(level):
    """A live current_level read answers 255/254; serve the last HA level."""
    with (
        mock.patch.object(level, "request", mock.AsyncMock()),
        mock.patch.object(level.endpoint.on_off, "request", mock.AsyncMock()),
    ):
        await level.move_to_level_with_on_off(level=128, transition_time=0)
    with mock.patch.object(
        type(level).__mro__[1], "read_attributes", mock.AsyncMock(return_value=({}, {}))
    ) as live:
        success, _ = await level.read_attributes(["current_level"], allow_cache=False)
    assert success["current_level"] == 128
    live.assert_not_awaited()


async def test_requests_are_serialized_per_device(level):
    """Both clusters (and both channels) share one request lock."""
    import asyncio

    on_off = level.endpoint.on_off
    active, peak = 0, 0

    async def slow(*a, **k):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        active -= 1
        return mock.Mock(status=foundation.Status.SUCCESS)

    with (
        mock.patch.object(type(level).__mro__[1], "request", side_effect=slow, autospec=False),
        mock.patch.object(type(on_off).__mro__[1], "request", side_effect=slow, autospec=False),
    ):
        await asyncio.gather(
            level.move_to_level(level=100, transition_time=0),
            on_off.on(),
            level.move_to_level(level=50, transition_time=0),
        )
    assert peak == 1


async def test_failed_request_is_retried_once(level):
    """A request that gets no answer is sent once more."""
    from zigpy.exceptions import DeliveryError

    calls = []

    async def flaky(*a, **k):
        calls.append(a)
        if len(calls) == 1:
            raise DeliveryError("no ack")
        return mock.Mock(status=foundation.Status.SUCCESS)

    with (
        mock.patch.object(ts110e, "_RETRY_DELAY", 0),
        mock.patch.object(type(level).__mro__[1], "request", side_effect=flaky, autospec=False),
    ):
        await level.move_to_level(level=100, transition_time=0)
    assert len(calls) == 2


async def test_slow_answer_holds_the_lock_only_briefly(level):
    """A request whose answer is late frees the other channel after _LOCK_HOLD."""
    import asyncio
    import time

    on_off = level.endpoint.on_off
    starts = []

    async def first_is_slow(*a, **k):
        starts.append(time.monotonic())
        if len(starts) == 1:
            await asyncio.sleep(0.5)  # answer lost; the stack resends later
        return mock.Mock(status=foundation.Status.SUCCESS)

    with (
        mock.patch.object(ts110e, "_LOCK_HOLD", 0.05),
        mock.patch.object(ts110e, "_SEQ_HOLD", 0.05),
        mock.patch.object(type(level).__mro__[1], "request", side_effect=first_is_slow, autospec=False),
        mock.patch.object(type(on_off).__mro__[1], "request", side_effect=first_is_slow, autospec=False),
    ):
        await asyncio.gather(on_off.off(), on_off.on())
    assert len(starts) == 2
    assert starts[1] - starts[0] < 0.3


# --- "Dimerização" switch (2026-12-08) ---------------------------------------


def _resolve(dimming: dict[int, bool] | None = None, wanted=None):
    """Resolve a raw TS110E whose device store holds the given choices."""
    import zigpy.store
    from zha.quirks import DEVICE_REGISTRY

    raw = _raw_device()
    stores = zigpy.store.DeviceStores()
    raw._application.device_stores = stores
    raw._store = stores[raw.ieee]
    ns = raw.store.namespace(ts110e._STORE_NS)
    for ep, on in (dimming or {}).items():
        ns.set(f"dimming_ep{ep}", on)
    for ep, pair in (wanted or {}).items():
        ns.set(f"wanted_ep{ep}", pair)
    return DEVICE_REGISTRY.resolve(raw)


def test_default_layout_is_dimmable_on_both_channels():
    device = _resolve()
    for ep in (1, 2):
        assert isinstance(device.endpoints[ep].level, ts110e.TS110ELevelControl)
        assert isinstance(device.endpoints[ep].on_off, ts110e.TS110EOnOff)


def test_stored_choice_removes_level_cluster_of_that_channel():
    device = _resolve({2: False})
    assert isinstance(device.endpoints[1].level, ts110e.TS110ELevelControl)
    assert LevelControl.cluster_id not in device.endpoints[2].in_clusters
    assert isinstance(device.endpoints[2].on_off, ts110e.TS110EOnOff)


async def test_dimming_switch_reads_and_writes_the_store():
    """Switching dimming OFF saves the dimmable min/max and writes 99/100 %."""
    device = _resolve()
    on_off = device.endpoints[2].on_off
    level = device.endpoints[2].level
    level._update_attribute(0xEF20, 950)
    level._update_attribute(0xEF21, 1000)
    store = {MIN_RAW: 950, MAX_RAW: 1000}
    read, write = _device(store)

    success, _ = await on_off.read_attributes(["dimming"])
    assert success["dimming"] is True or success["dimming"] == 1

    with (
        mock.patch.object(level, "_read_attributes", mock.AsyncMock(side_effect=read)),
        mock.patch.object(level, "_write_attributes", mock.AsyncMock(side_effect=write)),
    ):
        result = await on_off.write_attributes({"dimming": 0})
    assert result[0][0].status == foundation.Status.SUCCESS
    ns = device.store.namespace(ts110e._STORE_NS)
    assert ns.get("dimming_ep2") is False
    assert ns.get("dimmable_ep2") == [950, 1000]
    assert ns.get("wanted_ep2") == [990, 1000]
    assert store == {MIN_RAW: 990, MAX_RAW: 1000}
    assert on_off.get(ts110e._DIMMING) == 0
    assert on_off.get(ts110e._FIXED_MIN) == 99 and on_off.get(ts110e._FIXED_MAX) == 100
    # channel 1 untouched
    assert ns.get("dimming_ep1", True) is True


async def test_dimming_on_writes_saved_pair_blind():
    device = _resolve({2: False}, wanted={2: [990, 1000]})
    ns = device.store.namespace(ts110e._STORE_NS)
    ns.set("dimmable_ep2", [250, 500])
    on_off = device.endpoints[2].on_off
    sent = []

    async def fake_raw(self, attributes, manufacturer_code=None, **kwargs):
        sent.append((attributes[0].attrid, int(attributes[0].value.value)))

    with (
        mock.patch.object(LevelControl, "write_attributes_raw", fake_raw),
        mock.patch.object(ts110e, "_RESTORE_STEP", 0),
    ):
        await on_off.write_attributes({"dimming": 1})
    assert sent == [(MAX_RAW, 500), (MIN_RAW, 250)]
    assert ns.get("wanted_ep2") == [250, 500]
    assert ns.get("dimming_ep2") is True


async def test_fixed_sensors_served_from_store():
    device = _resolve({2: False}, wanted={2: [990, 1000]})
    on_off = device.endpoints[2].on_off
    success, _ = await on_off.read_attributes(["fixed_min_brightness", "fixed_max_brightness"])
    assert success["fixed_min_brightness"] == 99
    assert success["fixed_max_brightness"] == 100


def _level_packet(ep, command_id, records):
    """A raw level-cluster packet from the device, as zigpy receives it."""
    import zigpy.types as t

    hdr = foundation.ZCLHeader.general(
        tsn=7, command_id=command_id, direction=foundation.Direction.Server_to_Client
    )
    schema = foundation.GENERAL_COMMANDS[command_id].schema
    if command_id == foundation.GeneralCommand.Report_Attributes:
        args = schema(
            attribute_reports=[
                foundation.Attribute(a, foundation.TypeValue(0x21, t.uint16_t(v)))
                for a, v in records.items()
            ]
        )
    else:
        args = schema(
            status_records=[
                foundation.ReadAttributeRecord(
                    a, foundation.Status.SUCCESS, foundation.TypeValue(0x21, t.uint16_t(v))
                )
                for a, v in records.items()
            ]
        )
    return t.ZigbeePacket(
        src=t.AddrModeAddress(addr_mode=t.AddrMode.NWK, address=0x1234),
        src_ep=ep,
        dst=t.AddrModeAddress(addr_mode=t.AddrMode.NWK, address=0x0000),
        dst_ep=1,
        profile_id=0x0104,
        cluster_id=LevelControl.cluster_id,
        data=t.SerializableBytes(hdr.serialize() + args.serialize()),
        lqi=200,
        rssi=-60,
    )


@pytest.mark.parametrize(
    "command_id",
    [foundation.GeneralCommand.Report_Attributes, foundation.GeneralCommand.Read_Attributes_rsp],
)
def test_level_frame_of_channel_without_dimming_reaches_sensors(command_id, caplog):
    device = _resolve({2: False}, wanted={2: [990, 1000]})
    assert isinstance(device, ts110e.TS110EDevice)
    on_off = device.endpoints[2].on_off
    with mock.patch.object(ts110e.CustomZigpyDevice, "packet_received") as base:
        device.packet_received(_level_packet(2, command_id, {MIN_RAW: 515, MAX_RAW: 767}))
    base.assert_called_once()  # the packet still goes the normal way
    assert on_off.get(ts110e._FIXED_MIN) == 52 and on_off.get(ts110e._FIXED_MAX) == 77
    ns = device.store.namespace(ts110e._STORE_NS)
    assert ns.get("reported_ep2") == [515, 767]
    label = "report" if command_id == foundation.GeneralCommand.Report_Attributes else "read"
    assert f"TS110E min/max drift ({label})" in caplog.text


def test_level_frame_of_dimmable_channel_is_not_peeked():
    device = _resolve({2: False})
    level_on_off = device.endpoints[1].on_off
    with mock.patch.object(level_on_off, "level_frame") as seen, mock.patch.object(
        ts110e.CustomZigpyDevice, "packet_received"
    ):
        device.packet_received(
            _level_packet(1, foundation.GeneralCommand.Report_Attributes, {MIN_RAW: 250})
        )
    seen.assert_not_called()


async def test_read_button_without_dimming_sends_blind_read():
    device = _resolve({2: False})
    on_off = device.endpoints[2].on_off
    with mock.patch.object(LevelControl, "read_attributes_raw", mock.AsyncMock()) as rd:
        await on_off.write_attributes({"read_min_max": 1})
    rd.assert_awaited_once()
    assert list(rd.await_args.args[0]) == [MIN_RAW, MAX_RAW, 0xFC02]
    assert rd.await_args.kwargs.get("expect_reply") is False


async def test_read_button_with_dimming_reads_live():
    device = _resolve()
    on_off = device.endpoints[1].on_off
    level = device.endpoints[1].level
    with mock.patch.object(level, "_read_live", mock.AsyncMock()) as live:
        await on_off.write_attributes({"read_min_max": 1})
    live.assert_awaited_once_with([MIN_RAW, MAX_RAW])


async def test_switch_type_without_dimming_written_blind():
    device = _resolve({2: False})
    on_off = device.endpoints[2].on_off
    sent = []

    async def fake_raw(self, attributes, manufacturer_code=None, **kwargs):
        sent.append((attributes[0].attrid, int(attributes[0].value.value), kwargs))

    with mock.patch.object(LevelControl, "write_attributes_raw", fake_raw):
        result = await on_off.write_attributes({"switch_type_fixed": ts110e.SwitchType.Toggle})
    assert result[0][0].status == foundation.Status.SUCCESS
    assert [(a, v) for a, v, _ in sent] == [(0xFC02, 1)]
    assert sent[0][2].get("expect_reply") is False
    ns = device.store.namespace(ts110e._STORE_NS)
    assert ns.get("switch_type_ep2") == 1
    success, _ = await on_off.read_attributes(["switch_type_fixed"])
    assert success["switch_type_fixed"] == ts110e.SwitchType.Toggle


def test_switch_type_answer_of_channel_without_dimming_is_caught():
    device = _resolve({2: False}, wanted={2: [990, 1000]})
    on_off = device.endpoints[2].on_off
    with mock.patch.object(ts110e.CustomZigpyDevice, "packet_received"):
        device.packet_received(
            _level_packet(2, foundation.GeneralCommand.Read_Attributes_rsp, {0xFC02: 2, MIN_RAW: 990, MAX_RAW: 1000})
        )
    assert on_off.get(ts110e._SWITCH_TYPE_FIXED) == ts110e.SwitchType.State
    assert device.store.namespace(ts110e._STORE_NS).get("switch_type_ep2") == 2


async def test_dimming_off_keeps_switch_type():
    device = _resolve()
    on_off = device.endpoints[2].on_off
    level = device.endpoints[2].level
    level._update_attribute(0xFC02, ts110e.SwitchType.Toggle)
    level._update_attribute(0xEF20, 950)
    level._update_attribute(0xEF21, 1000)
    read, write = _device({MIN_RAW: 950, MAX_RAW: 1000})
    with (
        mock.patch.object(level, "_read_attributes", mock.AsyncMock(side_effect=read)),
        mock.patch.object(level, "_write_attributes", mock.AsyncMock(side_effect=write)),
    ):
        await on_off.write_attributes({"dimming": 0})
    assert device.store.namespace(ts110e._STORE_NS).get("switch_type_ep2") == 1


async def test_burst_keeps_level_and_on_together_in_order(level):
    """Turn on then off at once: level+on() go out as one block, then off()
    (2026-12-10 burst: the light ended ON after level, off, on)."""
    import asyncio

    order = []

    async def slow(tag):
        async def _req(*a, **k):
            await asyncio.sleep(0.01)
            order.append((tag, a[1]))
        return _req

    with (
        mock.patch.object(level, "request", side_effect=await slow("level")),
        mock.patch.object(level.endpoint.on_off, "request", side_effect=await slow("onoff")),
    ):
        await asyncio.gather(
            level.move_to_level_with_on_off(level=100, transition_time=0),
            level.endpoint.on_off.off(),
            level.move_to_level_with_on_off(level=50, transition_time=0),
        )
    on, off = OnOff.ServerCommandDefs.on.id, OnOff.ServerCommandDefs.off.id
    move = LevelControl.ServerCommandDefs.move_to_level.id
    assert order == [
        ("level", move), ("onoff", on), ("onoff", off), ("level", move), ("onoff", on),
    ]


def test_lock_hold_is_200_ms():
    assert ts110e._LOCK_HOLD == 0.2


async def test_on_off_only_channel_restores_min_max_blind():
    import asyncio

    device = _resolve({2: False}, wanted={2: [950, 1000]})
    on_off = device.endpoints[2].on_off
    sent = []

    async def fake_raw(self, attributes, manufacturer_code=None, **kwargs):
        sent.append((attributes[0].attrid, int(attributes[0].value.value), kwargs))

    with (
        mock.patch.object(LevelControl, "write_attributes_raw", fake_raw),
        mock.patch.object(ts110e, "_RESTORE_STEP", 0),
    ):
        on_off.handle_cluster_general_request(*_report_onoff())
        await asyncio.sleep(0)
        await on_off._blind_task

    assert [(a, v) for a, v, _ in sent] == [(MAX_RAW, 1000), (MIN_RAW, 950)]
    assert all(kw.get("expect_reply") is False for _, _, kw in sent)


async def test_new_power_up_restarts_the_blind_sequence():
    import asyncio

    device = _resolve({2: False})
    on_off = device.endpoints[2].on_off
    with mock.patch.object(ts110e, "_RESTORE_STEP", 3600), mock.patch.object(
        LevelControl, "write_attributes_raw", mock.AsyncMock()
    ):
        on_off.handle_cluster_general_request(*_report_onoff())
        first = on_off._blind_task
        await asyncio.sleep(0)
        on_off.handle_cluster_general_request(*_report_onoff())
        second = on_off._blind_task
        await asyncio.sleep(0)
        assert second is not first and first.cancelled()
        second.cancel()


async def test_report_after_own_command_is_not_a_power_up():
    import asyncio

    device = _resolve({2: False})
    on_off = device.endpoints[2].on_off
    on_off._last_command = asyncio.get_running_loop().time()
    on_off.handle_cluster_general_request(*_report_onoff())
    assert on_off._blind_task is None


async def test_dimmable_channel_does_not_restore_blind():
    device = _resolve()
    on_off = device.endpoints[1].on_off
    on_off.handle_cluster_general_request(*_report_onoff())
    assert on_off._blind_task is None


def _report_onoff():
    """Unsolicited OnOff report, as after a power-up."""
    import zigpy.types as t

    return _report_generic({OnOff.AttributeDefs.on_off.id: t.Bool(True)})


def _report_generic(values):
    hdr = foundation.ZCLHeader.general(
        tsn=1, command_id=foundation.GeneralCommand.Report_Attributes
    )
    args = foundation.GENERAL_COMMANDS[
        foundation.GeneralCommand.Report_Attributes
    ].schema(
        attribute_reports=[
            foundation.Attribute(a, foundation.TypeValue(type(v), v))
            for a, v in values.items()
        ]
    )
    return hdr, args


async def test_restore_off_only_logs_drift(level, monkeypatch, caplog):
    import asyncio

    monkeypatch.setattr(ts110e, "_RESTORE", False)
    level._update_attribute(0xEF20, 250)
    level._update_attribute(0xEF21, 500)
    write_mock = mock.AsyncMock()
    with mock.patch.object(level, "_write_attributes", write_mock):
        level.handle_cluster_general_request(*_report({MIN_RAW: 515, MAX_RAW: 767}))
        await asyncio.sleep(0)
    write_mock.assert_not_awaited()
    assert level._restore_task is None
    assert "TS110E min/max drift (report)" in caplog.text


async def test_restore_off_no_blind_writes(monkeypatch):
    monkeypatch.setattr(ts110e, "_RESTORE", False)
    device = _resolve({2: False})
    on_off = device.endpoints[2].on_off
    on_off.handle_cluster_general_request(*_report_onoff())
    assert on_off._blind_task is None


# --- live checks (2026-12-15) -------------------------------------------------


async def test_live_read_that_differs_restores(level, caplog):
    """A min/max READ (not a report) that differs is restored too."""
    store = {MIN_RAW: 250, MAX_RAW: 500}
    read, write = _device(store)
    write_mock = mock.AsyncMock(side_effect=write)
    with (
        mock.patch.object(level, "_read_attributes", mock.AsyncMock(side_effect=read)),
        mock.patch.object(level, "_write_attributes", write_mock),
        mock.patch.object(ts110e, "_RESTORE_STEP", 0),
    ):
        await level.write_attributes({"max_brightness": 50, "min_brightness": 25})
        store.update({MIN_RAW: 580, MAX_RAW: 640})  # silent drift (14-15/12)
        write_mock.reset_mock()
        level._last_restore = 0.0
        caplog.clear()
        await level._read_live([MIN_RAW, MAX_RAW])
        await level._restore_task
    assert store == {MIN_RAW: 250, MAX_RAW: 500}
    frames = [[r.attrid for r in c.args[0]] for c in write_mock.await_args_list]
    assert frames == [[MAX_RAW], [MIN_RAW]]
    assert caplog.text.count("TS110E min/max drift (read)") == 1  # not on read-backs
    assert "TS110E restoring min/max" in caplog.text


async def test_live_read_equal_to_wanted_does_nothing(level):
    store = {MIN_RAW: 250, MAX_RAW: 500}
    read, write = _device(store)
    write_mock = mock.AsyncMock(side_effect=write)
    with (
        mock.patch.object(level, "_read_attributes", mock.AsyncMock(side_effect=read)),
        mock.patch.object(level, "_write_attributes", write_mock),
    ):
        await level.write_attributes({"max_brightness": 50, "min_brightness": 25})
        write_mock.reset_mock()
        await level._read_live([MIN_RAW, MAX_RAW])
    write_mock.assert_not_awaited()


async def test_off_schedules_a_min_max_check(monkeypatch):
    import asyncio

    monkeypatch.setattr(ts110e, "_CHECKS", True)
    monkeypatch.setattr(ts110e, "_CHECK_AFTER_OFF", 0)
    device = _resolve()
    on_off = device.endpoints[1].on_off
    with (
        mock.patch.object(OnOff, "command", mock.AsyncMock(return_value=None)),
        mock.patch.object(on_off, "request_min_max", mock.AsyncMock()) as rq,
    ):
        await on_off.off()
        await on_off._check_task
    rq.assert_awaited_once()


async def test_burst_of_offs_ends_in_one_check(monkeypatch):
    import asyncio

    monkeypatch.setattr(ts110e, "_CHECKS", True)
    monkeypatch.setattr(ts110e, "_CHECK_AFTER_OFF", 0.05)
    device = _resolve()
    on_off = device.endpoints[1].on_off
    with (
        mock.patch.object(OnOff, "command", mock.AsyncMock(return_value=None)),
        mock.patch.object(on_off, "request_min_max", mock.AsyncMock()) as rq,
    ):
        await on_off.off()
        await on_off.off()
        await on_off.off()
        await on_off._check_task
    rq.assert_awaited_once()


async def test_on_does_not_schedule_a_check(monkeypatch):
    monkeypatch.setattr(ts110e, "_CHECKS", True)
    device = _resolve()
    on_off = device.endpoints[1].on_off
    with mock.patch.object(OnOff, "command", mock.AsyncMock(return_value=None)):
        await on_off.on()
    assert on_off._check_task is None


async def test_periodic_refresh_checks_at_most_every_gap(monkeypatch):
    import asyncio

    monkeypatch.setattr(ts110e, "_CHECKS", True)
    device = _resolve()
    on_off = device.endpoints[1].on_off
    on_off._update_attribute(OnOff.AttributeDefs.on_off.id, False)
    with mock.patch.object(on_off, "request_min_max", mock.AsyncMock()) as rq, mock.patch.object(
        ts110e.asyncio, "sleep", mock.AsyncMock()
    ):
        await on_off.read_attributes(["on_off"])
        await on_off._check_task
        await on_off.read_attributes(["on_off"])  # within the gap: no new check
        assert on_off._check_task.done()
        on_off._last_check -= ts110e._CHECK_MIN_GAP
        await on_off.read_attributes(["on_off"])
        await on_off._check_task
    assert rq.await_count == 2


async def test_read_answer_without_dimming_restores_blind(caplog):
    import asyncio

    device = _resolve({2: False}, wanted={2: [990, 1000]})
    on_off = device.endpoints[2].on_off
    sent = []

    async def fake_raw(self, attributes, manufacturer_code=None, **kwargs):
        sent.append((attributes[0].attrid, int(attributes[0].value.value)))

    with (
        mock.patch.object(LevelControl, "write_attributes_raw", fake_raw),
        mock.patch.object(ts110e, "_RESTORE_STEP", 0),
        mock.patch.object(ts110e.CustomZigpyDevice, "packet_received"),
    ):
        device.packet_received(
            _level_packet(
                2, foundation.GeneralCommand.Read_Attributes_rsp, {MIN_RAW: 760, MAX_RAW: 770}
            )
        )
        await on_off._blind_task
        # an echo while/after restoring within the cooldown does not restart it
        task = on_off._blind_task
        device.packet_received(
            _level_packet(
                2, foundation.GeneralCommand.Read_Attributes_rsp, {MIN_RAW: 760, MAX_RAW: 770}
            )
        )
        assert on_off._blind_task is task
    assert sent == [(MAX_RAW, 1000), (MIN_RAW, 990)]
    assert "TS110E min/max drift (read)" in caplog.text


async def test_restore_off_read_answer_only_logs(monkeypatch, caplog):
    monkeypatch.setattr(ts110e, "_RESTORE", False)
    device = _resolve({2: False}, wanted={2: [990, 1000]})
    on_off = device.endpoints[2].on_off
    with mock.patch.object(ts110e.CustomZigpyDevice, "packet_received"):
        device.packet_received(
            _level_packet(2, foundation.GeneralCommand.Read_Attributes_rsp, {MIN_RAW: 760})
        )
    assert on_off._blind_task is None
    assert "TS110E min/max drift (read)" in caplog.text
