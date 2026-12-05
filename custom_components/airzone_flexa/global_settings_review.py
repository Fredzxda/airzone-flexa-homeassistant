"""Select and durably approve settings after global journal reconstruction.

Only unresolved incident approvals can be reused as approvals. Old snapshots
are candidates, never recovery-stage authority. This component is read-only
with respect to hardware and the five peer journals.
"""
import base64
from dataclasses import asdict, dataclass

from .global_journal_reconstruction import GlobalJournalReconstruction
from .historical_settings import historical_settings
from .incident_store import deferrable_settings
from .repair_settings import RepairError
from .restoration import ZoneSettings


@dataclass(frozen=True)
class SettingsCandidate:
    source: str
    settings: tuple[ZoneSettings, ...]
    compatible: bool
    saved_mode: int | None = None
    incident_id: str | None = None


@dataclass(frozen=True)
class GlobalSettingsPreview:
    recovery_id: str
    token: str
    mode: int
    live: tuple[ZoneSettings, ...]
    candidates: tuple[SettingsCandidate, ...]
    previous: SettingsCandidate | None
    unresolved: tuple[str, ...]
    history_review: bool
    peer_revision: int = 0

    @property
    def preferred(self):
        return self.previous if self.previous is not None and self.previous.compatible else None


class GlobalSettingsReview(GlobalJournalReconstruction):
    async def _power_confirmed(self):
        # SettingsRepair uses this no-argument guard on every live read.
        # The trusted callback takes the current exclusive repair owner.
        return (await self._switch_state() in ("on", "manual")
                and self.manager.repair_owner is not None
                and await self.verify_controller(self.manager.repair_owner) is True)

    async def _context(self, owner):
        record = await self.record.load()
        if record is None or record["phase"] != "reconstructed":
            raise RepairError("Reconstructed global journals required")
        if record["scope"] != self.record.inspector.scope():
            raise RepairError("Global recovery scope changed")
        evidence, targets = self._plan(record)
        actions, power = await self._progress(record, evidence, targets)
        if any(action == "write" for _, action in actions):
            raise RepairError("Reconstructed journal changed")
        physical = await self._physical(owner, record, power)
        if physical.mode == 0:
            raise RepairError("Flexa stopped; select a supported operating mode manually")
        live = await self.repair.read_live(owner=owner, mode=physical.mode)
        data = await self.startup.incidents.snapshot()
        records = ([data["active"]] if data["active"] is not None else []) + data.get("deferred", [])
        settings_owner = next((r for r in records if deferrable_settings(r)), None)
        candidates = []
        previous = None
        def add(source, settings, mode=None, incident_id=None):
            settings = tuple(sorted(settings, key=lambda z: z.zone))
            compatible = not self._incompatible((physical.mode if mode is None else mode,
                                                  settings), physical.mode, live)
            candidate = SettingsCandidate(source, settings, compatible, mode, incident_id)
            candidates.append(candidate)
            return candidate

        if settings_owner is not None:
            incident_id = settings_owner["incident_id"]
            saved = data["repairs"].get(incident_id)
            if saved is not None:
                mode, settings = self.startup.incidents._decode_repair(saved)
                previous = add("saved_approval", settings, mode, incident_id)

        def add_checkpoint(source, raw):
            if raw is not None:
                try:
                    saved = historical_settings(raw, controller_id=record["scope"]["controller_id"],
                                                zones=self.repair.zones)
                except (ValueError, KeyError, TypeError, AttributeError):
                    return
                add(source, saved.settings, saved.mode)

        def add_legacy(source, raw):
            if raw is not None:
                try:
                    _, settings = self.startup.incidents._decode_repair(
                        {"mode": physical.mode, "settings": raw})
                except (ValueError, KeyError, TypeError, AttributeError):
                    return
                add(source, settings)

        checkpoint = await self.startup.checkpoints.raw_checkpoint()
        legacy = await self.startup.legacy.load()
        add_checkpoint("checkpoint", checkpoint)
        add_legacy("restoration", legacy)
        # An explicitly reviewed snapshot conflict does not authorize an old
        # checkpoint stage. Offer the displaced bytes only as settings candidates.
        snapshots = [*record.get("evidence_history", []), record]
        for index, snapshot in enumerate(snapshots):
            for decision in snapshot.get("conflict_review", []):
                name = decision["name"]
                if name not in ("checkpoint", "restoration"):
                    continue
                earlier = next((item for prior in reversed(snapshots[:index])
                    for item in prior["evidence"] if item["name"] == name
                    and item["status"] == "readable"
                    and item["digest"] == decision["previous_digest"]), None)
                if earlier is None:
                    raise RepairError("Archived conflict candidate unavailable")
                store = self.record.inspector.stores[name]
                payload = store._decode(base64.b64decode(earlier["bytes"], validate=True))
                source = f"archived_{name}_{index}"
                if name == "checkpoint":
                    add_checkpoint(source, payload["checkpoint"])
                else:
                    add_legacy(source, payload["settings"])
        # When a peer was lost, an unresolved settings incident may still
        # contain its original snapshot. Never pick a closed historical repair.
        if settings_owner is not None and settings_owner["evidence"].get("kind") == "conflicting_settings":
            original = settings_owner["evidence"]
            if checkpoint is None:
                add_checkpoint("incident_checkpoint", original.get("checkpoint"))
            if legacy is None:
                add_legacy("incident_restoration", original.get("legacy"))
        add("live", live)
        # Verify the durable peers again after the live reads.
        if (await self._progress(record, evidence, targets))[0] != actions or await self.record.load() != record:
            raise RepairError("Global recovery evidence changed")
        return record, GlobalSettingsPreview(record["recovery_id"], record["token"],
            physical.mode, live, tuple(candidates), previous,
            tuple(r["incident_id"] for r in records), data.get("history_loss_review") is not None,
            len(record.get("peer_repair_history", [])))

    async def preview(self):
        async with self._owned() as (owner, _):
            _, preview = await self._context(owner)
            return preview

    async def approve(self, preview, *, source, settings=None, confirmed=False,
                      replace_previous=False):
        if confirmed is not True or not isinstance(preview, GlobalSettingsPreview):
            raise RepairError("Explicit global settings confirmation required")
        async with self._owned() as (owner, _):
            record, current = await self._context(owner)
            if current != preview:
                raise RepairError("Global settings preview changed")
            previous = current.previous
            if previous is not None and previous.compatible:
                if source != "saved_approval" or settings is not None or replace_previous:
                    raise RepairError("Resume the compatible saved approval")
            elif previous is not None and replace_previous is not True:
                raise RepairError("Explicit replacement of incompatible saved approval required")
            elif previous is None and replace_previous:
                raise RepairError("No previous approval to replace")
            if source == "custom":
                if settings is None:
                    raise RepairError("Complete custom settings required")
                chosen = tuple(settings)
                # Refuse noninteger values before validation or persistence.
                if any(not isinstance(z, ZoneSettings) or
                       any(type(v) is not int for v in asdict(z).values()) for z in chosen):
                    raise RepairError("Invalid custom settings")
                chosen = tuple(sorted(chosen, key=lambda z: z.zone))
            else:
                candidate = next((c for c in current.candidates if c.source == source), None)
                if candidate is None or not candidate.compatible or settings is not None:
                    raise RepairError("Invalid or incompatible settings source")
                chosen = candidate.settings
            if tuple(z.zone for z in chosen) != self.repair.zones:
                raise RepairError("Incomplete configured-zone settings")
            await self.repair._validate(owner, chosen, current.mode)
            # Guard again against state/evidence drift during verification.
            latest_record, latest = await self._context(owner)
            if latest_record != record or latest != current:
                raise RepairError("Global settings or evidence changed")
            approval = {"mode": current.mode, "settings": [asdict(z) for z in chosen],
                        "source": source, "previous_incident": None if previous is None
                        else previous.incident_id, "reapproved": replace_previous is True}
            await self.record.save_settings_approval(record, approval)
        return "global_recovery"
