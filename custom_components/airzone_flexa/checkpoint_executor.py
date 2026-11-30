"""Resume register stages from a durable checkpoint without cycling power."""
from .restoration import plan, restoration_writes
from .recovery_checkpoint import STAGES
from .maintenance import Failure


class CheckpointExecutor:
    def __init__(self, executor, store, validate):
        self.executor = executor
        self.store = store
        self.validate = validate

    async def run(self, checkpoint, *, owner):
        """Caller owns maintenance and reconciles power before entering."""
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
            failures = await self.executor._batch(owner, stage.writes)
            if failures:
                return failures
            if stage.settle_seconds:
                await self.executor.sleep(stage.settle_seconds)
        await self.validate(checkpoint, owner)
        if checkpoint.stage != "verify":
            next_checkpoint = checkpoint.advance("verify")
            await self.store.save(next_checkpoint, expected=checkpoint)
            checkpoint = next_checkpoint
        failures = []
        for write in restoration_writes(checkpoint.settings):
            result = await manager.execute(
                write.address, presence_mask=write.presence,
                timeout=self.executor.timeout, max_attempts=1, owner=owner)
            observed = None if result.value is None else result.value & write.mask
            if result.status != "confirmed" or observed != write.value & write.mask:
                failures.append(Failure(write.address, write.value & write.mask,
                                        observed, "verification_failed"))
        if not failures:
            await self.store.save(None, expected=checkpoint)
        return failures
