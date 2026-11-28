"""Nova Digital MS-DM-1C-ZB - Zigbee in-wall dimmer module (Tuya TS0601).

Reports as TS0601 / _TZE28C1000000_huu3td85. Not covered by zha-quirks nor by
zigbee-herdsman-converters (2026-10). It is a stock Tuya in-wall dimmer, so
this reuses the zha-quirks Tuya dimmer clusters. Datapoints (same as the Nova
Digital Topazio TO-DM dimmer in zigbee2mqtt; a data query on the device
returned DPs 1, 2, 3, 4, 5, 6 and 14):
    DP 1  on/off                     DP 4  light type (0 led, 1 incandescent, 2 halogen)
    DP 2  brightness 0-1000          DP 6  countdown (s)
    DP 3  minimum brightness 10-1000 (exposed as 1-100 %)
    DP 5  maximum brightness 10-1000 (exposed as 1-100 %)
    DP 14 power-on behavior (0 off, 1 on, 2 previous)
The module's label shows L1/L2 and S1/S2, but it is sold as 1 channel; only
channel 1 is exposed. The wall switch on S1 drives the load locally and the
module reports the new state through DP 1/DP 2 (no separate input entity).

The "NM" (no manufacturer code) variants are used, as for other recent Tuya
dimmers whose firmware rejects frames carrying a manufacturer code.
"""

import asyncio
import time
from typing import Any, Final

from zigpy.profiles import zha
import zigpy.types as t
from zigpy.zcl.foundation import ZCLAttributeDef

from zhaquirks.builder import QuirkBuilder
from zhaquirks.tuya import TUYA_QUERY_DATA, TuyaCommand, TuyaDatapointData
from zhaquirks.tuya.mcu import (
    DPToAttributeMapping,
    TuyaClusterData,
    TuyaLevelControlManufCluster,
    TuyaOnOffNM,
)
from zhaquirks.tuya.ts0601_dimmer import TuyaInWallLevelControlNM


class LightType(t.enum8):
    """Connected load type (DP 4)."""

    LED = 0x00
    Incandescent = 0x01
    Halogen = 0x02


class PowerOnBehavior(t.enum8):
    """State after a power loss (DP 14)."""

    Off = 0x00
    On = 0x01
    Previous = 0x02


def _dp_to_pct(x):
    """Device 10-1000 (0.1 % steps) -> 1-100 %."""
    return max(1, min(100, round(x / 10)))


def _pct_to_dp(x):
    """1-100 % -> device 10-1000."""
    return max(10, min(1000, int(x) * 10))


# Periodic queries (Arthouse, 2026-11-28). The module sometimes hangs while idle (17/11,
# 25/11, 27/11: off for hours, no command before it, only a power cycle brings it back).
# Every QUERY_INTERVAL s the quirk (a) reads the Basic manufacturer name (Zigbee chip) and
# (b) sends a Tuya data query (0x03; the MCU answers by reporting all its datapoints).
# Goals: (1) keep the Zigbee chip and the MCU<->Zigbee link
# active, in case the hang comes from long idleness; (2) log the exact time the MCU stops
# answering ("MCU did not answer"), to investigate the hangs. State lives on the zigpy
# device object (custom-quirk modules can be imported twice, so no module/cluster state).
QUERY_INTERVAL = 300
QUERY_REPLY_WAIT = 20


