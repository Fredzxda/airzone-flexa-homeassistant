"""Exclusive staged register maintenance; caller owns power and mode validation."""
import asyncio
from dataclasses import asdict, dataclass

from .restoration import plan, restoration_writes, ZoneSettings
from .registers import ZONE_STATE, ZONE_TARGET


@dataclass(frozen=True)
class Failure:
    address: int
    expected: int
    observed: int | None
    status: str


class MaintenanceExecutor:
    def __init__(self, manager, journal, *, rounds=3, timeout=12, sleep=asyncio.sleep):
        if rounds < 1 or timeout <= 0:
            raise ValueError("Invalid maintenance retry settings")
        self.manager = manager
        self.journal = journal
        self.rounds = rounds
        self.timeout = timeout
        self.sleep = sleep

    async def _batch(self, owner, writes, *, revalidate=None):
        pending = list(writes)
        failures = []
        for attempt in range(self.rounds):
            failures = []
            remaining = []
            for write in pending:
                result = await self.manager.execute(
                    write.address, value=write.value, mask=write.mask,
                    presence_mask=write.presence if revalidate is None else 0,
                    timeout=self.timeout, max_attempts=1, owner=owner)
                if result.status != "confirmed":
                    # Never proceed after a failed transfer without fresh
                    # stage-wide evidence in the durable recovery path.
                    if revalidate is not None:
                        await revalidate()
                    remaining.append(write)
                    failures.append(Failure(write.address, write.value & write.mask,
                                            None if result.value is None else result.value & write.mask,
                                            result.status))
            pending = remaining
            if not pending:
                break
            if attempt + 1 < self.rounds:
                await self.sleep(5)
                if revalidate is not None:
                    await revalidate()
        return failures

    async def _compensate(self, owner, settings):
        # Restore targets before state, even when some targets fail.
        writes = restoration_writes(settings)
        targets = tuple(w for w in writes if w.offset == ZONE_TARGET)
        states = tuple(w for w in writes if w.offset == ZONE_STATE)
        failures = await self._batch(owner, targets) + await self._batch(owner, states)
        if failures:
            return failures
        for write in writes:
            result = await self.manager.execute(
                write.address, presence_mask=write.presence, timeout=self.timeout,
                max_attempts=1, owner=owner)
            observed = None if result.value is None else result.value & write.mask
            if result.status != "confirmed" or observed != write.value & write.mask:
                failures.append(Failure(write.address, write.value & write.mask,
                                        observed, "verification_failed"))
        return failures

    async def run(self, settings, *, retry_only=False, owner=None, prepared=False):
        """Caller supplies verified settings; no power operation is performed here."""
        settings = tuple(settings)
        stages = plan(settings)
        owns = owner is None
        if owns:
            owner = self.manager.begin_maintenance()
        elif owner is not self.manager.maintenance_owner:
            raise RuntimeError("Invalid maintenance owner")
        resolved = False
        try:
            await self.manager.drain()
            if retry_only or prepared:
                saved = await self.journal.load()
                if saved is None or tuple(ZoneSettings(**z) for z in saved) != settings:
                    raise RuntimeError("Retry must match persisted snapshot")
            else:
                if await self.journal.load() is not None:
                    raise RuntimeError("Unresolved restoration already exists")
                await self.journal.save([asdict(z) for z in settings])
            stage_failures = []
            try:
                if not retry_only:
                    for stage in stages[:-2]:
                        stage_failures = await self._batch(owner, stage.writes)
                        if stage_failures:
                            break
                        await self.sleep(stage.settle_seconds)
            finally:
                failures = await self._compensate(owner, settings)
                if not failures:
                    await self.journal.save(None)
                    resolved = True
            return stage_failures, failures
        finally:
            if owns:
                self.manager.end_maintenance(owner, resolved=resolved)
