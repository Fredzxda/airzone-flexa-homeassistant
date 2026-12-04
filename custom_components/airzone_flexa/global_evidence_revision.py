"""Explicit evidence revisions before reconstruction starts.

Preserve prior byte snapshots and invalidate all electrical confirmations.
A lost readable settings/incident peer can be reconstructed from its last
archived payload. Divergent readable settings/incident peers require a later
conflict-resolution workflow, not silent replacement of an obligation.
"""
import base64
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass

from .global_recovery_record import GlobalRecoveryRecord, latest_readable_peer
from .global_journal_reconstruction import _same_payload
from .repair_settings import RepairError


@dataclass(frozen=True)
class EvidenceRevisionPreview:
    recovery_id: str
    revision: int
    phase: str
    previous_token: str
    token: str
    old_switch: str | None
    new_switch: str | None
    changes: tuple[tuple[str, str, str], ...]
    recoverable_peers: tuple[str, ...]
    conflicts: tuple[str, ...]
    pending_on: bool | None


class GlobalEvidenceRevision:
    def __init__(self, startup):
        self.startup = startup
        self.record = GlobalRecoveryRecord(startup)

    @asynccontextmanager
    async def _owned(self):
        power_lock = (nullcontext() if self.startup.power is None
                      else self.startup.power.lock)
        async with self.startup.lock, power_lock:
            yield

    async def _context(self):
        record = await self.record.load()
        if record is None or record["phase"] not in ("archived", "power_confirmed"):
            raise RepairError("Evidence revision before reconstruction required")
        inspector = self.record.inspector
        scope = inspector.scope()
        if any(scope[key] != record["scope"][key]
               for key in ("entry_id", "controller_id", "zones")):
            raise RepairError("Changed controller or zones require separate review")
        diagnosis = await inspector.inspect_locked()
        if diagnosis.token is None:
            raise RepairError("Evidence inaccessible or oversized")
        if diagnosis.token == record["token"] and scope == record["scope"]:
            raise RepairError("No changed global evidence")
        changes, recoverable, conflicts = [], [], []
        for old, observed in zip(record["evidence"], diagnosis.journals):
            name = observed.name
            if (old["digest"], old["status"], old["detail"]) != (
                    observed.digest, observed.status, observed.detail):
                changes.append((name, old["status"], observed.status))
            if observed.status not in ("readable", "missing", "malformed"):
                conflicts.append(name)
                continue
            if name not in ("checkpoint", "restoration", "incidents"):
                continue
            previous = latest_readable_peer(record, name)
            if previous is None:
                continue
            if observed.status in ("missing", "malformed"):
                recoverable.append(name)
            elif previous["digest"] != observed.digest:
                store = inspector.stores[name]
                before = store._decode(base64.b64decode(previous["bytes"], validate=True))
                now = store._decode(observed.raw)
                if not _same_payload(before, now):
                    conflicts.append(name)
        return record, diagnosis, EvidenceRevisionPreview(record["recovery_id"],
            len(record.get("evidence_history", [])), record["phase"], record["token"],
            diagnosis.token, record["scope"]["switch_id"], scope["switch_id"],
            tuple(changes), tuple(recoverable), tuple(conflicts), diagnosis.matching_pending_on)

    async def preview(self):
        async with self._owned():
            return (await self._context())[-1]

    async def revise(self, preview, *, confirmed=False):
        if confirmed is not True or not isinstance(preview, EvidenceRevisionPreview):
            raise RepairError("Explicit evidence revision confirmation required")
        async with self._owned():
            record, diagnosis, current = await self._context()
            if current != preview:
                raise RepairError("Global evidence revision preview changed")
            if current.conflicts:
                raise RepairError("Divergent or unsupported journals require separate review")
            await self.record.save_evidence_revision(record, diagnosis)
        return "global_recovery"
