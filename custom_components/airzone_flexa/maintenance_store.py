"""Per-entry persistent settings obligation."""
import asyncio
from .verified_store import VerifiedStore


class MaintenanceStore:
    def __init__(self, hass, entry_id, *, require_existing=False):
        self.lock = asyncio.Lock()
        self.store = VerifiedStore(hass, 1, f"airzone_flexa.{entry_id}.restoration",
                                   require_existing=require_existing)

    async def load(self):
        async with self.lock:
            data = await self.store.async_load()
            return None if data is None else data["settings"]

    async def save(self, settings):
        async with self.lock:
            await self.store.async_save({"settings": settings})

    async def retire_repaired(self, *, expected, verified=False):
        if verified is not True or expected is None:
            raise ValueError("Verified legacy obligation required")
        async with self.lock:
            data = await self.store.async_load()
            if data is None or data["settings"] != expected:
                raise RuntimeError("Legacy obligation changed")
            await self.store.async_save({"settings": None})
