"""Complete a verified global recovery and resume ordinary startup.

Persist release intent, archive the complete record, restore the ready
manifest and remove the active hold, in that order. Never qualify a new cut.
"""
from dataclasses import dataclass
import hashlib
import json

from .global_obligation_retirement import GlobalObligationRetirement
from .global_journal_reconstruction import _same_payload
from .repair_settings import RepairError
from .verified_store import StorageError


@dataclass(frozen=True)
class ReleasePreview:
    recovery_id: str
    token: str
    phase: str
    record_digest: str
    archived: bool
    inventory_ready: bool
    expected_status: str


class GlobalRecoveryRelease(GlobalObligationRetirement):
    def _archive_store(self, record):
        return self.startup.inventory._store(
            "global_recovery_archive_" + record["recovery_id"])

    @staticmethod
    def _digest(record):
        return hashlib.sha256(json.dumps(record, sort_keys=True,
            separators=(",", ":"), allow_nan=False).encode()).hexdigest()

    async def _release_context(self, owner):
        record = await self.record.load()
        if (record is None or record["phase"] not in ("obligations_reconciled", "releasing")
                or record["scope"] != self.record.inspector.scope()):
            raise RepairError("Reconciled global recovery required")
        _, baseline, targets, _, retained, _ = self._retirement_plan(record)
        if retained:
            raise RepairError("Unresolved incident prevents release")
        marked = baseline["inventory"]
        ready = {key: value for key, value in marked.items() if key != "global_recovery_id"}
        if not self.startup.inventory.is_ready_manifest(ready):
            raise RepairError("Invalid final inventory")
        archive = await self._archive_store(record).async_load()
        frozen = {**record, "phase": "releasing"}
        if archive is not None and not _same_payload(archive, frozen):
            raise RepairError("Final recovery archive differs from release intent")

        async def observe():
            observations = []
            manifest_ready = False
            for name, store in self.record.inspector.stores.items():
                async with store.lock:
                    item = await self._observe_locked(name, store)
                    if item.raw is None:
                        raise RepairError("Final journal unavailable: " + name)
                    payload = store._decode(item.raw)
                expected = targets.get(name, baseline[name])
                if name == "inventory" and _same_payload(payload, ready):
                    if record["phase"] != "releasing" or archive is None:
                        raise RepairError("Inventory released before verified archive")
                    manifest_ready = True
                elif not _same_payload(payload, expected):
                    raise RepairError("Final journal differs from verified target: " + name)
                observations.append(item)
            return tuple(observations), manifest_ready

        observed, manifest_ready = await observe()
        power = next(item for item in observed if item.name == "power")
        await self._physical(owner, record, power)
        await self._verify_live(owner, record)
        if (await observe() != (observed, manifest_ready)
                or await self.record.load() != record
                or await self._archive_store(record).async_load() != archive):
            raise RepairError("Final release conditions changed")
        return record, marked, ready, ReleasePreview(
            record["recovery_id"], record["token"], record["phase"], self._digest(record),
            archive is not None, manifest_ready,
            "normal" if record["scope"]["switch_id"] is None else "degraded")

    async def preview(self):
        async with self._owned() as (owner, _):
            return (await self._release_context(owner))[-1]

    async def release(self, preview, *, confirmed=False):
        if confirmed is not True or not isinstance(preview, ReleasePreview):
            raise RepairError("Explicit final recovery release required")
        async with self._owned() as (owner, outcome):
            record, marked, ready, current = await self._release_context(owner)
            if current != preview:
                raise RepairError("Final release preview changed")
            if record["phase"] != "releasing":
                record = await self.record.begin_release(record)
            archive = self._archive_store(record)
            existing = await archive.async_load()
            if existing is None:
                strict = self.startup.inventory._store(
                    "global_recovery_archive_" + record["recovery_id"], require_existing=True)
                await strict.create_missing(record)
            if await archive.async_load() != record:
                raise StorageError("Final recovery archive unverified")
            latest, marked, ready, current = await self._release_context(owner)
            if latest != record or not current.archived:
                raise RepairError("Final release intent changed")
            if not current.inventory_ready:
                await self.record.inspector.stores["inventory"].replace_payload(
                    ready, expected=marked)
            latest, _, _, current = await self._release_context(owner)
            if latest != record or not current.archived or not current.inventory_ready:
                raise RepairError("Final release incomplete")
            guard = None if self.startup.power is None else self.startup.power.switch_health
            if guard is not None:
                now = self.startup.power.clock()
                guard.invalidate(now)
                guard.hold_incoherence(now)
            # Last persistent action: the independent archive and verified
            # ready manifest already exist. Startup remains suspended until
            # the ordinary startup gate runs again.
            strict = self.startup.inventory._store("global_recovery", require_existing=True)
            await strict.remove_expected(expected=record)
            outcome["resolved"] = True
        return await self.startup.retry()
