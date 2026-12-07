"""Gledopto GL-SD-001P - Zigbee 3.0 triac dimmer (Pro).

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
"""

from zigpy.zcl.clusters.lighting import Color

from zhaquirks.builder import QuirkBuilder

(
    QuirkBuilder("GLEDOPTO", "GL-SD-001P")
    .friendly_name(model="GL-SD-001P", manufacturer="Gledopto")
    .removes(Color.cluster_id, endpoint_id=11)
    .add_to_registry()
)
