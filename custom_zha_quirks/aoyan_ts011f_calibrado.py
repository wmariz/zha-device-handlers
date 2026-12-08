"""AOYAN TS011F smart plug (Tuya) - per-plug power/current correction factor.

Rebuilds zhaquirks.tuya.ts011f_plug.Plug_v3_NoGP as a v2 quirk (same Tuya
clusters, same exposed feature, so child lock / backlight / power-on state keep
their entities) and adds a "Fator de correção" number (0.500-1.500) that scales
the reported active power. The factor is a local setting: it
lives only in the attribute cache and is never sent to the plug.

The plugs report manufacturer "AOYAN", so matching on (manufacturer, model)
puts this quirk ahead of the built-in one, which matches on the model only.

Arthouse, 2026-12-08: measured against the PJ-1203A main-input meter and the
PJ-1103C no-break meter (both agreed within 1 %) with the CoreXY bed heater at
100 %, twice: plug +573 W, meters +525 W, so the CoreXY plug reads ~9 % high
(default factor 0.916 for it). The coffee-machine plug read 2.5 % low against
the phase meter (1298 W vs 1330 W): the error is per unit, so every other plug
starts at 1.000 and is adjusted in the UI.

Current is NOT scaled: with a ~2 kW hair dryer the abajur plug read
2127 W but 15.96 A x 126 V = 2011 VA, close to the phase meter's 1975 W, so
the current reading is right and only the power is off.

The energy counter (Metering summation) is NOT scaled either: rescaling a cumulative
total makes HA see a decrease and treat it as a meter reset.
"""

from typing import Any, Final

import zigpy.types as t
from zigpy.zcl import foundation
from zigpy.zcl.clusters.homeautomation import ElectricalMeasurement
from zigpy.zcl.foundation import ZCLAttributeDef

from zhaquirks.builder import QuirkBuilder
from zhaquirks.tuya import (
    TuyaZB1888Cluster,
    TuyaZBE000Cluster,
    TuyaZBElectricalMeasurement,
    TuyaZBMeteringClusterWithUnit,
    TuyaZBOnOffAttributeCluster,
)

try:  # ZHA feature flag used by the built-in TS011F quirks
    from zha.quirks import TUYA_PLUG_ONOFF
except ImportError:  # pragma: no cover
    TUYA_PLUG_ONOFF = "tuya.plug_on_off_attributes"

_FATOR = 0xFD20  # local attribute: factor x 1000
# IEEE -> initial factor x 1000 (until changed in the UI)
_PADRAO = {
    "a4:c1:38:bd:fc:a0:2a:df": 916,  # Escritório - tomada da impressora 3D (CoreXY)
}
_ESCALADOS = {
    ElectricalMeasurement.AttributeDefs.active_power.id,
}


class CalibratedElectricalMeasurement(TuyaZBElectricalMeasurement):
    """Tuya electrical measurement with a local power correction factor."""

    class AttributeDefs(TuyaZBElectricalMeasurement.AttributeDefs):
        """Attribute definitions."""

        correction_factor: Final = ZCLAttributeDef(
            id=_FATOR, type=t.uint16_t, is_manufacturer_specific=True
        )

    def get(self, key: int | str, default: Any | None = None) -> Any:
        """Serve the factor with its per-plug default when never set."""
        value = super().get(key, None)
        if value is not None:
            return value
        try:
            attr_id = self.find_attribute(key).id
        except KeyError:
            return default
        if attr_id == _FATOR:
            return _PADRAO.get(str(self.endpoint.device.ieee), 1000)
        return default

    def _update_attribute(self, attrid, value):
        """Scale the active power as it arrives from the plug."""
        if attrid in _ESCALADOS and isinstance(value, int):
            fator = int(self.get(_FATOR))
            if fator != 1000:
                value = type(value)(round(value * fator / 1000))
        super()._update_attribute(attrid, value)

    async def write_attributes(self, attributes, manufacturer=None, **kwargs):
        """Keep the factor in the cache; write the rest to the plug."""
        remote = {}
        records = []
        for key, value in attributes.items():
            attr_id = self.find_attribute(key).id
            if attr_id == _FATOR:
                self._update_attribute(attr_id, t.uint16_t(max(500, min(1500, int(value)))))
                records.append(
                    foundation.WriteAttributesStatusRecord(
                        status=foundation.Status.SUCCESS, attrid=attr_id
                    )
                )
            else:
                remote[key] = value
        if remote:
            result = await super().write_attributes(remote, manufacturer, **kwargs)
            if result and isinstance(result[0], list):
                records.extend(result[0])
        return [records]

    async def read_attributes(self, attributes, *args, **kwargs):
        """Serve the factor from the cache; read the rest."""
        local = [a for a in attributes if self.find_attribute(a).id == _FATOR]
        remote = [a for a in attributes if a not in local]
        success, failure = (
            await super().read_attributes(remote, *args, **kwargs)
            if remote
            else ({}, {})
        )
        for attr in local:
            success[attr] = self.get(_FATOR)
        return success, failure


(
    QuirkBuilder("AOYAN", "TS011F")
    .replaces(TuyaZBOnOffAttributeCluster)
    .replaces(TuyaZBMeteringClusterWithUnit)
    .replaces(CalibratedElectricalMeasurement)
    .replaces(TuyaZB1888Cluster)
    .replaces(TuyaZBE000Cluster)
    .exposes_feature(TUYA_PLUG_ONOFF)
    .number(
        CalibratedElectricalMeasurement.AttributeDefs.correction_factor.name,
        ElectricalMeasurement.cluster_id,
        min_value=0.5,
        max_value=1.5,
        step=0.001,
        multiplier=0.001,
        mode="box",
        translation_key="correction_factor",
        fallback_name="Fator de correção",
    )
    .add_to_registry()
)
