"""Orchestrate a manually authorized recovery with a verified snapshot."""
import asyncio
from dataclasses import asdict

from .registers import (ZONE_PRESENCE, SYSTEM_MODE, MODE_MASK, ZONE_MIN,
                        ZONE_MAX, ZONE_TARGET, ZONE_STATE, presence_mask,
                        zone_address)
from .restoration import ZoneSettings, plan
from .retry_fault import TransientRecoveryFailure


class RecoveryError(Exception):
    pass


class TemporaryRecoveryError(RecoveryError, TransientRecoveryFailure):
    """Unavailable live evidence, not contradictory evidence."""


class PresenceTimeout(TimeoutError, TransientRecoveryFailure):
    """Configured thermostats did not return within the recovery wait."""


class RecoveryCoordinator:
    def __init__(self, manager, power, executor, zones, *, wait_seconds=180,
                 sleep=asyncio.sleep):
        self.manager = manager
        self.power = power
        self.executor = executor
        self.zones = tuple(sorted(set(zones)))
        self.mask = presence_mask(self.zones)
        if not self.mask or wait_seconds <= 0:
            raise ValueError("Invalid recovery configuration")
        self.wait_seconds = wait_seconds
        self.sleep = sleep

    async def _read(self, owner, address, mask=0):
        result = await self.manager.execute(address, owner=owner,
                                            presence_mask=mask, timeout=12,
                                            max_attempts=1)
        if result.status == "expired":
            raise TemporaryRecoveryError(f"Unconfirmed register {address}")
        if result.status != "confirmed" or result.value is None:
            raise RecoveryError(f"Unconfirmed register {address}")
        return result.value

    async def _wait(self, owner):
        try:
            async with asyncio.timeout(self.wait_seconds):
                while True:
                    try:
                        word = await self._read(owner, ZONE_PRESENCE)
                        if word & self.mask == self.mask:
                            return
                    except RecoveryError:
                        pass
                    await self.sleep(5)
                    await asyncio.sleep(0)  # Yield even with an injected nonblocking sleep.
        except TimeoutError as err:
            raise PresenceTimeout("Configured zones did not return") from err

    async def snapshot(self, owner):
        settings = []
        for zone in self.zones:
            values = []
            for offset in (ZONE_MIN, ZONE_MAX, ZONE_TARGET, ZONE_STATE):
                values.append(await self._read(owner, zone_address(zone, offset),
                                               presence_mask((zone,))))
            settings.append(ZoneSettings(zone, *values))
        return tuple(settings)

    async def run(self, settings, *, approved_mode):
        """Use caller-verified pre-cycle snapshot; mode approval is mandatory."""
        if self.power is None:
            raise RecoveryError("Automatic power cycling is not configured")
        settings = tuple(sorted(settings, key=lambda z: z.zone))
        plan(settings)
        if tuple(z.zone for z in settings) != self.zones:
            raise RecoveryError("Incomplete configured-zone snapshot")
        if approved_mode not in (1, 3, 4):
            raise RecoveryError("Unvalidated operating mode")
        owner = self.manager.begin_maintenance()
        resolved = False
        try:
            await self.manager.drain()
            if await self.executor.journal.load() is not None:
                raise RecoveryError("Pending restoration")
            await self.executor.journal.save([asdict(z) for z in settings])
            await self.power.restart(owner=owner)
            await self._wait(owner)
            current = await self.snapshot(owner)
            mode = await self._read(owner, SYSTEM_MODE)
            if mode & MODE_MASK != approved_mode or any(
                (a.minimum, a.maximum) != (b.minimum, b.maximum)
                for a, b in zip(settings, current)
            ):
                # Do not perform temporary writes in an unexpected mode or limits.
                raise RecoveryError("Operating mode or limits changed")
            stages, failures = await self.executor.run(settings, owner=owner,
                                                        prepared=True)
            resolved = not failures
            return stages, failures
        finally:
            self.manager.end_maintenance(owner, resolved=resolved)
