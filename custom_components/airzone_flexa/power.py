"""Explicit, serialized power cycling with a durable recovery marker."""
import asyncio
from typing import Protocol


class PowerError(Exception):
    """Power operation could not be confirmed."""


class PreparationCancelled(PowerError):
    """Authorization refused before dispatching any electrical command."""


class PowerSwitch(Protocol):
    async def state(self) -> str: ...
    async def set_power(self, enabled: bool) -> None: ...


class RecoveryJournal(Protocol):
    async def mark_pending(self, pending: bool) -> None: ...


class PowerController:
    """Never cut power without first persisting the recovery obligation."""

    def __init__(self, manager, switch: PowerSwitch, journal: RecoveryJournal,
                 *, off_seconds=5, confirmation_timeout=15, sleep=asyncio.sleep,
                 presence_lifecycle=None, switch_health=None, clock=None,
                 allow_new_cut=None):
        if not 1 <= off_seconds <= 60 or confirmation_timeout <= 0:
            raise ValueError("Invalid power timing")
        self.manager = manager
        self.switch_health = switch_health
        self.clock = clock or (lambda: asyncio.get_running_loop().time())
        self.presence_lifecycle = presence_lifecycle
        self.switch = switch
        self.journal = journal
        self.off_seconds = off_seconds
        self.confirmation_timeout = confirmation_timeout
        self.sleep = sleep
        self.lock = asyncio.Lock()
        self.status = "idle"
        self._reservation = None
        self.allow_new_cut = allow_new_cut
        self.preparation_count = 0
        self.preparation_total = 0.0
        self.preparation_max = 0.0
        self.preparation_last = None
        self.authorization_expired = 0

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

    def _require_new_cut_allowed(self):
        if self.allow_new_cut is not None and not self.allow_new_cut():
            raise PreparationCancelled("Runtime closing; new cut prohibited")
        if self.manager.suspension_reasons & {"startup", "intervention"}:
            raise PowerError("New power cycle inhibited by unresolved intervention")
        # The production journal checks HA lifecycle synchronously. The
        # protocol also supports standalone test journals without HA.
        gate = getattr(self.journal, "require_new_cut_allowed", None)
        if gate is not None:
            gate()

    def require_restart_allowed(self):
        self._require_new_cut_allowed()
        if self.switch_health is not None and not self.switch_health.can_restart(self.clock()):
            raise PowerError("New power cycle inhibited by switch supervision")

    def reserve_restart(self):
        if self.lock.locked() or self.manager.maintenance_owner is not None:
            raise PowerError("Power preparation already active")
        self.require_restart_allowed()
        token = object()
        revision = self.switch_health.switch_revision if self.switch_health is not None else None
        self._reservation = (token, self.clock() + 30, revision)
        return token

    def cancel_reservation(self, token):
        if self._reservation is not None and self._reservation[0] is token:
            self._reservation = None

    def _check_reservation(self, reservation):
        token, deadline, revision = reservation
        if self.clock() >= deadline:
            self.authorization_expired += 1
            raise PreparationCancelled("Power authorization expired")
        if self.switch_health is not None and (
                self.switch_health.switch_revision != revision or self.switch_health.state != "on"):
            raise PreparationCancelled("Switch changed during power preparation")

    async def restart(self, *, owner=None, reservation=None):
        if self.lock.locked():
            raise PowerError("Power operation already running")
        async with self.lock:
            active = self.manager.maintenance_owner
            if (active is not None or owner is not None or "maintenance" in self.manager.suspension_reasons) and (owner is None or owner is not active):
                raise PowerError("Exclusive maintenance required")
            if "manual" in self.manager.suspension_reasons:
                raise PowerError("Maintenance already active")
            if reservation is None:
                if self.switch_health is not None and owner is not None:
                    raise PowerError("Maintenance requires prior power authorization")
                self.require_restart_allowed()
                revision = self.switch_health.switch_revision if self.switch_health is not None else None
                authorization = (object(), self.clock() + 30, revision)
            else:
                authorization = self._reservation
                if authorization is None or authorization[0] is not reservation:
                    raise PowerError("Invalid or consumed power authorization")
            self._reservation = None
            self._check_reservation(authorization)
            self._require_new_cut_allowed()
            async with asyncio.timeout(self.confirmation_timeout):
                if await self.switch.state() != "on":
                    raise PreparationCancelled("Power switch must initially be on")
            self.manager.suspend(reason="manual")
            pending = False
            restored = False
            supervising = False
            try:
                await self.manager.drain()
                if self.presence_lifecycle is not None:
                    await self.presence_lifecycle.before_power()
                self._check_reservation(authorization)
                if await self.switch.state() != "on":
                    raise PreparationCancelled("Power switch changed before cut")
                if hasattr(self.journal, "raw_marker"):
                    marker = await self.journal.raw_marker()
                    if marker is not None and (marker["pending"] or marker.get("incoherent", False)):
                        raise PowerError("Existing electrical obligation")
                self._require_new_cut_allowed()
                pending = True
                await self.journal.mark_pending(True)
                self.status = "cutting_power"
                dispatched = False
                try:
                    if await self.switch.state() != "on":
                        raise PreparationCancelled("Power switch changed before cut")
                    self._check_reservation(authorization)
                    # No await between this lifecycle check and OFF dispatch.
                    # Never apply this gate to emergency ON restoration.
                    self._require_new_cut_allowed()
                    duration = self.clock() - (authorization[1] - 30)
                    self.preparation_count += 1
                    self.preparation_total += duration
                    self.preparation_last = duration
                    self.preparation_max = max(self.preparation_max, duration)
                    if self.switch_health is not None:
                        self.switch_health.begin_power_operation(self.clock())
                        supervising = True
                    dispatched = True
                    await self._set(False)
                    self.status = "power_off"
                    await self.sleep(self.off_seconds)
                finally:
                    if dispatched:
                        self.status = "restoring_power"
                        await self._restore()
                    await self.journal.mark_pending(False)
                    restored = True
                self.status = "power_restored"
            except PreparationCancelled:
                self.status = "preparation_cancelled"
                raise
            except BaseException:
                self.status = "failed"
                raise
            finally:
                if supervising:
                    self.switch_health.end_power_operation(self.clock(), "on" if restored else "unknown")
                if not pending or restored:
                    self.manager.resume(reason="manual")

    async def recover_interrupted(self):
        """Explicit startup recovery for a previously persisted pending marker."""
        async with self.lock:
            self.manager.suspend(reason="manual")
            await self.manager.drain()
            self.status = "restoring_power"
            restored = False
            if self.switch_health is not None:
                self.switch_health.begin_power_operation(self.clock())
            try:
                await self._restore()
                await self.journal.mark_pending(False)
                restored = True
            except BaseException:
                self.status = "failed"
                raise
            finally:
                if self.switch_health is not None:
                    self.switch_health.end_power_operation(self.clock(), "on" if restored else "unknown")
            self.manager.resume(reason="manual")
            self.status = "power_restored"
