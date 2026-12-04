"""Explicit recovery of an absent or malformed electrical journal.

No electrical commands are issued. The user restores power independently.
The trusted runtime verifies controller identity; all mutations are serialized.
"""
import base64
import hashlib
import json
from dataclasses import dataclass

from .settings_repair_session import SettingsRepairSession
from .incident_store import deferrable_settings
from .repair_settings import RepairError
from .verified_store import CorruptJournalError, MissingJournalError, StorageError
from .registers import ZONE_PRESENCE, SYSTEM_MODE, MODE_MASK, present_zones


@dataclass(frozen=True)
class PowerDiagnostics:
    switch_state: str
    controller_confirmed: bool
    configured_zones: tuple[int, ...]
    present_zones: tuple[int, ...] | None
    mode: int | None
    checkpoint_present: bool | None
    legacy_present: bool | None
    obligations_digest: str

    @property
    def ready(self):
        return (self.switch_state in ("on", "manual")
                and self.controller_confirmed
                and self.present_zones is not None
                and set(self.configured_zones) <= set(self.present_zones)
                and self.mode in (0, 1, 3, 4)
                and self.checkpoint_present is not None
                and self.legacy_present is not None)


@dataclass(frozen=True)
class PowerJournalPreview:
    incident_id: str
    switch_id: str | None
    damage: str
    switch_state: str
    archived: bool
    diagnostics: PowerDiagnostics | None = None


