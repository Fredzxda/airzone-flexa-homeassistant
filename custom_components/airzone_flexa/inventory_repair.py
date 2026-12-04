"""Repair a missing or damaged manifest without rewriting its four journals.

The manifest describes expected files, not proof of resolved obligations.
A complete readable peer set and matching incident/controller identity are
required. Do not initialize absent peers or infer that they were empty.
The owning runtime serializes all journal mutations.
"""
import base64
import hashlib
import json
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass

from .repair_settings import RepairError
from .verified_store import CorruptJournalError, MissingJournalError


@dataclass(frozen=True)
class InventoryRepairPreview:
    token: str
    damage: str
    power_pending: bool
    checkpoint_present: bool
    legacy_present: bool
    incident_present: bool
    history_review_required: bool


class InventoryRepair:
    def __init__(self, startup):
        self.startup = startup
        self.manager = startup.manager
        self.inventory = startup.inventory
        if self.inventory is None:
            raise ValueError("Strict inventory required")
        self.store = self.inventory._store("inventory", require_existing=True)
        self.peers = {
            "power": startup.journal.store,
            "checkpoint": startup.checkpoints.store,
            "restoration": startup.legacy.store,
            "incidents": startup.incidents.storage,
        }
        if not all(store.require_existing for store in self.peers.values()):
            raise ValueError("Strict peer journals required")

    @asynccontextmanager
    async def _blocked(self):
        power_lock = (nullcontext() if self.startup.power is None
                      else self.startup.power.lock)
        async with self.startup.lock, power_lock:
            if ("startup" not in self.manager.suspension_reasons
                    or self.manager.maintenance_owner is not None):
                raise RepairError("Blocked startup required")
            await self.manager.drain()
            await self.inventory.require_no_global_recovery()
            yield

    async def _damage(self):
        try:
            payload = await self.store.async_load()
        except MissingJournalError:
            return {"kind": "missing"}
        except CorruptJournalError:
            return {"kind": "corrupt", "bytes": base64.b64encode(
                await self.store.read_corrupt()).decode("ascii")}
        kind = self.inventory.repairable_manifest_kind(payload)
        if kind is None:
            raise RepairError("Ready, foreign or unsupported manifest; no replacement authorized")
        return {"kind": kind, "payload": payload}

    async def _peer_evidence(self):
        # Read the actual persisted payloads, including archives and approvals,
        # not just derived state. A missing or unreadable peer is not empty.
        evidence = {}
        for name, store in self.peers.items():
            evidence[name] = await store.async_load()
        marker = await self.startup.journal.raw_marker()
        incident = await self.startup.incidents.snapshot()
        checkpoint = evidence["checkpoint"]
        legacy = evidence["restoration"]
        if (marker is None or marker != evidence["power"]
                or self.startup.incidents.controller_id != self.inventory.controller_id
                or incident["controller_id"] != self.inventory.controller_id
                or set(checkpoint) != {"checkpoint"}
                or set(legacy) != {"settings"}):
            raise RepairError("Peer identity or structure unconfirmed")
        raw_checkpoint = checkpoint["checkpoint"]
        if (isinstance(raw_checkpoint, dict)
                and "controller_id" in raw_checkpoint
                and raw_checkpoint["controller_id"] != self.inventory.controller_id):
            raise RepairError("Checkpoint belongs to another controller")
        # A readable but invalid settings snapshot is preserved for the
        # corresponding settings repair. Never use it to issue a command here.
        return evidence

    def _token(self, damage, peers):
        data = {"key": self.store.key,
                "controller_id": self.inventory.controller_id,
                "damage": damage, "peers": peers}
        return hashlib.sha256(json.dumps(data, sort_keys=True,
            separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()

    async def preview(self):
        async with self._blocked():
            damage = await self._damage()
            peers = await self._peer_evidence()
            return InventoryRepairPreview(self._token(damage, peers),
                damage["kind"], peers["power"]["pending"],
                peers["checkpoint"]["checkpoint"] is not None,
                peers["restoration"]["settings"] is not None,
                peers["incidents"]["active"] is not None,
                peers["incidents"].get("history_loss_review") is not None)

    async def apply(self, token, *, confirmed=False):
        if confirmed is not True:
            raise RepairError("Explicit inventory reconstruction approval required")
        async with self._blocked():
            damage = await self._damage()
            peers = await self._peer_evidence()
            if token != self._token(damage, peers):
                raise RepairError("Inventory or peer evidence changed")
            replacement = self.inventory._manifest("ready")
            # Archive the original manifest in the same atomic write. The
            # four peer journals (including active incidents) stay untouched.
            replacement["repair_evidence"] = damage
            if await self._peer_evidence() != peers:
                raise RepairError("Peer journals changed")
            async with self.inventory.lock:
                if await self._damage() != damage:
                    raise RepairError("Inventory evidence changed")
                if damage["kind"] == "missing":
                    await self.store.create_missing(replacement)
                elif damage["kind"] == "corrupt":
                    await self.store.replace_corrupt(replacement, expected=
                        base64.b64decode(damage["bytes"], validate=True))
                else:
                    await self.store.replace_payload(replacement, expected=damage["payload"])
                if await self.store.async_load() != replacement:
                    raise RepairError("Inventory reconstruction unconfirmed")
            await self.inventory.validate()
            if await self._peer_evidence() != peers:
                raise RepairError("Peer journals changed during reconstruction")
        # Startup remains suspended. Its normal retry decides the next action,
        # with known ON obligations retaining priority over settings replay.
        return "inventory_repaired"
