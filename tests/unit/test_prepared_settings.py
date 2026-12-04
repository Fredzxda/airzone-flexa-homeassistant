import unittest
from copy import deepcopy
from custom_components.airzone_flexa.incident_store import IncidentStore
from custom_components.airzone_flexa.restoration import ZoneSettings


class Storage:
    def __init__(self):
        self.data = None
        self.fail = False

    async def async_load(self):
        return deepcopy(self.data)

    async def async_save(self, data):
        if self.fail:
            raise OSError("disk failure")
        self.data = deepcopy(data)


class PreparedSettingsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.storage = Storage()
        self.store = IncidentStore(self.storage, controller_id="flexa")
        self.incident = await self.store.open("invalid_settings", {"original": "invalid"})
        self.settings = (ZoneSettings(1, 180, 300, 215, 4),)

    async def prepare(self):
        await self.store.prepare_settings(self.incident, self.settings, mode=4, zones=(1,))

    async def test_persistence_and_original_evidence(self):
        await self.store.archive(self.incident)
        await self.prepare()
        reopened = IncidentStore(self.storage, controller_id="flexa")
        self.assertEqual(await reopened.prepared_settings(self.incident), (4, self.settings))
        snapshot = await reopened.snapshot()
        self.assertEqual(snapshot["active"], snapshot["archives"][0])
        self.assertEqual(snapshot["active"]["evidence"], {"original": "invalid"})

    async def test_archive_required(self):
        with self.assertRaises(ValueError):
            await self.prepare()

    async def test_incomplete_settings_rejected(self):
        await self.store.archive(self.incident)
        with self.assertRaises(ValueError):
            await self.store.prepare_settings(self.incident, self.settings, mode=4, zones=(1, 2))
        self.assertIsNone(await self.store.prepared_settings(self.incident))

    async def test_failed_save_preserves_previous(self):
        await self.store.archive(self.incident)
        await self.prepare()
        self.storage.fail = True
        with self.assertRaises(OSError):
            await self.store.prepare_settings(self.incident,
                (ZoneSettings(1, 180, 300, 230, 4),), mode=4, zones=(1,),
                replace_expected=(4, self.settings), expected_revision=0)
        self.assertEqual(await self.store.prepared_settings(self.incident), (4, self.settings))

    async def test_verified_clear_retains_repair_evidence(self):
        await self.store.archive(self.incident)
        await self.prepare()
        await self.store.clear(self.incident, verified=True)
        self.assertIsNone(await self.store.current_incident())
        self.assertIn(self.incident.incident_id, (await self.store.snapshot())["repairs"])
        with self.assertRaises(ValueError):
            await self.store.prepared_settings(self.incident)

    async def test_old_storage_without_repairs(self):
        await self.store.archive(self.incident)
        self.storage.data.pop("repairs", None)
        self.assertIsNone(await self.store.prepared_settings(self.incident))
        await self.prepare()
        self.assertEqual(await self.store.prepared_settings(self.incident), (4, self.settings))
