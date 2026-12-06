"""Resolve conflicting or invalid settings snapshots without a new power cycle."""
import json
from dataclasses import dataclass

from .settings_repair_session import SettingsRepairSession
from .repair_settings import RepairError
from .restoration import ZoneSettings, plan
from .historical_settings import historical_settings
from .legacy_retirement import LegacyRetirement
from .checkpoint_retirement import CheckpointRetirement
from .incident_closure import SettingsIncidentClosure
from .reconciliation import RecoveryInventory


@dataclass(frozen=True)
class SettingsConflictPreview:
    incident_id: str
    mode: int
    checkpoint: tuple[ZoneSettings, ...] | None
    legacy: tuple[ZoneSettings, ...] | None
    live: tuple[ZoneSettings, ...]
    approved: tuple[ZoneSettings, ...] | None
    invalid_sources: tuple[str, ...]
    checkpoint_switch: str | None = None
    checkpoint_historical: bool = False
    current_switch: str | None = None
    electrical_revision: int = 0
    superseded: tuple | None = None
    approval_revision: int = 0


def _same(left, right):
    # JSON comparison preserves distinctions such as true versus 1.
    return json.dumps(left, sort_keys=True, allow_nan=False) == json.dumps(
        right, sort_keys=True, allow_nan=False)


