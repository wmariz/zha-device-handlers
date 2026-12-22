"""Tests for the custom SNZB-02P offset quirk (custom_zha_quirks)."""

import importlib.util
from pathlib import Path
from unittest import mock

import pytest
import zigpy.device
import zigpy.types as t
from zigpy.zcl.clusters.measurement import RelativeHumidity, TemperatureMeasurement

DEVICE_REGISTRY = pytest.importorskip("zha.quirks").DEVICE_REGISTRY

_PATH = (
    Path(__file__).parent.parent / "custom_zha_quirks" / "sonoff_snzb02p_calibrado.py"
)
_spec = importlib.util.spec_from_file_location("custom_snzb02p", _PATH)
quirk = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(quirk)  # registers the quirk

SUITE = "cc:36:bb:ff:fe:00:cd:0b"
OTHER = "e0:72:91:ff:fe:58:3b:70"


def _endpoint(ieee):
    device = zigpy.device.Device(mock.MagicMock(), t.EUI64.convert(ieee), 0x1234)
    device.manufacturer = "eWeLink"
    device.model = "SNZB-02P"
    ep = device.add_endpoint(1)
    ep.profile_id = 0x0104
    ep.device_type = 0x0302
    ep.add_input_cluster(TemperatureMeasurement.cluster_id)
    ep.add_input_cluster(RelativeHumidity.cluster_id)
    return DEVICE_REGISTRY.resolve(device).endpoints[1]


def _humidity(ieee):
    cluster = _endpoint(ieee).humidity
    assert isinstance(cluster, quirk.CalibratedRelativeHumidity)
    return cluster


@pytest.mark.parametrize(
    ("ieee", "raw", "shown"),
    [
        (SUITE, 6540, 6310),
        (OTHER, 6540, 6540),
        (SUITE, 100, 0),  # clamped
        (SUITE, 0xFFFF, 0xFFFF),  # invalid marker untouched
    ],
)
def test_report(ieee, raw, shown):
    """Reports get the per-sensor offset."""
    cluster = _humidity(ieee)
    cluster.update_attribute(0x0000, t.uint16_t(raw))
    assert cluster.get("measured_value") == shown


async def test_change_offset():
    """A new offset is kept locally and applied to the current value once."""
    cluster = _humidity(SUITE)
    cluster.update_attribute(0x0000, t.uint16_t(6540))
    cluster.request = mock.AsyncMock()
    await cluster.write_attributes({"humidity_offset": -99})  # -1.0 truncated by ZHA
    assert cluster.get("humidity_offset") == -100
    assert cluster.get("measured_value") == 6440
    cluster.update_attribute(0x0000, t.uint16_t(6000))
    assert cluster.get("measured_value") == 5900
    success, _ = await cluster.read_attributes(["humidity_offset"])
    assert success["humidity_offset"] == -100
    cluster.request.assert_not_called()


async def test_temperature_offset():
    """Temperature starts unchanged, takes negatives and keeps its own offset."""
    ep = _endpoint(SUITE)
    cluster = ep.temperature
    assert isinstance(cluster, quirk.CalibratedTemperature)
    cluster.request = mock.AsyncMock()
    cluster.update_attribute(0x0000, t.int16s(2490))
    assert cluster.get("measured_value") == 2490
    await cluster.write_attributes({"temperature_offset": -30})
    assert cluster.get("measured_value") == 2460
    cluster.update_attribute(0x0000, t.int16s(10))
    assert cluster.get("measured_value") == -20
    cluster.update_attribute(0x0000, t.int16s(-0x8000))
    assert cluster.get("measured_value") == -0x8000
    assert ep.humidity.get("humidity_offset") == -230
    cluster.request.assert_not_called()