async def _mcu_keepalive(cluster: "NovaDigitalDimmerManufCluster") -> None:
    """Query the MCU every QUERY_INTERVAL s and log when it stops answering."""
    dev = cluster.endpoint.device
    falhas = 0
    while True:
        await asyncio.sleep(QUERY_INTERVAL)
        # Stop if this device object is stale: ZHA rebuilds the device objects when it
        # restarts its controller, and the old object's loop must not keep running.
        try:
            atual = dev.application.devices.get(dev.ieee)
        except Exception:  # noqa: BLE001
            atual = None
        if atual is not dev:
            cluster.debug("Periodic queries stopped: stale device object")
            return
        # 1) Basic cluster read (manufacturer name, attr 4): answered by the Zigbee chip. This is
        #    the read that brought the module back on 17/11 (user asked for it, 28/11).
        try:
            basic = dev.endpoints[1].basic
            await basic.read_attributes(["manufacturer"], allow_cache=False)
            cluster.debug("Basic read answered")
        except Exception as exc:  # noqa: BLE001 - timeouts must not end the loop
            if "not running" in str(exc):  # controller of this object is gone: stale
                return
            cluster.warning("Basic read (manufacturer) not answered: %r", exc)
        # 2) Tuya data query: answered by the MCU (reports all datapoints).
        inicio = time.monotonic()
        try:
            await cluster.command(TUYA_QUERY_DATA, expect_reply=False)
        except Exception as exc:  # noqa: BLE001 - radio errors must not end the loop
            cluster.warning("MCU query not sent: %r", exc)
            continue
        await asyncio.sleep(QUERY_REPLY_WAIT)
        if getattr(dev, "_arthouse_mcu_last_report", 0.0) >= inicio:
            if falhas:
                cluster.warning("MCU answering again after %d missed queries", falhas)
            falhas = 0
            cluster.debug("MCU answered the periodic query")
        else:
            falhas += 1
            cluster.warning(
                "MCU did not answer the periodic query (%d in a row); the module may be hung",
                falhas,
            )


class NovaDigitalDimmerLevelControl(TuyaInWallLevelControlNM):
    """Level cluster carrying the dimmer settings (min/max brightness in %)."""

    class AttributeDefs(TuyaInWallLevelControlNM.AttributeDefs):
        """Attribute definitions."""

        bulb_type: Final = ZCLAttributeDef(
            id=0xEF02, type=LightType, is_manufacturer_specific=True
        )
        maximum_level: Final = ZCLAttributeDef(
            id=0xEF03, type=t.uint32_t, is_manufacturer_specific=True
        )
        power_on_behavior: Final = ZCLAttributeDef(
            id=0xEF04, type=PowerOnBehavior, is_manufacturer_specific=True
        )


