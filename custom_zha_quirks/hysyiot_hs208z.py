"""HYSYIOT HS208Z — PIR + 24 GHz radar presence sensor, battery (Tuya MCU).

Copy this file to the root of the ZHA custom quirks folder
(custom_quirks_path, e.g. /config/custom_zha_quirks/) and restart Home
Assistant.

Without a quirk ZHA only uses the standard clusters (IAS zone = presence,
illuminance, temperature, humidity, battery) and ignores the Tuya MCU
cluster 0xEF00, so none of the settings show up. This quirk keeps those
standard entities as they are and adds the settings from the Tuya
datapoints.

Datapoints from zigbee-herdsman-converters (src/devices/tuya.ts, HS208Z,
fingerprint TS0202/_TZD200_sjjp9bti, zigbeeModel "HS208Z"):
    3   battery_state          enum low/middle/high
    9   pir_sensitivity        enum low/middle/high
    12  pir_delay              s, 30-120
    101 light_sensor_time      1-60 (illuminance sample time)
    102 vibration              bool
    103 detection_distance     cm, 1-500 (radar)
    104 static_sensitivity     1-10
    105 motion_state           enum none/move/micro-move/static
    106 temperature_calibration  /10, -4.0..4.0 C
    107 indicator              LED on/off
    108 humidity_calibration   -10..10 %
    112 vibration_sensitivity  1-100
    113 vibration_delay        s, 1-1440
    122 motion_detection_mode  enum pir_and_radar/pir_or_radar/only_radar
    123 detection_sensitivity  1-10 (radar motion)
Not mapped (already provided by standard clusters): 1 occupancy (IAS),
11 illuminance (0x0400; firmware sends plain lux, re-encoded by HS208ZIlluminance), 110 temperature (0x0402), 111 humidity (0x0405),
4 battery (0x0001); 109 temperature unit (not needed).

The device is battery powered: settings written from HA reach it the next
time it wakes up (it wakes on detections and periodically).
"""

import asyncio
import logging
import math
import time

import zigpy.types as t
from zigpy.zcl import foundation

from zigpy.quirks import CustomCluster
from zigpy.zcl.clusters.measurement import IlluminanceMeasurement

from zhaquirks.builder import UnitOfLength, UnitOfTime
from zhaquirks.tuya import TUYA_QUERY_DATA
from zhaquirks.tuya.builder import TuyaQuirkBuilder
from zhaquirks.tuya.mcu import TuyaMCUCluster
from zha.application import EntityPlatform, EntityType
from zha.application.platforms.binary_sensor.device_class import BinarySensorDeviceClass

_LOGGER = logging.getLogger(__name__)


class HS208ZLevel(t.enum8):
    """Battery state / PIR sensitivity."""

    Baixo = 0x00
    Medio = 0x01
    Alto = 0x02


class HS208ZMotionState(t.enum8):
    """Radar motion state detail."""

    Nenhum = 0x00
    Movimento = 0x01
    Micromovimento = 0x02
    Parado = 0x03


class HS208ZDetectionMode(t.enum8):
    """Motion detection mode."""

    PIR_e_radar = 0x00
    PIR_ou_radar = 0x01
    So_radar = 0x02


# Set True to log (WARNING) datapoints this quirk does not know. Off since
# 2026-11-21: a day of logging on both sensors found none.
LOG_UNKNOWN_DPS = False

# Datapoints mapped here or already covered by standard clusters (see the
# module docstring); anything else is logged as unknown.
_KNOWN_DPS = {1, 3, 4, 9, 11, 12, 101, 102, 103, 104, 105, 106, 107, 108, 109, 110, 111, 112, 113, 122, 123}


_ZERO_GAP = 2.0  # s; see HS208ZIlluminance._update_attribute


