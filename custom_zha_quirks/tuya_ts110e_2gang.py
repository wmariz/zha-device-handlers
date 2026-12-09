"""Tuya TS110E 2-channel Zigbee dimmer module (_TZ3210_3mpwqzuu).

Plain ZCL device on endpoints 1 and 2. Without a quirk ZHA only exposes the
two lights; standard move_to_level_with_on_off works (verified 2026-10-29,
level 150 -> reported 0x0000 = 150, 0xF000 = 589). The firmware does not
rescale levels into its min/max range, so the quirk maps HA 1-254 onto
min..max (and back for reports). zigbee2mqtt ("TS110E_2gang_2") also exposes, per channel:
    0x0008 / 0xFC02 switch type        uint8 (0 momentary, 1 toggle, 2 state)
    0x0008 / 0xFC03 min brightness     uint16 0-1000
    0x0008 / 0xFC04 max brightness     uint16 0-1000
    0x0006 / 0x8002 power-on behavior  uint8 (0 off, 1 on, 2 previous)
All four were reported by both endpoints after pairing (FC02 = 0,
FC03 = 11, FC04 = 1000, 8002 = 2). Min/max are exposed as virtual
attributes in % (1-100).

Per-channel "Dimerização" config switch (2026-12-08): with it OFF the
channel is exposed as an on/off-only light (the LevelControl cluster is
removed from that endpoint, so ZHA, Alexa and Google show no slider). The
choice lives in the zigpy device store, which zigpy loads BEFORE quirks are
applied, so four quirk variants with filters pick the right layout when ZHA
starts. A change only takes effect after ZHA is reloaded (an HA automation
does that). Without the LevelControl cluster the quirk can no longer read
FC03/FC04 (zigpy drops frames of unknown clusters, replies included), so
after a power-up the wanted min/max are written blind (no reply expected).
"""

import asyncio
import itertools
import logging
from typing import Final

from zigpy import types as t
from zigpy.exceptions import DeliveryError
from zigpy.quirks import CustomCluster
from zigpy.zcl import foundation
from zigpy.zcl.clusters.general import LevelControl, OnOff
from zigpy.zcl.foundation import ZCLAttributeDef

from zhaquirks.builder import QuirkBuilder
from zhaquirks.tuya import PowerOnState


class SwitchType(t.enum8):
    """External (wall) switch type."""

    Momentary = 0x00
    Toggle = 0x01
    State = 0x02


_MIN_RAW = 0xFC03
_MAX_RAW = 0xFC04
_VIRT_MIN = 0xEF10
_VIRT_MAX = 0xEF11
# virtual (%) attribute -> real (0-1000) attribute
_VIRTUAL = {_VIRT_MIN: _MIN_RAW, _VIRT_MAX: _MAX_RAW}
_REAL = {v: k for k, v in _VIRTUAL.items()}
# move_to_level (0x00) and move_to_level_with_on_off (0x04)
_LEVEL_CMDS = {
    LevelControl.ServerCommandDefs.move_to_level.id,
    LevelControl.ServerCommandDefs.move_to_level_with_on_off.id,
}
_MAX_LEVEL = 253
_MOVE_TO_LEVEL = LevelControl.ServerCommandDefs.move_to_level.id
_WITH_ON_OFF = LevelControl.ServerCommandDefs.move_to_level_with_on_off.id
_CURRENT_LEVEL = LevelControl.AttributeDefs.current_level.id
# Last values successfully written by the user (raw 0-1000), kept as virtual
# attributes so zigpy persists them across HA restarts. The firmware does NOT
# keep FC03/FC04 across a power loss: after the breaker is cycled both
# channels come back as 515/767 (seen 2026-11-05) and report them on their
# own; the quirk then writes the wanted values back.
_WANT_MIN = 0xEF20
_WANT_MAX = 0xEF21
_WANT = {_MIN_RAW: _WANT_MIN, _MAX_RAW: _WANT_MAX}
# 2026-12-09 (user): restores OFF to watch whether the module keeps min/max on
# its own (the 09/12 power cut came back with the stored values). Drift is
# still detected (power-up reports and the live re-checks) and logged as a
# WARNING "TS110E min/max drift", without writing anything.
_RESTORE = False
_LOGGER = logging.getLogger(__name__)
_RESTORE_COOLDOWN = 30  # s, avoids loops if the device keeps refusing
_RESTORE_STEP = 2  # s between the max and the min write
# After power-up the device reports its STORED values, but a few minutes
# later it silently re-calibrates a channel with a non-dimmable lamp to
# 767/767 (no report; seen 2026-11-05 on the Box). Re-check live after these
# delays (s, cumulative 30 s / 2 min / 5 min) and restore if needed.
_RECHECK_DELAYS = (30, 90, 180)


