"""Explicit provisioning of critical journals; never auto-initialize on startup."""
import asyncio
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

    async def _validate_manifest(self):
        manifest = await self._store("inventory", require_existing=True).async_load()
        if manifest != self._manifest("ready"):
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
