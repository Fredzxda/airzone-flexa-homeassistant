"""Per-entry storage for confirmed settings; lifecycle wiring is separate."""
import asyncio
from homeassistant.helpers.storage import Store


class ConfirmedStore:
    def __init__(self, hass, entry_id, settings):
        self.store = Store(hass, 1, f"airzone_flexa.{entry_id}.confirmed")
        self.settings = settings
        self.lock = asyncio.Lock()
        self.saved_revision = -1

    async def load(self):
        data = await self.store.async_load()
        if data is not None:
            self.settings.restore(data)
        self.saved_revision = self.settings.revision

    async def flush(self):
        async with self.lock:
            revision = self.settings.revision
            if revision != self.saved_revision:
                await self.store.async_save(self.settings.export())
                self.saved_revision = revision
