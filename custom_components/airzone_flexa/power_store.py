"""Persist the power obligation against the configured switch identity."""
from homeassistant.helpers.storage import Store


class PowerStore:
    def __init__(self, hass, entry_id, switch_id):
        self.store = Store(hass, 1, f"airzone_flexa.{entry_id}.power")
        self.switch_id = switch_id

    async def pending(self):
        data = await self.store.async_load()
        if data is None:
            return False
        if data["pending"] is True:
            if data["switch_id"] != self.switch_id:
                raise RuntimeError("Pending power obligation belongs to another switch")
            return True
        if data["pending"] is not False:
            raise ValueError("Invalid power journal")
        return False

    async def mark_pending(self, pending):
        await self.store.async_save({"pending": pending, "switch_id": self.switch_id})
