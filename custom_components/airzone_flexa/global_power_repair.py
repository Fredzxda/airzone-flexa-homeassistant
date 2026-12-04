"""Global electrical review independent of damaged peer journals.

A manual confirmation records verified physical power/controller identity.
Known matching pending ON stays with startup's existing guarded retry. This
component sends no electrical commands and never changes the operating mode.
"""
from dataclasses import dataclass

from .global_recovery_record import GlobalRecoveryRecord
from .settings_repair_session import SettingsRepairSession
from .repair_settings import RepairError
from .registers import ZONE_PRESENCE, SYSTEM_MODE, MODE_MASK, present_zones


@dataclass(frozen=True)
class GlobalPowerPreview:
    recovery_id: str
    token: str
    switch_id: str | None
    power_digest: str | None
    power_detail: str
    state: str
    controller_confirmed: bool
    configured_zones: tuple[int, ...]
    present_zones: tuple[int, ...] | None
    mode: int | None
    pending_on: bool
    evidence_revision: int = 0

    @property
    def ready(self):
        return (not self.pending_on and self.state in ("on", "manual")
                and self.controller_confirmed and self.present_zones is not None
                and set(self.configured_zones) <= set(self.present_zones)
                and self.mode in (0, 1, 3, 4))


class GlobalPowerRepair(SettingsRepairSession):
    def __init__(self, startup, verify_controller):
        super().__init__(startup, startup.checkpoints.identity["zones"], verify_controller)
        self.verify_controller = verify_controller
        self.record = GlobalRecoveryRecord(startup)

    async def _switch_state(self):
        configured = self.startup.journal.switch_id
        power = self.startup.power
        if configured is None:
            return "manual" if power is None else "unknown"
        if (power is None or power.switch_health is None
                or getattr(power.switch, "entity_id", None) != configured):
            return "unknown"
        state = await power.switch.state()
        return state if state in ("on", "off") else "unknown"

    async def _evidence(self):
        record = await self.record.load()
        if record is None or record["phase"] != "archived":
            raise RepairError("Archived global recovery required")
        inspector = self.record.inspector
        if record["scope"] != inspector.scope():
            raise RepairError("Configuration changed; new global evidence review required")
        store = inspector.stores["power"]
        async with store.lock:
            observed = await store.hass.async_add_executor_job(
                inspector._observe, "power", store)
        original = next(j for j in record["evidence"] if j["name"] == "power")
        if observed.status in ("inaccessible", "oversized", "incompatible"):
            raise RepairError("Electrical evidence inaccessible or unsupported")
        same = (observed.digest == original["digest"]
                and observed.status == original["status"]
                and observed.detail == original["detail"])
        # Startup may have fulfilled an archived, known matching ON since the
        # archive was saved. No other unarchived mutation is accepted.
        fulfilled = (original["status"] == "readable" and original["detail"] == "pending_on"
                     and observed.status == "readable" and observed.detail == "clear")
        if not same and not fulfilled:
            raise RepairError("Electrical evidence changed; new global evidence review required")
        return record, observed

    async def _describe(self, owner, record, observed):
        state = await self._switch_state()
        confirmed = False
        present = mode = None
        pending = observed.pending_on is True
        if not pending and state in ("on", "manual"):
            confirmed = await self.verify_controller(owner) is True
            if confirmed:
                try:
                    present = present_zones(await self.repair._read(owner, ZONE_PRESENCE))
                    mode = await self.repair._read(owner, SYSTEM_MODE) & MODE_MASK
                except RepairError:
                    confirmed = False
            if await self._switch_state() != state:
                state, confirmed, present, mode = "unknown", False, None, None
        return GlobalPowerPreview(record["recovery_id"], record["token"],
            self.startup.journal.switch_id, observed.digest, observed.detail,
            state, confirmed, self.repair.zones, present, mode, pending,
            len(record.get("evidence_history", [])))

    async def preview(self):
        async with self._owned() as (owner, _):
            record, observed = await self._evidence()
            return await self._describe(owner, record, observed)

    async def confirm(self, preview, *, confirmed=False):
        if confirmed is not True or not isinstance(preview, GlobalPowerPreview) or not preview.ready:
            raise RepairError("Explicit verified manual power confirmation required")
        async with self._owned() as (owner, _):
            record, observed = await self._evidence()
            current = await self._describe(owner, record, observed)
            if current != preview or not current.ready:
                raise RepairError("Global electrical diagnosis changed")
            if await self._evidence() != (record, observed):
                raise RepairError("Electrical evidence changed during verification")
            proof = {"switch_id": current.switch_id, "state": current.state,
                     "present_zones": list(current.present_zones), "mode": current.mode,
                     "power_digest": current.power_digest}
            await self.record.save_power_confirmation(record, proof)
            # Do not qualify any new cut. The startup hold is still active.
            guard = None if self.startup.power is None else self.startup.power.switch_health
            if guard is not None:
                now = self.startup.power.clock()
                guard.invalidate(now)
                guard.hold_incoherence(now)
        return "global_recovery"