_STORE_NS = "arthouse_ts110e"
_DIMMING = 0xEF30  # virtual Bool on OnOff: channel dimmable (default True)
_BLIND_WINDOW = 10  # s after our own command in which a report is expected
_DEFAULT_WANTED = (950, 1000)  # raw min/max for a channel that never had any


def _ns(device):
    """The quirk's namespace in the zigpy device store (None if unavailable)."""
    try:
        return device.store.namespace(_STORE_NS)
    except Exception:  # noqa: BLE001 - mocked/closed store
        return None


def _dimming(device, ep_id: int) -> bool:
    """True if the channel should be exposed as a dimmable light."""
    ns = _ns(device)
    if ns is None:
        return True
    value = ns.get(f"dimming_ep{ep_id}", True)
    return value if isinstance(value, bool) else True


def _store_wanted(device, ep_id: int, attr_id: int, raw: int) -> None:
    """Mirror a wanted min/max (raw) into the device store."""
    ns = _ns(device)
    if ns is None:
        return
    key = f"wanted_ep{ep_id}"
    current = ns.get(key)
    pair = list(current) if isinstance(current, list) and len(current) == 2 else [None, None]
    pair[0 if attr_id == _MIN_RAW else 1] = int(raw)
    ns.set(key, pair)


_RETRY_DELAY = 0.5  # s before the single retry of a failed request


async def _serialized_request(cluster, send, *args, **kwargs):
    """Send one request at a time per device, retrying once on a timeout.

    Seen 2026-11-07: commands to this dimmer occasionally get no answer
    ("device did not respond"): from the UI slider (15:30, 15:31) and from
    the presence automation turning both channels on through the light
    group (10:04, 10:52). The link is good (LQI 132), so frames that overlap
    on the device are the likely cause. Both channels and both clusters share
    one lock (kept on the device object, which is shared even when this
    module is imported twice), and a lost request is sent once more.

    2026-11-18 TEST: _SERIALIZE = False. The 11-07 losses happened while the
    bathroom radar flooded the network with distance reports (129 frames in
    3 min, distance tracking now OFF). With the lock, one lost answer (5-7 s
    until the stack resends) held the other channel's command, so the Sanca
    lagged behind the Box. Without it both channels are sent at once; the
    single retry stays. Set back to True if overlapping losses return.

    2026-11-23: the lock is now held for at most _LOCK_HOLD. Debug log of
    23/11 01:08: off() to the Sanca was carried out at once (report after
    0.1 s) but its default response only arrived after the stack resent the
    command 5 s later, so the Box's off() waited 5.4 s in the queue. Normal
    answers take ~0.1 s; after _LOCK_HOLD the next request goes out while the
    slow one keeps waiting for its answer in the background.
    """
    if not _SERIALIZE:
        return await _send_with_retry(cluster, send, *args, **kwargs)
    device = cluster.endpoint.device
    lock = getattr(device, "_ts110e_request_lock", None)
    if lock is None:
        lock = asyncio.Lock()
        device._ts110e_request_lock = lock
    await lock.acquire()
    try:
        task = asyncio.ensure_future(_send_with_retry(cluster, send, *args, **kwargs))
        await asyncio.wait({task}, timeout=_LOCK_HOLD)
    finally:
        lock.release()
    return await task


