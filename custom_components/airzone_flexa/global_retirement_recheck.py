"""Reverify the same durable approval during or after obligation retirement.

Preserve deterministic partially retired peers and resolution receipts. Never
recreate retired obligations, change operating mode, or release startup here.
"""
from dataclasses import dataclass

from .global_obligation_retirement import GlobalObligationRetirement
from .repair_settings import RepairError
from .restoration import ZoneSettings


@dataclass(frozen=True)
class RetirementRecheckPreview:
    recovery_id: str
    token: str
    phase: str
    revision: int
    resume_phase: str
    mode: int
    approved: tuple[ZoneSettings, ...]
    live: tuple[ZoneSettings, ...]
    actions: tuple[tuple[str, str], ...]


class GlobalRetirementRecheck(GlobalObligationRetirement):
    def __init__(self, startup, verify_controller):
        super().__init__(startup, verify_controller)
        self._rechecking = None

    async def _check_retirement_peers(self, record, baseline, targets):
        actions = await self._retirement_progress(record, baseline, targets)
        resume = record.get("retirement_resume_phase", record["phase"])
        if resume == "obligations_reconciled" and any(
                action == "write" for _, action in actions):
            raise RepairError("Previously reconciled obligations changed")
        marker = await self.startup.journal.raw_marker()
        if (marker is None or marker["pending"]
                or marker["switch_id"] != record["scope"]["switch_id"]):
            raise RepairError("Electrical obligation not resolved")
        return actions

    async def _power_confirmed(self):
        if self._rechecking is not None:
            await self._check_retirement_peers(*self._rechecking)
        return await super()._power_confirmed()

    async def _recheck_context(self, owner):
        record = await self.record.load()
        if record is None or record["phase"] not in (
                "retiring", "obligations_reconciled", "retirement_rechecking"):
            raise RepairError("Retirement already started required")
        _, baseline, targets, _, retained, _ = self._retirement_plan(record)
        if retained:
            raise RepairError("Unresolved separate incident")
        actions = await self._check_retirement_peers(record, baseline, targets)
        mode, approved = self.startup.incidents._decode_repair(record["settings_approval"])
        # Guard refuses changed mode or missing zones; limits must still match.
        live = await self.repair.read_live(owner=owner, mode=mode)
        if self._incompatible((mode, approved), mode, live):
            raise RepairError("Approved zone limits changed")
        if (record["phase"] != "retirement_rechecking"
                and self._relevant(live) == self._relevant(approved)):
            raise RepairError("Settings still verified; no recheck needed")
        if await self._check_retirement_peers(record, baseline, targets) != actions:
            raise RepairError("Retirement evidence changed")
        return record, baseline, targets, RetirementRecheckPreview(
            record["recovery_id"], record["token"], record["phase"],
            record.get("settings_revision", 0),
            record.get("retirement_resume_phase", record["phase"]),
            mode, approved, live, actions)

    async def preview(self):
        async with self._owned() as (owner, _):
            return (await self._recheck_context(owner))[-1]

    async def recheck(self, preview, *, confirmed=False):
        if confirmed is not True or not isinstance(preview, RetirementRecheckPreview):
            raise RepairError("Explicit retirement recheck confirmation required")
        async with self._owned() as (owner, _):
            record, baseline, targets, current = await self._recheck_context(owner)
            if current != preview:
                raise RepairError("Retirement recheck preview changed")
            if record["phase"] != "retirement_rechecking":
                record = await self.record.begin_retirement_recheck(record)
            self._rechecking = (record, baseline, targets)
            try:
                await self._check_retirement_peers(record, baseline, targets)
                if await self.repair.restore(current.approved, owner=owner, mode=current.mode) is not True:
                    raise RepairError("Retirement recheck unconfirmed")
                await self._verify_live(owner, record)
                if await self._check_retirement_peers(record, baseline, targets) != current.actions:
                    raise RepairError("Retirement progress changed")
                await self.record.finish_retirement_recheck(record)
            finally:
                self._rechecking = None
        return "global_recovery"
