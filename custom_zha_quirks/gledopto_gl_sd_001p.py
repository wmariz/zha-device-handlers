"""Gledopto GL-SD-001P / GL-SD-301P (mini) - Zigbee 3.0 triac dimmers (Pro).

Endpoint 11 announces a dimmable light (0x0101) but also lists the Color
Control cluster (0x0300). The dimmer has no color: color_capabilities reads 0
and zigbee-herdsman-converters exposes it as brightness-only
(m.light({configureReporting: true})). ZHA still sees the cluster and creates a
color-temperature light plus a "start-up color temperature" number. This quirk
removes the Color cluster so HA gets a plain dimmable light.

Attribute scan (2026-12-07, fw 0x28013001, date code 20251230): no
manufacturer-specific attributes or clusters. Level Control has no min/max
level, on_level or transition attributes (only current_level and
start_up_current_level); On/Off has on_time/off_wait_time and start_up_on_off.
The GL-SD-301P (mini) has the same endpoints and attributes.

Minimum/maximum brightness (Arthouse, 2026-12-07). The dimmer only offers a
minimum setting through its physical Reset button (long press), and these
dimmers sit inside the plaster ceiling. So the quirk adds two local settings,
"Brilho mínimo" and "Brilho máximo" (1-100 %), kept only in the attribute
cache (never sent to the device), and scales every move-to-level command:
HA level 1-254 is spread over [min, max] of the device range, and levels
reported by the device are mapped back. With min 1 % / max 100 % (the
defaults) nothing is scaled. Measured on the bathroom PAR20 LED lamps: below
about 30 % they stay dark or flicker.
"""

from typing import Any, Final

import zigpy.types as t
from zigpy.zcl import foundation
from zigpy.zcl.clusters.general import LevelControl
from zigpy.zcl.clusters.lighting import Color
from zigpy.zcl.foundation import ZCLAttributeDef

from zhaquirks import CustomCluster
from zhaquirks.builder import QuirkBuilder

_MIN_PCT = 0xFD10
_MAX_PCT = 0xFD11
_LOCAL = {_MIN_PCT: 1, _MAX_PCT: 100}  # attribute id -> default %
_CURRENT_LEVEL = LevelControl.AttributeDefs.current_level.id
_LEVEL_CMDS = {
    LevelControl.ServerCommandDefs.move_to_level.id,
    LevelControl.ServerCommandDefs.move_to_level_with_on_off.id,
}


class GledoptoLevelControl(CustomCluster, LevelControl):
    """Level Control with quirk-side minimum/maximum brightness."""

    class AttributeDefs(LevelControl.AttributeDefs):
        """Attribute definitions."""

        min_brightness: Final = ZCLAttributeDef(
            id=_MIN_PCT, type=t.uint8_t, is_manufacturer_specific=True
        )
        max_brightness: Final = ZCLAttributeDef(
            id=_MAX_PCT, type=t.uint8_t, is_manufacturer_specific=True
        )

    def get(self, key: int | str, default: Any | None = None) -> Any:
        """Serve the local settings with their defaults when never set."""
        value = super().get(key, None)
        if value is not None:
            return value
        try:
            attr_id = self.find_attribute(key).id
        except KeyError:
            return default
        return _LOCAL.get(attr_id, default)

    def _range(self) -> tuple[int, int] | None:
        """Device level range (1-254) for HA levels 1-254, or None = no scaling."""
        lo_pct = int(self.get(_MIN_PCT))
        hi_pct = int(self.get(_MAX_PCT))
        if lo_pct <= 1 and hi_pct >= 100:
            return None
        lo = max(1, round(lo_pct * 254 / 100))
        hi = max(lo, min(254, round(hi_pct * 254 / 100)))
        return lo, hi

    def _to_device(self, level: int) -> int:
        """HA level 1-254 -> device level within [min, max]."""
        if level <= 0:
            return 0
        rng = self._range()
        if rng is None:
            return min(level, 254)
        lo, hi = rng
        return lo + round((min(level, 254) - 1) * (hi - lo) / 253)

    def _from_device(self, level: int) -> int:
        """Device level -> HA level 1-254 (clamped to [min, max])."""
        if level <= 0:
            return level
        rng = self._range()
        if rng is None:
            return min(level, 254)
        lo, hi = rng
        if hi == lo:
            return 254
        level = max(lo, min(hi, level))
        return 1 + round((level - lo) * 253 / (hi - lo))

    async def command(self, command_id, *args, **kwargs):
        """Scale the level of move-to-level commands into [min, max]."""
        if int(command_id) in _LEVEL_CMDS:
            if args and args[0] is not None:
                args = (t.uint8_t(self._to_device(int(args[0]))), *args[1:])
            elif kwargs.get("level") is not None:
                kwargs["level"] = t.uint8_t(self._to_device(int(kwargs["level"])))
        return await super().command(command_id, *args, **kwargs)

    def _update_attribute(self, attrid, value):
        """Map levels reported (or read) from the device back to the HA scale."""
        if attrid == _CURRENT_LEVEL and value is not None and int(value) <= 254:
            value = self._from_device(int(value))
        super()._update_attribute(attrid, value)

    async def write_attributes(self, attributes, manufacturer=None, **kwargs):
        """Store the local settings in the cache; write the rest to the device."""
        remote = {}
        records = []
        for key, value in attributes.items():
            attr_id = self.find_attribute(key).id
            if attr_id in _LOCAL:
                self._update_attribute(
                    attr_id, t.uint8_t(max(1, min(100, int(value))))
                )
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
        """Serve the local settings from the cache; read the rest."""
        local = [a for a in attributes if self.find_attribute(a).id in _LOCAL]
        remote = [a for a in attributes if a not in local]
        success, failure = (
            await super().read_attributes(remote, *args, **kwargs)
            if remote
            else ({}, {})
        )
        # A read from the device returns the RAW level (zigpy stores it in the
        # cache through _update_attribute, which maps it, but the returned dict
        # keeps the raw value), and ZHA uses the returned value on a refresh
        # (18/12: after a poll HA showed 203 instead of 254 with max 80 %).
        # Return the cached (mapped) level instead; values that came from the
        # cache are already mapped, so this never maps twice.
        for key, value in list(success.items()):
            try:
                attr_id = self.find_attribute(key).id
            except KeyError:
                continue
            if attr_id == _CURRENT_LEVEL and value is not None:
                success[key] = self.get(_CURRENT_LEVEL, value)
        for attr in local:
            success[attr] = self.get(self.find_attribute(attr).id)
        return success, failure


(
    QuirkBuilder("GLEDOPTO", "GL-SD-001P")
    .applies_to("GLEDOPTO", "GL-SD-301P")
    .removes(Color.cluster_id, endpoint_id=11)
    .replaces(GledoptoLevelControl, endpoint_id=11)
    .number(
        GledoptoLevelControl.AttributeDefs.min_brightness.name,
        GledoptoLevelControl.cluster_id,
        endpoint_id=11,
        min_value=1,
        max_value=100,
        step=1,
        unit="%",
        mode="box",
        translation_key="min_brightness",
        fallback_name="Brilho mínimo",
    )
    .number(
        GledoptoLevelControl.AttributeDefs.max_brightness.name,
        GledoptoLevelControl.cluster_id,
        endpoint_id=11,
        min_value=1,
        max_value=100,
        step=1,
        unit="%",
        mode="box",
        translation_key="max_brightness",
        fallback_name="Brilho máximo",
    )
    .add_to_registry()
)