_SERIALIZE = True  # see _serialized_request (back on 2026-11-22: no-queue test was worse)
_LOCK_HOLD = 1.0  # s, longest a slow request may hold the other channel back


async def _send_with_retry(cluster, send, *args, **kwargs):
    try:
        return await send(*args, **kwargs)
    except (DeliveryError, asyncio.TimeoutError) as exc:
        cluster.debug("request failed (%r), retrying once", exc)
        await asyncio.sleep(_RETRY_DELAY)
        return await send(*args, **kwargs)


def _raw_to_pct(raw: int) -> int:
    return max(1, min(100, round(raw / 10)))


def _pct_to_raw(pct: int) -> int:
    return max(0, min(1000, int(pct) * 10))


class TS110ELevelControl(CustomCluster, LevelControl):
    """LevelControl with the Tuya switch type and min/max brightness."""

    class AttributeDefs(LevelControl.AttributeDefs):
        """Attribute definitions."""

        tuya_level: Final = ZCLAttributeDef(id=0xF000, type=t.uint16_t)
        switch_type: Final = ZCLAttributeDef(id=0xFC02, type=SwitchType)
        min_brightness_raw: Final = ZCLAttributeDef(id=_MIN_RAW, type=t.uint16_t)
        max_brightness_raw: Final = ZCLAttributeDef(id=_MAX_RAW, type=t.uint16_t)
        min_brightness: Final = ZCLAttributeDef(id=_VIRT_MIN, type=t.uint8_t)
        max_brightness: Final = ZCLAttributeDef(id=_VIRT_MAX, type=t.uint8_t)
        wanted_min_raw: Final = ZCLAttributeDef(id=_WANT_MIN, type=t.uint16_t)
        wanted_max_raw: Final = ZCLAttributeDef(id=_WANT_MAX, type=t.uint16_t)

    async def request(self, *args, **kwargs):
        """Serialize and retry requests (see _serialized_request)."""
        return await _serialized_request(self, super().request, *args, **kwargs)

    _restore_task = None
    _recheck_task = None
    _last_restore = 0.0
    _last_ha_level = None

    def handle_cluster_general_request(self, hdr, args, *, dst_addressing=None):
        """Restore the wanted min/max when the device reports other values.

        After a power loss the dimmer reports FC03/FC04 on its own with its
        default values; that report is the cue to write the wanted ones back.
        """
        super().handle_cluster_general_request(hdr, args, dst_addressing=dst_addressing)
        if hdr.command_id != foundation.GeneralCommand.Report_Attributes:
            return
        reported = {
            a.attrid: a.value.value
            for a in getattr(args, "attribute_reports", [])
            if a.attrid in _WANT
        }
        if reported:
            self._schedule_restore(reported)
            self._schedule_recheck()

    def _schedule_recheck(self) -> None:
        """Re-check min/max a few times after a power-up report."""
        if not any(self.get(w) is not None for w in _WANT.values()):
            return
        if self._recheck_task is not None and not self._recheck_task.done():
            return
        self._recheck_task = asyncio.create_task(self._recheck())

    async def _recheck(self) -> None:
        """Read min/max live after each delay and restore if they drifted."""
        for delay in _RECHECK_DELAYS:
            await asyncio.sleep(delay)
            await self._read_live(list(_WANT))
            drift = self._differs_from_wanted({a: self.get(a) for a in _WANT})
            if drift:
                self.debug("min/max drifted after power-up: %s", drift)
                if not _RESTORE:
                    self._log_drift("re-check", drift)
                    continue
                await self._restore()

    def _differs_from_wanted(self, values: dict[int, int]) -> dict[int, int]:
        """Return {real attr: wanted raw} for values that differ from wanted."""
        out = {}
        for attr_id, value in values.items():
            wanted = self.get(_WANT[attr_id])
            if wanted is not None and value is not None and int(value) != int(wanted):
                out[attr_id] = int(wanted)
        return out

    def _log_drift(self, when: str, drift: dict[int, int]) -> None:
        """Log (WARNING) values that differ from the wanted ones."""
        _LOGGER.warning(
            "TS110E min/max drift (%s) on %s ep%s: device %s, wanted %s",
            when,
            self.endpoint.device.ieee,
            self.endpoint.endpoint_id,
            {f"0x{a:04X}": self.get(a) for a in drift},
            {f"0x{a:04X}": w for a, w in drift.items()},
        )

    def _schedule_restore(self, values: dict[int, int]) -> None:
        """Write the wanted values back if the device reported others."""
        drift = self._differs_from_wanted(values)
        if not drift:
            return
        if not _RESTORE:
            self._log_drift("report", drift)
            return
        now = asyncio.get_running_loop().time()
        if now - self._last_restore < _RESTORE_COOLDOWN or (
            self._restore_task is not None and not self._restore_task.done()
        ):
            return
        self._last_restore = now
        self._restore_task = asyncio.create_task(self._restore())

    async def _restore(self) -> None:
        """Write every wanted min/max value to the device."""
        wanted = {
            attr_id: int(self.get(want_id))
            for attr_id, want_id in _WANT.items()
            if self.get(want_id) is not None
        }
        if not wanted:
            return
        self.debug("restoring min/max after the device lost them: %s", wanted)
        # One attribute per frame, max first, with a pause: in a single frame
        # the freshly powered device applies min before max, clamps min to
        # the old max and drops the max (seen 2026-11-05: wanted 1000/1000
        # came back as 767/767).
        for attr_id in sorted(wanted, key=lambda a: a != _MAX_RAW):
            try:
                await self.write_attributes({attr_id: wanted[attr_id]})
            except Exception as exc:  # noqa: BLE001 - radio/timeout
                self.debug("restore of 0x%04X failed: %r", attr_id, exc)
            await asyncio.sleep(_RESTORE_STEP)

    async def command(self, command_id, *args, **kwargs):
        """Cap move-to-level commands at level 253.

        With level 254 (100 %) this firmware accepts the command but does not
        switch the output on (seen 2026-11-05 with min 90 %/max 100 %: the
        Interruptor Banheiro automation at 100 % failed, 99 % and a plain
        turn_on worked). 253 is 99.6 %, indistinguishable in practice.
        """
        # HA level the channel is already at (cache keeps the HA scale)
        previous_level = self.get(_CURRENT_LEVEL)
        if int(command_id) in _LEVEL_CMDS:
            if args and args[0] is not None:
                if int(args[0]) > 0:
                    self._last_ha_level = int(args[0])
                args = (t.uint8_t(self._to_device(int(args[0]))), *args[1:])
            elif kwargs.get("level") is not None:
                if int(kwargs["level"]) > 0:
                    self._last_ha_level = int(kwargs["level"])
                kwargs["level"] = t.uint8_t(self._to_device(int(kwargs["level"])))
        if int(command_id) == _WITH_ON_OFF:
            level = args[0] if args else kwargs.get("level")
            if level is not None and int(level) > 0:
                # The firmware often applies the level of a
                # move_to_level_with_on_off but leaves the output OFF (it
                # answers SUCCESS and reports the level, never on_off=true;
                # seen 2026-11-06 00:02 with level 253 on both channels).
                # A plain OnOff.on() always works, so send the level without
                # the on/off part and then switch on.
                #
                # Skip the level part when the channel is already at the
                # requested level (the usual case: presence turning the
                # bathroom on at 100 % again). Seen 2026-11-18: with all
                # requests serialized, one lost answer (5-7 s until the stack
                # resends) holds every following command, so 2 frames per
                # turn-on instead of 4 halve the chance of a long delay.
                if (
                    previous_level is not None
                    and self._last_ha_level is not None
                    # compare on the device scale (HA 253 and 254 both end
                    # up as device 253 because of the cap)
                    and self._to_device(int(previous_level))
                    == self._to_device(self._last_ha_level)
                ):
                    return await self.endpoint.on_off.on()
                result = await super().command(_MOVE_TO_LEVEL, *args, **kwargs)
                await self.endpoint.on_off.on()
                return result
            if level is not None and int(level) == 0:
                # Turning off with move_to_level_with_on_off(0) (what ZHA
                # sends for light.turn_off with a transition) darkens the
                # output but leaves the OnOff attribute TRUE. ZHA's periodic
                # light refresh (every 45-75 min) then reads on_off = true and
                # shows the light ON while it is dark (seen night of
                # 2026-11-07: ghost "on" at 00:58/01:12/03:15/03:39, lux 0).
                # A plain OnOff.off() switches off and clears the attribute.
                return await self.endpoint.on_off.off()
        return await super().command(command_id, *args, **kwargs)

    def _range(self) -> tuple[int, int] | None:
        """Return the (min, max) output range in raw 0-1000, if known."""
        lo = self.get(_MIN_RAW)
        if lo is None:
            lo = self.get(_WANT_MIN)
        hi = self.get(_MAX_RAW)
        if hi is None:
            hi = self.get(_WANT_MAX)
        if lo is None or hi is None:
            return None
        lo, hi = int(lo), int(hi)
        if hi <= lo or (lo <= 0 and hi >= 1000):
            return None
        return lo, hi

    def _to_device(self, level: int) -> int:
        """Map an HA level (1-254) onto the device's min..max output.

        The firmware does NOT rescale levels into its min/max range: with
        min 20 % (0xFC03 = 200) an HA brightness of 1 % stays dark (seen
        2026-11-06 on the Box PAR20). So 1 -> min and 254 -> max here, and
        the result is capped at 253 (see command()).
        """
        if level <= 0:
            return 0
        rng = self._range()
        if rng is not None:
            lo, hi = rng
            raw = lo + (hi - lo) * (min(level, 254) - 1) / 253
            level = round(raw * 254 / 1000)
        return max(1, min(_MAX_LEVEL, level))

    def _from_device(self, level: int) -> int:
        """Inverse of _to_device, for levels reported by the device."""
        if level <= 0:
            return level
        rng = self._range()
        if rng is None:
            return min(level, 254)
        lo, hi = rng
        raw = level * 1000 / 254
        return max(1, min(254, round(1 + (raw - lo) * 253 / (hi - lo))))

    def _update_attribute(self, attrid, value):
        if attrid == LevelControl.AttributeDefs.current_level.id and value is not None:
            if int(value) == 0xFF:
                # The firmware reports current_level 255 (invalid) after every
                # level change (seen 2026-11-06), which HA shows as 100 %:
                # keep the last level HA asked for instead.
                if self._last_ha_level is None:
                    return
                value = self._last_ha_level
            else:
                value = self._from_device(int(value))
        super()._update_attribute(attrid, value)
        if attrid in _REAL and value is not None:
            super()._update_attribute(_REAL[attrid], _raw_to_pct(value))

    async def write_attributes(self, attributes, manufacturer=None, **kwargs):
        """Write the virtual % attributes to 0xFC03/0xFC04.

        zigpy only updates the attribute cache for records the device
        accepted, which also refreshes the virtual % value through
        _update_attribute. The cache must NOT be updated unconditionally: if
        the device rejected the write, HA would keep showing a value the
        dimmer never stored (seen 2026-11-04: HA showed min 100 % while the
        device kept 51.5 %). After the write, the real attribute is read back
        so HA always shows what the dimmer actually has.
        """
        real = {}
        for key, value in attributes.items():
            attr_id = self.find_attribute(key).id
            if attr_id in _VIRTUAL:
                real[_VIRTUAL[attr_id]] = _pct_to_raw(value)
            else:
                real[key] = value
        result = await super().write_attributes(real, manufacturer, **kwargs)
        written = [a for a in real if isinstance(a, int) and a in _REAL]
        if written:
            records = result[0] if result and isinstance(result[0], list) else []
            failed = {
                r.attrid
                for r in records
                if r.status != foundation.Status.SUCCESS and r.attrid is not None
            }
            if any(r.status != foundation.Status.SUCCESS and r.attrid is None for r in records):
                failed = set(written)  # a global failure: nothing was stored
            for attr_id in written:
                if attr_id not in failed:
                    # remember what the user wants, to restore after a power loss
                    self._update_attribute(_WANT[attr_id], int(real[attr_id]))
                    _store_wanted(
                        self.endpoint.device,
                        self.endpoint.endpoint_id,
                        attr_id,
                        int(real[attr_id]),
                    )
            await self._read_live(written)
        return result

    async def _read_live(self, attr_ids):
        """Read real attributes from the device, ignoring the cache.

        Errors (device asleep or unreachable) are swallowed: the caller then
        falls back to whatever is in the cache.
        """
        try:
            await super().read_attributes(attr_ids, allow_cache=False, only_cache=False)
        except Exception as exc:  # noqa: BLE001 - any radio/timeout error
            self.debug("live read of %s failed: %r", attr_ids, exc)

    async def read_attributes(self, attributes, *args, **kwargs):
        """Serve the virtual % attributes by reading 0xFC03/0xFC04.

        The real attributes behind the virtual ones are always read LIVE from
        the device, even when the caller asked for cached values: the cache
        held stale pairing-time values (11 / 1000) that overwrote the real
        ones a few minutes after a restart.

        current_level is served from the last level HA asked for: a live
        read answers 255/254 whatever the real level (seen 2026-11-07: a
        light at 50 % showed 100 % after ZHA's periodic refresh).
        """
        real, virt, level_cached = [], [], []
        for attr in attributes:
            attr_id = self.find_attribute(attr).id
            if attr_id == _CURRENT_LEVEL and self._last_ha_level is not None:
                level_cached.append(attr)
                continue
            (virt if attr_id in _VIRTUAL else real).append(attr)
        targets = []
        for attr in virt:
            target = _VIRTUAL[self.find_attribute(attr).id]
            if target not in targets:
                targets.append(target)
        # real attributes that are also read live are served from that read
        also_live = [a for a in real if self.find_attribute(a).id in targets]
        real = [a for a in real if a not in also_live]
        success, failure = (
            await super().read_attributes(real, *args, **kwargs) if real else ({}, {})
        )
        if targets:
            await self._read_live(targets)
        for attr in level_cached:
            success[attr] = t.uint8_t(self._last_ha_level)
        for attr in also_live + virt:
            value = self.get(self.find_attribute(attr).id)
            if value is None:
                failure[attr] = foundation.Status.UNSUPPORTED_ATTRIBUTE
            else:
                success[attr] = value
        return success, failure