class HS208ZIlluminance(CustomCluster, IlluminanceMeasurement):
    """Illuminance: the firmware sends plain lux in measured_value.

    The ZCL attribute should be 10000*log10(lux)+1; ZHA converts it back to lux,
    so the raw lux showed up as ~1-2 lx in daylight (14/12/2026: raw 2965 at
    16h in the shade of the balcony = 2965 lx, not 2 lx). Re-encode it here.
    """

    def _update_attribute(self, attrid, value):
        if attrid == IlluminanceMeasurement.AttributeDefs.measured_value.id and value is not None:
            # 16/12/2026: the firmware sometimes sends a second report with 0
            # ~15 ms after a real value (logged frames: 2957 tsn 159, then 0 tsn
            # 160), and the 0 then sticks until the next report 30 min later.
            # Drop a 0 that arrives within _ZERO_GAP s of a non-zero reading; a
            # real dark reading arrives alone and still passes. State lives on
            # the device object (quirk modules can be imported twice).
            dev = self.endpoint.device
            now = time.monotonic()
            try:
                raw = float(value)
            except (TypeError, ValueError):
                raw = None
            if raw is not None and raw <= 0:
                last = getattr(dev, "_hs208z_last_lux_ts", None)
                if last is not None and now - last < _ZERO_GAP:
                    _LOGGER.info("HS208Z %s: ignored spurious 0 lux %.3f s after a real reading",
                                 dev.ieee, now - last)
                    return
            elif raw is not None:
                dev._hs208z_last_lux_ts = now
            try:
                lux = float(value)
                value = 0 if lux <= 0 else min(0xFFFE, int(round(10000 * math.log10(lux) + 1)))
            except (TypeError, ValueError):
                pass
        super()._update_attribute(attrid, value)


class HS208ZMCUCluster(TuyaMCUCluster):
    """Tuya MCU cluster that asks the device for all datapoints once per HA
    session, so the settings are not 'unknown' until each one changes."""

    def handle_cluster_request(self, hdr, args, *, dst_addressing=None):
        if LOG_UNKNOWN_DPS:
            self._log_unknown_datapoints(args)
        super().handle_cluster_request(hdr, args, dst_addressing=dst_addressing)
        device = self.endpoint.device
        if not getattr(device, "_hs208z_queried", False):
            device._hs208z_queried = True
            asyncio.get_running_loop().create_task(self._query_all_datapoints())

    def _log_unknown_datapoints(self, args) -> None:
        """Log (WARNING) every datapoint id not mapped by this quirk, to find
        settings z2m does not know (e.g. a radar hold time)."""
        try:
            cmd = args[0] if isinstance(args, (list, tuple)) and args else args
            for dp in getattr(cmd, "datapoints", None) or []:
                if dp.dp in _KNOWN_DPS:
                    continue
                _LOGGER.warning(
                    "HS208Z %s: unknown datapoint %s type %s value %r",
                    self.endpoint.device.ieee, dp.dp, dp.data.dp_type, dp.data.payload,
                )
        except Exception:
            _LOGGER.debug("HS208Z: could not inspect datapoints", exc_info=True)

    async def _query_all_datapoints(self) -> None:
        try:
            await self.command(TUYA_QUERY_DATA, expect_reply=False)
        except Exception:
            self.endpoint.device._hs208z_queried = False  # retry on next message
            _LOGGER.warning("HS208Z %s: data query failed", self.endpoint.device.ieee, exc_info=True)


