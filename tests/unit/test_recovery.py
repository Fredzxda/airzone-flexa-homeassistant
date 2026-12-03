import unittest
import asyncio
from custom_components.airzone_flexa.command_manager import CommandManager
from custom_components.airzone_flexa.maintenance import MaintenanceExecutor
from custom_components.airzone_flexa.recovery import RecoveryCoordinator, RecoveryError
from custom_components.airzone_flexa.restoration import ZoneSettings


class Bus:
    def __init__(self):
        self.words = {0: 4, 9: 1, 256: 0, 257: 180, 258: 300, 259: 220}
    async def read(self, address):
        return self.words[address]
    async def write(self, address, value):
        self.words[address] = value


class Journal:
    data = None
    async def load(self):
        return self.data
    async def save(self, data):
        self.data = data


class Power:
    def __init__(self, manager, journal):
        self.manager = manager
        self.journal = journal
    async def restart(self, *, owner):
        assert self.journal.data is not None
        assert owner is self.manager.maintenance_owner
        assert (await self.manager.execute(9, health_probe=True)).status == "suspended"


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_complete_recovery(self):
        bus = Bus()
        manager = CommandManager(bus)
        journal = Journal()
        sleep = lambda _: asyncio.sleep(0)
        executor = MaintenanceExecutor(manager, journal, sleep=sleep)
        recovery = RecoveryCoordinator(manager, Power(manager, journal), executor,
                                       [1], sleep=sleep)
        stages, failures = await recovery.run([ZoneSettings(1, 180, 300, 220, 0)],
                                              approved_mode=4)
        self.assertEqual((stages, failures), ([], []))
        self.assertEqual(bus.words[259], 220)
        self.assertEqual(bus.words[256], 0)
        self.assertIsNone(journal.data)
        self.assertFalse(manager.suspended)

    async def test_changed_mode_retains_obligation(self):
        bus = Bus()
        bus.words[0] = 0
        manager = CommandManager(bus)
        journal = Journal()
        executor = MaintenanceExecutor(manager, journal)
        recovery = RecoveryCoordinator(manager, Power(manager, journal), executor, [1])
        with self.assertRaises(RecoveryError):
            await recovery.run([ZoneSettings(1, 180, 300, 220, 0)], approved_mode=4)
        self.assertIsNotNone(journal.data)
        self.assertTrue(manager.suspended)

    async def test_ventilation_allowed(self):
        bus = Bus()
        bus.words[0] = 3
        manager = CommandManager(bus)
        journal = Journal()
        sleep = lambda _: asyncio.sleep(0)
        executor = MaintenanceExecutor(manager, journal, sleep=sleep)
        recovery = RecoveryCoordinator(manager, Power(manager, journal), executor,
                                       [1], sleep=sleep)
        self.assertEqual(await recovery.run([ZoneSettings(1, 180, 300, 220, 0)],
                                            approved_mode=3), ([], []))

    async def test_off_mode_refused_before_power_cycle(self):
        manager = CommandManager(Bus())
        journal = Journal()
        executor = MaintenanceExecutor(manager, journal)
        recovery = RecoveryCoordinator(manager, Power(manager, journal), executor, [1])
        with self.assertRaises(RecoveryError):
            await recovery.run([ZoneSettings(1, 180, 300, 220, 0)], approved_mode=0)
        self.assertIsNone(journal.data)
        self.assertFalse(manager.suspended)
