import unittest
from custom_components.airzone_flexa.command_manager import CommandManager
from custom_components.airzone_flexa.intervention import Intervention, InterventionResolver


class Bus:
    def __init__(self):
        self.word = 300
    async def read(self, address):
        return self.word
    async def write(self, address, value):
        self.word = value


class Backend:
    async def current_incident(self):
        return Intervention("invalid_settings", "current")


class RepairTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_repair_owner_can_write(self):
        bus = Bus()
        manager = CommandManager(bus)
        manager.suspend(reason="intervention")
        owner = manager.begin_repair()
        self.assertEqual((await manager.execute(259, value=220)).status, "suspended")
        self.assertEqual((await manager.execute(259, value=220, owner=object())).status, "suspended")
        self.assertEqual((await manager.execute(259, value=220, owner=owner)).status, "confirmed")
        manager.end_maintenance(owner, resolved=False)
        self.assertEqual((await manager.execute(259, value=230, owner=owner)).status, "suspended")
        self.assertEqual(bus.word, 220)

    async def test_ordinary_maintenance_cannot_bypass_intervention(self):
        manager = CommandManager(Bus())
        manager.suspend(reason="intervention")
        owner = manager.begin_maintenance()
        self.assertEqual((await manager.execute(259, owner=owner)).status, "suspended")
        manager.end_maintenance(owner, resolved=False)

    async def test_manual_block_revokes_repair_access(self):
        manager = CommandManager(Bus())
        manager.suspend(reason="intervention")
        owner = manager.begin_repair()
        manager.suspend(reason="manual")
        self.assertEqual((await manager.execute(259, owner=owner)).status, "suspended")
        manager.end_maintenance(owner, resolved=False)

    async def test_stale_or_invalid_action_does_not_suspend(self):
        manager = CommandManager(Bus())
        resolver = InterventionResolver(manager, Backend())
        for incident, action in (("old", "abandon"), ("current", "unknown")):
            with self.assertRaises(ValueError):
                await resolver.resolve(incident, action, confirmed=True)
            self.assertFalse(manager.suspended)

    async def test_startup_blocks_repair(self):
        manager = CommandManager(Bus())
        manager.suspend(reason="startup")
        with self.assertRaises(RuntimeError):
            manager.begin_repair()
