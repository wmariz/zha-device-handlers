"""Tuya ZY-M100-24GV3 24 GHz mmWave presence sensor (TS0601 _TZE204_gkfbdvyx).

Overrides the built-in zhaquirks.tuya.tuya_motion quirk for this device
(custom quirks register later and win in zha's DeviceRegistry). Compared to
the built-in one, following zigbee2mqtt's "ZY-M100-24GV3" definition:
  - DP 9 target distance is in decimetres (z2m divideBy10); the built-in
    quirk divides by 100, showing a distance 10x too small.
  - DP 1 is none/presence/move; besides occupancy, expose it as a state sensor.
  - DP 3/4 min/max range: 0-6 m / 0.5-9 m (z2m: 0.5 m steps for this
    manufacturer, but the device accepts any cm value: 2.2/2.4 m tested
    2026-11-18, so the entities use 0.1 m steps).
  - DP 2/102 sensitivities are 1-10.
  - DP 104 is sent after every DP 1 change (seen: 0 vacant, 1 occupied, 7)
    and is mapped by neither z2m nor zha; exposed raw as a diagnostic sensor.
Attribute names match the built-in quirk so existing entities are kept.

Settings memory (2026-11-18): the firmware does not reliably persist the
config DPs. After a power cycle, and sometimes even without one, it reports an
older value (e.g. range 2.0 m written, 2.5 m reported after power-up;
presence sensitivity 9 written, 7 reported at night). The MCU cluster below
keeps the last value written from HA as a "desired" attribute (persisted in
the zigpy database with the attribute cache). When the device reports a
different value, the report is dropped and the desired value is written back.
At most MAX_RETRIES rewrites per attribute in RETRY_WINDOW seconds; after
that the device value is accepted so a real mismatch stays visible.

Presence watchdog (2026-11-30): the device reports DP 1 only when it changes, so
a lost "none" report leaves HA showing presence until the next change (kitchen
radar, 30/11: "move" from 00:59:55 to 09:26:53 with nobody there). While DP 1 is
presence or move, the MCU cluster sends a Tuya data query (0x03) after a random
60-120 s, and again after each further random interval while it stays occupied.
The device answers with its current DPs, so a lost "none" is corrected within
~2 min. Real presence simply gets confirmed. The random interval keeps several
radars from querying at the same time.
"""

import asyncio
import random
import time

import zigpy.types as t
from zigpy.typing import UNDEFINED
from zigpy.zcl import foundation
from zigpy.zcl.clusters.measurement import OccupancySensing

from zhaquirks.builder import (
    EntityPlatform,
    EntityType,
    SensorDeviceClass,
    SensorStateClass,
    UnitOfLength,
    UnitOfTime,
)
from zhaquirks.tuya import TUYA_CLUSTER_ID, TUYA_QUERY_DATA
from zhaquirks.tuya.builder import TuyaQuirkBuilder
from zhaquirks.tuya.mcu import DPToAttributeMapping, TuyaMCUCluster
from zhaquirks.tuya.tuya_motion import TuyaOccupancySensing


class PresenceState(t.enum8):
    """DP 1 presence state."""

    none = 0x00
    presence = 0x01
    move = 0x02


# Config DPs guarded by the settings memory: attribute name -> DP id.
GUARDED = {
    "move_sensitivity": 2,
    "detection_distance_min": 3,
    "detection_distance_max": 4,
    "distance_tracking": 101,
    "presence_sensitivity": 102,
    "presence_timeout": 105,
}
# "Desired" attribute ids: 0xEE00 + DP (the Tuya attributes use 0xEF00 + DP).
DESIRED = {name: (f"desired_{name}", 0xEE00 + dp) for name, dp in GUARDED.items()}
MAX_RETRIES = 3
RETRY_WINDOW = 120  # s
# Presence watchdog: random interval between data queries while occupied.
WATCHDOG_MIN = 60  # s
WATCHDOG_MAX = 120  # s


