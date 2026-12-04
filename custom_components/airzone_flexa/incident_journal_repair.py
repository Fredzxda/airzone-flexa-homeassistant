"""Repair lost incident history without touching electrical or settings obligations.

A durable review hold prevents automatic replay of potentially obsolete
settings after lost approvals. Archive the exact malformed bytes in the
replacement itself. The owning runtime serializes all journal mutations.
"""
import base64
import hashlib
import json
import uuid
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass

from .repair_settings import RepairError
from .verified_store import CorruptJournalError, MissingJournalError


@dataclass(frozen=True)
class IncidentJournalPreview:
    token: str
    damage: str
    power_pending: bool
    checkpoint_present: bool
    legacy_present: bool


class IncidentJournalRepair:
    def __init__(self, startup):
        self.startup = startup
        self.manager = startup.manager
        self.incidents = startup.incidents
        self.store = self.incidents.storage
        if startup.inventory is None or not self.store.require_existing:
            raise ValueError("Strict incident journal required")

    @asynccontextmanager
    async def _blocked(self):
        # No Modbus or switch access, even if a pending ON could not be
        # confirmed or belongs to a different switch. Keep all suspensions.
        power_lock = (nullcontext() if self.startup.power is None
                      else self.startup.power.lock)
        async with self.startup.lock, power_lock:
            if ("startup" not in self.manager.suspension_reasons
                    or self.manager.maintenance_owner is not None):
                raise RepairError("Blocked startup required")
            await self.manager.drain()
            await self.startup.inventory.validate_manifest()
            yield

    async def _damage(self):
        try:
            await self.store.async_load()
        except MissingJournalError:
            return {"kind": "missing"}
        except CorruptJournalError:
            return {"kind": "corrupt", "bytes": base64.b64encode(
                await self.store.read_corrupt()).decode("ascii")}
        raise RepairError("Incident journal exists; no replacement authorized")

    async def _obligations(self):
        # Raw settings may themselves be invalid: keep them as evidence, never
        # interpret them as commands. Missing or unreadable peers are refused.
        marker = await self.startup.journal.raw_marker()
        if marker is None:
            raise RepairError("Electrical evidence missing")
        return {"power": marker,
                "checkpoint": await self.startup.checkpoints.raw_checkpoint(),
                "legacy": await self.startup.legacy.load()}

    def _token(self, damage, obligations):
        payload = {"key": self.store.key,
                   "controller_id": self.incidents.controller_id,
                   "damage": damage, "obligations": obligations}
        return hashlib.sha256(json.dumps(payload, sort_keys=True,
            separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()

    async def preview(self):
        async with self._blocked(), self.incidents.lock:
            damage = await self._damage()
            obligations = await self._obligations()
            return IncidentJournalPreview(self._token(damage, obligations),
                damage["kind"], obligations["power"]["pending"],
                obligations["checkpoint"] is not None,
                obligations["legacy"] is not None)

    async def apply(self, token, *, confirmed=False):
        if confirmed is not True:
            raise RepairError("Explicit acknowledgement of lost history required")
        async with self._blocked(), self.incidents.lock:
            damage = await self._damage()
            obligations = await self._obligations()
            if token != self._token(damage, obligations):
                raise RepairError("Incident damage or recovery obligations changed")
            review_id = uuid.uuid4().hex
            record = {"incident_id": review_id, "reason": "invalid_settings",
                      "evidence": {"kind": "incident_history_loss",
                                   "damage": damage, "obligations": obligations}}
            replacement = {"version": 1,
                "controller_id": self.incidents.controller_id,
                "active": None, "archives": [record], "repairs": {},
                "history_loss_review": review_id}
            # One atomic commit includes the original bytes, all surviving
            # obligations, and the persistent hold. No other file is written.
            if await self._obligations() != obligations:
                raise RepairError("Recovery obligations changed")
            if damage["kind"] == "missing":
                await self.store.create_missing(replacement)
            else:
                await self.store.replace_corrupt(replacement, expected=
                    base64.b64decode(damage["bytes"], validate=True))
            if await self.incidents._load() != replacement:
                raise RepairError("Incident reconstruction unconfirmed")
        return "incident_history_review"

    async def prepare_settings_review(self, *, confirmed=False):
        """Establish a fresh settings incident, without approving any settings."""
        if confirmed is not True:
            raise RepairError("Explicit new review required")
        async with self._blocked():
            await self.startup.inventory.validate()
            obligations = await self._obligations()
            marker = obligations["power"]
            if marker["pending"] or marker["switch_id"] != self.startup.journal.switch_id:
                raise RepairError("Resolve electrical obligation first")
            # This does not retire any obligation, including prepared/manual
            # checkpoints. A fresh ConflictingSettingsRepair approval and
            # live verification are required even if both snapshots are empty.
            return await self.incidents.begin_history_review(
                checkpoint=obligations["checkpoint"], legacy=obligations["legacy"])
