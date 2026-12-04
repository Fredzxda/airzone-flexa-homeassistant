"""Restore only the durable globally approved settings, with restart-safe guards.

The existing restricted SettingsRepair performs masked, verified register
commands, skipping already confirmed values. Neither peer retirement nor
startup release belongs to this phase.
"""
from dataclasses import dataclass

from .global_settings_review import GlobalSettingsReview
from .repair_settings import RepairError
from .registers import ENABLED_MASK, NIGHT_MASK
from .restoration import ZoneSettings


@dataclass(frozen=True)
class RestorationPreview:
    recovery_id: str
    token: str
    phase: str
    mode: int
    approved: tuple[ZoneSettings, ...]
    live: tuple[ZoneSettings, ...]
    source: str
    previous_incident: str | None
    reapproved: bool
    revision: int = 0


class GlobalSettingsRestoration(GlobalSettingsReview):
    def __init__(self, startup, verify_controller):
        super().__init__(startup, verify_controller)
        self._executing = None

    async def _check_peers(self, record):
        if (await self.record.load() != record
                or record["scope"] != self.record.inspector.scope()):
            raise RepairError("Global approval or scope changed")
        evidence, targets = self._plan(record)
        actions, power = await self._progress(record, evidence, targets)
        if any(action == "write" for _, action in actions):
            raise RepairError("Reconstructed journals no longer complete")
        if (power.status != "readable" or power.pending_on is not False
                or power.detail not in ("clear", "incoherent")):
            raise RepairError("Electrical marker not reconciled")
        return power

    async def _power_confirmed(self):
        if self._executing is not None:
            # SettingsRepair invokes this guard before each restricted write,
            # and before verification. Do not rely on an earlier disk snapshot.
            await self._check_peers(self._executing)
        return await super()._power_confirmed()

    @staticmethod
    def _relevant(settings):
        return tuple(sorted((z.zone, z.minimum, z.maximum, z.target,
                             z.state & (ENABLED_MASK | NIGHT_MASK)) for z in settings))

    async def _context(self, owner):
        record = await self.record.load()
        if record is None or record["phase"] not in ("settings_approved", "settings_restoring"):
            raise RepairError("Persisted global settings approval required")
        power = await self._check_peers(record)
        physical = await self._physical(owner, record, power)
        approval = record["settings_approval"]
        mode, settings = self.startup.incidents._decode_repair(approval)
        if physical.mode != mode:
            raise RepairError("Approved operating mode changed")
        live = await self.repair.read_live(owner=owner, mode=mode)
        if self._incompatible((mode, settings), mode, live):
            raise RepairError("Approved zone limits or scope changed")
        await self._check_peers(record)
        return record, RestorationPreview(record["recovery_id"], record["token"],
            record["phase"], mode, settings, live, approval["source"],
            approval["previous_incident"], approval["reapproved"],
            record.get("settings_revision", 0))

    async def preview(self):
        async with self._owned() as (owner, _):
            _, preview = await self._context(owner)
            return preview

    async def restore(self, preview, *, confirmed=False):
        if confirmed is not True or not isinstance(preview, RestorationPreview):
            raise RepairError("Explicit restoration confirmation required")
        async with self._owned() as (owner, _):
            record, current = await self._context(owner)
            if current != preview:
                raise RepairError("Global restoration preview changed")
            if record["phase"] == "settings_approved":
                record = await self.record.advance_settings_restoration(
                    record, "settings_restoring")
            self._executing = record
            try:
                await self._check_peers(record)
                if await self.repair.restore(current.approved, owner=owner, mode=current.mode) is not True:
                    raise RepairError("Global settings restoration unconfirmed")
                # Final full live comparison includes mode, limits and all
                # approved targets and relevant state bits, not unrelated bits.
                verified = await self.repair.read_live(owner=owner, mode=current.mode)
                if self._relevant(verified) != self._relevant(current.approved):
                    raise RepairError("Verified settings differ from approval")
                await self._check_peers(record)
                await self.record.advance_settings_restoration(record, "settings_verified")
            finally:
                self._executing = None
        return "global_recovery"
