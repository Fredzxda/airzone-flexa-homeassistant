"""Persist the power obligation against the configured switch identity."""
import asyncio
from homeassistant.helpers.storage import Store


class PowerStore:
    def __init__(self, hass, entry_id, switch_id):
        self.store = Store(hass, 1, f"airzone_flexa.{entry_id}.power")
        self.switch_id = switch_id
        self.lock = asyncio.Lock()

    async def _load(self):
        data = await self.store.async_load()
        if data is None:
            return None
        if type(data["pending"]) is not bool:
            raise ValueError("Invalid power journal")
        if data["pending"] and (not isinstance(data["switch_id"], str)
                                or not data["switch_id"].startswith("switch.")):
            raise ValueError("Invalid pending switch identity")
        return dict(data)

    async def raw_marker(self):
        async with self.lock:
            return await self._load()

    async def pending(self):
        async with self.lock:
            data = await self._load()
            if data is None or not data["pending"]:
                return False
            if data["switch_id"] != self.switch_id:
                raise RuntimeError("Pending power obligation belongs to another switch")
            return True

    async def mark_pending(self, pending):
        if type(pending) is not bool:
            raise ValueError("Invalid power marker")
        async with self.lock:
            data = await self._load()
            if data is not None and data["pending"] and data["switch_id"] != self.switch_id:
                raise RuntimeError("Pending power obligation belongs to another switch")
            await self.store.async_save({"pending": pending, "switch_id": self.switch_id})

    async def retire_mismatch(self, *, expected, verified=False):
        if verified is not True or expected is None or expected.get("pending") is not True:
            raise ValueError("Verified pending marker required")
        async with self.lock:
            if await self._load() != expected or expected["switch_id"] == self.switch_id:
                raise RuntimeError("Power obligation changed")
            await self.store.async_save({"pending": False, "switch_id": self.switch_id})
