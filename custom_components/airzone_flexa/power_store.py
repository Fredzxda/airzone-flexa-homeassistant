"""Persist the power obligation against the configured switch identity."""
import asyncio
from .verified_store import VerifiedStore
from .power_identity import mismatched_marker


class PowerStore:
    def __init__(self, hass, entry_id, switch_id, *, require_existing=False, inventory=None):
        self.store = VerifiedStore(hass, 1, f"airzone_flexa.{entry_id}.power",
                                   require_existing=require_existing)
        self.switch_id = switch_id
        self.inventory = inventory
        self.lock = asyncio.Lock()

    def require_new_cut_allowed(self):
        """Synchronous final gate before sending OFF, never applied to ON."""
        self.store.require_writable()

    async def _load(self):
        data = await self.store.async_load()
        if data is None:
            return None
        if type(data["pending"]) is not bool:
            raise ValueError("Invalid power journal")
        if (data["pending"] or data.get("incoherent", False)) and (not isinstance(data["switch_id"], str)
                                or not data["switch_id"].startswith("switch.")):
            raise ValueError("Invalid pending switch identity")
        if "incoherent" in data and (type(data["incoherent"]) is not bool or (data["incoherent"] and data["pending"])):
            raise ValueError("Invalid electrical state")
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
            if (data is not None and data["switch_id"] != self.switch_id
                    and (data["pending"] or data.get("incoherent", False)
                         or self.inventory is not None)):
                raise RuntimeError("Electrical identity must be reconciled before changing the marker")
            if data is not None and data.get("incoherent", False):
                raise RuntimeError("Electrical incoherence must be resolved before a new cut")
            if pending and self.inventory is not None:
                await self.inventory.validate()
            await self.store.async_save({"pending": pending, "switch_id": self.switch_id})

    async def retire_mismatch(self, *, expected, verified=False, requalify=False):
        if (verified is not True or expected is None
                or not (expected.get("pending") is True
                        or (requalify is True and mismatched_marker(expected, self.switch_id)))):
            raise ValueError("Verified mismatched marker required")
        async with self.lock:
            if await self._load() != expected or expected["switch_id"] == self.switch_id:
                raise RuntimeError("Power obligation changed")
            replacement = {"pending": False, "switch_id": self.switch_id}
            if requalify is True and self.switch_id is not None:
                replacement["incoherent"] = True
            await self.store.async_save(replacement)

    async def mark_incoherent(self, *, expected, verified=False):
        if verified is not True:
            raise ValueError("Live controller verification required")
        async with self.lock:
            current = await self._load()
            if current != expected or (current is not None and current["switch_id"] != self.switch_id):
                raise RuntimeError("Electrical evidence changed")
            await self.store.async_save({"pending": False, "incoherent": True,
                                         "switch_id": self.switch_id})

    async def clear_incoherent(self, *, expected, verified=False):
        if verified is not True or expected is None or expected.get("incoherent") is not True:
            raise ValueError("Verified switch recovery required")
        async with self.lock:
            if await self._load() != expected or expected["switch_id"] != self.switch_id:
                raise RuntimeError("Electrical evidence changed")
            await self.store.async_save({"pending": False, "switch_id": self.switch_id})
