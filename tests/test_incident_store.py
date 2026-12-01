import unittest
from copy import deepcopy
from custom_components.airzone_flexa.incident_store import IncidentStore


class Storage:
    def __init__(self):
        self.data = None
        self.fail = False
    async def async_load(self):
        return deepcopy(self.data)
    async def async_save(self, data):
        if self.fail:
            raise OSError("Storage failure")
        self.data = deepcopy(data)


class IncidentTests(unittest.IsolatedAsyncioTestCase):
    async def test_reload_and_archive(self):
        storage = Storage()
        store = IncidentStore(storage, controller_id="flexa")
        evidence = {"target": 220}
        incident = await store.open("invalid_settings", evidence)
        evidence["target"] = 300
        restored = IncidentStore(storage, controller_id="flexa")
        self.assertEqual(await restored.current_incident(), incident)
        await restored.archive(incident)
        await restored.archive(incident)
        await restored.clear(incident, verified=True)
        self.assertIsNone(await restored.current_incident())
        self.assertEqual(len((await restored.snapshot())["archives"]), 1)
        self.assertEqual((await restored.snapshot())["archives"][0]["evidence"]["target"], 220)

    async def test_clear_requires_archive_and_verification(self):
        store = IncidentStore(Storage(), controller_id="flexa")
        incident = await store.open("switch_changed", {})
        with self.assertRaises(RuntimeError):
            await store.clear(incident, verified=True)
        await store.archive(incident)
        with self.assertRaises(ValueError):
            await store.clear(incident)
        self.assertEqual(await store.current_incident(), incident)

    async def test_stale_action_and_identity(self):
        storage = Storage()
        store = IncidentStore(storage, controller_id="flexa")
        old = await store.open("invalid_settings", {})
        await store.archive(old)
        await store.clear(old, verified=True)
        new = await store.open("invalid_settings", {})
        with self.assertRaises(ValueError):
            await store.archive(old)
        self.assertEqual(await store.current_incident(), new)
        with self.assertRaises(ValueError):
            await IncidentStore(storage, controller_id="other").current_incident()

    async def test_storage_failure_preserves_active(self):
        storage = Storage()
        store = IncidentStore(storage, controller_id="flexa")
        incident = await store.open("invalid_settings", {})
        storage.fail = True
        with self.assertRaises(OSError):
            await store.archive(incident)
        self.assertEqual(await store.current_incident(), incident)
        storage.fail = False
        await store.archive(incident)
        storage.fail = True
        with self.assertRaises(OSError):
            await store.clear(incident, verified=True)
        self.assertEqual(await store.current_incident(), incident)

    async def test_no_overwrite(self):
        store = IncidentStore(Storage(), controller_id="flexa")
        incident = await store.open("switch_changed", {})
        with self.assertRaises(RuntimeError):
            await store.open("invalid_settings", {})
        self.assertEqual(await store.current_incident(), incident)
