"""Per-entry persistent settings obligation."""
from homeassistant.helpers.storage import Store


class MaintenanceStore:
    def __init__(self, hass, entry_id):
        self.store = Store(hass, 1, f"airzone_flexa.{entry_id}.restoration")

    async def load(self):
        data = await self.store.async_load()
        return None if data is None else data["settings"]

    async def save(self, settings):
        await self.store.async_save({"settings": settings})
