"""Real HA Core and Store, isolated temporary config directories, no hardware."""
import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from dataclasses import asdict

from homeassistant.core import HomeAssistant
from tests.fixtures.recovery import Bus
from custom_components.airzone_flexa.checkpoint_store import CheckpointStore
from custom_components.airzone_flexa.power_store import PowerStore
from custom_components.airzone_flexa.maintenance_store import MaintenanceStore
from custom_components.airzone_flexa.incident_store import create_incident_store
from custom_components.airzone_flexa.recovery_checkpoint import RecoveryCheckpoint, STAGES
from custom_components.airzone_flexa.restoration import ZoneSettings
from custom_components.airzone_flexa.command_manager import CommandManager
from custom_components.airzone_flexa.maintenance import MaintenanceExecutor
from custom_components.airzone_flexa.durable_recovery import DurableRecovery
from custom_components.airzone_flexa.durable_startup import DurableStartup
from custom_components.airzone_flexa.power import PowerController
from custom_components.airzone_flexa.switch_health import SwitchHealth


class Switch:
    def __init__(self):
        self.calls = []

    async def state(self):
        return "on"

    async def set_power(self, enabled):
        self.calls.append(enabled)
        raise AssertionError("Register-only recovery must not command power")


class RealStorageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.settings = (ZoneSettings(1, 180, 300, 220, 1),)
        self.entry_id = "entry_a"
        self.switch_id = "switch.flexa"
        self.controller_id = "controller_a"
        self.hass = self.new_hass()

    def new_hass(self):
        # No HA bootstrap, integration setup, storage patch or fixture mock.
        hass = HomeAssistant(str(self.directory))
        self.addCleanup(hass.import_executor.shutdown)
        return hass

    def checkpoints(self, hass, **overrides):
        identity = dict(controller_id=self.controller_id,
                        switch_id=self.switch_id, zones=(1,))
        identity.update(overrides)
        return CheckpointStore(hass, self.entry_id, **identity)

    def power(self, hass, switch_id=None):
        return PowerStore(hass, self.entry_id, switch_id or self.switch_id)

    def incidents(self, hass):
        return create_incident_store(hass, self.entry_id,
                                     controller_id=self.controller_id)

    async def disk_data(self, suffix):
        path = self.directory / ".storage" / f"airzone_flexa.{self.entry_id}.{suffix}"
        envelope = json.loads(await asyncio.to_thread(path.read_text, encoding="utf-8"))
        self.assertEqual(envelope["key"], f"airzone_flexa.{self.entry_id}.{suffix}")
        self.assertEqual(envelope["version"], 1)
        return envelope["data"]

    async def seed_checkpoint(self, stage):
        store = self.checkpoints(self.hass)
        checkpoint = RecoveryCheckpoint(self.controller_id, self.switch_id, 4,
                                        self.settings)
        await store.save(checkpoint, expected=None)
        for next_stage in STAGES[1:STAGES.index(stage) + 1]:
            advanced = checkpoint.advance(next_stage)
            await store.save(advanced, expected=checkpoint)
            checkpoint = advanced
        return checkpoint

    async def test_checkpoint_roundtrip_all_stages_and_clear(self):
        checkpoint = await self.seed_checkpoint("prepared")
        for stage in STAGES:
            self.assertEqual(checkpoint.stage, stage)
            self.assertEqual(await self.disk_data("checkpoint"),
                             {"checkpoint": checkpoint.export()})
            store = self.checkpoints(self.new_hass())
            self.assertEqual(await store.load(), checkpoint)
            if stage != "verify":
                with self.assertRaises(ValueError):
                    await store.save(None, expected=checkpoint)
                advanced = checkpoint.advance(STAGES[STAGES.index(stage) + 1])
                await store.save(advanced, expected=checkpoint)
                checkpoint = advanced
        await store.save(None, expected=checkpoint)
        self.assertIsNone(await self.checkpoints(self.new_hass()).load())
        self.assertEqual(await self.disk_data("checkpoint"), {"checkpoint": None})

    async def test_checkpoint_rejects_identity_and_stale_snapshot(self):
        checkpoint = await self.seed_checkpoint("minimum")
        hass = self.new_hass()
        for overrides in ({"controller_id": "other"}, {"switch_id": "switch.other"},
                          {"zones": (1, 2)}):
            with self.subTest(overrides=overrides):
                with self.assertRaises(ValueError):
                    await self.checkpoints(hass, **overrides).load()
        store = self.checkpoints(hass)
        stale = RecoveryCheckpoint(self.controller_id, self.switch_id, 4,
                                   self.settings, "minimum")
        with self.assertRaises(RuntimeError):
            await store.save(stale.advance("maximum"), expected=stale)
        self.assertEqual(await self.checkpoints(self.new_hass()).load(), checkpoint)

    async def test_pending_and_incoherent_power_survive_recreation(self):
        await self.power(self.hass).mark_pending(True)
        marker = {"pending": True, "switch_id": self.switch_id}
        self.assertEqual(await self.disk_data("power"), marker)
        hass = self.new_hass()
        power = self.power(hass)
        self.assertTrue(await power.pending())
        other = self.power(hass, "switch.other")
        with self.assertRaises(RuntimeError):
            await other.pending()
        with self.assertRaises(RuntimeError):
            await other.mark_pending(False)
        await power.mark_incoherent(expected=marker, verified=True)
        power = self.power(self.new_hass())
        marker = await power.raw_marker()
        self.assertTrue(marker["incoherent"])
        self.assertFalse(await power.pending())
        for pending in (False, True):
            with self.assertRaises(RuntimeError):
                await power.mark_pending(pending)
        self.assertEqual(await self.disk_data("power"), marker)
        await power.clear_incoherent(expected=marker, verified=True)
        self.assertEqual(await self.power(self.new_hass()).raw_marker(),
                         {"pending": False, "switch_id": self.switch_id})

    async def test_incident_and_legacy_evidence_survive_recreation(self):
        legacy = [asdict(zone) for zone in self.settings]
        await MaintenanceStore(self.hass, self.entry_id).save(legacy)
        incident_store = self.incidents(self.hass)
        incident = await incident_store.open("invalid_settings", {"legacy": legacy})
        await incident_store.archive(incident)
        await incident_store.archive_legacy(incident, legacy)
        await incident_store.prepare_settings(incident, self.settings, mode=4, zones=(1,))
        hass = self.new_hass()
        incident_store = self.incidents(hass)
        legacy_store = MaintenanceStore(hass, self.entry_id)
        self.assertEqual(await legacy_store.load(), legacy)
        self.assertEqual(await incident_store.current_incident(), incident)
        self.assertEqual(await incident_store.prepared_settings(incident),
                         (4, self.settings))
        self.assertIsNone(await MaintenanceStore(hass, "entry_b").load())
        with self.assertRaises(RuntimeError):
            await legacy_store.retire_repaired(expected=[], verified=True)
        await legacy_store.retire_repaired(expected=legacy, verified=True)
        await incident_store.clear(incident, verified=True)
        hass = self.new_hass()
        self.assertIsNone(await MaintenanceStore(hass, self.entry_id).load())
        self.assertIsNone(await self.incidents(hass).current_incident())
        evidence = await self.disk_data("incidents")
        self.assertEqual(evidence["legacy_evidence"][incident.incident_id], legacy)
        self.assertEqual(evidence["archives"][0]["incident_id"], incident.incident_id)
        self.assertIn(incident.incident_id, evidence["repairs"])

    async def test_recovery_from_real_saved_checkpoint(self):
        saved = await self.seed_checkpoint("maximum")
        await self.power(self.hass).mark_pending(False)
        hass = self.new_hass()
        checkpoints = self.checkpoints(hass)
        self.assertEqual(await checkpoints.load(), saved)
        journal = self.power(hass)
        legacy = MaintenanceStore(hass, self.entry_id)
        incidents = self.incidents(hass)
        bus = Bus()
        bus.words.update({256: 6, 259: 180})
        switch = Switch()
        manager = CommandManager(bus)
        guard = SwitchHealth(configured=True)
        delays = []
        async def sleep(seconds):
            delays.append(seconds)
            await asyncio.sleep(0)
        power = PowerController(manager, switch, journal,
                                switch_health=guard, clock=lambda: 30, sleep=sleep)
        executor = MaintenanceExecutor(manager, legacy, sleep=sleep)
        recovery = DurableRecovery(manager, power, executor, [1],
                                   checkpoints, journal,
                                   controller_id=self.controller_id,
                                   switch_id=self.switch_id, sleep=sleep)
        startup = DurableStartup(manager, power, journal, recovery,
                                 checkpoints, legacy, incidents)
        self.assertEqual(await asyncio.wait_for(startup.run(), 10), "normal")
        self.assertEqual(bus.words[259], 220)
        self.assertEqual(bus.words[256], 3)
        self.assertEqual(delays, [30])
        self.assertEqual(switch.calls, [])
        self.assertFalse(manager.suspended)
        self.assertIsNone(await self.checkpoints(self.new_hass()).load())
        self.assertEqual(await self.disk_data("checkpoint"), {"checkpoint": None})