class ConflictingSettingsRepair(SettingsRepairSession):
    def __init__(self, startup, zones, verify_power, *, single_source=None):
        super().__init__(startup, zones, verify_power)
        if single_source not in (None, "legacy", "prepared"):
            raise ValueError("Invalid singleton review scope")
        self.single_source = single_source
        self.checkpoints = startup.checkpoints
        self.legacy = startup.legacy
        self.power = startup.journal
        legacy = LegacyRetirement(self.incidents, self.legacy, self.checkpoints,
                                  self.power, self.repair)
        checkpoint = CheckpointRetirement(self.incidents, self.checkpoints, self.power,
                                          self.legacy, self.repair)
        inventory = RecoveryInventory(self.manager, self.power, self.checkpoints,
                                      self.legacy, self.incidents)
        self.closure = SettingsIncidentClosure(self.incidents, legacy, checkpoint,
                                              inventory, self.repair)

    async def _raw(self):
        await self.startup.inventory.validate()
        if not await self._power_confirmed():
            raise RepairError("Electrical safety not confirmed")
        return {"checkpoint": await self.checkpoints.raw_checkpoint(),
                "legacy": await self.legacy.load()}

    def _candidates(self, raw, mode):
        invalid = []
        checkpoint = legacy = None
        checkpoint_switch = None
        historical = False
        if raw["checkpoint"] is not None:
            try:
                saved = historical_settings(raw["checkpoint"],
                    controller_id=self.checkpoints.identity["controller_id"],
                    zones=self.repair.zones)
                if saved.mode != mode:
                    raise ValueError("Saved operating mode differs")
                checkpoint = saved.settings
                checkpoint_switch = saved.switch_id
                historical = saved.switch_id != self.power.switch_id
            except (ValueError, KeyError, TypeError, AttributeError):
                invalid.append("checkpoint")
        if raw["legacy"] is not None:
            try:
                if not isinstance(raw["legacy"], list):
                    raise ValueError("Invalid legacy snapshot")
                if any(not isinstance(z, dict) or set(z) != {
                        "zone", "minimum", "maximum", "target", "state"}
                       or any(type(v) is not int for v in z.values())
                       for z in raw["legacy"]):
                    raise ValueError("Invalid legacy zone")
                legacy = tuple(sorted((ZoneSettings(**z) for z in raw["legacy"]),
                                      key=lambda z: z.zone))
                plan(legacy)
                if tuple(z.zone for z in legacy) != self.repair.zones:
                    raise ValueError("Incomplete legacy zones")
            except (ValueError, KeyError, TypeError, AttributeError):
                legacy = None
                invalid.append("legacy")
        return checkpoint, legacy, tuple(invalid), checkpoint_switch, historical

    async def _incident(self, incident_id=None):
        data = await self.incidents.snapshot()
        active = data["active"]
        if active is None:
            if incident_id is not None:
                raise RepairError("Stale intervention")
            return None, None
        evidence = active["evidence"]
        if (active["reason"] != "invalid_settings"
                or evidence.get("kind") != "conflicting_settings"
                or set(evidence) != {"kind", "checkpoint", "legacy"}
                or (incident_id is not None and active["incident_id"] != incident_id)):
            raise RepairError("Separate or stale intervention")
        incident = await self.incidents.current_incident()
        if incident is None or incident.incident_id != active["incident_id"]:
            raise RepairError("Intervention changed")
        return incident, {name: evidence[name] for name in ("checkpoint", "legacy")}

    @staticmethod
    def _require_unchanged(current, original, *, approved):
        # Only an approved, already archived retirement may leave a source empty.
        for name in ("checkpoint", "legacy"):
            if not _same(current[name], original[name]) and not (
                    approved and current[name] is None):
                raise RepairError("Settings evidence changed")

    async def preview(self, *, mode=None):
        async with self._owned() as (owner, _):
            current = await self._raw()
            incident, original = await self._incident()
            mode = await self._preview_mode(owner, mode)
            live = await self.repair.read_live(owner=owner, mode=mode)
            superseded = None
            if incident is None:
                original = current
                checkpoint, legacy, invalid, checkpoint_switch, historical = self._candidates(original, mode)
                singleton = (
                    self.single_source == "legacy" and original["checkpoint"] is None
                    and original["legacy"] is not None
                    or self.single_source == "prepared" and original["legacy"] is None
                    and isinstance(original["checkpoint"], dict)
                    and original["checkpoint"].get("stage") == "prepared"
                    and original["checkpoint"].get("switch_id") is not None)
                if not singleton and not invalid and not historical and (checkpoint is None or legacy is None):
                    raise RepairError("No conflicting or invalid settings obligation")
                if self.single_source is not None and not singleton:
                    raise RepairError("Original single-source obligation changed")
                incident = await self.incidents.open("invalid_settings",
                    {"kind": "conflicting_settings", **original})
                approved = None
            else:
                prepared = await self.incidents.prepared_settings(incident)
                self._require_unchanged(current, original, approved=prepared is not None)
                superseded = prepared if self._incompatible(prepared, mode, live) else None
                approved = None if prepared is None or superseded is not None else prepared[1]
                checkpoint, legacy, invalid, checkpoint_switch, historical = self._candidates(original, mode)
            return SettingsConflictPreview(incident.incident_id, mode, checkpoint,
                                           legacy, live, approved, invalid,
                                           checkpoint_switch, historical, self.power.switch_id,
                                           await self.incidents.electrical_revision(), superseded,
                                           await self.incidents.approval_revision(incident))

    async def apply(self, incident_id, *, mode, settings=None, confirmed=False,
                    expected_preview=None):
        if confirmed is not True:
            raise RepairError("Explicit user confirmation required")
        async with self._owned() as (owner, outcome):
            current = await self._raw()
            incident, original = await self._incident(incident_id)
            if incident is None:
                raise RepairError("Stale intervention")
            prepared = await self.incidents.prepared_settings(incident)
            self._require_unchanged(current, original, approved=prepared is not None)
            if expected_preview is not None and expected_preview.current_switch != self.power.switch_id:
                raise RepairError("Configured switch changed since preview")
            replacing = await self._check_preview(owner, incident, mode, prepared, expected_preview)
            if prepared is None or replacing:
                if settings is None:
                    raise RepairError("Complete approved settings required")
                settings = tuple(settings)
                # Validate and archive both original snapshots before Modbus writes.
                await self.repair._validate(owner, settings, mode)
                await self.incidents.archive(incident)
                if original["checkpoint"] is not None:
                    await self.incidents.archive_checkpoint(incident, original["checkpoint"])
                if original["legacy"] is not None:
                    await self.incidents.archive_legacy(incident, original["legacy"])
            elif settings is not None or prepared[0] != mode:
                raise RepairError("Resume the saved approval without changes")
            evidence = await self.incidents.snapshot()
            if (evidence["active"] not in evidence["archives"]
                    or evidence.get("checkpoint_evidence", {}).get(incident_id) != original["checkpoint"]
                    or evidence.get("legacy_evidence", {}).get(incident_id) != original["legacy"]):
                raise RepairError("Original settings evidence not archived")
            if replacing:
                await self.incidents.prepare_settings(incident, settings, mode=mode,
                    zones=self.repair.zones, replace_expected=prepared,
                    expected_revision=expected_preview.approval_revision)
                settings = None
            await self.durable.restore(incident, owner=owner, mode=mode, settings=settings)
            self._require_unchanged(await self._raw(), original, approved=True)
            await self.closure.close(incident, owner=owner)
            outcome["resolved"] = True
        return await self.startup.retry()
