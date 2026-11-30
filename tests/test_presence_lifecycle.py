import unittest
from custom_components.airzone_flexa.presence import PresenceTracker
from custom_components.airzone_flexa.presence_store import PresenceStore
from custom_components.airzone_flexa.presence_lifecycle import PresenceLifecycle
from custom_components.airzone_flexa.command_manager import CommandManager
from custom_components.airzone_flexa.power import PowerController


class Storage:
    data = None
    writes = 0
    fail = False
    async def async_load(self):
        return self.data
    async def async_save(self, data):
        if self.fail:
            raise OSError("Storage unavailable")
        self.data = data
        self.writes += 1


class Switch:
    def __init__(self):
        self.calls = []
    async def state(self):
        return "on"
    async def set_power(self, enabled):
        self.calls.append(enabled)


class Journal:
    async def mark_pending(self, pending):
        raise AssertionError("Must not reach journal when presence save fails")


class LifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.now = 100
        self.tracker = PresenceTracker((1,), clock=lambda: self.now)
        self.storage = Storage()
        self.lifecycle = PresenceLifecycle(self.tracker,
            PresenceStore(self.storage, self.tracker), clock=lambda: self.now)
        await self.lifecycle.start()

    async def test_transitions_and_periodic(self):
        self.tracker.observe(1)
        await self.lifecycle.after_step()
        self.assertEqual(self.storage.writes, 1)
        self.now += 15
        self.tracker.observe(1)
        await self.lifecycle.after_step()
        self.assertEqual(self.storage.writes, 1)
        self.now += 300
        self.tracker.observe(1)
        await self.lifecycle.after_step()
        self.assertEqual(self.storage.writes, 2)
        self.tracker.observe(0)
        await self.lifecycle.after_step()
        self.assertEqual(self.storage.data["records"]["1"]["loss_count"], 1)
        self.tracker.observe(1)
        await self.lifecycle.after_step()
        self.assertIsNone(self.storage.data["records"]["1"]["open_loss_at"])

    async def test_maintenance_before_power(self):
        await self.lifecycle.before_power()
        self.assertTrue(self.storage.data["maintenance"])
        self.tracker.observe(0)
        await self.lifecycle.after_step()
        self.assertFalse(self.storage.data["maintenance"])

    async def test_storage_failure_prevents_cut(self):
        self.storage.fail = True
        switch = Switch()
        power = PowerController(CommandManager(object()), switch, Journal(),
                                presence_lifecycle=self.lifecycle)
        with self.assertRaises(OSError):
            await power.restart()
        self.assertEqual(switch.calls, [])

    async def test_close_flushes_timestamp(self):
        self.tracker.observe(1)
        await self.lifecycle.after_step()
        self.now += 15
        self.tracker.observe(1)
        await self.lifecycle.close()
        self.assertEqual(self.storage.data["records"]["1"]["last_confirmed_at"], self.now)