class NovaDigitalDimmerManufCluster(TuyaLevelControlManufCluster):
    """Tuya MCU cluster with the Nova Digital dimmer settings datapoints.

    The firmware stores DP 3/DP 5 (min/max brightness) but does NOT apply them
    to DP 2 set over Zigbee: with max = 30 % a DP 2 of 988 was accepted and
    reported back as 988 (2026-10-11). So the quirk enforces them itself: the
    HA level range 1-254 is scaled into [min, max] when sending DP 2, and a
    reported DP 2 is scaled back (clamped) into 1-254.
    """

    dp_to_attribute = dict(TuyaLevelControlManufCluster.dp_to_attribute)
    dp_to_attribute.update(
        {
            # raw DP 2 value; scaling is done in from_cluster_data/_dp_2_level_update
            2: DPToAttributeMapping(
                NovaDigitalDimmerLevelControl.ep_attribute,
                "current_level",
            ),
            3: DPToAttributeMapping(
                NovaDigitalDimmerLevelControl.ep_attribute,
                "minimum_level",
                converter=_dp_to_pct,
                dp_converter=_pct_to_dp,
            ),
            4: DPToAttributeMapping(
                NovaDigitalDimmerLevelControl.ep_attribute,
                "bulb_type",
                converter=LightType,
            ),
            5: DPToAttributeMapping(
                NovaDigitalDimmerLevelControl.ep_attribute,
                "maximum_level",
                converter=_dp_to_pct,
                dp_converter=_pct_to_dp,
            ),
            14: DPToAttributeMapping(
                NovaDigitalDimmerLevelControl.ep_attribute,
                "power_on_behavior",
                converter=PowerOnBehavior,
            ),
        }
    )
    data_point_handlers = dict(TuyaLevelControlManufCluster.data_point_handlers)
    data_point_handlers.update(
        {2: "_dp_2_level_update", 5: "_dp_2_attr_update", 14: "_dp_2_attr_update"}
    )

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Start the periodic MCU query once per device."""
        super().__init__(*args, **kwargs)
        dev = self.endpoint.device
        tarefa = getattr(dev, "_arthouse_mcu_keepalive", None)
        if tarefa is not None and not tarefa.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # built outside an event loop (tests, tooling)
            return
        dev._arthouse_mcu_keepalive = loop.create_task(_mcu_keepalive(self))

    def handle_get_data(self, command: TuyaCommand) -> Any:
        """Note the time of every MCU report (used by the periodic query)."""
        self.endpoint.device._arthouse_mcu_last_report = time.monotonic()
        return super().handle_get_data(command)

    def handle_set_data_response(self, command: TuyaCommand) -> Any:
        """Note the time of every set_data response."""
        self.endpoint.device._arthouse_mcu_last_report = time.monotonic()
        return super().handle_set_data_response(command)

    def handle_active_status_report(self, command: TuyaCommand) -> Any:
        """Note the time of every active status report."""
        self.endpoint.device._arthouse_mcu_last_report = time.monotonic()
        return super().handle_active_status_report(command)

    def _dp_range(self) -> tuple[int, int]:
        """Current [min, max] brightness in device units (10-1000)."""
        level = self.endpoint.level
        lo = _pct_to_dp(level.get("minimum_level") or 1)
        hi = _pct_to_dp(level.get("maximum_level") or 100)
        return lo, max(lo, hi)

    def _level_to_dp(self, value: int) -> int:
        """HA level 1-254 -> device brightness within [min, max]."""
        lo, hi = self._dp_range()
        value = max(1, min(254, int(value)))
        return lo + round((value - 1) * (hi - lo) / 253)

    def _dp_to_level(self, value: int) -> int:
        """Device brightness -> HA level 1-254 (clamped to [min, max])."""
        lo, hi = self._dp_range()
        if hi == lo:
            return 254
        value = max(lo, min(hi, int(value)))
        return 1 + round((value - lo) * 253 / (hi - lo))

    def from_cluster_data(self, data: TuyaClusterData) -> list[TuyaCommand]:
        """Scale outgoing level into the configured brightness range."""
        if data.cluster_attr == "current_level":
            data = data.replace(attr_value=self._level_to_dp(data.attr_value))
        return super().from_cluster_data(data)

    def _dp_2_level_update(self, datapoint: TuyaDatapointData) -> None:
        """Scale a reported DP 2 back into the HA level range."""
        level = self._dp_to_level(datapoint.data.payload)
        self.debug("DP 2 = %s -> current_level %s", datapoint.data.payload, level)
        self.endpoint.level.update_attribute("current_level", level)


(
    QuirkBuilder("_TZE28C1000000_huu3td85", "TS0601")
    .friendly_name(model="MS-DM-1C-ZB", manufacturer="Nova Digital")
    # expose EP 1 as a dimmable light (the device announces itself as a smart plug)
    .replaces_endpoint(1, profile_id=zha.PROFILE_ID, device_type=zha.DeviceType.DIMMABLE_LIGHT)
    .replaces(NovaDigitalDimmerManufCluster)
    .adds(TuyaOnOffNM)
    .adds(NovaDigitalDimmerLevelControl)
    .number(
        "minimum_level",
        NovaDigitalDimmerLevelControl.cluster_id,
        min_value=1,
        max_value=100,
        step=1,
        unit="%",
        mode="box",
        translation_key="minimum_brightness",
        fallback_name="Minimum brightness",
    )
    .number(
        "maximum_level",
        NovaDigitalDimmerLevelControl.cluster_id,
        min_value=1,
        max_value=100,
        step=1,
        unit="%",
        mode="box",
        translation_key="maximum_brightness",
        fallback_name="Maximum brightness",
    )
    .enum(
        "bulb_type",
        LightType,
        NovaDigitalDimmerLevelControl.cluster_id,
        translation_key="light_type",
        fallback_name="Light type",
    )
    .enum(
        "power_on_behavior",
        PowerOnBehavior,
        NovaDigitalDimmerLevelControl.cluster_id,
        translation_key="power_on_behavior",
        fallback_name="Power on behavior",
    )
    .add_to_registry()
)
