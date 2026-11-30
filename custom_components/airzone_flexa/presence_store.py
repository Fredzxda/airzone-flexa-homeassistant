"""Persist Tacto history with serialized writes."""
import asyncio

from .presence_history import export_history, restore_history


class PresenceStore:
    def __init__(self, storage, tracker):
        self.storage = storage
        self.tracker = tracker
        self.lock = asyncio.Lock()
        self.saved = None

    async def load(self):
        async with self.lock:
            data = await self.storage.async_load()
            if data is not None:
                restore_history(self.tracker, data)
            self.saved = export_history(self.tracker)

    async def flush(self):
        async with self.lock:
            data = export_history(self.tracker)
            if data != self.saved:
                await self.storage.async_save(data)
                self.saved = data


def create_presence_store(hass, entry_id, tracker):
    from homeassistant.helpers.storage import Store
    return PresenceStore(Store(hass, 1, f"airzone_flexa.{entry_id}.presence"),
                         tracker)
