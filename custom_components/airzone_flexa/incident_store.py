"""Durable incident identity and evidence, independent of HA runtime."""
import asyncio
import json
import uuid
from .intervention import Intervention


def clone(value):
    return json.loads(json.dumps(value, allow_nan=False))


class IncidentStore:
    def __init__(self, storage, *, controller_id):
        if not isinstance(controller_id, str) or not controller_id.strip():
            raise ValueError("Missing controller identity")
        self.storage = storage
        self.controller_id = controller_id
        self.lock = asyncio.Lock()

    async def _load(self):
        data = await self.storage.async_load()
        if data is None:
            return dict(version=1, controller_id=self.controller_id,
                        active=None, archives=[])
        if (type(data["version"]) is not int or data["version"] != 1
                or data["controller_id"] != self.controller_id):
            raise ValueError("Incident storage identity or version mismatch")
        if not isinstance(data["archives"], list):
            raise ValueError("Invalid archives")
        for record in [*data["archives"], *([] if data["active"] is None else [data["active"]])]:
            if (not isinstance(record["incident_id"], str) or not record["incident_id"]
                    or record["reason"] not in ("switch_changed", "invalid_settings")
                    or not isinstance(record["evidence"], dict)):
                raise ValueError("Invalid incident record")
        return clone(data)

    async def current_incident(self):
        async with self.lock:
            record = (await self._load())["active"]
            return None if record is None else Intervention(record["reason"], record["incident_id"])

    async def open(self, reason, evidence):
        if reason not in ("switch_changed", "invalid_settings") or not isinstance(evidence, dict):
            raise ValueError("Invalid incident")
        evidence = clone(evidence)
        async with self.lock:
            data = await self._load()
            if data["active"] is not None:
                raise RuntimeError("Existing incident must be resolved first")
            incident = Intervention(reason, uuid.uuid4().hex)
            data["active"] = dict(reason=reason, incident_id=incident.incident_id, evidence=evidence)
            await self.storage.async_save(data)
            return incident

    @staticmethod
    def _require(data, incident):
        record = data["active"]
        if record is None or Intervention(record["reason"], record["incident_id"]) != incident:
            raise ValueError("Stale intervention")
        return record

    async def archive(self, incident):
        async with self.lock:
            data = await self._load()
            record = self._require(data, incident)
            if not any(item["incident_id"] == incident.incident_id for item in data["archives"]):
                data["archives"].append(clone(record))
                await self.storage.async_save(data)

    async def clear(self, incident, *, verified=False):
        if verified is not True:
            raise ValueError("Verified resolution required")
        async with self.lock:
            data = await self._load()
            record = self._require(data, incident)
            if record not in data["archives"]:
                raise RuntimeError("Original evidence not archived")
            data["active"] = None
            await self.storage.async_save(data)

    async def snapshot(self):
        async with self.lock:
            return await self._load()


def create_incident_store(hass, entry_id, *, controller_id):
    from homeassistant.helpers.storage import Store
    return IncidentStore(Store(hass, 1, f"airzone_flexa.{entry_id}.incidents"),
                         controller_id=controller_id)
