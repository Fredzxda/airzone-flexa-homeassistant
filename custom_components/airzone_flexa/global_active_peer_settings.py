"""Reapprove or restore settings while a durable roll-forward is paused.

The existing retirement intent and its exact preimages remain unchanged.
A reconstructed electrical marker is mandatory before register writes.
"""
from dataclasses import asdict, dataclass

from .global_late_peer_repair import GlobalLatePeerRepair
from .repair_settings import RepairError
from .restoration import ZoneSettings


@dataclass(frozen=True)
class ActivePeerSettingsPreview:
    recovery_id: str
    intent_token: str
    observed_token: str
    revision: int
    pending: bool
    old_mode: int
    approved: tuple[ZoneSettings, ...]
    mode: int
    live: tuple[ZoneSettings, ...]
    incompatible: bool
    actions: tuple[tuple[str, str], ...]


class GlobalActivePeerSettings(GlobalLatePeerRepair):
    def __init__(self, startup, verify_controller):
        super().__init__(startup, verify_controller)
        self._active_guard = None

    async def _check_active(self, record, diagnosis):
        if (await self.record.load(allow_peer_repair=True) != record
                or record["scope"] != self.record.inspector.scope()
                or await self._inspect_owned() != diagnosis):
            raise RepairError("Active peer evidence changed")
        marker = await self.startup.journal.raw_marker()
        if (marker is None or marker["pending"]
                or marker["switch_id"] != record["scope"]["switch_id"]):
            raise RepairError("Reconstructed electrical marker required")

    async def _power_confirmed(self):
        if self._active_guard is not None:
            await self._check_active(*self._active_guard)
        return await super()._power_confirmed()

    async def _settings_context(self, owner):
        record = await self.record.load(allow_peer_repair=True)
        if (record is None or record["phase"] != "retiring"
                or "advance" not in record.get("peer_repair", {})
                or record["scope"] != self.record.inspector.scope()):
            raise RepairError("Active retirement continuation required")
        if "safety_repair" in record["peer_repair"]:
            raise RepairError("Complete active safety repair first")
        choices = self._choices(record)
        diagnosis = await self._inspect_owned()
        actions = self._actions(record, diagnosis, choices, roll_forward=True)
        if dict(actions)["power"] not in ("preserve", "done"):
            raise RepairError("Reconstructed electrical marker required")
        await self._check_active(record, diagnosis)
        power = next(j for j in diagnosis.journals if j.name == "power")
        physical = await self._physical(owner, record, power)
        if physical.mode not in (1, 3, 4):
            raise RepairError("Select a supported operating mode manually")
        old_mode, approved = self.startup.incidents._decode_repair(record["settings_approval"])
        live = await self.repair.read_live(owner=owner, mode=physical.mode)
        incompatible = self._incompatible((old_mode, approved), physical.mode, live)
        if (not record.get("peer_settings_recheck") and not incompatible
                and self._relevant(live) == self._relevant(approved)):
            raise RepairError("Settings still verified; resume peer repair")
        await self._check_active(record, diagnosis)
        return record, diagnosis, ActivePeerSettingsPreview(
            record["recovery_id"], record["peer_repair"]["token"], diagnosis.token,
            record.get("settings_revision", 0), bool(record.get("peer_settings_recheck")),
            old_mode, approved, physical.mode, live, incompatible, actions)

    async def settings_preview(self):
        async with self._owned() as (owner, _):
            return (await self._settings_context(owner))[-1]

    async def approve_settings(self, preview, *, source, settings=None, confirmed=False):
        if confirmed is not True or not isinstance(preview, ActivePeerSettingsPreview):
            raise RepairError("Explicit active peer settings approval required")
        async with self._owned() as (owner, _):
            record, diagnosis, current = await self._settings_context(owner)
            if current != preview:
                raise RepairError("Active peer settings preview changed")
            previous = record["settings_approval"]
            if current.incompatible:
                if source == "live" and settings is None:
                    chosen = current.live
                elif source == "custom" and settings is not None:
                    chosen = tuple(settings)
                    if any(not isinstance(z, ZoneSettings) or
                           any(type(v) is not int for v in asdict(z).values()) for z in chosen):
                        raise RepairError("Invalid revised settings")
                    chosen = tuple(sorted(chosen, key=lambda z: z.zone))
                else:
                    raise RepairError("Explicit complete compatible settings required")
                if tuple(z.zone for z in chosen) != self.repair.zones:
                    raise RepairError("Incomplete configured-zone settings")
                await self.repair._validate(owner, chosen, current.mode)
                approval = {"mode": current.mode, "settings": [asdict(z) for z in chosen],
                            "source": source, "previous_incident": previous["previous_incident"],
                            "reapproved": previous["previous_incident"] is not None}
            elif source == "resume" and settings is None and not current.pending:
                approval = previous
            else:
                raise RepairError("Resume the existing approval without replacement")
            latest, evidence, fresh = await self._settings_context(owner)
            if (latest, evidence, fresh) != (record, diagnosis, current):
                raise RepairError("Active peer settings conditions changed")
            await self.record.begin_peer_settings_recheck(record, approval,
                                                         replace=current.incompatible)
        return "global_recovery"

    async def restore_settings(self, preview, *, confirmed=False):
        if confirmed is not True or not isinstance(preview, ActivePeerSettingsPreview):
            raise RepairError("Explicit active peer restoration confirmation required")
        async with self._owned() as (owner, _):
            record, diagnosis, current = await self._settings_context(owner)
            if current != preview or not current.pending or current.incompatible:
                raise RepairError("Current compatible durable approval required")
            self._active_guard = (record, diagnosis)
            try:
                await self._check_active(record, diagnosis)
                if await self.repair.restore(current.approved, owner=owner, mode=current.mode) is not True:
                    raise RepairError("Active peer restoration unconfirmed")
                verified = await self.repair.read_live(owner=owner, mode=current.mode)
                if self._relevant(verified) != self._relevant(current.approved):
                    raise RepairError("Active peer settings verification failed")
                await self._check_active(record, diagnosis)
                await self.record.finish_peer_settings_recheck(record)
            finally:
                self._active_guard = None
        return "global_recovery"
