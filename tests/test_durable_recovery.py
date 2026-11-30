import unittest
from custom_components.airzone_flexa.command_manager import CommandManager
from custom_components.airzone_flexa.maintenance import MaintenanceExecutor
from custom_components.airzone_flexa.durable_recovery import DurableRecovery
from custom_components.airzone_flexa.recovery import RecoveryError
from custom_components.airzone_flexa.recovery_checkpoint import RecoveryCheckpoint
from custom_components.airzone_flexa.restoration import ZoneSettings


class Bus:
    def __init__(self):
        self.words = {0: 4, 9: 1, 256: 4, 257: 180, 258: 300, 259: 220}
    async def read(self, address):
        return self.words[address]
    async def write(self, address, value):
        self.words[address] = value


class Store:
    def __init__(self, current=None):
        self.current = current
    async def load(self):
        return self.current
    async def save(self, checkpoint, *, expected):
        assert self.current == expected
        self.current = checkpoint


class Power:
    def __init__(self):
        self.switch = self
        self.cuts = 0
        self.restores = 0
        self.flag = False
    async def state(self):
        return "off" if self.flag else "on"
    async def pending(self):
        return self.flag
    async def restart(self, *, owner):
        self.cuts += 1
    async def recover_interrupted(self):
        self.restores += 1
        self.flag = False


class DurableTests(unittest.IsolatedAsyncioTestCase):
    def setup_recovery(self, stage=None):
        self.settings = (ZoneSettings(1, 180, 300, 220, 4),)
        self.bus = Bus()
        self.manager = CommandManager(self.bus)
        self.power = Power()
        self.store = Store(None if stage is None else RecoveryCheckpoint(
            "c", "s", 4, self.settings, stage))
        async def sleep(seconds):
            pass
        executor = MaintenanceExecutor(self.manager, Store(), sleep=sleep)
        return DurableRecovery(self.manager, self.power, executor, [1],
            self.store, self.power, controller_id="c", switch_id="s", sleep=sleep)

    async def test_fresh_recovery(self):
        recovery = self.setup_recovery()
        self.assertEqual(await recovery.run(self.settings, approved_mode=4), [])
        self.assertEqual(self.power.cuts, 1)
        self.assertIsNone(self.store.current)

    async def test_pending_power_resume(self):
        recovery = self.setup_recovery("power_started")
        self.power.flag = True
        self.assertEqual(await recovery.resume(), [])
        self.assertEqual(self.power.cuts, 0)
        self.assertEqual(self.power.restores, 1)

    async def test_register_resume_no_cut(self):
        recovery = self.setup_recovery("minimum")
        self.bus.words[259] = 180
        self.assertEqual(await recovery.resume(), [])
        self.assertEqual(self.power.cuts, 0)
        self.assertEqual(self.bus.words[259], 220)

    async def test_changed_mode_blocks(self):
        recovery = self.setup_recovery("minimum")
        self.bus.words[0] = 0
        with self.assertRaisesRegex(RecoveryError, "Operating mode changed"):
            await recovery.resume()
        self.assertEqual(self.store.current.stage, "minimum")
        self.assertTrue(self.manager.suspended)