class TS110EOnOff(CustomCluster, OnOff):
    """OnOff with the Tuya power-on behavior."""

    class AttributeDefs(OnOff.AttributeDefs):
        """Attribute definitions."""

        power_on_behavior: Final = ZCLAttributeDef(id=0x8002, type=PowerOnState)
        dimming: Final = ZCLAttributeDef(id=_DIMMING, type=t.Bool)

    _last_command = -1e9
    _blind_task = None

    async def request(self, *args, **kwargs):
        """Serialize and retry requests (see _serialized_request)."""
        return await _serialized_request(self, super().request, *args, **kwargs)

    # --- "Dimerização" switch -------------------------------------------

    def _dimming_value(self) -> bool:
        return _dimming(self.endpoint.device, self.endpoint.endpoint_id)

    async def write_attributes(self, attributes, manufacturer=None, **kwargs):
        """Keep the virtual dimming flag in the device store, not the device."""
        rest, records = {}, []
        for key, value in attributes.items():
            if self.find_attribute(key).id != _DIMMING:
                rest[key] = value
                continue
            on = bool(value)
            device = self.endpoint.device
            ep_id = self.endpoint.endpoint_id
            ns = _ns(device)
            if ns is None:
                records.append(
                    foundation.WriteAttributesStatusRecord(
                        foundation.Status.FAILURE, _DIMMING
                    )
                )
                continue
            if not on:
                # keep the min/max the level cluster knows, for blind restores
                level = self.endpoint.in_clusters.get(LevelControl.cluster_id)
                if level is not None:
                    for attr_id, want_id in _WANT.items():
                        raw = level.get(want_id)
                        if raw is None:
                            raw = level.get(attr_id)
                        if raw is not None:
                            _store_wanted(device, ep_id, attr_id, int(raw))
            ns.set(f"dimming_ep{ep_id}", on)
            self._update_attribute(_DIMMING, t.Bool(on))
            records.append(
                foundation.WriteAttributesStatusRecord(foundation.Status.SUCCESS)
            )
        if rest:
            result = await super().write_attributes(rest, manufacturer, **kwargs)
            if result and isinstance(result[0], list):
                records.extend(
                    r for r in result[0] if r.status != foundation.Status.SUCCESS
                )
        if not records or all(r.status == foundation.Status.SUCCESS for r in records):
            return [[foundation.WriteAttributesStatusRecord(foundation.Status.SUCCESS)]]
        return [[r for r in records if r.status != foundation.Status.SUCCESS]]

    # --- blind min/max restore for an on/off-only channel --------------------

    def handle_cluster_general_request(self, hdr, args, *, dst_addressing=None):
        """Restore min/max blind after a power-up when the channel is on/off only.

        A report that does not follow one of our own commands is taken as a
        power-up (or a press of a wall switch wired to the module, which
        only costs a few extra frames).
        """
        super().handle_cluster_general_request(hdr, args, dst_addressing=dst_addressing)
        if hdr.command_id != foundation.GeneralCommand.Report_Attributes:
            return
        if LevelControl.cluster_id in self.endpoint.in_clusters:
            return  # the level cluster restores on its own reports
        if not _RESTORE:
            return
        now = asyncio.get_running_loop().time()
        if now - self._last_command < _BLIND_WINDOW:
            return
        if self._blind_task is not None and not self._blind_task.done():
            # a new power-up restarts the sequence (seen 2026-12-09: the
            # breaker was cycled twice; the second power-up came while the
            # first sequence was waiting 3 min for its last write)
            self._blind_task.cancel()
        self._blind_task = asyncio.create_task(self._blind_restore())

    def _wanted_raw(self) -> tuple[int, int]:
        ns = _ns(self.endpoint.device)
        pair = ns.get(f"wanted_ep{self.endpoint.endpoint_id}") if ns else None
        lo, hi = _DEFAULT_WANTED
        if isinstance(pair, list) and len(pair) == 2:
            lo = int(pair[0]) if pair[0] is not None else lo
            hi = int(pair[1]) if pair[1] is not None else hi
        return lo, hi

    async def _blind_restore(self) -> None:
        """Write max then min to the absent level cluster, without replies.

        Repeated after the same delays as the level cluster's re-check: the
        firmware silently re-calibrates a channel minutes after power-up.
        """
        lo, hi = self._wanted_raw()
        sender = LevelControl(self.endpoint, is_server=True)  # not registered
        zcl_type = ZCLAttributeDef(id=_MIN_RAW, type=t.uint16_t).zcl_type
        for delay in (0, *_RECHECK_DELAYS):
            await asyncio.sleep(delay)
            for attr_id, raw in ((_MAX_RAW, hi), (_MIN_RAW, lo)):
                attr = foundation.Attribute(attr_id, foundation.TypeValue())
                attr.value.type = zcl_type
                attr.value.value = t.uint16_t(raw)
                try:
                    await sender.write_attributes_raw([attr], expect_reply=False)
                except Exception as exc:  # noqa: BLE001 - radio/timeout
                    self.debug("blind write of 0x%04X failed: %r", attr_id, exc)
                await asyncio.sleep(_RESTORE_STEP)

    async def command(self, command_id, *args, **kwargs):
        """Remember the on/off state this quirk commanded."""
        self._last_command = asyncio.get_running_loop().time()
        result = await super().command(command_id, *args, **kwargs)
        cmd = int(command_id)
        if cmd in (_OFF, _ON) and _succeeded(result):
            self._update_attribute(_ON_OFF, t.Bool(cmd == _ON))
        elif cmd == _TOGGLE and _succeeded(result):
            self._update_attribute(_ON_OFF, t.Bool(not self.get(_ON_OFF)))
        return result

    async def read_attributes(self, attributes, *args, **kwargs):
        """Serve on_off from the cache instead of asking the device.

        A live read of on_off ALWAYS answers TRUE on this firmware, even
        right after an OnOff.off() that really darkened the lamp (seen
        2026-11-07: lux 0, read = true). ZHA's periodic light refresh
        (45-75 min) then showed both lights ON all night. The cache holds
        what was commanded (see command()) or reported.
        """
        cached, real = {}, []
        for attr in attributes:
            if self.find_attribute(attr).id == _DIMMING:
                value = t.Bool(self._dimming_value())
                self._update_attribute(_DIMMING, value)
                cached[attr] = value
                continue
            if self.find_attribute(attr).id == _ON_OFF and self.get(_ON_OFF) is not None:
                cached[attr] = self.get(_ON_OFF)
            else:
                real.append(attr)
        success, failure = (
            await super().read_attributes(real, *args, **kwargs) if real else ({}, {})
        )
        success.update(cached)
        return success, failure


