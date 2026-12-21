import unittest
from custom_components.airzone_flexa.command_manager import CommandManager, TransportError
from custom_components.airzone_flexa.maintenance import MaintenanceExecutor
from custom_components.airzone_flexa.checkpoint_executor import CheckpointExecutor
from custom_components.airzone_flexa.recovery_checkpoint import RecoveryCheckpoint, STAGES
from custom_components.airzone_flexa.restoration import ZoneSettings


class Bus:
    def __init__(self):
        self.words = {9: 1, 256: 4, 259: 220}
    async def read(self, address):
        return self.words[address]
    async def write(self, address, value):
        self.words[address] = value


class Store:
    def __init__(self, checkpoint):
        self.current = checkpoint
    async def load(self):
        return self.current
    async def save(self, checkpoint, *, expected):
        assert self.current == expected
        self.current = checkpoint


class ResumeTests(unittest.IsolatedAsyncioTestCase):
    async def test_resume_each_register_stage(self):
        for stage in STAGES[2:]:
            with self.subTest(stage=stage):
                checkpoint = RecoveryCheckpoint("c", "s", 4,
                    (ZoneSettings(1, 180, 300, 220, 4),), stage)
                bus = Bus()
                manager = CommandManager(bus)
                store = Store(checkpoint)
                delays = []
                async def sleep(seconds):
                    delays.append(seconds)
                async def validate(checkpoint, owner):
                    pass
                executor = MaintenanceExecutor(manager, None, sleep=sleep)
                owner = manager.begin_maintenance()
                self.assertEqual(await CheckpointExecutor(executor, store, validate).run(
                    checkpoint, owner=owner), [])
                self.assertIsNone(store.current)
                self.assertEqual(bus.words[259], 220)
                expected = {"power_restored": [10, 30, 30], "enable": [10, 30, 30],
                            "minimum": [30, 30], "maximum": [30]}
                self.assertEqual(delays, expected.get(stage, []))

    async def test_interrupted_delay_retains_stage(self):
        checkpoint = RecoveryCheckpoint("c", "s", 4,
            (ZoneSettings(1, 180, 300, 220, 4),), "minimum")
        bus = Bus()
        manager = CommandManager(bus)
        store = Store(checkpoint)
        async def sleep(seconds):
            raise InterruptedError()
        async def validate(checkpoint, owner):
            pass
        owner = manager.begin_maintenance()
        executor = MaintenanceExecutor(manager, None, sleep=sleep)
        with self.assertRaises(InterruptedError):
            await CheckpointExecutor(executor, store, validate).run(checkpoint, owner=owner)
        self.assertEqual(store.current, checkpoint)
        self.assertEqual(bus.words[259], 180)

    async def test_unavailable_and_mismatch_are_distinct(self):
        checkpoint = RecoveryCheckpoint("c", "s", 4,
            (ZoneSettings(1, 180, 300, 220, 4),), "verify")
        bus = Bus()
        bus.words[259] = 300
        bus.words[256] = 0
        original_read = bus.read
        async def read(address):
            if address == 256:
                raise TransportError("Unavailable")
            return await original_read(address)
        bus.read = read
        manager = CommandManager(bus)
        store = Store(checkpoint)
        async def validate(checkpoint, owner):
            pass
        owner = manager.begin_maintenance()
        failures = await CheckpointExecutor(
            MaintenanceExecutor(manager, None), store, validate).run(checkpoint, owner=owner)
        self.assertEqual([(f.address, f.status) for f in failures],
                         [(259, "verification_mismatch"), (256, "verification_unavailable")])
        self.assertEqual(store.current, checkpoint)
        self.assertEqual(bus.words[259], 300)
        self.assertEqual(bus.words[256], 0)

    async def test_stage_verification_transient_read_requires_distinct_resume(self):
        checkpoint = RecoveryCheckpoint("c", "s", 4,
            (ZoneSettings(1, 180, 300, 220, 4),), "verify")
        bus = Bus()
        original = bus.read
        reads = []
        async def read(address):
            if address == 259:
                reads.append(address)
                if len(reads) == 1:
                    raise TransportError("Transient failure")
            return await original(address)
        bus.read = read
        manager = CommandManager(bus, retry_delay=.001)
        owner = manager.begin_maintenance()
        store = Store(checkpoint)
        async def validate(checkpoint, owner):
            pass
        executor = CheckpointExecutor(MaintenanceExecutor(manager, None),
                                      store, validate, stage_presence=True)
        failures = await executor.run(checkpoint, owner=owner)
        self.assertEqual([f.status for f in failures], ["verification_unavailable"])
        self.assertEqual(reads, [259])
        self.assertEqual(store.current, checkpoint)
        self.assertEqual(executor.last_failure, {"stage": "verify", "address": 259,
                                                "status": "verification_unavailable"})
        self.assertEqual(await executor.run(checkpoint, owner=owner), [])
        self.assertEqual(reads, [259, 259])
        self.assertIsNone(executor.last_failure)
        self.assertIsNone(store.current)

    async def test_stage_verification_exhaustion_exposes_failure_without_retiring(self):
        checkpoint = RecoveryCheckpoint("c", "s", 4,
            (ZoneSettings(1, 180, 300, 220, 4),), "verify")
        bus = Bus()
        original = bus.read
        async def read(address):
            if address == 259:
                raise TransportError("Persistent failure")
            return await original(address)
        bus.read = read
        manager = CommandManager(bus, retry_delay=.001)
        owner = manager.begin_maintenance()
        store = Store(checkpoint)
        async def validate(checkpoint, owner):
            pass
        executor = CheckpointExecutor(MaintenanceExecutor(manager, None),
                                      store, validate, stage_presence=True)
        failures = await executor.run(checkpoint, owner=owner)
        self.assertEqual([f.status for f in failures], ["verification_unavailable"])
        self.assertEqual(executor.last_failure, {"stage": "verify", "address": 259,
                                                "status": "verification_unavailable"})
        self.assertEqual(store.current, checkpoint)
