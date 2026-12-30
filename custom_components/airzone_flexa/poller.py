"""Single periodic polling owner; no Home Assistant dependencies."""
import asyncio
from dataclasses import dataclass

from .health import HealthGuard
from .read_mode import READ_UNIT, READ_BURST, READ_MODES
from .registers import input_register_allowed
from .presence import PresenceTracker
from .registers import (
    SYSTEM_MODE, ZONE_PRESENCE, ZONE_STATE, ZONE_TARGET, ZONE_CURRENT,
    ZONE_MIN, ZONE_MAX, ZONE_MASTER, presence_mask, present_zones, zone_address,
)


@dataclass(frozen=True)
class Sample:
    value: int | None
    timestamp: float


class Poller:
    """Interleave health probes with individual bounded register reads."""

    def __init__(self, manager, zones, *, health_interval=15,
                 fast_interval=30, limits_interval=900, read_timeout=4,
                 presence_lifecycle=None, read_mode=READ_UNIT, switch_health=None,
                 system_bursts=False, read_only_fc04=False):
        if read_mode not in READ_MODES:
            raise ValueError("Invalid read mode")
        if type(read_only_fc04) is not bool:
            raise ValueError("Invalid FC04 option")
        self.read_only_fc04 = read_only_fc04
        self.read_mode = read_mode
        self.system_bursts = system_bursts
        # The independent health probe owns register 9. These blocks never
        # exceed the existing 11-word zone burst size.
        self.system_blocks = {0: (9, fast_interval),
                              10: (11, fast_interval),
                              21: (4, limits_interval)} if system_bursts else {}
        self.manager = manager
        self.switch_health = switch_health
        self.zones = tuple(sorted(set(zones)))
        self.mask = presence_mask(self.zones)
        if not self.mask or min(health_interval, fast_interval, limits_interval, read_timeout) <= 0:
            raise ValueError("Invalid polling configuration")
        self.health_interval = health_interval
        self.fast_interval = fast_interval
        self.limits_interval = limits_interval
        self.read_timeout = read_timeout
        self.health = HealthGuard(manager, configured_mask=self.mask,
                                  max_sample_gap=2 * health_interval)
        self.presence_lifecycle = presence_lifecycle
        self.presence = (PresenceTracker(self.zones) if presence_lifecycle is None
                         else presence_lifecycle.tracker)
        if self.presence.zones != self.zones:
            raise ValueError("Presence lifecycle zones mismatch")
        self.samples = {}
        # Display only: never consumed by health, presence or command admission.
        self.last_good = {}
        self.quick_retry = set()
        self.probe_retried = False
        self.due = {}
        self.next_health = 0
        self.present = ()
        self.lock = asyncio.Lock()
        self.maintenance_epoch = manager.maintenance_epoch
        self.diagnostic_mode = False

    async def _read(self, address, *, probe=False):
        options = ({"input_register": True} if self.read_only_fc04
                   and not self.diagnostic_mode and input_register_allowed(address) else {})
        result = await self.manager.execute(address, timeout=self.read_timeout,
                                            health_probe=probe, max_attempts=1,
                                            diagnostic=self.diagnostic_mode, **options)
        now = asyncio.get_running_loop().time()
        value = result.value if result.status == "confirmed" else None
        self._record(address, value, now)
        return result, now

    def _record(self, address, value, now):
        sample = Sample(value, now)
        self.samples[address] = sample
        if value is not None:
            self.last_good[address] = sample

    def _clear_display(self):
        self.last_good.clear()
        self.quick_retry.clear()
        self.probe_retried = False

    def _invalidate_zone(self, zone, *, confirmed_absence=False):
        for offset in (ZONE_STATE, ZONE_TARGET, ZONE_CURRENT, ZONE_MIN, ZONE_MAX, ZONE_MASTER):
            address = zone_address(zone, offset)
            self.samples.pop(address, None)
            self.due.pop(address, None)
            if confirmed_absence:
                self.last_good.pop(address, None)
                self.quick_retry.discard(address)

    def _sync_maintenance(self):
        epoch = self.manager.maintenance_epoch
        active = bool(self.manager.suspension_reasons & {"manual", "maintenance"}) and not self.manager.diagnostic_reads_allowed
        if active or epoch != self.maintenance_epoch:
            self.maintenance_epoch = epoch
            self.presence.observe(None, maintenance=True)
            self._clear_display()
            self.samples.clear()
            self.due.clear()
            self.present = ()
            self.next_health = 0
            self.health.loss_since = None
            self.health.good_reads = 0
            self.health.last_sample = None
            if self.switch_health is not None:
                self.switch_health.invalidate(asyncio.get_running_loop().time())
            return True
        return False

    async def step(self):
        """Perform at most one read and persist important presence changes."""
        if self.presence_lifecycle is not None and not self.presence_lifecycle.started:
            raise RuntimeError("Presence lifecycle not started")
        try:
            await self._step()
        finally:
            if self.presence_lifecycle is not None:
                await self.presence_lifecycle.after_step()

    async def _step(self):
        async with self.lock:
            loop = asyncio.get_running_loop()
            now = loop.time()
            self._sync_maintenance()
            diagnostic = self.manager.diagnostic_reads_allowed
            if diagnostic != self.diagnostic_mode:
                self.diagnostic_mode = diagnostic
                self._clear_display()
                self.samples.clear()
                self.due.clear()
                self.present = ()
                self.next_health = 0
            if self.manager.suspension_reasons - {"health"} and not diagnostic:
                if self.switch_health is not None:
                    self.switch_health.invalidate(loop.time())
                self._clear_display()
                self.samples.clear()
                self.present = ()
                self.next_health = 0
                if not self.manager.suspension_reasons & {"manual", "maintenance"}:
                    self.presence.observe(None)
                return
            if now >= self.next_health:
                result, now = await self._read(ZONE_PRESENCE, probe=True)
                # One expedited retry for an isolated missing response, not
                # for a confirmed absence or a suspended/diagnostic read.
                if (result.status == "expired" and not self.probe_retried
                        and not diagnostic and not self.manager.suspended):
                    self.next_health = now + min(2, self.health_interval)
                    self.probe_retried = True
                else:
                    self.next_health = now + self.health_interval
                    self.probe_retried = False
                if self._sync_maintenance() or diagnostic != self.manager.diagnostic_reads_allowed:
                    self.samples.clear()
                    self.present = ()
                    self.next_health = 0
                    return
                if result.status not in ("confirmed", "expired"):
                    self.presence.observe(None)
                    self._clear_display()
                    self.samples.clear()
                    self.present = ()
                    return
                word = result.value if result.status == "confirmed" else None
                self.presence.observe(word)
                if not diagnostic:
                    self.health.observe(now, word)
                    if self.switch_health is not None:
                        self.switch_health.observe_probe(now, confirmed=word is not None)
                self.present = tuple(z for z in present_zones(word or 0) if z in self.zones)
                for zone in self.zones:
                    if zone not in self.present:
                        self._invalidate_zone(zone, confirmed_absence=word is not None)
                if word is None or (self.manager.suspended and not diagnostic):
                    for address in range(25) if self.system_bursts else (SYSTEM_MODE,):
                        if address != ZONE_PRESENCE:
                            self.samples.pop(address, None)
                            self.due.pop(address, None)
                    # Burst keys are 0, 10 and 21; all must become due again.
                    # A 15-minute register must not stay missing until its old deadline.
                if self.manager.suspended and not diagnostic:
                    self._clear_display()
                    for zone in self.zones:
                        self._invalidate_zone(zone)
                return
            if (self.manager.suspended and not diagnostic) or self.samples.get(ZONE_PRESENCE, Sample(None, 0)).value is None:
                return
            plan = [(SYSTEM_MODE, self.fast_interval)]
            if self.system_bursts and self.read_mode == READ_UNIT:
                # Match the native burst's register coverage and freshness.
                plan = [(address + offset, interval)
                        for address, (count, interval) in self.system_blocks.items()
                        for offset in range(count)]
            for zone in self.present:
                plan.extend((zone_address(zone, offset), interval)
                            for offset, interval in (
                                (ZONE_STATE, self.fast_interval),
                                (ZONE_TARGET, self.fast_interval),
                                (ZONE_CURRENT, self.fast_interval),
                                (ZONE_MIN, self.fast_interval if self.system_bursts else self.limits_interval),
                                (ZONE_MAX, self.fast_interval if self.system_bursts else self.limits_interval)))
                if self.system_bursts and self.read_mode == READ_UNIT:
                    plan.append((zone_address(zone, ZONE_MASTER), self.fast_interval))
            if self.read_mode == READ_BURST:
                plan = ([(address, interval) for address, (_, interval)
                         in self.system_blocks.items()] if self.system_bursts
                        else [(SYSTEM_MODE, self.fast_interval)])
                plan.extend((zone_address(zone, ZONE_STATE), self.fast_interval)
                            for zone in self.present)
            due = [(self.due.get(address, 0), address, interval)
                   for address, interval in plan if self.due.get(address, 0) <= now]
            if due:
                _, address, interval = min(due)
                if self.read_mode == READ_BURST and (address in self.system_blocks
                                                     or address != SYSTEM_MODE):
                    count = self.system_blocks.get(address, (11, 0))[0]
                    result = await self.manager.execute(
                        address, count=count, timeout=self.read_timeout,
                        max_attempts=1, diagnostic=diagnostic)
                    finished = loop.time()
                    words = result.value if result.status == "confirmed" else None
                    offsets = (range(count) if address in self.system_blocks else
                               (ZONE_STATE, ZONE_TARGET, ZONE_CURRENT, ZONE_MIN, ZONE_MAX, ZONE_MASTER))
                    for offset in offsets:
                        self._record(address + offset,
                                     words[offset] if words is not None else None, finished)
                else:
                    result, finished = await self._read(address)
                if self._sync_maintenance() or diagnostic != self.manager.diagnostic_reads_allowed:
                    self.samples.clear()
                    self.present = ()
                    self.next_health = 0
                else:
                    if (result.status == "expired" and address not in self.quick_retry
                            and not diagnostic and not self.manager.suspended):
                        self.quick_retry.add(address)
                        self.due[address] = finished + min(2, interval)
                    else:
                        self.quick_retry.discard(address)
                        self.due[address] = finished + interval

    def snapshot(self):
        return dict(self.samples)