_ON_OFF = OnOff.AttributeDefs.on_off.id
_OFF = OnOff.ServerCommandDefs.off.id
_ON = OnOff.ServerCommandDefs.on.id
_TOGGLE = OnOff.ServerCommandDefs.toggle.id


def _succeeded(result) -> bool:
    """True unless the default response carries an error status."""
    status = getattr(result, "status", None)
    if status is None and isinstance(result, (list, tuple)) and len(result) > 1:
        status = result[1]
    return status in (None, foundation.Status.SUCCESS)


def _layout_filter(layout: dict[int, bool]):
    """Quirk filter: match devices whose stored dimming choice is `layout`."""

    def _filter(device) -> bool:
        return all(_dimming(device, ep) == dim for ep, dim in layout.items())

    return _filter


for _dims in itertools.product((True, False), repeat=2):
    _layout = dict(zip((1, 2), _dims))
    builder = QuirkBuilder("_TZ3210_3mpwqzuu", "TS110E").filter(_layout_filter(_layout))
    for _ep, _dimmable in _layout.items():
        builder = builder.replaces(TS110EOnOff, endpoint_id=_ep).switch(
            "dimming",
            OnOff.cluster_id,
            endpoint_id=_ep,
            translation_key=f"dimming_l{_ep}",
            fallback_name=f"Dimerização (canal {_ep})",
            # virtual: served from the device store
            attribute_initialized_from_cache=False,
        )
        if not _dimmable:
            builder = builder.removes(LevelControl.cluster_id, endpoint_id=_ep)
        else:
            builder = (
                builder.replaces(TS110ELevelControl, endpoint_id=_ep)
                .number(
                    "min_brightness",
                    LevelControl.cluster_id,
                    endpoint_id=_ep,
                    min_value=1,
                    max_value=100,
                    step=1,
                    unit="%",
                    mode="box",
                    translation_key=f"minimum_brightness_l{_ep}",
                    fallback_name=f"Brilho mínimo (canal {_ep})",
                    # virtual: read 0xFC03 at startup instead of trusting the cache
                    attribute_initialized_from_cache=False,
                )
                .number(
                    "max_brightness",
                    LevelControl.cluster_id,
                    endpoint_id=_ep,
                    min_value=1,
                    max_value=100,
                    step=1,
                    unit="%",
                    mode="box",
                    translation_key=f"maximum_brightness_l{_ep}",
                    fallback_name=f"Brilho máximo (canal {_ep})",
                    # virtual: read 0xFC04 at startup instead of trusting the cache
                    attribute_initialized_from_cache=False,
                )
                .enum(
                    "switch_type",
                    SwitchType,
                    LevelControl.cluster_id,
                    endpoint_id=_ep,
                    translation_key=f"switch_type_l{_ep}",
                    fallback_name=f"Tipo de interruptor (canal {_ep})",
                )
            )
        builder = builder.enum(
            "power_on_behavior",
            PowerOnState,
            OnOff.cluster_id,
            endpoint_id=_ep,
            translation_key=f"power_on_behavior_l{_ep}",
            fallback_name=f"Ao ligar a energia (canal {_ep})",
        )
    builder.add_to_registry()
