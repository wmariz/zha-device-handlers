"""Tests for the custom Tuya/JWCOM TS0052 dimmer quirk (custom_zha_quirks)."""

import importlib.util
from pathlib import Path
from unittest import mock

import zigpy.device
import zigpy.types as t
from zigpy.zcl.clusters.general import LevelControl, OnOff

_PATH = Path(__file__).parent.parent / "custom_zha_quirks" / "tuya_ts0052_dimmer.py"
_spec = importlib.util.spec_from_file_location("custom_tuya_ts0052_dimmer", _PATH)
ts0052 = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ts0052)  # registers the quirk


def _device():
    from zha.quirks import DEVICE_REGISTRY

    app = mock.MagicMock()
    dev = zigpy.device.Device(app, t.EUI64.convert("a4:c1:38:00:00:00:00:52"), 0x1252)
    dev.manufacturer = "_TZ3000_mr2qqt8j"
    dev.model = "TS0052"
    ep = dev.add_endpoint(1)
    ep.profile_id = 0x0104
    ep.device_type = 0x0101
    ep.add_input_cluster(OnOff.cluster_id)
    ep.add_input_cluster(LevelControl.cluster_id)
    return DEVICE_REGISTRY.resolve(dev)


async def test_off_with_transition_sends_plain_off():
    dev = _device()
    level = dev.endpoints[1].level
    assert isinstance(level, ts0052.TS0052LevelControl)
    on_off = dev.endpoints[1].on_off
    with mock.patch.object(on_off, "off", mock.AsyncMock()) as off, mock.patch.object(
        LevelControl, "command", mock.AsyncMock()
    ) as lvl_cmd:
        await level.move_to_level_with_on_off(level=0, transition_time=30)
    off.assert_awaited_once()
    lvl_cmd.assert_not_awaited()


async def test_on_with_level_still_scaled():
    dev = _device()
    level = dev.endpoints[1].level
    level._update_attribute(0x0002, 2)
    level._update_attribute(0x0003, 102)
    on_off = dev.endpoints[1].on_off
    with mock.patch.object(on_off, "off", mock.AsyncMock()) as off, mock.patch(
        "zigpy.quirks.CustomCluster.command", mock.AsyncMock()
    ) as sup:
        await level.move_to_level_with_on_off(level=254, transition_time=0)
    off.assert_not_awaited()
    assert sup.await_args.kwargs.get("level", sup.await_args.args[1] if len(sup.await_args.args) > 1 else None) == 102
