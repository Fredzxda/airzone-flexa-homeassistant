"""Resume register stages from a durable checkpoint without cycling power."""
from .restoration import plan, restoration_writes
from .recovery_checkpoint import STAGES
from .maintenance import Failure
from .registers import ZONE_TARGET, ZONE_STATE


class CheckpointExecutor:
    def __init__(self, executor, store, validate, *, stage_presence=False):
        self.executor = executor
        self.store = store
        self.validate = validate
        self.stage_presence = stage_presence
        self.last_failure = None

    async def _batch(self, checkpoint, owner, writes):
        if not self.stage_presence:
            return await self.executor._batch(owner, writes)
        async def revalidate():
            await self.validate(checkpoint, owner)
            if await self.store.load() != checkpoint:
                raise RuntimeError("Checkpoint changed")
        failures = await self.executor._batch(owner, writes, revalidate=revalidate)
        if failures:
            self.last_failure = {"stage": checkpoint.stage, "address": failures[-1].address,
                                 "status": failures[-1].status}
        return failures

    async def run(self, checkpoint, *, owner):
        """Caller owns maintenance and reconciles power before entering."""
        self.last_failure = None
        manager = self.executor.manager
        if owner is None or owner is not manager.maintenance_owner:
            raise RuntimeError("Exclusive maintenance required")
        if await self.store.load() != checkpoint:
            raise RuntimeError("Checkpoint changed")
        if STAGES.index(checkpoint.stage) < STAGES.index("power_restored"):
            raise RuntimeError("Power reconciliation required")
        for stage in plan(checkpoint.settings):
            if STAGES.index(stage.name) < STAGES.index(checkpoint.stage):
                continue
            await self.validate(checkpoint, owner)
            if checkpoint.stage != stage.name:
                next_checkpoint = checkpoint.advance(stage.name)
                await self.store.save(next_checkpoint, expected=checkpoint)
                checkpoint = next_checkpoint
            failures = await self._batch(checkpoint, owner, stage.writes)
            if failures:
                return failures
            if stage.settle_seconds:
                await self.executor.sleep(stage.settle_seconds)
        await self.validate(checkpoint, owner)
        if checkpoint.stage != "verify":
            next_checkpoint = checkpoint.advance("verify")
            await self.store.save(next_checkpoint, expected=checkpoint)
            checkpoint = next_checkpoint
        writes = restoration_writes(checkpoint.settings)
        failures, mismatches = await self._verify(checkpoint, owner, writes)
        if failures and len(mismatches) == len(failures):
            # All final reads succeeded. Correct only confirmed discrepancies,
            # with targets before states, and at most one corrective pass.
            # Keep the durable stage at verify so interruption is resumable.
            for offset in (ZONE_TARGET, ZONE_STATE):
                group = tuple(write for write in mismatches if write.offset == offset)
                if not group:
                    continue
                await self.validate(checkpoint, owner)
                if await self.store.load() != checkpoint:
                    raise RuntimeError("Checkpoint changed")
                failures = await self._batch(checkpoint, owner, group)
                if failures:
                    return failures
            await self.validate(checkpoint, owner)
            failures, _ = await self._verify(checkpoint, owner, writes)
        if not failures:
            await self.validate(checkpoint, owner)
            await self.store.save(None, expected=checkpoint)
            self.last_failure = None
        return failures

    async def _verify(self, checkpoint, owner, writes):
        failures = []
        mismatches = []
        for write in writes:
            result = await self.executor.manager.execute(
                write.address, presence_mask=0 if self.stage_presence else write.presence,
                timeout=self.executor.timeout, max_attempts=3 if self.stage_presence else 1, owner=owner)
            observed = None if result.value is None else result.value & write.mask
            expected = write.value & write.mask
            if result.status != "confirmed" or observed is None:
                if self.stage_presence:
                    await self.validate(checkpoint, owner)
                    if await self.store.load() != checkpoint:
                        raise RuntimeError("Checkpoint changed")
                failures.append(Failure(write.address, expected, observed,
                                        "verification_unavailable"))
                self.last_failure = {"stage": checkpoint.stage, "address": write.address,
                                     "status": "verification_unavailable"}
            elif observed != expected:
                failures.append(Failure(write.address, expected, observed,
                                        "verification_mismatch"))
                mismatches.append(write)
                self.last_failure = {"stage": checkpoint.stage, "address": write.address,
                                     "status": "verification_mismatch"}
        return failures, mismatches
