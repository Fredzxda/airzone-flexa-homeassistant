import unittest
from types import SimpleNamespace
from custom_components.airzone_flexa.command_manager import CommandManager
from custom_components.airzone_flexa.startup_recovery import StartupRecovery


class Journal:
    def __init__(self, pending=False, saved=None):
        self.flag = pending
        self.saved = saved
    async def pending(self):
        return self.flag
    async def load(self):
        return self.saved


class StartupTests(unittest.IsolatedAsyncioTestCase):
    async def test_no_obligation_no_power_action(self):
        manager = CommandManager(None)
        journal = Journal()
        recovery = StartupRecovery(manager, None, journal,
                                   SimpleNamespace(journal=journal), [1])
        self.assertEqual(await recovery.run(), [])
        self.assertFalse(manager.suspended)

    async def test_pending_power_without_switch_blocks(self):
        manager = CommandManager(None)
        journal = Journal(pending=True)
        recovery = StartupRecovery(manager, None, journal,
                                   SimpleNamespace(journal=journal), [1])
        with self.assertRaises(RuntimeError):
            await recovery.run()
        self.assertTrue(manager.suspended)

    async def test_power_before_settings(self):
        manager = CommandManager(None)
        journal = Journal(True, [dict(zone=1, minimum=180, maximum=300,
                                      target=220, state=0)])
        calls = []
        class Power:
            async def recover_interrupted(self):
                calls.append("power")
            async def state(self):
                return "on"
            @property
            def switch(self):
                return self
        class Executor:
            async def run(self, settings, *, retry_only):
                assert retry_only
                calls.append("settings")
                manager.resume(reason="maintenance")
                return [], []
        executor = Executor()
        executor.journal = journal
        recovery = StartupRecovery(manager, Power(), journal, executor, [1])
        self.assertEqual(await recovery.run(), [])
        self.assertEqual(calls, ["power", "settings"])
        self.assertFalse(manager.suspended)