async def _presence_watchdog(cluster: "SettingsMemoryMCUCluster") -> None:
    """While DP 1 says presence/move, query the MCU every random 60-120 s."""
    dev = cluster.endpoint.device
    while True:
        await asyncio.sleep(random.uniform(WATCHDOG_MIN, WATCHDOG_MAX))
        # Stop if this device object is stale (ZHA rebuilt its device objects).
        try:
            atual = dev.application.devices.get(dev.ieee)
        except Exception:  # noqa: BLE001
            atual = None
        if atual is not dev:
            return
        state = cluster.get("presence_state")
        if state is None or int(state) == 0:
            return  # vacant: nothing to confirm
        try:
            await cluster.command(TUYA_QUERY_DATA, expect_reply=False)
            cluster.debug("Presence watchdog: data query sent (state %s)", state)
        except Exception as exc:  # noqa: BLE001 - radio errors must not end the loop
            if "not running" in str(exc):
                return
            cluster.warning("Presence watchdog: data query not sent: %r", exc)


class SettingsMemoryMCUCluster(TuyaMCUCluster):
    """Tuya MCU cluster that re-applies the last settings written from HA."""

    def _retries(self) -> dict:
        # Kept on the device object: custom quirk modules can be imported twice,
        # so module- or class-level state is not reliable.
        dev = self.endpoint.device
        if not hasattr(dev, "_radar_settings_retries"):
            dev._radar_settings_retries = {}
        return dev._radar_settings_retries

    async def write_attributes(self, attributes, manufacturer=UNDEFINED, **kwargs):
        """Remember every guarded setting written from HA as the desired value."""
        for attr, value in attributes.items():
            attr_def = self.find_attribute(attr)
            if attr_def.name in GUARDED:
                desired = int(attr_def.type(value))
                self._update_attribute(DESIRED[attr_def.name][1], desired)
                self._retries().pop(attr_def.name, None)
        return await super().write_attributes(
            attributes, manufacturer=manufacturer, **kwargs
        )

    def update_attribute(self, attr_name, value):
        """Device report: drop and rewrite a guarded value that differs from the desired one."""
        if attr_name == "presence_state" and value is not None and int(value) != 0:
            self._start_presence_watchdog()
        if attr_name in GUARDED and value is not None:
            desired_name = DESIRED[attr_name][0]
            desired = self.get(desired_name)
            if desired is None:
                # First report since this version: adopt the value HA already had
                # (the last one written/known), else the reported one.
                current = self.get(attr_name)
                desired = int(current if current is not None else value)
                self._update_attribute(DESIRED[attr_name][1], desired)
            if int(value) != int(desired):
                now = time.monotonic()
                hist = [x for x in self._retries().get(attr_name, []) if now - x < RETRY_WINDOW]
                if len(hist) < MAX_RETRIES:
                    hist.append(now)
                    self._retries()[attr_name] = hist
                    self.warning(
                        "%s reported %s but the desired value is %s: rewriting (try %d)",
                        attr_name, value, desired, len(hist),
                    )
                    asyncio.get_running_loop().create_task(
                        self._rewrite(attr_name, desired)
                    )
                    return None
                self.warning(
                    "%s still reports %s instead of %s after %d rewrites: accepting the device value",
                    attr_name, value, desired, MAX_RETRIES,
                )
        return super().update_attribute(attr_name, value)

    def _start_presence_watchdog(self) -> None:
        """Start the presence watchdog for this device if it is not running."""
        dev = self.endpoint.device
        tarefa = getattr(dev, "_radar_presence_watchdog", None)
        if tarefa is not None and not tarefa.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # built outside an event loop (tests, tooling)
            return
        dev._radar_presence_watchdog = loop.create_task(_presence_watchdog(self))

    async def _rewrite(self, attr_name, desired):
        try:
            await TuyaMCUCluster.write_attributes(self, {attr_name: desired})
        except Exception as exc:  # noqa: BLE001
            self.warning("rewrite of %s failed: %s", attr_name, exc)


