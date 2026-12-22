"""Sonoff SNZB-02P (eWeLink) - per-sensor humidity and temperature offsets.

The SNZB-02P has no calibration exposed in ZHA. This quirk adds two numbers,
"Ajuste de umidade" and "Ajuste de temperatura" (-10.0 to +10.0), that are
added to every report. The offsets are local settings: they live only in the
attribute cache and are never sent to the sensor (a sleepy battery device).

Arthouse, 2026-12-22: three SNZB-02P side by side for a whole night (stable
window 04:45-09:25). Clima Suite read 2.3 points of humidity above Clima
Entrada (44.19 vs 41.89 %, sd 0.1), so Clima Suite starts at -2.3 to match it.
Temperatures agreed within 0.1 C, so the temperature offset starts at 0.
"""

from typing import Any, Final

import zigpy.types as t
from zigpy.zcl import foundation
from zigpy.zcl.clusters.measurement import RelativeHumidity, TemperatureMeasurement
from zigpy.zcl.foundation import ZCLAttributeDef

from zhaquirks import CustomCluster
from zhaquirks.builder import QuirkBuilder

_AJUSTE = 0xFD21  # local attribute (one per cluster): offset x 100
_MEDIDO = 0x0000  # measured_value in both clusters
# IEEE -> initial humidity offset x 100 (until changed in the UI)
_UMIDADE_PADRAO = {
    "cc:36:bb:ff:fe:00:cd:0b": -230,  # Clima Suite
}


class _OffsetMixin:
    """Add a local offset to measured_value."""

    _PADRAO: dict[str, int] = {}
    _INVALIDO: int
    _MIN: int
    _MAX: int

    def get(self, key: int | str, default: Any | None = None) -> Any:
        """Serve the offset with its per-sensor default when never set."""
        value = super().get(key, None)
        if value is not None:
            return value
        try:
            attr_id = self.find_attribute(key).id
        except KeyError:
            return default
        if attr_id == _AJUSTE:
            return self._PADRAO.get(str(self.endpoint.device.ieee), 0)
        return default

    def _update_attribute(self, attrid, value):
        """Add the offset as the measurement arrives from the sensor."""
        if attrid == _MEDIDO and isinstance(value, int) and value != self._INVALIDO:
            tipo = self.AttributeDefs.measured_value.type
            value = tipo(max(self._MIN, min(self._MAX, value + int(self.get(_AJUSTE)))))
        super()._update_attribute(attrid, value)

    async def write_attributes(self, attributes, manufacturer=None, **kwargs):
        """Keep the offset in the cache; write the rest to the sensor."""
        remote = {}
        records = []
        for key, value in attributes.items():
            attr_id = self.find_attribute(key).id
            if attr_id != _AJUSTE:
                remote[key] = value
                continue
            old = int(self.get(_AJUSTE))
            # ZHA truncates (-2.3 / 0.01 -> -229): round back to the 0.1 step
            new = max(-1000, min(1000, round(int(value) / 10) * 10))
            medido = self.get(_MEDIDO)
            self._update_attribute(_AJUSTE, t.int16s(new))
            if medido is not None and medido != self._INVALIDO:
                # raw value again, so the new offset shows without waiting for a report
                self._update_attribute(_MEDIDO, int(medido) - old)
            records.append(
                foundation.WriteAttributesStatusRecord(
                    status=foundation.Status.SUCCESS, attrid=attr_id
                )
            )
        if remote:
            result = await super().write_attributes(remote, manufacturer, **kwargs)
            if result and isinstance(result[0], list):
                records.extend(result[0])
        return [records]

    async def read_attributes(self, attributes, *args, **kwargs):
        """Serve the offset from the cache; read the rest."""
        local = [a for a in attributes if self.find_attribute(a).id == _AJUSTE]
        remote = [a for a in attributes if a not in local]
        success, failure = (
            await super().read_attributes(remote, *args, **kwargs)
            if remote
            else ({}, {})
        )
        for attr in local:
            success[attr] = self.get(_AJUSTE)
        return success, failure


class CalibratedRelativeHumidity(_OffsetMixin, CustomCluster, RelativeHumidity):
    """Relative humidity with a local offset."""

    _PADRAO = _UMIDADE_PADRAO
    _INVALIDO = 0xFFFF
    _MIN = 0
    _MAX = 10000

    class AttributeDefs(RelativeHumidity.AttributeDefs):
        """Attribute definitions."""

        humidity_offset: Final = ZCLAttributeDef(
            id=_AJUSTE, type=t.int16s, is_manufacturer_specific=True
        )


class CalibratedTemperature(_OffsetMixin, CustomCluster, TemperatureMeasurement):
    """Temperature with a local offset."""

    _INVALIDO = -0x8000
    _MIN = -27315
    _MAX = 32767

    class AttributeDefs(TemperatureMeasurement.AttributeDefs):
        """Attribute definitions."""

        temperature_offset: Final = ZCLAttributeDef(
            id=_AJUSTE, type=t.int16s, is_manufacturer_specific=True
        )


(
    QuirkBuilder("eWeLink", "SNZB-02P")
    .replaces(CalibratedRelativeHumidity)
    .replaces(CalibratedTemperature)
    .number(
        CalibratedRelativeHumidity.AttributeDefs.humidity_offset.name,
        RelativeHumidity.cluster_id,
        min_value=-10,
        max_value=10,
        step=0.1,
        unit="%",
        multiplier=0.01,
        mode="box",
        translation_key="humidity_offset",
        fallback_name="Ajuste de umidade",
    )
    .number(
        CalibratedTemperature.AttributeDefs.temperature_offset.name,
        TemperatureMeasurement.cluster_id,
        min_value=-10,
        max_value=10,
        step=0.1,
        unit="°C",
        multiplier=0.01,
        mode="box",
        translation_key="temperature_offset",
        fallback_name="Ajuste de temperatura",
    )
    .add_to_registry()
)
