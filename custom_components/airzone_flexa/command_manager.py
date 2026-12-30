"""Serialized, verified register transactions independent of Home Assistant."""
import asyncio
from dataclasses import dataclass
from typing import Protocol

from .registers import masked_value, input_register_allowed
from .statistics import PersistentStatistics, MeteredTransport


class TransportError(Exception):
    """Retryable transport failure."""


class Transport(Protocol):
    async def read(self, address: int) -> int: ...
    async def read_input(self, address: int) -> int: ...
    async def read_burst(self, address: int, count: int) -> tuple[int, ...]: ...
    async def write(self, address: int, value: int) -> None: ...


@dataclass(frozen=True)
class Result:
    status: str
    value: int | tuple[int, ...] | None
    attempts: int


class CommandManager:
    """Bound concurrent callers; release the bus between retries."""

    def __init__(self, transport: Transport, *, capacity=32, retry_delay=5.0, confirmed_settings=None):
        self.confirmed_settings = confirmed_settings
        self.statistics = PersistentStatistics()
        self.transport = MeteredTransport(transport, self.statistics)
        self.capacity = capacity
        self.retry_delay = retry_delay
        self.lock = asyncio.Lock()
        self.pending = 0
        self.generation = 0
        self.suspension_reasons = set()
        self.active_writes = {}
        self.maintenance_owner = None
        self.repair_owner = None
        self.maintenance_epoch = 0
        self._diagnostics_enabled = False

    @property
    def suspended(self):
        return bool(self.suspension_reasons)

    @property
    def diagnostic_reads_allowed(self):
        return (self._diagnostics_enabled and self.maintenance_owner is None
                and bool(self.suspension_reasons & {"intervention", "maintenance"})
                and not self.suspension_reasons - {"intervention", "maintenance", "health"})

    def enable_diagnostic_reads(self, *, power_confirmed=False):
        """Trusted runtime must verify power and controller identity first."""
        if power_confirmed is not True or self.maintenance_owner is not None or not self.suspension_reasons & {"intervention", "maintenance"} or self.suspension_reasons - {"intervention", "maintenance", "health"}:
            raise RuntimeError("Diagnostic reads not safe")
        self._diagnostics_enabled = True

    def disable_diagnostic_reads(self):
        if self._diagnostics_enabled:
            self._diagnostics_enabled = False
            self.generation += 1

    def suspend(self, *, reason="manual"):
        """Invalidate outstanding requests; caller must drain before reset."""
        if reason != "health":
            self.disable_diagnostic_reads()
        if reason not in self.suspension_reasons:
            self.suspension_reasons.add(reason)
            self.generation += 1
            if reason in {"manual", "maintenance"}:
                self.maintenance_epoch += 1

    async def drain(self):
        async with self.lock:
            pass

    def resume(self, *, reason="manual"):
        self.suspension_reasons.discard(reason)
        if not self.suspension_reasons & {"intervention", "maintenance"}:
            self.disable_diagnostic_reads()

    def begin_maintenance(self):
        if self.maintenance_owner is not None or "manual" in self.suspension_reasons:
            raise RuntimeError("Maintenance already active")
        self.maintenance_owner = object()
        self.suspend(reason="maintenance")
        return self.maintenance_owner

    def begin_repair(self):
        if self.suspension_reasons - {"intervention", "maintenance", "health"}:
            raise RuntimeError("Repair not safe under current suspension")
        owner = self.begin_maintenance()
        self.repair_owner = owner
        return owner

    def end_maintenance(self, owner, *, resolved):
        if owner is not self.maintenance_owner or owner is None:
            raise RuntimeError("Invalid maintenance owner")
        self.maintenance_owner = None
        self.repair_owner = None
        self.generation += 1
        if resolved:
            self.resume(reason="maintenance")

    async def execute(self, address: int, *, value: int | None = None,
                      mask: int = 0xffff, timeout: float = 120,
                      presence_mask: int = 0, health_probe: bool = False, max_attempts: int | None = None, owner=None, diagnostic=False, count: int = 1, blocked_probe=False, input_register=False) -> Result:
        if (type(input_register) is not bool or (input_register and (
                not input_register_allowed(address) or count != 1 or value is not None
                or owner is not None or presence_mask or diagnostic or blocked_probe))):
            raise ValueError("FC04 restricted to whitelisted ordinary unit reads")
        if type(count) is not int or not 1 <= count <= 125 or address + count > 65536:
            raise ValueError("Invalid read count")
        if count > 1 and (value is not None or health_probe or owner is not None or presence_mask):
            raise ValueError("Burst is restricted to ordinary or diagnostic reads")
        kind = "read_burst" if count > 1 else "probe" if health_probe else "read" if value is None else "write"

        def finish(status, observed, attempts):
            if (status == "confirmed" and owner is None and not self.suspended
                    and self.confirmed_settings is not None):
                if count > 1:
                    for offset, word in enumerate(observed):
                        self.confirmed_settings.record(address + offset, word)
                else:
                    self.confirmed_settings.record(address, observed)
            self.statistics.command(kind, status, attempts)
            return Result(status, observed, attempts)

        if not 0 <= address <= 65535 or not 0 < mask <= 65535:
            raise ValueError("Invalid address or mask")
        if value is not None and not 0 <= value <= 65535:
            raise ValueError("Invalid value")
        if timeout <= 0 or not 0 <= presence_mask <= 65535:
            raise ValueError("Invalid timeout or presence mask")
        if max_attempts is not None and max_attempts < 1:
            raise ValueError("Invalid attempt limit")
        if blocked_probe and (address not in (0, 9) or value is not None
                or owner is not None or diagnostic or health_probe or count != 1
                or presence_mask or max_attempts != 1):
            raise ValueError("Blocked supervision is restricted to single FC03 reads of 0 and 9")
        if diagnostic and (value is not None or owner is not None):
            raise ValueError("Diagnostics must be read only and unowned")
        if health_probe and value is not None:
            raise ValueError("Health probes must be read only")
        authorized = owner is not None and owner is self.maintenance_owner
        def blocked():
            if blocked_probe:
                return (self.maintenance_owner is not None
                        or "startup" not in self.suspension_reasons
                        or bool(self.suspension_reasons - {"startup", "maintenance", "health"}))
            if diagnostic:
                return not self.diagnostic_reads_allowed
            if owner is not None:
                allowed = {"maintenance", "health"}
                if owner is self.repair_owner:
                    allowed.add("intervention")
                return owner is not self.maintenance_owner or bool(self.suspension_reasons - allowed)
            return bool(self.suspension_reasons - ({"health"} if health_probe else set()))
        if blocked():
            return finish("suspended", None, 0)
        if self.pending >= self.capacity and not health_probe and not authorized:
            return finish("queue_full", None, 0)
        self.pending += 1
        token = object()
        obsolete = asyncio.Event()
        if value is not None:
            for old_address, old_mask, old_event in self.active_writes.values():
                if old_address == address and old_mask & mask:
                    old_event.set()
            self.active_writes[token] = (address, mask, obsolete)
        generation = self.generation
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        attempts = 0
        observed = None
        try:
            while loop.time() < deadline:
                if obsolete.is_set():
                    return finish("superseded", observed, attempts)
                if generation != self.generation or blocked():
                    return finish("suspended", observed, attempts)
                try:
                    async with asyncio.timeout_at(deadline):
                        async with self.lock:
                            if generation != self.generation or blocked():
                                return finish("suspended", observed, attempts)
                            if obsolete.is_set():
                                return finish("superseded", observed, attempts)
                            attempts += 1
                            if presence_mask and (await self.transport.read(9) & presence_mask) != presence_mask:
                                raise TransportError("Zone absent")
                            if count > 1:
                                words = await self.transport.read_burst(address, count)
                                if len(words) != count or any(type(w) is not int or not 0 <= w <= 65535 for w in words):
                                    raise TransportError("Invalid burst response")
                                observed = tuple(words)
                            else:
                                observed = await (self.transport.read_input(address) if input_register
                                                  else self.transport.read(address))
                            if obsolete.is_set():
                                return finish("superseded", observed, attempts)
                            if generation != self.generation:
                                return finish("suspended", observed, attempts)
                            if value is None or observed & mask == value & mask:
                                return finish("confirmed", observed, attempts)
                            if generation != self.generation:
                                return finish("suspended", observed, attempts)
                            await self.transport.write(address, masked_value(observed, value, mask))
                            observed = await self.transport.read(address)
                            if obsolete.is_set():
                                return finish("superseded", observed, attempts)
                            if generation != self.generation:
                                return finish("suspended", observed, attempts)
                            if observed & mask == value & mask:
                                return finish("confirmed", observed, attempts)
                except TransportError:
                    pass
                except TimeoutError:
                    break
                if max_attempts is not None and attempts >= max_attempts:
                    break
                try:
                    await asyncio.wait_for(obsolete.wait(), min(self.retry_delay, max(0, deadline-loop.time())))
                except TimeoutError:
                    pass
                if obsolete.is_set():
                    return finish("superseded", observed, attempts)
            return finish("expired", observed, attempts)
        finally:
            self.active_writes.pop(token, None)
            self.pending -= 1

    async def synchronize_clock(self, now):
        """One bounded, serialized clock transaction. Recompute at dispatch
        and compare fresh local time at readback; never retry a stale word.
        """
        from .clock_sync import encode_clock, clock_matches
        from .registers import SYSTEM_CLOCK, CLOCK_MASK
        if self.suspended or self.pending >= self.capacity:
            return Result("suspended", None, 0)
        generation = self.generation
        self.pending += 1
        observed = None
        def current():
            return not self.suspended and generation == self.generation
        def finish(status):
            self.statistics.command("clock_sync", status, 1)
            return Result(status, observed, 1)
        try:
            async with asyncio.timeout(12):
                async with self.lock:
                    if not current():
                        return finish("suspended")
                    observed = await self.transport.read(SYSTEM_CLOCK)
                    if not current():
                        return finish("suspended")
                    local = now()
                    if clock_matches(observed, local):
                        return finish("confirmed")
                    await self.transport.write(SYSTEM_CLOCK,
                        masked_value(observed, encode_clock(local), CLOCK_MASK))
                    observed = await self.transport.read(SYSTEM_CLOCK)
                    if not current():
                        return finish("suspended")
                    return finish("confirmed" if clock_matches(observed, now()) else "expired")
        except (TransportError, TimeoutError):
            return finish("expired")
        finally:
            self.pending -= 1