builder = (
    TuyaQuirkBuilder("_TZE204_gkfbdvyx", "TS0601")
    .applies_to("_TZE200_gkfbdvyx", "TS0601")
    .adds(TuyaOccupancySensing)
    .tuya_attribute(
        dp_id=1,
        attribute_name="presence_state",
        type=PresenceState,
        access=foundation.ZCLAttributeAccess.Read
        | foundation.ZCLAttributeAccess.Report,
    )
    .tuya_dp_multi(
        dp_id=1,
        attribute_mapping=[
            DPToAttributeMapping(
                TuyaOccupancySensing.ep_attribute,
                OccupancySensing.AttributeDefs.occupancy.name,
                converter=lambda x: x in (1, 2),
            ),
            DPToAttributeMapping(
                TuyaMCUCluster.ep_attribute,
                "presence_state",
                converter=lambda x: PresenceState(x) if x in (0, 1, 2) else PresenceState.none,
            ),
        ],
    )
    .enum(
        "presence_state",
        PresenceState,
        TUYA_CLUSTER_ID,
        entity_platform=EntityPlatform.SENSOR,
        entity_type=EntityType.STANDARD,
        translation_key="presence_state",
        fallback_name="Presence state",
    )
    .tuya_number(
        dp_id=2,
        attribute_name="move_sensitivity",
        type=t.uint16_t,
        min_value=1,
        max_value=10,
        step=1,
        translation_key="move_sensitivity",
        fallback_name="Motion sensitivity",
    )
    .tuya_number(
        dp_id=3,
        attribute_name="detection_distance_min",
        type=t.uint16_t,
        device_class=SensorDeviceClass.DISTANCE,
        unit=UnitOfLength.METERS,
        min_value=0,
        max_value=6,
        step=0.1,
        multiplier=0.01,
        translation_key="detection_distance_min",
        fallback_name="Minimum range",
    )
    .tuya_number(
        dp_id=4,
        attribute_name="detection_distance_max",
        type=t.uint16_t,
        device_class=SensorDeviceClass.DISTANCE,
        unit=UnitOfLength.METERS,
        min_value=0.5,
        max_value=9.0,
        step=0.1,
        multiplier=0.01,
        translation_key="detection_distance_max",
        fallback_name="Maximum range",
    )
    .tuya_sensor(
        dp_id=9,
        attribute_name="distance",
        type=t.uint16_t,
        divisor=10,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.DISTANCE,
        unit=UnitOfLength.METERS,
        entity_type=EntityType.STANDARD,
        translation_key="distance",
        fallback_name="Target distance",
    )
    .tuya_switch(
        dp_id=101,
        attribute_name="distance_tracking",
        entity_type=EntityType.CONFIG,
        translation_key="distance_tracking",
        fallback_name="Distance tracking",
    )
    .tuya_number(
        dp_id=102,
        attribute_name="presence_sensitivity",
        type=t.uint16_t,
        min_value=1,
        max_value=10,
        step=1,
        translation_key="presence_sensitivity",
        fallback_name="Presence sensitivity",
    )
    .tuya_illuminance(dp_id=103)
    .tuya_sensor(
        dp_id=104,
        attribute_name="dp104_state",
        type=t.uint8_t,
        converter=int,  # arrives as a Tuya enum8
        entity_type=EntityType.DIAGNOSTIC,
        translation_key="dp104_state",
        fallback_name="DP 104 (unknown)",
    )
    .tuya_number(
        dp_id=105,
        attribute_name="presence_timeout",
        type=t.uint16_t,
        device_class=SensorDeviceClass.DURATION,
        unit=UnitOfTime.SECONDS,
        min_value=1,
        max_value=15000,
        step=1,
        translation_key="fading_time",
        fallback_name="Fading time",
    )
    .skip_configuration()
)
for _name, (_desired_name, _attr_id) in DESIRED.items():
    builder.new_attributes.add(
        foundation.ZCLAttributeDef(
            id=_attr_id,
            type=t.uint16_t,
            access=foundation.ZCLAttributeAccess.NONE,
            is_manufacturer_specific=True,
            name=_desired_name,
        )
    )
builder.add_to_registry(replacement_cluster=SettingsMemoryMCUCluster)