class PowerJournalRepair(SettingsRepairSession):
    def __init__(self, startup, zones, verify_controller):
        # The shared session is used only for ownership and serialization;
        # its ordinary settings guard requires a journal, which is lost here.
        super().__init__(startup, zones, verify_controller)
        self.verify_controller = verify_controller
        self.journal = startup.journal
        self.store = self.journal.store
        if not self.store.require_existing:
            raise ValueError("Strict electrical journal required")
        if self.journal.switch_id is not None and (
                startup.power is None or startup.power.switch_health is None):
            raise ValueError("Configured switch requires supervision")
        if self.journal.switch_id is None and startup.power is not None:
            raise ValueError("Unexpected power controller")

    def _replacement(self):
        marker = {"pending": False, "switch_id": self.journal.switch_id}
        if self.journal.switch_id is not None:
            # Unknown history: require fresh supervision before another OFF.
            marker["incoherent"] = True
        return marker

    async def _damage(self):
        try:
            payload = await self.store.async_load()
        except MissingJournalError:
            return {"kind": "missing"}
        except CorruptJournalError:
            return {"kind": "corrupt",
                    "bytes": base64.b64encode(await self.store.read_corrupt()).decode("ascii")}
        if payload == self._replacement() and type(payload["pending"]) is bool and (
                "incoherent" not in payload or type(payload["incoherent"]) is bool):
            return None
        raise RepairError("Existing electrical evidence requires separate resolution")

    async def _incident(self, incident_id=None):
        data = await self.incidents.snapshot()
        active = data["active"]
        if active is None:
            if incident_id is not None:
                raise RepairError("Stale power repair")
            return None, None, False
        evidence = active["evidence"]
        if (active["reason"] != "invalid_power"
                or evidence.get("switch_id") != self.journal.switch_id
                or evidence.get("replacement") != self._replacement()
                or (incident_id is not None and incident_id != active["incident_id"])):
            raise RepairError("Separate or stale intervention")
        damage = evidence.get("damage")
        if not isinstance(damage, dict) or damage.get("kind") not in ("missing", "corrupt"):
            raise RepairError("Invalid original electrical evidence")
        if damage["kind"] == "corrupt":
            encoded = damage.get("bytes")
            if not isinstance(encoded, str):
                raise RepairError("Invalid archived electrical bytes")
            try:
                raw = base64.b64decode(encoded, validate=True)
            except ValueError as err:
                raise RepairError("Invalid archived electrical bytes") from err
            if len(raw) > 1024 * 1024:
                raise RepairError("Archived electrical journal too large")
        incident = await self.incidents.current_incident()
        if incident is None or incident.incident_id != active["incident_id"]:
            raise RepairError("Intervention changed")
        return incident, damage, active in data["archives"]

    async def _switch_state(self):
        if self.startup.power is None:
            return "manual"
        return await self.startup.power.switch.state()

    async def _verify_live(self, owner):
        if owner is not self.manager.repair_owner:
            raise RepairError("Exclusive repair authorization required")
        if await self._switch_state() not in ("on", "manual"):
            raise RepairError("Restore power manually before continuing")
        if await self.verify_controller(owner) is not True:
            raise RepairError("Controller identity or communication unconfirmed")
        # No writes or changes of mode, including when the Flexa is stopped.
        if await self.repair._read(owner, ZONE_PRESENCE) & self.repair.mask != self.repair.mask:
            raise RepairError("Configured zones missing")
        if await self.repair._read(owner, SYSTEM_MODE) & MODE_MASK not in (0, 1, 3, 4):
            raise RepairError("Unknown operating mode")
        if await self._switch_state() not in ("on", "manual"):
            raise RepairError("Electrical state changed")

    async def _diagnose(self, owner):
        """One on-demand, read-only observation under exclusive ownership."""
        if owner is not self.manager.repair_owner:
            raise RepairError("Exclusive repair authorization required")
        state = await self._switch_state()
        state = state if state in ("on", "off", "manual") else "unknown"
        controller = False
        present = mode = None
        if state in ("on", "manual"):
            controller = await self.verify_controller(owner) is True
            if controller:
                try:
                    present = present_zones(await self.repair._read(owner, ZONE_PRESENCE))
                except RepairError:
                    pass
                try:
                    mode = await self.repair._read(owner, SYSTEM_MODE) & MODE_MASK
                except RepairError:
                    pass
            current = await self._switch_state()
            current = current if current in ("on", "off", "manual") else "unknown"
            if current != state:
                state, controller, present, mode = current, False, None, None
        # A missing/unreadable settings peer is unknown, never empty. This UI
        # path requires both to be readable; do not infer or retire obligations.
        evidence = {}
        flags = []
        for name, load in (("checkpoint", self.startup.checkpoints.raw_checkpoint),
                           ("legacy", self.startup.legacy.load)):
            try:
                payload = await load()
            except (StorageError, ValueError, KeyError, TypeError):
                evidence[name] = {"unreadable": True}
                flags.append(None)
            else:
                evidence[name] = {"payload": payload}
                flags.append(payload is not None)
        digest = hashlib.sha256(json.dumps(evidence, sort_keys=True,
            separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()
        return PowerDiagnostics(state, controller, self.repair.zones,
            present, mode, *flags, digest)

    async def preview(self, *, inspect_live=False):
        async with self._owned() as (owner, _):
            await self.startup.inventory.validate_manifest()
            damage = await self._damage()
            active = (await self.incidents.snapshot())["active"]
            if active is None or deferrable_settings(active):
                if damage is None:
                    raise RepairError("No lost electrical journal")
                incident = await self.incidents.open_electrical("invalid_power", {
                    "switch_id": self.journal.switch_id, "damage": damage,
                    "replacement": self._replacement()})
                original, archived = damage, False
            else:
                incident, original, archived = await self._incident()
            if damage != original and not (damage is None and archived):
                raise RepairError("Electrical evidence changed")
            diagnostics = await self._diagnose(owner) if inspect_live else None
            return PowerJournalPreview(incident.incident_id, self.journal.switch_id,
                original["kind"], diagnostics.switch_state if diagnostics is not None
                else await self._switch_state(), archived, diagnostics)

    async def apply(self, incident_id, *, confirmed=False, approved_switch=None,
                    expected_preview=None):
        """Confirm physical restoration and reconstruct only approved evidence."""
        if confirmed is not True or approved_switch != self.journal.switch_id:
            raise RepairError("Explicit power and switch identity confirmation required")
        async with self._owned() as (owner, outcome):
            await self.startup.inventory.validate_manifest()
            incident, original, archived = await self._incident(incident_id)
            if incident is None:
                raise RepairError("Stale power repair")
            damage = await self._damage()
            if damage != original and not (damage is None and archived):
                raise RepairError("Electrical evidence changed")
            if expected_preview is not None:
                if (expected_preview.incident_id != incident.incident_id
                        or expected_preview.switch_id != self.journal.switch_id
                        or expected_preview.damage != original["kind"]
                        or expected_preview.archived != archived
                        or expected_preview.diagnostics is None
                        or not expected_preview.diagnostics.ready
                        or await self._diagnose(owner) != expected_preview.diagnostics):
                    raise RepairError("Electrical preview changed or incomplete")
            await self._verify_live(owner)
            await self.incidents.archive(incident)
            if await self._incident(incident_id) != (incident, original, True):
                raise RepairError("Electrical evidence not durably archived")
            await self._verify_live(owner)
            if await self._damage() != damage:
                raise RepairError("Electrical evidence changed")
            if damage is not None:
                if damage["kind"] == "missing":
                    await self.store.create_missing(self._replacement())
                else:
                    await self.store.replace_corrupt(self._replacement(),
                        expected=base64.b64decode(damage["bytes"], validate=True))
            if await self.journal.raw_marker() != self._replacement():
                raise RepairError("Electrical journal reconstruction unconfirmed")
            await self._verify_live(owner)
            if await self._incident(incident_id) != (incident, original, True):
                raise RepairError("Electrical approval changed")
            guard = None if self.startup.power is None else self.startup.power.switch_health
            if guard is not None:
                now = self.startup.power.clock()
                guard.invalidate(now)
                guard.hold_incoherence(now)
            await self.incidents.clear(incident, verified=True)
            remaining = await self.incidents.current_incident()
            outcome["resolved"] = True
        # The ordinary startup coordinator owns further settings obligations.
        # Do not silently restore/retire them as part of this electrical repair.
        return "incident" if remaining is not None else "power_repaired"
