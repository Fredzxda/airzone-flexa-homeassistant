"""Explicit, serialized power cycling with a durable recovery marker."""
import asyncio
from typing import Protocol


class PowerError(Exception):
    """Power operation could not be confirmed."""


class PowerSwitch(Protocol):
    async def state(self) -> str: ...
    async def set_power(self, enabled: bool) -> None: ...


class RecoveryJournal(Protocol):
    async def mark_pending(self, pending: bool) -> None: ...


class PowerController:
    """Never cut power without first persisting the recovery obligation."""

    def __init__(self, manager, switch: PowerSwitch, journal: RecoveryJournal,
                 *, off_seconds=5, confirmation_timeout=15, sleep=asyncio.sleep,
                 presence_lifecycle=None):
        if not 1 <= off_seconds <= 60 or confirmation_timeout <= 0:
            raise ValueError("Invalid power timing")
        self.manager = manager
        self.presence_lifecycle = presence_lifecycle
        self.switch = switch
        self.journal = journal
        self.off_seconds = off_seconds
        self.confirmation_timeout = confirmation_timeout
        self.sleep = sleep
        self.lock = asyncio.Lock()
        self.status = "idle"

    async def _set(self, enabled):
        expected = "on" if enabled else "off"
        async with asyncio.timeout(self.confirmation_timeout):
            await self.switch.set_power(enabled)
            while await self.switch.state() != expected:
                await self.sleep(.25)

    async def _restore(self):
        for _ in range(3):
            try:
                await self._set(True)
                return
            except Exception:
                continue
        raise PowerError("Power restoration not confirmed")

    async def restart(self, *, owner=None):
        if self.lock.locked():
            raise PowerError("Power operation already running")
        async with self.lock:
            active = self.manager.maintenance_owner
            if (active is not None or owner is not None or "maintenance" in self.manager.suspension_reasons) and (owner is None or owner is not active):
                raise PowerError("Exclusive maintenance required")
            if "manual" in self.manager.suspension_reasons:
                raise PowerError("Maintenance already active")
            async with asyncio.timeout(self.confirmation_timeout):
                if await self.switch.state() != "on":
                    raise PowerError("Power switch must initially be on")
            self.manager.suspend(reason="manual")
            pending = False
            restored = False
            try:
                await self.manager.drain()
                if self.presence_lifecycle is not None:
                    await self.presence_lifecycle.before_power()
                await self.journal.mark_pending(True)
                pending = True
                self.status = "cutting_power"
                try:
                    await self._set(False)
                    self.status = "power_off"
                    await self.sleep(self.off_seconds)
                finally:
                    self.status = "restoring_power"
                    await self._restore()
                    restored = True
                    await self.journal.mark_pending(False)
                self.status = "power_restored"
            except BaseException:
                self.status = "failed"
                raise
            finally:
                if not pending or restored:
                    self.manager.resume(reason="manual")

    async def recover_interrupted(self):
        """Explicit startup recovery for a previously persisted pending marker."""
        async with self.lock:
            self.manager.suspend(reason="manual")
            await self.manager.drain()
            self.status = "restoring_power"
            try:
                await self._restore()
                await self.journal.mark_pending(False)
            except BaseException:
                self.status = "failed"
                raise
            self.manager.resume(reason="manual")
            self.status = "power_restored"
