"""Tuya PJ-1203A - Zigbee bidirectional dual-clamp energy meter (TS0601).

Reports as TS0601 / _TZE28C1000000_81yrt3lo (same new Tuya module family as the
Nova Digital MS-DM-1C-ZB). Not covered by zha-quirks 2.5.1 (HA 2026.12) - open
request zigpy/zha-device-handlers#5505. Datapoints from zigbee-herdsman-converters
(PJ-1203A, fingerprints _TZE204_/_TZE284_/_TZE28C1000000_81yrt3lo):

    DP 101 power A (W x10, unsigned)     DP 105 power B (W x10, unsigned)
    DP 113 current A (mA)                DP 114 current B (mA)
    DP 110 power factor A (%)            DP 121 power factor B (%)
    DP 102 energy flow A (0 in, 1 out)   DP 104 energy flow B (0 in, 1 out)
    DP 106 energy A forward (kWh x100)   DP 108 energy B forward (kWh x100)
    DP 107 energy A reverse (kWh x100)   DP 109 energy B reverse (kWh x100)
    DP 112 voltage (V x10)               DP 111 frequency (Hz x100)
    DP 129 update interval (s, 3-60)     DP 115 power A+B (broken; ignored)

A reading sequence (flow, voltage, current, power, PF, frequency per channel)
arrives every "update interval" seconds; energy totals every few minutes. With
no current on a channel the flow DP is not sent and power/current read 0.

Arthouse: one meter per phase - clamp A on the main input of that phase, clamp
B on the air conditioner conductor of the same phase. No generation in the
house, so power is exposed unsigned and the flow DP as a diagnostic sensor
(it shows "Saindo" if a clamp is mounted backwards).
"""

from zigpy.quirks.v2 import EntityType
from zigpy.quirks.v2.homeassistant import (
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfFrequency,
    UnitOfPower,
    UnitOfTime,
    PERCENTAGE,
)
from zigpy.quirks.v2.homeassistant.sensor import SensorDeviceClass, SensorStateClass
from zigpy.quirks.v2 import EntityPlatform
import zigpy.types as t

from zhaquirks.tuya.builder import TuyaQuirkBuilder


class EnergyFlow(t.enum8):
    """Direction of the energy through a clamp (DP 102/104)."""

    Entrando = 0x00
    Saindo = 0x01


builder = (
    TuyaQuirkBuilder("_TZE28C1000000_81yrt3lo", "TS0601")
    .applies_to("_TZE284_81yrt3lo", "TS0601")
    .applies_to("_TZE204_81yrt3lo", "TS0601")
    .friendly_name(model="PJ-1203A", manufacturer="Tuya")
)

for canal, dp_pot, dp_cor, dp_fp, dp_fluxo, dp_ent, dp_sai in (
    ("A", 101, 113, 110, 102, 106, 107),
    ("B", 105, 114, 121, 104, 108, 109),
):
    c = canal.lower()
    builder = (
        builder.tuya_sensor(
            dp_id=dp_pot,
            attribute_name=f"power_{c}",
            type=t.uint32_t,
            divisor=10,
            device_class=SensorDeviceClass.POWER,
            state_class=SensorStateClass.MEASUREMENT,
            unit=UnitOfPower.WATT,
            translation_key=f"power_{c}",
            fallback_name=f"Potência {canal}",
        )
        .tuya_sensor(
            dp_id=dp_cor,
            attribute_name=f"current_{c}",
            type=t.uint32_t,
            divisor=1000,
            device_class=SensorDeviceClass.CURRENT,
            state_class=SensorStateClass.MEASUREMENT,
            unit=UnitOfElectricCurrent.AMPERE,
            translation_key=f"current_{c}",
            fallback_name=f"Corrente {canal}",
        )
        .tuya_sensor(
            dp_id=dp_fp,
            attribute_name=f"power_factor_{c}",
            type=t.uint16_t,
            device_class=SensorDeviceClass.POWER_FACTOR,
            state_class=SensorStateClass.MEASUREMENT,
            unit=PERCENTAGE,
            translation_key=f"power_factor_{c}",
            fallback_name=f"Fator de potência {canal}",
        )
        .tuya_enum(
            dp_id=dp_fluxo,
            attribute_name=f"energy_flow_{c}",
            enum_class=EnergyFlow,
            entity_platform=EntityPlatform.SENSOR,
            entity_type=EntityType.DIAGNOSTIC,
            translation_key=f"energy_flow_{c}",
            fallback_name=f"Sentido {canal}",
        )
        .tuya_sensor(
            dp_id=dp_ent,
            attribute_name=f"energy_{c}",
            type=t.uint32_t,
            divisor=100,
            device_class=SensorDeviceClass.ENERGY,
            state_class=SensorStateClass.TOTAL_INCREASING,
            unit=UnitOfEnergy.KILO_WATT_HOUR,
            translation_key=f"energy_{c}",
            fallback_name=f"Energia {canal}",
        )
        .tuya_sensor(
            dp_id=dp_sai,
            attribute_name=f"energy_produced_{c}",
            type=t.uint32_t,
            divisor=100,
            device_class=SensorDeviceClass.ENERGY,
            state_class=SensorStateClass.TOTAL_INCREASING,
            unit=UnitOfEnergy.KILO_WATT_HOUR,
            entity_type=EntityType.DIAGNOSTIC,
            translation_key=f"energy_produced_{c}",
            fallback_name=f"Energia devolvida {canal}",
        )
    )

(
    builder.tuya_sensor(
        dp_id=112,
        attribute_name="voltage",
        type=t.uint16_t,
        divisor=10,
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        unit=UnitOfElectricPotential.VOLT,
            translation_key="voltage",
            fallback_name="Tensão",
    )
    .tuya_sensor(
        dp_id=111,
        attribute_name="ac_frequency",
        type=t.uint16_t,
        divisor=100,
        device_class=SensorDeviceClass.FREQUENCY,
        state_class=SensorStateClass.MEASUREMENT,
        unit=UnitOfFrequency.HERTZ,
            translation_key="ac_frequency",
            fallback_name="Frequência",
    )
    .tuya_number(
        dp_id=129,
        type=t.uint16_t,
        attribute_name="update_frequency",
        min_value=3,
        max_value=60,
        step=1,
        unit=UnitOfTime.SECONDS,
        mode="box",
            translation_key="update_frequency",
            fallback_name="Intervalo de leitura",
    )
)

# Calibration coefficients (vendor DP table quoted in Koenkk/zigbee2mqtt#18419;
# x1000, 1000 = no correction; shown in the Tuya app as voltage_calibration,
# freq_calibration, current_a_calibration...). Not in zigbee-herdsman-converters.
# Energy coefficients (119/125 fwd, 127/128 rev) are left out on purpose: they
# rescale the cumulative totals (big jumps in the energy statistics).
for dp, attr, nome in (
    (116, "voltage_coef", "Calibração da tensão"),
    (122, "frequency_coef", "Calibração da frequência"),
    (117, "current_a_coef", "Calibração da corrente A"),
    (118, "power_a_coef", "Calibração da potência A"),
    (123, "current_b_coef", "Calibração da corrente B"),
    (124, "power_b_coef", "Calibração da potência B"),
):
    builder = builder.tuya_number(
        dp_id=dp,
        type=t.uint32_t,
        attribute_name=attr,
        min_value=0.5,
        max_value=2.0,
        step=0.001,
        multiplier=0.001,
        mode="box",
        translation_key=attr,
        fallback_name=nome,
    )

builder.skip_configuration().add_to_registry()
