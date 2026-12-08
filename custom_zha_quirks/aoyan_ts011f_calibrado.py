"""AOYAN TS011F smart plug (Tuya) - per-plug power/current calibration.

Same device as zhaquirks.tuya.ts011f_plug.Plug_v3_NoGP (this is a subclass, so
every cluster stays as in the built-in quirk). The plugs report manufacturer
"AOYAN", so matching on (manufacturer, model) puts this quirk ahead of the
built-in one, which matches on the model only.

Arthouse, 2026-12-08: measured against the PJ-1203A main-input meter and the
PJ-1103C no-break meter (both agreed within 1 %), with the CoreXY bed heater
at 100 % twice: plug +573 W, meters +525 W. So the CoreXY plug reads ~9 % high
(factor 0.916). The coffee-machine plug (same model) read 2.5 % LOW against the
phase meter (1298 W vs 1330 W), so the error is per unit, not per model: the
factor is chosen by IEEE and defaults to 1.0.

Only instantaneous power and current are scaled. The energy counter
(Metering summation) is left as reported: rescaling a cumulative total makes
HA see a decrease and treat it as a meter reset.
"""

from zigpy.zcl.clusters.homeautomation import ElectricalMeasurement

from zhaquirks.const import ENDPOINTS, INPUT_CLUSTERS, MANUFACTURER, MODEL
from zhaquirks.tuya import TuyaZBElectricalMeasurement
from zhaquirks.tuya.ts011f_plug import Plug_v3_NoGP

# IEEE -> factor applied to active power and RMS current
FATORES = {
    "a4:c1:38:bd:fc:a0:2a:df": 0.916,  # Escritório - tomada da impressora 3D (CoreXY)
}

_ESCALADOS = {
    ElectricalMeasurement.AttributeDefs.active_power.id,
    ElectricalMeasurement.AttributeDefs.rms_current.id,
}


class CalibratedElectricalMeasurement(TuyaZBElectricalMeasurement):
    """Tuya electrical measurement with a per-device correction factor."""

    def _update_attribute(self, attrid, value):
        if attrid in _ESCALADOS and isinstance(value, int):
            fator = FATORES.get(str(self.endpoint.device.ieee), 1.0)
            if fator != 1.0:
                value = type(value)(round(value * fator))
        super()._update_attribute(attrid, value)


class AoyanPlugCalibrated(Plug_v3_NoGP):
    """AOYAN TS011F plug with per-unit power/current calibration."""

    signature = {
        **Plug_v3_NoGP.signature,
        MANUFACTURER: "AOYAN",
    }

    replacement = {
        ENDPOINTS: {
            1: {
                **Plug_v3_NoGP.replacement[ENDPOINTS][1],
                INPUT_CLUSTERS: [
                    CalibratedElectricalMeasurement
                    if c is TuyaZBElectricalMeasurement
                    else c
                    for c in Plug_v3_NoGP.replacement[ENDPOINTS][1][INPUT_CLUSTERS]
                ],
            }
        }
    }
