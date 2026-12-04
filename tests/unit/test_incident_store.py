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

    async def test_electrical_priority_preserves_saved_approval_and_rejects_stale_action(self):
        from custom_components.airzone_flexa.restoration import ZoneSettings
        storage = Storage()
        store = IncidentStore(storage, controller_id="flexa")
        settings = await store.open("invalid_settings", {"kind": "conflicting_settings"})
        chosen = (ZoneSettings(1, 180, 300, 220, 1),)
        await store.archive(settings)
        await store.prepare_settings(settings, chosen, mode=4, zones=(1,))
        self.assertEqual(await store.electrical_revision(), 0)
        electrical = await store.open_electrical("invalid_power", {"damage": "missing"})
        store = IncidentStore(storage, controller_id="flexa")
        self.assertEqual(await store.current_incident(), electrical)
        self.assertEqual((await store.snapshot())["deferred"][0]["incident_id"], settings.incident_id)
        with self.assertRaises(ValueError):
            await store.prepared_settings(settings)
        with self.assertRaises(RuntimeError):
            await store.open_electrical("switch_changed", {})
        await store.archive(electrical)
        await store.clear(electrical, verified=True)
        self.assertEqual(await store.current_incident(), settings)
        self.assertEqual(await store.prepared_settings(settings), (4, chosen))
        self.assertEqual(await store.electrical_revision(), 1)
        self.assertNotIn("deferred", await store.snapshot())

    async def test_priority_write_failure_is_atomic_and_legacy_load_unchanged(self):
        storage = Storage()
        store = IncidentStore(storage, controller_id="flexa")
        settings = await store.open("invalid_settings", {"kind": "missing_settings"})
        before = deepcopy(storage.data)
        self.assertNotIn("deferred", await store.snapshot())
        self.assertEqual(storage.data, before)
        storage.fail = True
        with self.assertRaises(OSError):
            await store.open_electrical("invalid_power", {})
        self.assertEqual(storage.data, before)
        self.assertEqual(await store.electrical_revision(), 0)
        storage.fail = False
        electrical = await store.open_electrical("invalid_power", {})
        await store.archive(electrical)
        before = deepcopy(storage.data)
        storage.fail = True
        with self.assertRaises(OSError):
            await store.clear(electrical, verified=True)
        self.assertEqual(storage.data, before)
        self.assertEqual(await store.current_incident(), electrical)
        storage.fail = False
        await store.clear(electrical, verified=True)
        self.assertEqual(await store.current_incident(), settings)

    async def test_invalid_deferred_data_cannot_disappear_silently(self):
        storage = Storage()
        store = IncidentStore(storage, controller_id="flexa")
        await store.open("invalid_settings", {"kind": "conflicting_settings"})
        original = deepcopy(storage.data)
        for deferred in (None, {}, [deepcopy(original["active"])]):
            storage.data = deepcopy(original)
            storage.data["deferred"] = deferred
            with self.assertRaises(ValueError):
                await store.snapshot()

    async def test_replace_approval_is_atomic_and_preserves_history(self):
        from custom_components.airzone_flexa.restoration import ZoneSettings
        storage = Storage()
        store = IncidentStore(storage, controller_id="flexa")
        incident = await store.open("invalid_settings", {"kind": "conflicting_settings"})
        await store.archive(incident)
        first = (ZoneSettings(1, 180, 300, 220, 1),)
        second = (ZoneSettings(1, 190, 300, 240, 1),)
        await store.prepare_settings(incident, first, mode=4, zones=(1,))
        before = deepcopy(storage.data)
        with self.assertRaises(ValueError):
            await store.prepare_settings(incident, second, mode=1, zones=(1,))
        storage.fail = True
        with self.assertRaises(OSError):
            await store.prepare_settings(incident, second, mode=1, zones=(1,),
                replace_expected=(4, first), expected_revision=0)
        self.assertEqual(storage.data, before)
        storage.fail = False
        await store.prepare_settings(incident, second, mode=1, zones=(1,),
            replace_expected=(4, first), expected_revision=0)
        store = IncidentStore(storage, controller_id="flexa")
        self.assertEqual(await store.prepared_settings(incident), (1, second))
        self.assertEqual(await store.approval_revision(incident), 1)
        self.assertEqual((await store.snapshot())["approval_history"][incident.incident_id],
                         [before["repairs"][incident.incident_id]])
        with self.assertRaises(ValueError):
            await store.prepare_settings(incident, first, mode=4, zones=(1,),
                replace_expected=(1, second), expected_revision=0)
