"""Tuya solar rain sensor _TZE200_u6x1zyv2 / TS0601 (Tuya MCU + standard clusters).

Not in zigbee2mqtt nor zha-quirks (2026-11). Rain, illuminance and battery already
work through the standard IAS Zone (0x0500), Illuminance (0x0400) and Power (0x0001)
clusters. Datapoints this unit actually sends on 0xEF00 (captured 2026-11-13):
    DP 1   enum   0 dry / 1 wet        -> same as the IAS zone; kept as a silent attribute
    DP 2   value  5 (once, right after joining) -> per the manual very likely the
           SENSITIVITY (scale and direction unknown). Exposed as an editable number
           since 2026-11-30. Spray/drip tests 30/11: higher = more sensitive; mist (3 sprays)
           needs >=4, a steady drip (~1/s) needs >=3, 2-0 never. Set to 3 (ignore drizzle).
    DP 102 value  lux, every ~2 min    -> same as the Illuminance cluster; silent
    DP 104 value  100                  -> battery %, same as Power cluster; silent
(An earlier version mapped DPs 9/103/104 by mistake: those frames came from the
ZY-M100 radar at NWK 0xF10F, not from this sensor.)
"""

import zigpy.types as t

from zhaquirks.tuya.builder import TuyaQuirkBuilder

(
    TuyaQuirkBuilder("_TZE200_u6x1zyv2", "TS0601")
    .tuya_dp_attribute(dp_id=1, attribute_name="rain_dp", type=t.uint8_t, converter=lambda x: int(x))
    .tuya_dp_attribute(dp_id=102, attribute_name="illuminance_dp", type=t.uint32_t)
    .tuya_dp_attribute(dp_id=104, attribute_name="battery_dp", type=t.uint32_t)
    .tuya_number(
        dp_id=2,
        type=t.uint32_t,
        attribute_name="dp_2",
        # Tested 30/11 with a spray and a drip: higher = more sensitive, applied at once
        # (even on a wet plate). 0-10 covers the useful range; 3 = ignores mist, catches a drip.
        min_value=0,
        max_value=10,
        step=1,
        translation_key="rain_sensitivity",
        fallback_name="Sensibilidade",
    )
    .add_to_registry()
)
