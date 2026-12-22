"""Serialized checkpoint storage. Caller must await persistence before side effects."""
import asyncio
from .verified_store import VerifiedStore
from .recovery_checkpoint import RecoveryCheckpoint


class CheckpointStore:
    def __init__(self, hass, entry_id, *, controller_id, switch_id, zones, require_existing=False):
        self.store = VerifiedStore(hass, 1, f"airzone_flexa.{entry_id}.checkpoint",
                                   require_existing=require_existing)
        self.identity = dict(controller_id=controller_id, switch_id=switch_id,
                             zones=tuple(zones))
        self.lock = asyncio.Lock()
        self.hass = hass
        self.entry_id = entry_id

    async def load(self):
        async with self.lock:
            data = await self.store.async_load()
            if data is None or data == {"checkpoint": None}:
                return None
            return RecoveryCheckpoint.restore(data["checkpoint"], **self.identity)

    async def save(self, checkpoint, *, expected):
        async with self.lock:
            data = await self.store.async_load()
            current = None if data is None or data == {"checkpoint": None} else (
                RecoveryCheckpoint.restore(data["checkpoint"], **self.identity))
            if current != expected:
                raise RuntimeError("Checkpoint changed")
            if checkpoint is None:
                if current is None or current.stage != "verify":
                    raise ValueError("Cannot clear unfinished checkpoint")
            else:
                RecoveryCheckpoint.restore(checkpoint.export(), **self.identity)
                if current is None:
                    if checkpoint.stage != "prepared":
                        raise ValueError("Expected initial checkpoint")
                elif current.advance(checkpoint.stage) != checkpoint:
                    raise ValueError("Checkpoint snapshot changed")
            await self.store.async_save({"checkpoint": None if checkpoint is None
                                         else checkpoint.export()})

    async def cancel_manual(self, *, expected):
        """Caller has verified live settings; CAS prevents clearing another recovery."""
        async with self.lock:
            data = await self.store.async_load()
            current = None if data is None or data == {"checkpoint": None} else (
                RecoveryCheckpoint.restore(data["checkpoint"], **self.identity))
            if current is None or current != expected:
                raise RuntimeError("Checkpoint changed")
            if current.switch_id is not None or current.stage != "prepared":
                raise ValueError("Only unstarted manual recovery may be cancelled")
            await self.store.async_save({"checkpoint": None})

    async def retire_repaired(self, *, expected, verified=False):
        """Retire an exact archived checkpoint after independent live verification."""
        if verified is not True or expected is None:
            raise ValueError("Verified checkpoint required")
        async with self.lock:
            data = await self.store.async_load()
            if data is None or data == {"checkpoint": None}:
                raise RuntimeError("Checkpoint changed")
            if data["checkpoint"] != expected:
                raise RuntimeError("Checkpoint changed")
            await self.store.async_save({"checkpoint": None})

    async def raw_checkpoint(self):
        """Read even invalid snapshots for explicit archival, never for replay."""
        from copy import deepcopy
        async with self.lock:
            data = await self.store.async_load()
            return None if data is None else deepcopy(data["checkpoint"])

    async def cancel_unstarted(self, *, expected, no_dispatch=False):
        """Only for the live owner that knows no electrical command was dispatched."""
        if no_dispatch is not True:
            raise ValueError("Explicit no-dispatch evidence required")
        async with self.lock:
            data = await self.store.async_load()
            current = None if data is None or data == {"checkpoint": None} else (
                RecoveryCheckpoint.restore(data["checkpoint"], **self.identity))
            if current is None or current != expected:
                raise RuntimeError("Checkpoint changed")
            if current.switch_id is None or current.stage not in ("prepared", "power_started"):
                raise ValueError("Not an unstarted automatic recovery")
            await self.store.async_save({"checkpoint": None})


    async def abandon(self, *, expected):
        """Archive exact settings before retiring a post-power checkpoint.

        Separate immutable archive per recovery; a crash before retirement
        leaves the active obligation intact. Never modify electrical journals.
        """
        async with self.lock:
            data = await self.store.async_load()
            if data is None or data == {"checkpoint": None}:
                raise RuntimeError("Checkpoint changed")
            current = RecoveryCheckpoint.restore(data["checkpoint"], **self.identity)
            if current != expected or current.stage in ("prepared", "power_started"):
                raise ValueError("Only confirmed post-power restoration can be abandoned")
            archive = VerifiedStore(self.hass, 1,
                f"airzone_flexa.{self.entry_id}.abandoned.{current.recovery_id}")
            payload = {"reason": "operator_abandoned", "checkpoint": current.export()}
            previous = await archive.async_load()
            if previous is None:
                await archive.async_save(payload)
            elif previous != payload:
                raise RuntimeError("Existing abandonment archive differs")
            await self.store.async_save({"checkpoint": None})
