"""Explicit provisioning of critical journals; never auto-initialize on startup."""
import asyncio
import base64
from dataclasses import dataclass

from .verified_store import StorageError, VerifiedStore
from .checkpoint_store import CheckpointStore
from .power_store import PowerStore
from .maintenance_store import MaintenanceStore
from .incident_store import create_incident_store

JOURNALS = ("power", "checkpoint", "restoration", "incidents")


@dataclass(frozen=True)
class CriticalJournals:
    inventory: object
    power: PowerStore
    checkpoints: CheckpointStore
    legacy: MaintenanceStore
    incidents: object


class JournalInventory:
    """One owner per config entry; provision only from explicit new setup."""

    def __init__(self, hass, entry_id, *, controller_id):
        if not isinstance(controller_id, str) or not controller_id.strip():
            raise ValueError("Missing controller identity")
        self.hass = hass
        self.entry_id = entry_id
        self.controller_id = controller_id
        self.lock = asyncio.Lock()

    def _store(self, suffix, *, require_existing=False):
        return VerifiedStore(self.hass, 1, f"airzone_flexa.{self.entry_id}.{suffix}",
                             require_existing=require_existing)

    async def global_recovery_active(self):
        # Optional for existing installations, but any existing record blocks
        # narrow recovery and new cuts. Unreadable records fail closed.
        return await self._store("global_recovery").async_load() is not None

    async def require_no_global_recovery(self):
        if await self.global_recovery_active():
            raise StorageError("Independent global recovery must be resolved first")

    def _manifest(self, phase):
        return {"controller_id": self.controller_id, "phase": phase,
                "journals": list(JOURNALS)}

    async def provision_new(self, *, switch_id, confirmed_new=False):
        """Refuse existing or partially initialized evidence; no implicit repair.

        The trusted config flow must establish this really is a new entry.
        Existing installations must never call this on startup.
        """
        if confirmed_new is not True:
            raise ValueError("Explicit new installation required")
        async with self.lock:
            await self.require_no_global_recovery()
            manifest = self._store("inventory")
            stores = {name: self._store(name) for name in JOURNALS}
            for store in (manifest, *stores.values()):
                if await store.async_load() is not None:
                    raise StorageError("Existing or incomplete critical journal inventory")
            # Write intent first: even an interruption before the first journal
            # is created must not be interpreted as a complete installation.
            await manifest.async_save(self._manifest("initializing"))
            initial = {
                "power": {"pending": False, "switch_id": switch_id},
                "checkpoint": {"checkpoint": None},
                "restoration": {"settings": None},
                "incidents": {"version": 1, "controller_id": self.controller_id,
                              "active": None, "archives": [], "repairs": {}},
            }
            for name in JOURNALS:
                await stores[name].async_save(initial[name])
            await manifest.async_save(self._manifest("ready"))

    def repairable_manifest_kind(self, payload):
        """Recognize only this controller's known, readable manifest format."""
        if (not isinstance(payload, dict)
                or set(payload) != {"controller_id", "phase", "journals"}
                or payload["controller_id"] != self.controller_id
                or payload["phase"] not in ("initializing", "ready")
                or not isinstance(payload["journals"], list)
                or any(not isinstance(name, str) or name not in JOURNALS
                       for name in payload["journals"])):
            return None
        if payload["phase"] == "initializing":
            return "initializing"
        if payload != self._manifest("ready"):
            return "inconsistent"
        return None

    def _valid_repair_evidence(self, evidence):
        if not isinstance(evidence, dict):
            return False
        kind = evidence.get("kind")
        if kind == "missing":
            return set(evidence) == {"kind"}
        if kind == "corrupt":
            if set(evidence) != {"kind", "bytes"} or not isinstance(evidence["bytes"], str):
                return False
            try:
                return len(base64.b64decode(evidence["bytes"], validate=True)) <= 1024 * 1024
            except ValueError:
                return False
        return (kind in ("initializing", "inconsistent")
                and set(evidence) == {"kind", "payload"}
                and self.repairable_manifest_kind(evidence["payload"]) == kind)

    def is_ready_manifest(self, manifest):
        if manifest == self._manifest("ready"):
            return True
        if not isinstance(manifest, dict):
            return False
        expected = self._manifest("ready")
        return (set(manifest) == set(expected) | {"repair_evidence"}
                and all(manifest[key] == value for key, value in expected.items())
                and self._valid_repair_evidence(manifest["repair_evidence"]))

    async def _validate_manifest(self):
        await self.require_no_global_recovery()
        manifest = await self._store("inventory", require_existing=True).async_load()
        if not self.is_ready_manifest(manifest):
            raise StorageError("Critical journal inventory incomplete or mismatched")

    async def validate_manifest(self):
        async with self.lock:
            await self._validate_manifest()

    async def validate(self):
        async with self.lock:
            await self._validate_manifest()
            for name in JOURNALS:
                await self._store(name, require_existing=True).async_load()

    def open_journals(self, *, switch_id, zones):
        """Build strict adapters without mutating files or assuming readiness.

        Startup must receive this inventory as well, and validate it after
        attempting any known, matching electrical obligation.
        """
        return CriticalJournals(
            self,
            PowerStore(self.hass, self.entry_id, switch_id,
                       require_existing=True, inventory=self),
            CheckpointStore(self.hass, self.entry_id,
                            controller_id=self.controller_id, switch_id=switch_id,
                            zones=zones, require_existing=True),
            MaintenanceStore(self.hass, self.entry_id, require_existing=True),
            create_incident_store(self.hass, self.entry_id,
                                  controller_id=self.controller_id, require_existing=True),
        )
