import unittest
from custom_components.airzone_flexa.presence import PresenceTracker
from custom_components.airzone_flexa.presence_history import export_history, restore_history
from custom_components.airzone_flexa.presence_store import PresenceStore


class Storage:
    data = None
    writes = 0
    async def async_load(self):
        return self.data
    async def async_save(self, data):
        self.data = data
        self.writes += 1


class HistoryTests(unittest.IsolatedAsyncioTestCase):
    async def test_open_loss_survives_reload(self):
        now = [100]
        tracker = PresenceTracker((1, 6), clock=lambda: now[0])
        tracker.observe(33)
        now[0] = 115
        tracker.observe(1)
        storage = Storage()
        await PresenceStore(storage, tracker).flush()
        restored = PresenceTracker((1, 6), clock=lambda: now[0])
        await PresenceStore(storage, restored).load()
        self.assertEqual(restored.records[6].state, "unknown")
        self.assertEqual(restored.records[6].loss_count, 1)
        now[0] = 145
        restored.observe(1)
        self.assertEqual(restored.records[6].loss_count, 1)
        now[0] = 160
        restored.observe(33)
        self.assertEqual(restored.records[6].last_loss_duration, 45)

    async def test_maintenance_survives_reload(self):
        tracker = PresenceTracker((1,))
        tracker.observe(1)
        tracker.observe(None, maintenance=True)
        restored = PresenceTracker((1,))
        restore_history(restored, export_history(tracker))
        restored.observe(0)
        self.assertEqual(restored.records[1].loss_count, 0)

    async def test_invalid_history_is_atomic(self):
        tracker = PresenceTracker((1, 6))
        tracker.observe(33)
        before = tracker.snapshot()
        data = export_history(tracker)
        data["records"]["6"]["loss_count"] = -1
        with self.assertRaises(ValueError):
            restore_history(tracker, data)
        self.assertEqual(tracker.snapshot(), before)

    async def test_zone_mismatch(self):
        with self.assertRaises(ValueError):
            restore_history(PresenceTracker((2,)), export_history(PresenceTracker((1,))))

    async def test_no_redundant_save(self):
        storage = Storage()
        tracker = PresenceTracker((1,))
        store = PresenceStore(storage, tracker)
        await store.load()
        tracker.observe(1)
        await store.flush()
        await store.flush()
        self.assertEqual(storage.writes, 1)
