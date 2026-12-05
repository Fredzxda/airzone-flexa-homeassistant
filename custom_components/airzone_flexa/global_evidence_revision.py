"""Explicit evidence revisions before reconstruction starts.

Preserve prior byte snapshots and invalidate all electrical confirmations.
A lost readable settings/incident peer can be reconstructed from its last
archived payload. A separate explicit conflict review may retain a changed
readable snapshot without dropping unresolved incident obligations.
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


@dataclass(frozen=True)
class ReadableConflict:
    name: str
    previous_digest: str | None
    current_digest: str | None
    allowed: bool
    reason: str


@dataclass(frozen=True)
class ReadableConflictPreview:
    evidence: EvidenceRevisionPreview
    conflicts: tuple[ReadableConflict, ...]


def _contains_all_incident_evidence(before, after):
    """Conservative monotonic extension; never infer that an incident closed."""
    def unresolved(data):
        return ([data["active"]] if data["active"] is not None else []) + data.get("deferred", [])
    if any(not any(_same_payload(old, item) for item in unresolved(after))
           for old in unresolved(before)):
        return False
    if not _same_payload(before.get("history_loss_review"), after.get("history_loss_review")):
        return False
    if after.get("electrical_revision", 0) < before.get("electrical_revision", 0):
        return False
    # Keep exact order and contents of existing archive/approval history.
    if not _same_payload(before["archives"], after["archives"][:len(before["archives"])]):
        return False
    for key in ("repairs", "approval_history"):
        old = before.get(key, {})
        new = after.get(key, {})
        if any(name not in new or not _same_payload(value, new[name])
               for name, value in old.items()):
            return False
    # A same-ID record with a conflicting body is not an additive change.
    by_id = {}
    for item in [*after["archives"], *unresolved(after)]:
        iid = item["incident_id"]
        if iid in by_id and not _same_payload(by_id[iid], item):
            return False
        by_id[iid] = item
    known = {"active", "deferred", "archives", "repairs", "approval_history",
             "electrical_revision", "history_loss_review"}
    # Preserve all other metadata exactly, including unfamiliar receipt types.
    return _same_payload({k: v for k, v in before.items() if k not in known},
                         {k: v for k, v in after.items() if k not in known})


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

    async def _conflict_context(self):
        record, diagnosis, preview = await self._context()
        if not preview.conflicts:
            raise RepairError("No readable journal conflict")
        by_name = {j.name: j for j in diagnosis.journals}
        items = []
        for name in preview.conflicts:
            current = by_name[name]
            previous = latest_readable_peer(record, name)
            prior = None if previous is None else previous["digest"]
            allowed = (name in ("checkpoint", "restoration", "incidents")
                       and previous is not None and current.status == "readable")
            reason = "retain_current_snapshot_and_archived_candidate" if allowed else "unsupported_evidence"
            if allowed and name == "incidents":
                store = self.record.inspector.stores[name]
                before = self.startup.incidents.validate_payload(store._decode(
                    base64.b64decode(previous["bytes"], validate=True)))
                after = self.startup.incidents.validate_payload(store._decode(current.raw))
                allowed = _contains_all_incident_evidence(before, after)
                reason = "all_incident_evidence_preserved" if allowed else "incident_or_approval_conflict"
            items.append(ReadableConflict(name, prior, current.digest, allowed, reason))
        return record, diagnosis, ReadableConflictPreview(preview, tuple(items))

    async def conflict_preview(self):
        async with self._owned():
            return (await self._conflict_context())[-1]

    async def review_conflicts(self, preview, *, confirmed=False):
        if confirmed is not True or not isinstance(preview, ReadableConflictPreview):
            raise RepairError("Explicit readable conflict confirmation required")
        async with self._owned():
            record, diagnosis, current = await self._conflict_context()
            if current != preview:
                raise RepairError("Readable conflict preview changed")
            if not all(item.allowed for item in current.conflicts):
                raise RepairError("Unresolved incident or unsupported evidence conflict")
            decisions = [{"name": item.name, "previous_digest": item.previous_digest,
                          "current_digest": item.current_digest} for item in current.conflicts]
            await self.record.save_evidence_revision(record, diagnosis, conflict_review=decisions)
        return "global_recovery"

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