(
    TuyaQuirkBuilder("HYSYIOT", "HS208Z")
    .tuya_enum(
        dp_id=122,
        attribute_name="motion_detection_mode",
        enum_class=HS208ZDetectionMode,
        translation_key="hs208z_motion_detection_mode",
        fallback_name="Modo de detecção",
    )
    .tuya_enum(
        dp_id=9,
        attribute_name="pir_sensitivity",
        enum_class=HS208ZLevel,
        translation_key="hs208z_pir_sensitivity",
        fallback_name="Sensibilidade do PIR",
    )
    .tuya_number(
        dp_id=12,
        type=t.uint16_t,
        attribute_name="pir_delay",
        unit=UnitOfTime.SECONDS,
        # z2m says 30-120; opened to 5 on 2026-11-21 to test if the device
        # accepts shorter times (user test with 15 s).
        min_value=5,
        max_value=120,
        step=1,
        translation_key="hs208z_pir_delay",
        fallback_name="Tempo do PIR",
    )
    .tuya_number(
        dp_id=103,
        type=t.uint16_t,
        attribute_name="detection_distance",
        unit=UnitOfLength.CENTIMETERS,
        min_value=1,
        max_value=500,
        step=10,
        translation_key="hs208z_detection_distance",
        fallback_name="Alcance do radar",
    )
    .tuya_number(
        dp_id=123,
        type=t.uint16_t,
        attribute_name="detection_sensitivity",
        min_value=1,
        max_value=10,
        step=1,
        translation_key="hs208z_detection_sensitivity",
        fallback_name="Sensibilidade de movimento do radar",
    )
    .tuya_number(
        dp_id=104,
        type=t.uint16_t,
        attribute_name="static_sensitivity",
        min_value=1,
        max_value=10,
        step=1,
        translation_key="hs208z_static_sensitivity",
        fallback_name="Sensibilidade de presença parada",
    )
    .tuya_number(
        dp_id=101,
        type=t.uint16_t,
        attribute_name="light_sensor_time",
        min_value=1,
        max_value=60,
        step=1,
        translation_key="hs208z_light_sensor_time",
        fallback_name="Intervalo da luminosidade",
    )
    .tuya_switch(
        dp_id=107,
        attribute_name="indicator",
        translation_key="hs208z_indicator",
        fallback_name="LED indicador",
    )
    .tuya_number(
        dp_id=106,
        type=t.int16s,
        attribute_name="temperature_calibration",
        min_value=-4,
        max_value=4,
        step=0.5,
        multiplier=0.1,
        unit="°C",
        translation_key="hs208z_temperature_calibration",
        fallback_name="Calibração da temperatura",
    )
    .tuya_number(
        dp_id=108,
        type=t.int16s,
        attribute_name="humidity_calibration",
        min_value=-10,
        max_value=10,
        step=1,
        unit="%",
        translation_key="hs208z_humidity_calibration",
        fallback_name="Calibração da umidade",
    )
    .tuya_number(
        dp_id=112,
        type=t.uint16_t,
        attribute_name="vibration_sensitivity",
        min_value=1,
        max_value=100,
        step=1,
        translation_key="hs208z_vibration_sensitivity",
        fallback_name="Sensibilidade de vibração",
    )
    .tuya_number(
        dp_id=113,
        type=t.uint16_t,
        attribute_name="vibration_delay",
        unit=UnitOfTime.SECONDS,
        min_value=1,
        max_value=1440,
        step=1,
        translation_key="hs208z_vibration_delay",
        fallback_name="Tempo da vibração",
    )
    .tuya_binary_sensor(
        dp_id=102,
        attribute_name="vibration",
        device_class=BinarySensorDeviceClass.VIBRATION,
        entity_type=EntityType.STANDARD,
        translation_key="hs208z_vibration",
        fallback_name="Vibração",
    )
    .tuya_enum(
        dp_id=105,
        attribute_name="motion_state",
        enum_class=HS208ZMotionState,
        access=foundation.ZCLAttributeAccess.Read,
        entity_platform=EntityPlatform.SENSOR,
        entity_type=EntityType.STANDARD,
        translation_key="hs208z_motion_state",
        fallback_name="Estado do radar",
    )
    .tuya_enum(
        dp_id=3,
        attribute_name="battery_state",
        enum_class=HS208ZLevel,
        access=foundation.ZCLAttributeAccess.Read,
        entity_platform=EntityPlatform.SENSOR,
        entity_type=EntityType.DIAGNOSTIC,
        translation_key="hs208z_battery_state",
        fallback_name="Nível da bateria",
    )
    .replaces(HS208ZIlluminance)
    .add_to_registry(replacement_cluster=HS208ZMCUCluster)
)
