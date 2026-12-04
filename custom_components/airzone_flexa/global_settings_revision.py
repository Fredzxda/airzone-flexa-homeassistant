"""Explicit revision of a global approval before any obligation retirement.

A changed mode/limits requires a new complete approval. Compatible settings
remain binding: if verified values drift, reopen the same approval, never
silently accept new live values. All operations here are register-read-only.
"""
from dataclasses import asdict, dataclass

from .global_settings_restoration import GlobalSettingsRestoration
from .repair_settings import RepairError
from .restoration import ZoneSettings


@dataclass(frozen=True)
class SettingsRevisionPreview:
    recovery_id: str
    token: str
    phase: str
    revision: int
    old_mode: int
    old_settings: tuple[ZoneSettings, ...]
    mode: int
    live: tuple[ZoneSettings, ...]
    incompatible: bool

    @property
    def can_reopen(self):
        return not self.incompatible and self.phase == "settings_verified" and (
            GlobalSettingsRestoration._relevant(self.old_settings)
            != GlobalSettingsRestoration._relevant(self.live))


class GlobalSettingsRevision(GlobalSettingsRestoration):
    async def _revision_context(self, owner):
        record = await self.record.load()
        if record is None or record["phase"] not in (
                "settings_approved", "settings_restoring", "settings_verified"):
            raise RepairError("Global settings revision unavailable after retirement begins")
        power = await self._check_peers(record)
        physical = await self._physical(owner, record, power)
        if physical.mode == 0:
            raise RepairError("Flexa stopped; select a supported operating mode manually")
        old_mode, settings = self.startup.incidents._decode_repair(record["settings_approval"])
        live = await self.repair.read_live(owner=owner, mode=physical.mode)
        incompatible = self._incompatible((old_mode, settings), physical.mode, live)
        await self._check_peers(record)
        return record, SettingsRevisionPreview(record["recovery_id"], record["token"],
            record["phase"], record.get("settings_revision", 0), old_mode, settings,
            physical.mode, live, incompatible)

    async def preview(self):
        async with self._owned() as (owner, _):
            return (await self._revision_context(owner))[1]

    async def revise(self, preview, *, source, settings=None, confirmed=False):
        if confirmed is not True or not isinstance(preview, SettingsRevisionPreview):
            raise RepairError("Explicit settings revision confirmation required")
        async with self._owned() as (owner, _):
            record, current = await self._revision_context(owner)
            if current != preview:
                raise RepairError("Global settings revision preview changed")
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
                    raise RepairError("Explicit new complete settings required")
                if tuple(z.zone for z in chosen) != self.repair.zones:
                    raise RepairError("Incomplete configured-zone settings")
                await self.repair._validate(owner, chosen, current.mode)
                approval = {"mode": current.mode, "settings": [asdict(z) for z in chosen],
                            "source": source, "previous_incident": previous["previous_incident"],
                            "reapproved": previous["previous_incident"] is not None}
            elif current.can_reopen and source == "resume" and settings is None:
                approval = previous
            else:
                raise RepairError("Compatible approval must be resumed without replacement")
            latest_record, latest = await self._revision_context(owner)
            if latest_record != record or latest != current:
                raise RepairError("Global settings revision conditions changed")
            await self.record.revise_settings_approval(record, approval,
                                                       replace=current.incompatible)
        return "global_recovery"
