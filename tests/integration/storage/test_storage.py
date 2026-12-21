"""Real HA Core and Store, isolated temporary config directories, no hardware."""
import asyncio
import base64
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event as ThreadEvent
import unittest
from dataclasses import asdict

from homeassistant.core import CoreState, HomeAssistant
from homeassistant.helpers import issue_registry as ir
from custom_components.airzone_flexa.repairs import RepairsBridge, async_create_fix_flow
from homeassistant.util.file import WriteError
from unittest.mock import patch
from custom_components.airzone_flexa.verified_store import StorageError, VerifiedStore
from custom_components.airzone_flexa.runtime import AirzoneRuntime, RuntimeConfig
from custom_components.airzone_flexa.installation import (
    endpoint_identity, binding_valid, validate_connection, authorize_new, provision_once)
from custom_components.airzone_flexa.config_flow import AirzoneFlexaConfigFlow
from custom_components.airzone_flexa import async_setup_entry, async_unload_entry
from types import SimpleNamespace
from custom_components.airzone_flexa.journal_inventory import JournalInventory, JOURNALS
from custom_components.airzone_flexa.missing_settings_repair import MissingSettingsRepair
from custom_components.airzone_flexa.conflicting_settings_repair import ConflictingSettingsRepair
from custom_components.airzone_flexa.power_journal_repair import PowerJournalRepair
from custom_components.airzone_flexa.incident_journal_repair import IncidentJournalRepair
from custom_components.airzone_flexa.inventory_repair import InventoryRepair
from custom_components.airzone_flexa.global_recovery_diagnosis import GlobalRecoveryInspector, MAX_DIAGNOSTIC_BYTES
from custom_components.airzone_flexa.global_recovery_record import GlobalRecoveryRecord
from custom_components.airzone_flexa.global_power_repair import GlobalPowerRepair
from custom_components.airzone_flexa.global_journal_reconstruction import GlobalJournalReconstruction
from custom_components.airzone_flexa.global_settings_review import GlobalSettingsReview
from custom_components.airzone_flexa.global_settings_restoration import GlobalSettingsRestoration
from custom_components.airzone_flexa.global_obligation_retirement import GlobalObligationRetirement
from custom_components.airzone_flexa.global_recovery_release import GlobalRecoveryRelease
from custom_components.airzone_flexa.global_settings_revision import GlobalSettingsRevision
from custom_components.airzone_flexa.global_evidence_revision import GlobalEvidenceRevision
from custom_components.airzone_flexa.global_retirement_recheck import GlobalRetirementRecheck
from custom_components.airzone_flexa.global_late_peer_repair import GlobalLatePeerRepair
from custom_components.airzone_flexa.global_active_peer_settings import GlobalActivePeerSettings
from custom_components.airzone_flexa.global_active_safety_repair import GlobalActiveSafetyRepair
from custom_components.airzone_flexa.global_active_damage_revision import GlobalActiveDamageRevision
from custom_components.airzone_flexa.automatic_recovery import AutomaticRecovery
from custom_components.airzone_flexa.repair_settings import RepairError
from custom_components.airzone_flexa.command_manager import TransportError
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

    async def test_corrupt_json_is_not_treated_as_missing_or_overwritten(self):
        checkpoint = await self.seed_checkpoint("minimum")
        path = self.directory / ".storage" / f"airzone_flexa.{self.entry_id}.checkpoint"
        corrupt = b'{"version":1,"data":'
        await asyncio.to_thread(path.write_bytes, corrupt)
        store = self.checkpoints(self.new_hass())
        with self.assertRaises(StorageError):
            await store.load()
        with self.assertRaises(StorageError):
            await store.save(checkpoint.advance("maximum"), expected=checkpoint)
        self.assertEqual(await asyncio.to_thread(path.read_bytes), corrupt)
        self.assertEqual(list(path.parent.glob(path.name + ".corrupt.*")), [])

    async def test_silent_ha_write_failure_detected_and_old_marker_retained(self):
        power = self.power(self.hass)
        await power.mark_pending(True)
        with patch("homeassistant.helpers.storage.write_utf8_file_atomic",
                   side_effect=WriteError("Injected write failure")) as writer:
            with self.assertRaises(StorageError):
                await power.mark_pending(False)
            writer.assert_called_once()
        self.assertTrue(await self.power(self.new_hass()).pending())
        self.assertEqual(await self.disk_data("power"),
                         {"pending": True, "switch_id": self.switch_id})

    async def test_shutdown_refuses_deferred_save(self):
        power = self.power(self.hass)
        await power.mark_pending(True)
        for state in (CoreState.stopping, CoreState.final_write, CoreState.stopped):
            self.hass.set_state(state)
            with self.subTest(state=state):
                with self.assertRaises(StorageError):
                    await power.mark_pending(False)
        self.assertTrue(await self.power(self.new_hass()).pending())

    async def test_real_filesystem_error_is_not_empty_journal(self):
        # A regular file where the storage directory belongs makes reads fail.
        await asyncio.to_thread((self.directory / ".storage").write_text, "blocked")
        power = self.power(self.hass)
        with self.assertRaises(StorageError):
            await power.pending()
        with self.assertRaises(StorageError):
            await power.mark_pending(True)

    async def test_failed_pending_save_prevents_any_electrical_command(self):
        power = self.power(self.hass)
        await power.mark_pending(False)
        switch = Switch()
        manager = CommandManager(Bus())
        controller = PowerController(manager, switch, power)
        with patch("homeassistant.helpers.storage.write_utf8_file_atomic",
                   side_effect=WriteError("Injected write failure")) as writer:
            with self.assertRaises(StorageError):
                await controller.restart()
            writer.assert_called_once()
        self.assertEqual(switch.calls, [])
        self.assertTrue(manager.suspended)
        self.assertEqual(controller.status, "failed")
        self.assertFalse(await self.power(self.new_hass()).pending())

    async def test_wrong_envelope_and_duplicate_keys_are_refused(self):
        power = self.power(self.hass)
        await power.mark_pending(True)
        path = self.directory / ".storage" / f"airzone_flexa.{self.entry_id}.power"
        for raw in ('{"version":1,"version":1,"key":"duplicate","data":{}}',
                    '{"version":1,"key":"other","data":{}}',
                    '{"version":true,"key":"airzone_flexa.entry_a.power","data":{}}'):
            with self.subTest(raw=raw):
                await asyncio.to_thread(path.write_text, raw)
                with self.assertRaises(StorageError):
                    await self.power(self.new_hass()).raw_marker()
                self.assertEqual(await asyncio.to_thread(path.read_text), raw)

    async def test_shutdown_after_pending_save_blocks_off_dispatch(self):
        journal = self.power(self.hass)
        await journal.mark_pending(False)
        hass = self.hass
        class ShutdownSwitch(Switch):
            async def state(self):
                if await journal.pending():
                    hass.set_state(CoreState.stopping)
                return "on"
        switch = ShutdownSwitch()
        manager = CommandManager(Bus())
        controller = PowerController(manager, switch, journal)
        with self.assertRaises(StorageError):
            await controller.restart()
        self.assertEqual(switch.calls, [])
        self.assertTrue(manager.suspended)
        self.assertFalse(controller.lock.locked())
        self.assertTrue(await self.power(self.new_hass()).pending())

    async def test_shutdown_after_off_still_restores_power(self):
        journal = self.power(self.hass)
        hass = self.hass
        class CyclingSwitch:
            def __init__(self):
                self.calls = []
                self.enabled = True
            async def state(self):
                return "on" if self.enabled else "off"
            async def set_power(self, enabled):
                self.calls.append(enabled)
                self.enabled = enabled
        switch = CyclingSwitch()
        manager = CommandManager(Bus())
        async def sleep(seconds):
            self.assertEqual(seconds, 5)
            self.assertFalse(switch.enabled)
            self.assertTrue(await journal.pending())
            hass.set_state(CoreState.stopping)
        controller = PowerController(manager, switch, journal, sleep=sleep)
        with self.assertRaises(StorageError):
            await controller.restart()
        self.assertEqual(switch.calls, [False, True])
        self.assertTrue(switch.enabled)
        self.assertTrue(manager.suspended)
        self.assertTrue(await self.power(self.new_hass()).pending())

    async def test_failed_clear_after_on_recovers_without_second_cut(self):
        journal = self.power(self.hass)
        class CyclingSwitch:
            def __init__(self):
                self.calls = []
                self.enabled = True
            async def state(self):
                return "on" if self.enabled else "off"
            async def set_power(self, enabled):
                self.calls.append(enabled)
                self.enabled = enabled
        switch = CyclingSwitch()
        manager = CommandManager(Bus())
        async def sleep(seconds):
            self.assertTrue(await journal.pending())
        controller = PowerController(manager, switch, journal, sleep=sleep)
        from homeassistant.helpers.storage import write_utf8_file_atomic
        def fail_clear(path, *args, **kwargs):
            if switch.calls == [False, True]:
                raise WriteError("Cannot clear pending marker")
            return write_utf8_file_atomic(path, *args, **kwargs)
        with patch("homeassistant.helpers.storage.write_utf8_file_atomic",
                   side_effect=fail_clear) as writer:
            with self.assertRaises(StorageError):
                await controller.restart()
            self.assertEqual(writer.call_count, 2)
        self.assertEqual(switch.calls, [False, True])
        self.assertTrue(switch.enabled)
        self.assertTrue(manager.suspended)
        hass = self.new_hass()
        journal = self.power(hass)
        self.assertTrue(await journal.pending())
        new_manager = CommandManager(Bus())
        controller = PowerController(new_manager, switch, journal)
        startup = DurableStartup(new_manager, controller, journal, None,
                                 self.checkpoints(hass),
                                 MaintenanceStore(hass, self.entry_id),
                                 self.incidents(hass))
        self.assertEqual(await asyncio.wait_for(startup.run(), 10), "normal")
        self.assertEqual(switch.calls, [False, True, True])
        self.assertFalse(await self.power(self.new_hass()).pending())
        self.assertFalse(new_manager.suspended)

    async def test_shutdown_before_preparation_never_creates_obligation(self):
        journal = self.power(self.hass)
        self.hass.set_state(CoreState.stopping)
        switch = Switch()
        controller = PowerController(CommandManager(Bus()), switch, journal)
        with self.assertRaises(StorageError):
            await controller.restart()
        self.assertEqual(switch.calls, [])
        self.assertIsNone(await self.power(self.new_hass()).raw_marker())

    async def cancel_disk_commit(self, *, fail=False, after_replace=False):
        """Pause the actual HA file writer, not the async storage adapter."""
        from homeassistant.helpers.storage import write_utf8_file_atomic
        journal = self.power(self.hass)
        await journal.mark_pending(False)
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        release = ThreadEvent()
        calls = []

        def paused_writer(path, *args, **kwargs):
            calls.append(path)
            if len(calls) != 1:
                return write_utf8_file_atomic(path, *args, **kwargs)
            if after_replace:
                write_utf8_file_atomic(path, *args, **kwargs)
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(5):
                raise AssertionError("Test did not release disk writer")
            if fail:
                raise WriteError("Injected failure after cancellation")
            if not after_replace:
                return write_utf8_file_atomic(path, *args, **kwargs)

        tasks = []
        with patch("homeassistant.helpers.storage.write_utf8_file_atomic",
                   side_effect=paused_writer):
            try:
                first = asyncio.create_task(journal.mark_pending(True))
                tasks.append(first)
                await asyncio.wait_for(entered.wait(), 2)
                self.assertTrue(journal.lock.locked())
                self.assertTrue(journal.store.lock.locked())
                self.assertEqual(await self.disk_data("power"),
                                 {"pending": after_replace,
                                  "switch_id": self.switch_id})
                first.cancel()
                await asyncio.sleep(0)
                first.cancel()  # A repeated cancellation must not release either lock.
                await asyncio.sleep(0)
                reader_entered = asyncio.Event()
                writer_entered = asyncio.Event()

                async def read_next():
                    reader_entered.set()
                    return await journal.pending()

                async def write_next():
                    writer_entered.set()
                    await journal.mark_pending(False)

                reader = asyncio.create_task(read_next())
                tasks.append(reader)
                await asyncio.wait_for(reader_entered.wait(), 2)
                second = asyncio.create_task(write_next())
                tasks.append(second)
                await asyncio.wait_for(writer_entered.wait(), 2)
                self.assertFalse(first.done())
                self.assertFalse(reader.done())
                self.assertFalse(second.done())
                self.assertTrue(journal.lock.locked())
                self.assertTrue(journal.store.lock.locked())
                self.assertEqual(len(calls), 1)
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(first, 3)
                # The queued read sees the actual first commit outcome, not a
                # pending in-memory payload or the subsequent queued write.
                self.assertEqual(await asyncio.wait_for(reader, 3), not fail)
                await asyncio.wait_for(second, 3)
                self.assertEqual(len(calls), 2)
                self.assertFalse(journal.lock.locked())
                self.assertFalse(journal.store.lock.locked())
                self.assertFalse(await self.power(self.new_hass()).pending())
            finally:
                release.set()
                await asyncio.gather(*tasks, return_exceptions=True)

    async def test_cancel_before_atomic_replace_serializes_next_operations(self):
        await self.cancel_disk_commit()

    async def test_cancel_after_atomic_replace_serializes_next_operations(self):
        await self.cancel_disk_commit(after_replace=True)

    async def test_cancel_failed_disk_commit_releases_locks_after_failure(self):
        await self.cancel_disk_commit(fail=True)

    async def test_cancel_pending_save_never_dispatches_off(self):
        from homeassistant.helpers.storage import write_utf8_file_atomic
        journal = self.power(self.hass)
        await journal.mark_pending(False)
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        release = ThreadEvent()

        def paused_writer(path, *args, **kwargs):
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(5):
                raise AssertionError("Test did not release pending writer")
            return write_utf8_file_atomic(path, *args, **kwargs)

        switch = Switch()
        manager = CommandManager(Bus())
        controller = PowerController(manager, switch, journal)
        with patch("homeassistant.helpers.storage.write_utf8_file_atomic",
                   side_effect=paused_writer):
            task = asyncio.create_task(controller.restart())
            try:
                await asyncio.wait_for(entered.wait(), 2)
                task.cancel()
                await asyncio.sleep(0)
                self.assertFalse(task.done())
                self.assertTrue(controller.lock.locked())
                self.assertTrue(journal.store.lock.locked())
                self.assertTrue(manager.suspended)
                self.assertEqual(switch.calls, [])
                self.assertFalse((await self.disk_data("power"))["pending"])
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 3)
            finally:
                release.set()
                await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(switch.calls, [])
        self.assertTrue(manager.suspended)
        self.assertEqual(controller.status, "failed")
        self.assertFalse(controller.lock.locked())
        self.assertFalse(journal.lock.locked())
        self.assertFalse(journal.store.lock.locked())
        self.assertTrue(await self.power(self.new_hass()).pending())

    def build_disk_startup(self, hass, *, switch_id=None, confirms=True):
        journal = self.power(hass, switch_id)
        checkpoints = self.checkpoints(hass, switch_id=journal.switch_id)
        legacy = MaintenanceStore(hass, self.entry_id)
        incidents = self.incidents(hass)
        bus = Bus()
        bus.words.update({256: 6, 259: 230})
        manager = CommandManager(bus)
        guard = SwitchHealth(configured=True)

        class OnOnlySwitch:
            def __init__(self):
                self.calls = []
                self.enabled = confirms
            async def state(self):
                return "on" if self.enabled else "unknown"
            async def set_power(self, enabled):
                self.calls.append(enabled)
                if not enabled:
                    raise AssertionError("Startup must not send OFF")
                if not confirms:
                    raise OSError("Unconfirmed ON")
                self.enabled = True

        switch = OnOnlySwitch()
        async def sleep(seconds):
            await asyncio.sleep(0)
        power = PowerController(manager, switch, journal,
                                switch_health=guard, clock=lambda: 30, sleep=sleep)
        executor = MaintenanceExecutor(manager, legacy, sleep=sleep)
        recovery = DurableRecovery(manager, power, executor, [1],
                                   checkpoints, journal,
                                   controller_id=self.controller_id,
                                   switch_id=journal.switch_id, sleep=sleep)
        startup = DurableStartup(manager, power, journal, recovery,
                                 checkpoints, legacy, incidents)
        return startup, bus, switch

    async def check_startup_matrix(self, electrical):
        # Each combination has independent files, with newly created HA and
        # integration objects reading them. The expectation is an explicit
        # priority table, not a call to the production routing code.
        for stage in (None, "prepared", "power_started", "minimum"):
            for legacy_pending in (False, True):
                for incident_pending in (False, True):
                    with self.subTest(electrical=electrical, stage=stage,
                                      legacy=legacy_pending, incident=incident_pending):
                        self.entry_id = (f"matrix_{electrical}_{stage}_"
                                         f"{int(legacy_pending)}_{int(incident_pending)}")
                        journal = self.power(self.hass)
                        if electrical == "pending":
                            await journal.mark_pending(True)
                        elif electrical == "incoherent":
                            await journal.mark_incoherent(expected=None, verified=True)
                        else:
                            await journal.mark_pending(False)
                        saved = None if stage is None else await self.seed_checkpoint(stage)
                        legacy = [asdict(zone) for zone in self.settings] if legacy_pending else None
                        if legacy_pending:
                            await MaintenanceStore(self.hass, self.entry_id).save(legacy)
                        incident = None
                        if incident_pending:
                            incident = await self.incidents(self.hass).open(
                                "invalid_settings", {"original": "preserve"})
                        hass = self.new_hass()
                        startup, bus, switch = self.build_disk_startup(hass)
                        if incident_pending:
                            expected = "incident"
                        elif legacy_pending:
                            expected = "legacy_recovery" if stage is None else "conflicting_settings"
                        elif stage == "prepared":
                            expected = "interrupted_preparation"
                        else:
                            expected = "degraded" if electrical == "incoherent" else "normal"
                        self.assertEqual(await asyncio.wait_for(startup.run(), 10), expected)
                        self.assertEqual(switch.calls, [True] if electrical == "pending" else [])
                        blocked = expected not in ("normal", "degraded")
                        self.assertEqual(startup.manager.suspended, blocked)
                        self.assertIsNone(startup.manager.maintenance_owner)
                        self.assertFalse(await startup.journal.pending())
                        marker = await startup.journal.raw_marker()
                        self.assertEqual(marker.get("incoherent", False),
                                         electrical == "incoherent")
                        self.assertEqual(await startup.legacy.load(), legacy)
                        self.assertEqual(await startup.incidents.current_incident(), incident)
                        if blocked:
                            self.assertEqual(await startup.checkpoints.load(), saved)
                            self.assertEqual(bus.words[259], 230)
                            self.assertEqual(bus.words[256], 6)
                            result = await startup.manager.execute(259, value=225, max_attempts=1)
                            self.assertEqual(result.status, "suspended")
                            from custom_components.airzone_flexa.power import PowerError
                            with self.assertRaises(PowerError):
                                await startup.power.restart()
                        else:
                            self.assertIsNone(await startup.checkpoints.load())
                            if saved is not None:
                                self.assertEqual(bus.words[259], 220)
                                self.assertEqual(bus.words[256], 3)
                            else:
                                self.assertEqual(bus.words[259], 230)
                        self.assertEqual(switch.calls, [True] if electrical == "pending" else [])

    async def test_matrix_no_pending_electrical_obligation(self):
        await self.check_startup_matrix("clear")

    async def test_matrix_pending_electrical_obligation(self):
        await self.check_startup_matrix("pending")

    async def test_matrix_persisted_electrical_incoherence(self):
        await self.check_startup_matrix("incoherent")

    async def test_mismatched_switch_never_receives_on_or_off(self):
        old = self.power(self.hass)
        await old.mark_pending(True)
        marker = await old.raw_marker()
        startup, bus, switch = self.build_disk_startup(
            self.new_hass(), switch_id="switch.replacement")
        self.assertEqual(await startup.run(), "switch_intervention")
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)
        self.assertEqual(await old.raw_marker(), marker)
        self.assertEqual(bus.words[259], 230)

    async def test_pending_power_restored_before_corrupt_checkpoint(self):
        await self.power(self.hass).mark_pending(True)
        await self.seed_checkpoint("power_started")
        path = self.directory / ".storage" / f"airzone_flexa.{self.entry_id}.checkpoint"
        corrupt = b'{"version":1,"data":'
        await asyncio.to_thread(path.write_bytes, corrupt)
        startup, bus, switch = self.build_disk_startup(self.new_hass())
        with self.assertRaises(StorageError):
            await startup.run()
        self.assertEqual(switch.calls, [True])
        self.assertFalse(await startup.journal.pending())
        self.assertTrue(startup.manager.suspended)
        self.assertEqual(await asyncio.to_thread(path.read_bytes), corrupt)
        self.assertEqual(bus.words[259], 230)

    async def test_unconfirmed_on_with_conflicting_journals_preserves_all(self):
        await self.power(self.hass).mark_pending(True)
        saved = await self.seed_checkpoint("power_started")
        legacy = [asdict(zone) for zone in self.settings]
        await MaintenanceStore(self.hass, self.entry_id).save(legacy)
        startup, bus, switch = self.build_disk_startup(self.new_hass(), confirms=False)
        self.assertEqual(await startup.run(), "conflicting_settings")
        self.assertEqual(switch.calls, [True] * 3)
        self.assertTrue(await startup.journal.pending())
        self.assertTrue(startup.manager.suspended)
        self.assertEqual(await startup.checkpoints.load(), saved)
        self.assertEqual(await startup.legacy.load(), legacy)
        self.assertEqual(bus.words[259], 230)

    def inventory(self, hass):
        return JournalInventory(hass, self.entry_id, controller_id=self.controller_id)

    async def provision_inventory(self):
        inventory = self.inventory(self.hass)
        await inventory.provision_new(switch_id=self.switch_id, confirmed_new=True)
        return inventory.open_journals(switch_id=self.switch_id, zones=(1,))

    def strict_startup(self):
        hass = self.new_hass()
        inventory = self.inventory(hass)
        journals = inventory.open_journals(switch_id=self.switch_id, zones=(1,))
        startup, bus, switch = self.build_disk_startup(hass)
        startup.inventory = inventory
        startup.journal = journals.power
        startup.power.journal = journals.power
        startup.checkpoints = journals.checkpoints
        startup.legacy = journals.legacy
        startup.incidents = journals.incidents
        # Construct the actual recovery coordinator against the same strict
        # adapters; no legacy/lazy store can bypass inventory checking.
        executor = MaintenanceExecutor(startup.manager, journals.legacy,
                                       sleep=startup.recovery.sleep)
        startup.recovery = DurableRecovery(startup.manager, startup.power,
            executor, [1], journals.checkpoints, journals.power,
            controller_id=self.controller_id, switch_id=self.switch_id,
            sleep=startup.recovery.sleep)
        return startup, bus, switch

    async def test_explicit_new_inventory_roundtrip(self):
        inventory = self.inventory(self.hass)
        with self.assertRaises(ValueError):
            await inventory.provision_new(switch_id=self.switch_id)
        self.assertFalse((self.directory / ".storage").exists())
        await self.provision_inventory()
        startup, bus, switch = self.strict_startup()
        self.assertEqual(await startup.run(), "normal")
        self.assertFalse(startup.manager.suspended)
        self.assertEqual(switch.calls, [])
        self.assertEqual((await self.disk_data("inventory"))["phase"], "ready")
        self.assertEqual((await self.disk_data("inventory"))["journals"], list(JOURNALS))
        with self.assertRaises(StorageError):
            await inventory.provision_new(switch_id=self.switch_id, confirmed_new=True)

    async def test_each_missing_file_blocks_without_recreation(self):
        for suffix in (*JOURNALS, "inventory"):
            with self.subTest(suffix=suffix):
                self.entry_id = f"missing_{suffix}"
                await self.provision_inventory()
                path = self.directory / ".storage" / f"airzone_flexa.{self.entry_id}.{suffix}"
                await asyncio.to_thread(path.unlink)
                startup, bus, switch = self.strict_startup()
                with self.assertRaises(StorageError):
                    await startup.run()
                self.assertTrue(startup.manager.suspended)
                self.assertEqual(switch.calls, [])
                self.assertEqual(bus.words[259], 230)
                self.assertFalse(path.exists())
                with self.assertRaises(StorageError):
                    await self.inventory(self.new_hass()).provision_new(
                        switch_id=self.switch_id, confirmed_new=True)
                self.assertFalse(path.exists())

    async def test_pending_power_restored_before_missing_settings_or_inventory(self):
        for suffix in ("checkpoint", "restoration", "incidents", "inventory"):
            with self.subTest(suffix=suffix):
                self.entry_id = f"pending_missing_{suffix}"
                journals = await self.provision_inventory()
                await journals.power.mark_pending(True)
                path = self.directory / ".storage" / f"airzone_flexa.{self.entry_id}.{suffix}"
                await asyncio.to_thread(path.unlink)
                startup, bus, switch = self.strict_startup()
                with self.assertRaises(StorageError):
                    await startup.run()
                self.assertEqual(switch.calls, [True])
                self.assertFalse(await startup.journal.pending())
                self.assertTrue(startup.manager.suspended)
                self.assertFalse(path.exists())
                self.assertEqual(bus.words[259], 230)

    async def test_missing_power_marker_never_guesses_electrical_obligation(self):
        journals = await self.provision_inventory()
        await journals.power.mark_pending(True)
        path = self.directory / ".storage" / f"airzone_flexa.{self.entry_id}.power"
        await asyncio.to_thread(path.unlink)
        startup, _, switch = self.strict_startup()
        with self.assertRaises(StorageError):
            await startup.run()
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)
        with self.assertRaises(StorageError):
            await startup.journal.mark_pending(False)
        self.assertFalse(path.exists())

    async def test_partial_provisioning_is_not_a_new_installation(self):
        from homeassistant.helpers.storage import write_utf8_file_atomic
        def fail_checkpoint(path, *args, **kwargs):
            if str(path).endswith(".checkpoint"):
                raise WriteError("Provisioning interrupted")
            return write_utf8_file_atomic(path, *args, **kwargs)
        with patch("homeassistant.helpers.storage.write_utf8_file_atomic",
                   side_effect=fail_checkpoint):
            with self.assertRaises(StorageError):
                await self.provision_inventory()
        self.assertEqual((await self.disk_data("inventory"))["phase"], "initializing")
        startup, _, switch = self.strict_startup()
        with self.assertRaises(StorageError):
            await startup.run()
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)
        with self.assertRaises(StorageError):
            await self.inventory(self.new_hass()).provision_new(
                switch_id=self.switch_id, confirmed_new=True)

    async def test_existing_uninventoried_data_is_not_adopted_implicitly(self):
        saved = await self.seed_checkpoint("minimum")
        with self.assertRaises(StorageError):
            await self.inventory(self.hass).provision_new(
                switch_id=self.switch_id, confirmed_new=True)
        self.assertEqual(await self.checkpoints(self.new_hass()).load(), saved)
        self.assertFalse((self.directory / ".storage" /
                          f"airzone_flexa.{self.entry_id}.inventory").exists())

    async def test_missing_other_journal_after_startup_prevents_new_cut(self):
        await self.provision_inventory()
        startup, _, switch = self.strict_startup()
        self.assertEqual(await startup.run(), "normal")
        # Use a standalone controller with the same strict PowerStore to
        # isolate persistence authorization from switch-health timing.
        controller = PowerController(startup.manager, switch, startup.journal)
        path = self.directory / ".storage" / f"airzone_flexa.{self.entry_id}.checkpoint"
        await asyncio.to_thread(path.unlink)
        with self.assertRaises(StorageError):
            await controller.restart()
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)
        self.assertFalse(await startup.journal.pending())
        self.assertFalse(path.exists())

    async def missing_repair_fixture(self, missing=("checkpoint",)):
        journals = await self.provision_inventory()
        for suffix in missing:
            path = self.directory / ".storage" / f"airzone_flexa.{self.entry_id}.{suffix}"
            await asyncio.to_thread(path.unlink)
        startup, bus, switch = self.strict_startup()
        with self.assertRaises(StorageError):
            await startup.run()
        async def verify_power():
            return await switch.state() == "on"
        repair = MissingSettingsRepair(startup, (1,), verify_power)
        return journals, startup, bus, switch, repair

    async def test_missing_settings_explicit_correction_and_unblock(self):
        _, startup, bus, switch, repair = await self.missing_repair_fixture(
            ("checkpoint", "restoration"))
        preview = await repair.preview(mode=4)
        self.assertEqual(preview.missing, ("checkpoint", "restoration"))
        self.assertEqual(preview.settings, (ZoneSettings(1, 180, 300, 230, 6),))
        self.assertEqual(bus.words[259], 230)
        self.assertTrue(startup.manager.suspended)
        with self.assertRaises(RepairError):
            await repair.apply(preview.incident_id, mode=4, settings=self.settings)
        self.assertEqual(bus.words[259], 230)
        self.assertEqual(await repair.apply(preview.incident_id, mode=4,
                         settings=self.settings, confirmed=True), "normal")
        self.assertEqual(bus.words[259], 220)
        self.assertEqual(bus.words[256], 3)
        self.assertEqual(switch.calls, [])
        self.assertFalse(startup.manager.suspended)
        self.assertIsNone(await startup.checkpoints.load())
        self.assertIsNone(await startup.legacy.load())
        self.assertIsNone(await startup.incidents.current_incident())
        evidence = await startup.incidents.snapshot()
        self.assertEqual(evidence["archives"][0]["evidence"]["missing"],
                         ["checkpoint", "restoration"])
        self.assertIn(preview.incident_id, evidence["repairs"])

    async def test_missing_settings_accept_live_without_register_writes(self):
        _, startup, bus, switch, repair = await self.missing_repair_fixture()
        preview = await repair.preview(mode=4)
        async def no_write(*args):
            raise AssertionError("Accepting unchanged live settings must not write")
        bus.write = no_write
        self.assertEqual(await repair.apply(preview.incident_id, mode=4,
                         settings=preview.settings, confirmed=True), "normal")
        self.assertEqual(bus.words[259], 230)
        self.assertEqual(switch.calls, [])
        self.assertFalse(startup.manager.suspended)

    async def test_missing_settings_failed_write_resumes_original_approval(self):
        _, startup, bus, switch, repair = await self.missing_repair_fixture()
        preview = await repair.preview(mode=4)
        original_write = bus.write
        async def fail(address, value):
            raise TransportError("Injected communication failure")
        bus.write = fail
        with self.assertRaises(RepairError):
            await repair.apply(preview.incident_id, mode=4,
                               settings=self.settings, confirmed=True)
        self.assertTrue(startup.manager.suspended)
        self.assertEqual(await startup.incidents.prepared_settings(
            await startup.incidents.current_incident()), (4, self.settings))
        # Recreate the runtime and recover the same persisted approval.
        startup, bus, switch = self.strict_startup()
        with self.assertRaises(StorageError):
            await startup.run()
        async def verify_power():
            return await switch.state() == "on"
        repair = MissingSettingsRepair(startup, (1,), verify_power)
        preview2 = await repair.preview(mode=4)
        self.assertEqual(preview2.incident_id, preview.incident_id)
        self.assertEqual(preview2.settings, self.settings)
        with self.assertRaises(RepairError):
            await repair.apply(preview.incident_id, mode=4,
                               settings=preview.settings, confirmed=True)
        self.assertEqual(await repair.apply(preview.incident_id, mode=4,
                                           confirmed=True), "normal")
        self.assertEqual(bus.words[259], 220)
        self.assertEqual(switch.calls, [])
        self.assertFalse(startup.manager.suspended)

    async def test_missing_settings_does_not_discard_surviving_obligation(self):
        journals, startup, bus, switch, repair = await self.missing_repair_fixture()
        legacy = [asdict(zone) for zone in self.settings]
        await journals.legacy.save(legacy)
        with self.assertRaises(RepairError):
            await repair.preview(mode=4)
        self.assertEqual(await startup.legacy.load(), legacy)
        self.assertIsNone(await startup.incidents.current_incident())
        self.assertEqual(bus.words[259], 230)
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)

    async def test_missing_settings_rejects_stale_preview_and_pending_power(self):
        journals, startup, bus, switch, repair = await self.missing_repair_fixture()
        preview = await repair.preview(mode=4)
        with self.assertRaises(RepairError):
            await repair.apply("stale", mode=4, settings=self.settings, confirmed=True)
        # Recreate valid evidence after preview: must not overwrite it.
        await startup.checkpoints.store.create_missing({"checkpoint": None})
        with self.assertRaises(RepairError):
            await repair.apply(preview.incident_id, mode=4,
                               settings=self.settings, confirmed=True)
        self.assertEqual(bus.words[259], 230)
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)

    async def test_missing_settings_repair_requires_confirmed_power(self):
        _, startup, bus, switch, repair = await self.missing_repair_fixture()
        async def unconfirmed():
            return False
        repair.verify_power = unconfirmed
        with self.assertRaises(RepairError):
            await repair.preview(mode=4)
        self.assertIsNone(await startup.incidents.current_incident())
        self.assertEqual(bus.words[259], 230)
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)

    async def corrupt_repair_fixture(self, *, suffix="checkpoint", raw=b'{"version":1,"data":'):
        await self.provision_inventory()
        path = self.directory / ".storage" / f"airzone_flexa.{self.entry_id}.{suffix}"
        await asyncio.to_thread(path.write_bytes, raw)
        startup, bus, switch = self.strict_startup()
        with self.assertRaises(StorageError):
            await startup.run()
        async def verify_power():
            return await switch.state() == "on"
        repair = MissingSettingsRepair(startup, (1,), verify_power)
        return path, startup, bus, switch, repair

    async def test_corrupt_settings_archived_exactly_before_replacement(self):
        raw = b'\xff{"damaged":'
        path, startup, bus, switch, repair = await self.corrupt_repair_fixture(raw=raw)
        preview = await repair.preview(mode=4)
        self.assertEqual(preview.corrupt, ("checkpoint",))
        self.assertEqual(preview.missing, ())
        self.assertEqual(await asyncio.to_thread(path.read_bytes), raw)
        self.assertEqual(bus.words[259], 230)
        self.assertEqual(await repair.apply(preview.incident_id, mode=4,
                         settings=self.settings, confirmed=True), "normal")
        evidence = await startup.incidents.snapshot()
        encoded = evidence["archives"][0]["evidence"]["corrupt"]["checkpoint"]
        self.assertEqual(base64.b64decode(encoded), raw)
        self.assertEqual(await self.disk_data("checkpoint"), {"checkpoint": None})
        self.assertEqual(bus.words[259], 220)
        self.assertEqual(switch.calls, [])
        self.assertFalse(startup.manager.suspended)

    async def test_changed_corrupt_bytes_refuse_stale_approval(self):
        path, startup, bus, switch, repair = await self.corrupt_repair_fixture()
        preview = await repair.preview(mode=4)
        changed = b'{"changed":'
        await asyncio.to_thread(path.write_bytes, changed)
        with self.assertRaises(RepairError):
            await repair.apply(preview.incident_id, mode=4,
                               settings=self.settings, confirmed=True)
        self.assertEqual(await asyncio.to_thread(path.read_bytes), changed)
        self.assertEqual(bus.words[259], 230)
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)

    async def test_corrupt_settings_replacement_failure_retains_approval(self):
        raw = b'{"broken":'
        path, startup, bus, switch, repair = await self.corrupt_repair_fixture(
            suffix="restoration", raw=raw)
        preview = await repair.preview(mode=4)
        from homeassistant.helpers.storage import write_utf8_file_atomic
        def fail_replacement(path, *args, **kwargs):
            if str(path).endswith(".restoration"):
                raise WriteError("Cannot replace malformed settings")
            return write_utf8_file_atomic(path, *args, **kwargs)
        with patch("homeassistant.helpers.storage.write_utf8_file_atomic",
                   side_effect=fail_replacement):
            with self.assertRaises(StorageError):
                await repair.apply(preview.incident_id, mode=4,
                                   settings=self.settings, confirmed=True)
        self.assertEqual(await asyncio.to_thread(path.read_bytes), raw)
        self.assertTrue(startup.manager.suspended)
        self.assertEqual(bus.words[259], 220)
        startup, bus, switch = self.strict_startup()
        with self.assertRaises(StorageError):
            await startup.run()
        async def verify_power():
            return await switch.state() == "on"
        repair = MissingSettingsRepair(startup, (1,), verify_power)
        resumed = await repair.preview(mode=4)
        self.assertEqual(resumed.incident_id, preview.incident_id)
        self.assertEqual(resumed.settings, self.settings)
        self.assertEqual(await repair.apply(resumed.incident_id, mode=4,
                                           confirmed=True), "normal")
        evidence = await startup.incidents.snapshot()
        self.assertEqual(base64.b64decode(
            evidence["archives"][0]["evidence"]["corrupt"]["restoration"]), raw)
        self.assertIsNone(await startup.legacy.load())
        self.assertFalse(startup.manager.suspended)
        self.assertEqual(switch.calls, [])

    async def test_missing_and_corrupt_settings_repaired_together(self):
        path, startup, bus, switch, repair = await self.corrupt_repair_fixture(raw=b"")
        legacy = self.directory / ".storage" / f"airzone_flexa.{self.entry_id}.restoration"
        await asyncio.to_thread(legacy.unlink)
        preview = await repair.preview(mode=4)
        self.assertEqual(preview.missing, ("restoration",))
        self.assertEqual(preview.corrupt, ("checkpoint",))
        self.assertEqual(await repair.apply(preview.incident_id, mode=4,
                         settings=preview.settings, confirmed=True), "normal")
        evidence = await startup.incidents.snapshot()
        self.assertEqual(evidence["archives"][0]["evidence"]["corrupt"]["checkpoint"], "")
        self.assertIsNone(await startup.checkpoints.load())
        self.assertIsNone(await startup.legacy.load())
        self.assertEqual(switch.calls, [])

    async def test_corrupt_repair_does_not_replace_unsupported_envelope(self):
        raw = b'{"version":99,"key":"airzone_flexa.entry_a.checkpoint","data":{}}'
        path, startup, bus, switch, repair = await self.corrupt_repair_fixture(raw=raw)
        with self.assertRaises(StorageError):
            await repair.preview(mode=4)
        self.assertEqual(await asyncio.to_thread(path.read_bytes), raw)
        self.assertIsNone(await startup.incidents.current_incident())
        self.assertEqual(bus.words[259], 230)
        self.assertEqual(switch.calls, [])

    async def test_corrupt_repair_refuses_surviving_settings_obligation(self):
        path, startup, bus, switch, repair = await self.corrupt_repair_fixture()
        await startup.legacy.save([asdict(zone) for zone in self.settings])
        with self.assertRaises(RepairError):
            await repair.preview(mode=4)
        self.assertEqual(await asyncio.to_thread(path.read_bytes), b'{"version":1,"data":')
        self.assertEqual(bus.words[259], 230)
        self.assertEqual(switch.calls, [])

    async def conflict_fixture(self, *, invalid=False):
        journals = await self.provision_inventory()
        checkpoint = await self.seed_checkpoint("minimum")
        legacy = [asdict(ZoneSettings(1, 180, 300, 240, 4))]
        if invalid:
            legacy[0]["target"] = 310
        await journals.legacy.save(legacy)
        startup, bus, switch = self.strict_startup()
        self.assertEqual(await startup.run(), "conflicting_settings")
        async def verify_power():
            return await switch.state() == "on"
        repair = ConflictingSettingsRepair(startup, (1,), verify_power)
        return checkpoint, legacy, startup, bus, switch, repair

    async def test_conflict_three_sources_choose_custom_settings(self):
        checkpoint, legacy, startup, bus, switch, repair = await self.conflict_fixture()
        preview = await repair.preview(mode=4)
        self.assertEqual(preview.checkpoint, self.settings)
        self.assertEqual(preview.legacy, (ZoneSettings(1, 180, 300, 240, 4),))
        self.assertEqual(preview.live, (ZoneSettings(1, 180, 300, 230, 6),))
        self.assertIsNone(preview.approved)
        self.assertEqual(preview.invalid_sources, ())
        self.assertEqual(bus.words[259], 230)
        chosen = (ZoneSettings(1, 180, 300, 245, 1),)
        with self.assertRaises(RepairError):
            await repair.apply(preview.incident_id, mode=4, settings=chosen)
        self.assertEqual(await repair.apply(preview.incident_id, mode=4,
                         settings=chosen, confirmed=True), "normal")
        self.assertEqual(bus.words[259], 245)
        self.assertEqual(bus.words[256], 3)
        self.assertEqual(switch.calls, [])
        self.assertFalse(startup.manager.suspended)
        self.assertIsNone(await startup.checkpoints.load())
        self.assertIsNone(await startup.legacy.load())
        self.assertIsNone(await startup.incidents.current_incident())
        evidence = await startup.incidents.snapshot()
        self.assertEqual(evidence["checkpoint_evidence"][preview.incident_id], checkpoint.export())
        self.assertEqual(evidence["legacy_evidence"][preview.incident_id], legacy)
        self.assertEqual(evidence["repairs"][preview.incident_id]["settings"],
                         [asdict(z) for z in chosen])

    async def test_conflict_accept_live_without_modbus_write(self):
        _, _, startup, bus, switch, repair = await self.conflict_fixture()
        preview = await repair.preview(mode=4)
        async def no_write(*args):
            raise AssertionError("Unchanged live settings must not write")
        bus.write = no_write
        self.assertEqual(await repair.apply(preview.incident_id, mode=4,
                         settings=preview.live, confirmed=True), "normal")
        self.assertFalse(startup.manager.suspended)
        self.assertEqual(switch.calls, [])

    async def test_conflict_invalid_legacy_is_not_selectable_but_archived(self):
        _, legacy, startup, bus, switch, repair = await self.conflict_fixture(invalid=True)
        preview = await repair.preview(mode=4)
        self.assertIsNone(preview.legacy)
        self.assertEqual(preview.invalid_sources, ("legacy",))
        self.assertEqual(await repair.apply(preview.incident_id, mode=4,
                         settings=preview.checkpoint, confirmed=True), "normal")
        self.assertEqual(bus.words[259], 220)
        self.assertEqual((await startup.incidents.snapshot())["legacy_evidence"][
                         preview.incident_id], legacy)
        self.assertEqual(switch.calls, [])

    async def test_conflict_stale_sources_prevent_register_writes(self):
        checkpoint, _, startup, bus, switch, repair = await self.conflict_fixture()
        preview = await repair.preview(mode=4)
        changed = [asdict(ZoneSettings(1, 180, 300, 250, 4))]
        await startup.legacy.save(changed)
        with self.assertRaises(RepairError):
            await repair.apply(preview.incident_id, mode=4,
                               settings=preview.checkpoint, confirmed=True)
        self.assertEqual(await startup.legacy.load(), changed)
        self.assertEqual(await startup.checkpoints.load(), checkpoint)
        self.assertEqual(bus.words[259], 230)
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)

    async def test_conflict_resume_after_first_journal_retired(self):
        checkpoint, legacy, startup, bus, switch, repair = await self.conflict_fixture()
        preview = await repair.preview(mode=4)
        from homeassistant.helpers.storage import write_utf8_file_atomic
        def fail_checkpoint(path, *args, **kwargs):
            if str(path).endswith(".checkpoint"):
                raise WriteError("Cannot retire checkpoint")
            return write_utf8_file_atomic(path, *args, **kwargs)
        with patch("homeassistant.helpers.storage.write_utf8_file_atomic",
                   side_effect=fail_checkpoint):
            with self.assertRaises(StorageError):
                await repair.apply(preview.incident_id, mode=4,
                                   settings=preview.checkpoint, confirmed=True)
        self.assertIsNone(await startup.legacy.load())
        self.assertEqual(await startup.checkpoints.load(), checkpoint)
        self.assertTrue(startup.manager.suspended)
        startup, bus, switch = self.strict_startup()
        self.assertEqual(await startup.run(), "incident")
        async def verify_power():
            return await switch.state() == "on"
        repair = ConflictingSettingsRepair(startup, (1,), verify_power)
        resumed = await repair.preview(mode=4)
        self.assertEqual(resumed.incident_id, preview.incident_id)
        self.assertEqual(resumed.approved, self.settings)
        self.assertEqual(resumed.legacy, (ZoneSettings(1, 180, 300, 240, 4),))
        self.assertEqual(await repair.apply(resumed.incident_id, mode=4,
                                           confirmed=True), "normal")
        self.assertFalse(startup.manager.suspended)
        self.assertEqual(bus.words[259], 220)
        self.assertEqual(switch.calls, [])
        self.assertEqual((await startup.incidents.snapshot())["legacy_evidence"][
                         preview.incident_id], legacy)

    async def test_invalid_checkpoint_payload_can_be_explicitly_retired(self):
        journals = await self.provision_inventory()
        checkpoint = await self.seed_checkpoint("minimum")
        raw = checkpoint.export()
        raw["settings"][0]["target"] = 310
        await journals.checkpoints.store.async_save({"checkpoint": raw})
        startup, bus, switch = self.strict_startup()
        with self.assertRaises(ValueError):
            await startup.run()
        async def verify_power():
            return await switch.state() == "on"
        repair = ConflictingSettingsRepair(startup, (1,), verify_power)
        preview = await repair.preview(mode=4)
        self.assertEqual(preview.invalid_sources, ("checkpoint",))
        self.assertIsNone(preview.checkpoint)
        self.assertIsNone(preview.legacy)
        self.assertEqual(await repair.apply(preview.incident_id, mode=4,
                         settings=self.settings, confirmed=True), "normal")
        self.assertEqual((await startup.incidents.snapshot())["checkpoint_evidence"][
                         preview.incident_id], raw)
        self.assertEqual(switch.calls, [])
        self.assertFalse(startup.manager.suspended)

    def power_repair_for(self, startup):
        async def verify_controller(owner):
            return owner is startup.manager.repair_owner
        return PowerJournalRepair(startup, (1,), verify_controller)

    async def lost_power_fixture(self, *, raw=None, pending=True):
        journals = await self.provision_inventory()
        if pending:
            await journals.power.mark_pending(True)
        path = self.directory / ".storage" / f"airzone_flexa.{self.entry_id}.power"
        if raw is None:
            await asyncio.to_thread(path.unlink)
        else:
            await asyncio.to_thread(path.write_bytes, raw)
        startup, bus, switch = self.strict_startup()
        with self.assertRaises(StorageError):
            await startup.run()
        return path, startup, bus, switch, self.power_repair_for(startup)

    async def test_missing_power_rebuild_requires_manual_confirmation_and_stays_degraded(self):
        path, startup, bus, switch, repair = await self.lost_power_fixture()
        preview = await repair.preview()
        self.assertEqual(preview.damage, "missing")
        self.assertEqual(preview.switch_id, self.switch_id)
        self.assertFalse(path.exists())
        with self.assertRaises(RepairError):
            await repair.apply(preview.incident_id, approved_switch=self.switch_id)
        with self.assertRaises(RepairError):
            await repair.apply(preview.incident_id, confirmed=True, approved_switch="switch.other")
        self.assertFalse(path.exists())
        self.assertEqual(await repair.apply(preview.incident_id, confirmed=True,
                         approved_switch=self.switch_id), "power_repaired")
        self.assertTrue(startup.manager.suspended)
        self.assertEqual(await startup.journal.raw_marker(),
                         {"pending": False, "switch_id": self.switch_id, "incoherent": True})
        self.assertEqual(await startup.retry(), "degraded")
        self.assertFalse(startup.manager.suspended)
        self.assertTrue(startup.power.switch_health.persisted_incoherence)
        self.assertFalse(startup.power.switch_health.can_restart(30))
        self.assertEqual(switch.calls, [])
        self.assertEqual(bus.words[259], 230)

    async def test_corrupt_power_archives_bytes_and_preserves_settings(self):
        raw = b'\xff{"pending":'
        path, startup, bus, switch, repair = await self.lost_power_fixture(raw=raw)
        # Another settings obligation must survive electrical repair.
        saved = await self.seed_checkpoint("minimum")
        legacy = [asdict(zone) for zone in self.settings]
        await startup.legacy.save(legacy)
        preview = await repair.preview()
        self.assertEqual(preview.damage, "corrupt")
        self.assertEqual(await asyncio.to_thread(path.read_bytes), raw)
        self.assertEqual(await repair.apply(preview.incident_id, confirmed=True,
                         approved_switch=self.switch_id), "power_repaired")
        self.assertEqual(await startup.checkpoints.load(), saved)
        self.assertEqual(await startup.legacy.load(), legacy)
        evidence = (await startup.incidents.snapshot())["archives"][0]["evidence"]
        self.assertEqual(base64.b64decode(evidence["damage"]["bytes"]), raw)
        self.assertEqual(await startup.retry(), "conflicting_settings")
        self.assertTrue(startup.manager.suspended)
        self.assertEqual(switch.calls, [])
        self.assertEqual(bus.words[259], 230)

    async def test_power_repair_refuses_off_missing_zone_and_unconfirmed_identity(self):
        path, startup, bus, switch, repair = await self.lost_power_fixture()
        preview = await repair.preview()
        switch.enabled = False
        with self.assertRaises(RepairError):
            await repair.apply(preview.incident_id, confirmed=True, approved_switch=self.switch_id)
        switch.enabled = True
        bus.words[9] = 0
        with self.assertRaises(RepairError):
            await repair.apply(preview.incident_id, confirmed=True, approved_switch=self.switch_id)
        bus.words[9] = 1
        async def unconfirmed(owner):
            return False
        repair.verify_controller = unconfirmed
        with self.assertRaises(RepairError):
            await repair.apply(preview.incident_id, confirmed=True, approved_switch=self.switch_id)
        self.assertFalse(path.exists())
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)

    async def test_power_repair_changed_evidence_is_not_replaced(self):
        path, startup, bus, switch, repair = await self.lost_power_fixture(raw=b'{"old":')
        preview = await repair.preview()
        changed = b'{"new":'
        await asyncio.to_thread(path.write_bytes, changed)
        with self.assertRaises(RepairError):
            await repair.apply(preview.incident_id, confirmed=True, approved_switch=self.switch_id)
        self.assertEqual(await asyncio.to_thread(path.read_bytes), changed)
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)

    async def test_power_repair_resume_after_marker_rebuilt_before_incident_clear(self):
        path, startup, bus, switch, repair = await self.lost_power_fixture()
        preview = await repair.preview()
        from homeassistant.helpers.storage import write_utf8_file_atomic
        def fail_clear(path, *args, **kwargs):
            if str(path).endswith(".incidents") and startup.journal.store.path.exists():
                raise WriteError("Cannot clear power repair incident")
            return write_utf8_file_atomic(path, *args, **kwargs)
        with patch("homeassistant.helpers.storage.write_utf8_file_atomic",
                   side_effect=fail_clear):
            with self.assertRaises(StorageError):
                await repair.apply(preview.incident_id, confirmed=True,
                                   approved_switch=self.switch_id)
        self.assertTrue(path.exists())
        self.assertTrue(startup.manager.suspended)
        startup, bus, switch = self.strict_startup()
        self.assertEqual(await startup.run(), "incident")
        repair = self.power_repair_for(startup)
        resumed = await repair.preview()
        self.assertEqual(resumed.incident_id, preview.incident_id)
        self.assertTrue(resumed.archived)
        self.assertEqual(await repair.apply(resumed.incident_id, confirmed=True,
                         approved_switch=self.switch_id), "power_repaired")
        self.assertEqual(await startup.retry(), "degraded")
        self.assertEqual(switch.calls, [])

    async def test_power_repair_does_not_replace_other_active_incident(self):
        path, startup, bus, switch, repair = await self.lost_power_fixture()
        incident = await startup.incidents.open("invalid_settings", {"original": 1})
        with self.assertRaises(RepairError):
            await repair.preview()
        self.assertEqual(await startup.incidents.current_incident(), incident)
        self.assertFalse(path.exists())
        self.assertEqual(switch.calls, [])

    async def test_power_repair_without_configured_switch(self):
        self.switch_id = None
        inventory = self.inventory(self.hass)
        await inventory.provision_new(switch_id=None, confirmed_new=True)
        path = self.directory / ".storage" / f"airzone_flexa.{self.entry_id}.power"
        await asyncio.to_thread(path.unlink)
        hass = self.new_hass()
        inventory = self.inventory(hass)
        journals = inventory.open_journals(switch_id=None, zones=(1,))
        bus = Bus()
        manager = CommandManager(bus)
        startup = DurableStartup(manager, None, journals.power, None,
                                 journals.checkpoints, journals.legacy,
                                 journals.incidents, inventory=inventory)
        with self.assertRaises(StorageError):
            await startup.run()
        repair = self.power_repair_for(startup)
        preview = await repair.preview()
        self.assertEqual(preview.switch_state, "manual")
        self.assertEqual(await repair.apply(preview.incident_id, confirmed=True),
                         "power_repaired")
        self.assertEqual(await startup.retry(), "normal")
        self.assertEqual(await journals.power.raw_marker(),
                         {"pending": False, "switch_id": None})
        self.assertFalse(manager.suspended)

    async def lost_incident_fixture(self, *, raw=None, checkpoint=False, legacy=False):
        journals = await self.provision_inventory()
        if checkpoint:
            await self.seed_checkpoint("minimum")
        if legacy:
            await journals.legacy.save([asdict(zone) for zone in self.settings])
        path = journals.incidents.storage.path
        if raw is None:
            await asyncio.to_thread(path.unlink)
        else:
            await asyncio.to_thread(path.write_bytes, raw)
        startup, bus, switch = self.strict_startup()
        with self.assertRaises(StorageError):
            await startup.run()
        return path, startup, bus, switch, IncidentJournalRepair(startup)

    async def test_lost_incidents_preserve_both_settings_obligations_and_hold(self):
        _, startup, bus, switch, repair = await self.lost_incident_fixture(
            checkpoint=True, legacy=True)
        checkpoint = await startup.checkpoints.raw_checkpoint()
        legacy = await startup.legacy.load()
        preview = await repair.preview()
        self.assertTrue(preview.checkpoint_present)
        self.assertTrue(preview.legacy_present)
        with self.assertRaises(RepairError):
            await repair.apply(preview.token)
        self.assertEqual(await repair.apply(preview.token, confirmed=True),
                         "incident_history_review")
        self.assertEqual(await startup.checkpoints.raw_checkpoint(), checkpoint)
        self.assertEqual(await startup.legacy.load(), legacy)
        self.assertEqual(bus.words[259], 230)
        self.assertEqual(switch.calls, [])
        startup, bus, switch = self.strict_startup()
        self.assertEqual(await startup.run(), "incident_history_review")
        self.assertTrue(startup.manager.suspended)
        repair = IncidentJournalRepair(startup)
        incident = await repair.prepare_settings_review(confirmed=True)
        self.assertEqual(await startup.incidents.current_incident(), incident)
        self.assertEqual(await startup.checkpoints.raw_checkpoint(), checkpoint)
        self.assertEqual(await startup.legacy.load(), legacy)
        self.assertEqual(await startup.retry(), "incident")
        async def verify_power():
            return await switch.state() == "on"
        settings_repair = ConflictingSettingsRepair(startup, (1,), verify_power)
        preview = await settings_repair.preview(mode=4)
        self.assertIsNone(preview.approved)
        self.assertEqual(await settings_repair.apply(preview.incident_id, mode=4,
                         settings=preview.live, confirmed=True), "normal")
        self.assertFalse(startup.manager.suspended)
        self.assertEqual(switch.calls, [])

    async def test_corrupt_incidents_exact_bytes_survive_reconstruction(self):
        raw = b'\xff{"repairs":'
        path, startup, bus, switch, repair = await self.lost_incident_fixture(raw=raw)
        preview = await repair.preview()
        self.assertEqual(preview.damage, "corrupt")
        self.assertEqual(await asyncio.to_thread(path.read_bytes), raw)
        await repair.apply(preview.token, confirmed=True)
        data = await startup.incidents.snapshot()
        evidence = data["archives"][0]["evidence"]
        self.assertEqual(base64.b64decode(evidence["damage"]["bytes"]), raw)
        self.assertIsNone(data["active"])
        self.assertEqual(await startup.retry(), "incident_history_review")
        self.assertEqual(bus.words[259], 230)
        self.assertEqual(switch.calls, [])

    async def test_incident_repair_stale_obligation_refuses_reconstruction(self):
        path, startup, bus, switch, repair = await self.lost_incident_fixture()
        preview = await repair.preview()
        await startup.legacy.save([asdict(zone) for zone in self.settings])
        with self.assertRaises(RepairError):
            await repair.apply(preview.token, confirmed=True)
        self.assertFalse(path.exists())
        self.assertTrue(startup.manager.suspended)
        self.assertEqual(switch.calls, [])

    async def test_incident_repair_changed_corrupt_bytes_refused(self):
        path, startup, _, switch, repair = await self.lost_incident_fixture(raw=b'{"old":')
        preview = await repair.preview()
        await asyncio.to_thread(path.write_bytes, b'{"new":')
        with self.assertRaises(RepairError):
            await repair.apply(preview.token, confirmed=True)
        self.assertEqual(await asyncio.to_thread(path.read_bytes), b'{"new":')
        self.assertEqual(switch.calls, [])

    async def test_incident_reconstruction_write_failure_keeps_original(self):
        raw = b'{"broken":'
        path, startup, _, switch, repair = await self.lost_incident_fixture(raw=raw)
        preview = await repair.preview()
        with patch("homeassistant.helpers.storage.write_utf8_file_atomic",
                   side_effect=WriteError("Cannot reconstruct incidents")):
            with self.assertRaises(StorageError):
                await repair.apply(preview.token, confirmed=True)
        self.assertEqual(await asyncio.to_thread(path.read_bytes), raw)
        self.assertTrue(startup.manager.suspended)
        self.assertEqual(switch.calls, [])
        await repair.apply(preview.token, confirmed=True)
        self.assertTrue(await startup.incidents.history_review_required())

    async def test_incident_repair_keeps_pending_electrical_obligation(self):
        _, startup, bus, switch, repair = await self.lost_incident_fixture(checkpoint=True)
        # Model a surviving pending marker while the startup is blocked.
        marker = {"pending": True, "switch_id": self.switch_id}
        await startup.journal.store.async_save(marker)
        preview = await repair.preview()
        self.assertTrue(preview.power_pending)
        await repair.apply(preview.token, confirmed=True)
        self.assertEqual(await startup.journal.raw_marker(), marker)
        with self.assertRaises(RepairError):
            await repair.prepare_settings_review(confirmed=True)
        self.assertEqual(switch.calls, [])
        self.assertEqual(await startup.retry(), "incident_history_review")
        self.assertEqual(switch.calls, [True])
        self.assertFalse(await startup.journal.pending())
        self.assertIsNotNone(await startup.checkpoints.load())
        self.assertEqual(bus.words[259], 230)
        self.assertTrue(startup.manager.suspended)

    async def test_incident_repair_without_switch_still_requires_fresh_review(self):
        self.switch_id = None
        journals = await self.provision_inventory()
        await asyncio.to_thread(journals.incidents.storage.path.unlink)
        hass = self.new_hass()
        inventory = self.inventory(hass)
        journals = inventory.open_journals(switch_id=None, zones=(1,))
        bus = Bus()
        manager = CommandManager(bus)
        startup = DurableStartup(manager, None, journals.power, None,
                                 journals.checkpoints, journals.legacy,
                                 journals.incidents, inventory=inventory)
        with self.assertRaises(StorageError):
            await startup.run()
        repair = IncidentJournalRepair(startup)
        preview = await repair.preview()
        await repair.apply(preview.token, confirmed=True)
        self.assertEqual(await startup.retry(), "incident_history_review")
        await repair.prepare_settings_review(confirmed=True)
        async def verify_power():
            return True
        settings_repair = ConflictingSettingsRepair(startup, (1,), verify_power)
        preview = await settings_repair.preview(mode=4)
        self.assertIsNone(preview.approved)
        self.assertEqual(await settings_repair.apply(preview.incident_id, mode=4,
                         settings=preview.live, confirmed=True), "normal")
        self.assertFalse(manager.suspended)

    async def inventory_repair_fixture(self, *, kind="missing", obligations=False):
        journals = await self.provision_inventory()
        if obligations:
            await self.seed_checkpoint("minimum")
            await journals.legacy.save([asdict(zone) for zone in self.settings])
            incident = await journals.incidents.open("invalid_settings", {"original": 1})
            await journals.incidents.archive(incident)
            await journals.incidents.prepare_settings(incident, self.settings, mode=4, zones=(1,))
        store = journals.inventory._store("inventory", require_existing=True)
        path = store.path
        if kind == "missing":
            await asyncio.to_thread(path.unlink)
        elif kind == "corrupt":
            await asyncio.to_thread(path.write_bytes, b'\xff{"inventory":')
        elif kind == "initializing":
            await store.async_save(journals.inventory._manifest("initializing"))
        elif kind == "inconsistent":
            data = journals.inventory._manifest("ready")
            data["journals"] = ["power", "checkpoint", "checkpoint"]
            await store.async_save(data)
        else:
            raise AssertionError("Unexpected fixture")
        startup, bus, switch = self.strict_startup()
        with self.assertRaises(StorageError):
            await startup.run()
        return path, startup, bus, switch, InventoryRepair(startup)

    async def inventory_peer_bytes(self, repair):
        return {name: await asyncio.to_thread(store.path.read_bytes)
                for name, store in repair.peers.items()}

    async def test_missing_inventory_preserves_active_incident_and_obligations(self):
        path, startup, bus, switch, repair = await self.inventory_repair_fixture(
            obligations=True)
        before = await self.inventory_peer_bytes(repair)
        preview = await repair.preview()
        self.assertTrue(preview.checkpoint_present)
        self.assertTrue(preview.legacy_present)
        self.assertTrue(preview.incident_present)
        with self.assertRaises(RepairError):
            await repair.apply(preview.token)
        self.assertFalse(path.exists())
        self.assertEqual(await repair.apply(preview.token, confirmed=True),
                         "inventory_repaired")
        self.assertEqual(await self.inventory_peer_bytes(repair), before)
        self.assertTrue(startup.manager.suspended)
        self.assertEqual(switch.calls, [])
        self.assertEqual(bus.words[259], 230)
        startup, bus, switch = self.strict_startup()
        self.assertEqual(await startup.run(), "incident")
        incident = await startup.incidents.current_incident()
        self.assertEqual(await startup.incidents.prepared_settings(incident), (4, self.settings))
        self.assertTrue(startup.manager.suspended)
        self.assertEqual(switch.calls, [])

    async def test_inventory_corrupt_bytes_archived_in_replacement(self):
        path, startup, bus, switch, repair = await self.inventory_repair_fixture(kind="corrupt")
        raw = await asyncio.to_thread(path.read_bytes)
        before = await self.inventory_peer_bytes(repair)
        preview = await repair.preview()
        self.assertEqual(preview.damage, "corrupt")
        await repair.apply(preview.token, confirmed=True)
        self.assertEqual(await self.inventory_peer_bytes(repair), before)
        evidence = (await self.disk_data("inventory"))["repair_evidence"]
        self.assertEqual(base64.b64decode(evidence["bytes"]), raw)
        self.assertEqual(await startup.retry(), "normal")
        self.assertEqual(switch.calls, [])
        self.assertEqual(bus.words[259], 230)

    async def test_inventory_initializing_complete_and_inconsistent_are_repairable(self):
        for kind in ("initializing", "inconsistent"):
            with self.subTest(kind=kind):
                self.entry_id = "inventory_" + kind
                _, startup, bus, switch, repair = await self.inventory_repair_fixture(kind=kind)
                original = await self.disk_data("inventory")
                before = await self.inventory_peer_bytes(repair)
                preview = await repair.preview()
                self.assertEqual(preview.damage, kind)
                await repair.apply(preview.token, confirmed=True)
                self.assertEqual(await self.inventory_peer_bytes(repair), before)
                self.assertEqual((await self.disk_data("inventory"))["repair_evidence"],
                                 {"kind": kind, "payload": original})
                self.assertEqual(await startup.retry(), "normal")
                self.assertEqual(switch.calls, [])

    async def test_inventory_initializing_missing_peer_never_recreates_it(self):
        path, startup, bus, switch, repair = await self.inventory_repair_fixture(kind="initializing")
        original = await asyncio.to_thread(path.read_bytes)
        peer = repair.peers["checkpoint"].path
        await asyncio.to_thread(peer.unlink)
        with self.assertRaises(StorageError):
            await repair.preview()
        self.assertFalse(peer.exists())
        self.assertEqual(await asyncio.to_thread(path.read_bytes), original)
        self.assertTrue(startup.manager.suspended)
        self.assertEqual(switch.calls, [])

    async def test_inventory_approval_invalidated_by_peer_or_manifest_change(self):
        path, startup, bus, switch, repair = await self.inventory_repair_fixture(kind="corrupt")
        preview = await repair.preview()
        await startup.legacy.save([asdict(zone) for zone in self.settings])
        with self.assertRaises(RepairError):
            await repair.apply(preview.token, confirmed=True)
        preview = await repair.preview()
        changed = b'{"changed":'
        await asyncio.to_thread(path.write_bytes, changed)
        with self.assertRaises(RepairError):
            await repair.apply(preview.token, confirmed=True)
        self.assertEqual(await asyncio.to_thread(path.read_bytes), changed)
        self.assertTrue(startup.manager.suspended)
        self.assertEqual(switch.calls, [])

    async def test_inventory_foreign_identity_and_ready_manifest_not_replaced(self):
        path, startup, bus, switch, repair = await self.inventory_repair_fixture(kind="initializing")
        foreign = startup.inventory._manifest("ready")
        foreign["controller_id"] = "foreign"
        await repair.store.async_save(foreign)
        with self.assertRaises(RepairError):
            await repair.preview()
        self.assertEqual(await self.disk_data("inventory"), foreign)
        await repair.store.async_save(startup.inventory._manifest("ready"))
        with self.assertRaises(RepairError):
            await repair.preview()
        self.assertEqual(switch.calls, [])

    async def test_inventory_write_failure_preserves_original_and_all_peers(self):
        path, startup, bus, switch, repair = await self.inventory_repair_fixture(kind="corrupt")
        raw = await asyncio.to_thread(path.read_bytes)
        before = await self.inventory_peer_bytes(repair)
        preview = await repair.preview()
        with patch("homeassistant.helpers.storage.write_utf8_file_atomic",
                   side_effect=WriteError("Cannot reconstruct inventory")):
            with self.assertRaises(StorageError):
                await repair.apply(preview.token, confirmed=True)
        self.assertEqual(await asyncio.to_thread(path.read_bytes), raw)
        self.assertEqual(await self.inventory_peer_bytes(repair), before)
        self.assertTrue(startup.manager.suspended)
        await repair.apply(preview.token, confirmed=True)
        self.assertEqual(await startup.retry(), "normal")
        self.assertEqual(switch.calls, [])

    async def test_inventory_repair_retains_pending_on_until_startup_retry(self):
        _, startup, bus, switch, repair = await self.inventory_repair_fixture()
        await self.seed_checkpoint("prepared")
        marker = {"pending": True, "switch_id": self.switch_id}
        await startup.journal.store.async_save(marker)
        preview = await repair.preview()
        self.assertTrue(preview.power_pending)
        self.assertTrue(preview.checkpoint_present)
        before = await self.inventory_peer_bytes(repair)
        await repair.apply(preview.token, confirmed=True)
        self.assertEqual(await self.inventory_peer_bytes(repair), before)
        self.assertEqual(switch.calls, [])
        self.assertEqual(await startup.retry(), "interrupted_preparation")
        self.assertEqual(switch.calls, [True])
        self.assertFalse(await startup.journal.pending())
        self.assertIsNotNone(await startup.checkpoints.load())
        self.assertTrue(startup.manager.suspended)

    async def test_inventory_repair_without_switch_and_history_review_preserved(self):
        self.switch_id = None
        journals = await self.provision_inventory()
        await asyncio.to_thread(journals.incidents.storage.path.unlink)
        hass = self.new_hass()
        inventory = self.inventory(hass)
        journals = inventory.open_journals(switch_id=None, zones=(1,))
        bus = Bus()
        manager = CommandManager(bus)
        startup = DurableStartup(manager, None, journals.power, None,
                                 journals.checkpoints, journals.legacy,
                                 journals.incidents, inventory=inventory)
        with self.assertRaises(StorageError):
            await startup.run()
        incident_repair = IncidentJournalRepair(startup)
        preview = await incident_repair.preview()
        await incident_repair.apply(preview.token, confirmed=True)
        await asyncio.to_thread(inventory._store("inventory").path.unlink)
        repair = InventoryRepair(startup)
        before = await self.inventory_peer_bytes(repair)
        preview = await repair.preview()
        self.assertTrue(preview.history_review_required)
        await repair.apply(preview.token, confirmed=True)
        self.assertEqual(await self.inventory_peer_bytes(repair), before)
        self.assertEqual(await startup.retry(), "incident_history_review")
        self.assertTrue(manager.suspended)

    async def test_automatic_recovery_resumes_after_transient_register_failure(self):
        await self.provision_inventory()
        await self.seed_checkpoint("minimum")
        startup, bus, switch = self.strict_startup()
        original = bus.read
        fail = True
        async def read(address):
            if fail and address == 0:
                raise TransportError("Temporary communication loss")
            return await original(address)
        bus.read = read
        delays = []
        async def sleep(delay):
            nonlocal fail
            delays.append(delay)
            self.assertTrue(startup.manager.suspended)
            self.assertIsNotNone(await startup.checkpoints.load())
            fail = False
        auto = AutomaticRecovery(startup, sleep=sleep)
        self.assertEqual(await auto.start(), "normal")
        self.assertEqual(delays, [30])
        self.assertEqual(bus.words[259], 220)
        self.assertEqual(switch.calls, [])
        self.assertIsNone(await startup.checkpoints.load())
        self.assertFalse(startup.manager.suspended)

    async def test_automatic_recovery_after_missing_zone_during_validation(self):
        await self.provision_inventory()
        await self.seed_checkpoint("minimum")
        startup, bus, switch = self.strict_startup()
        original = bus.read
        presence_reads = 0
        missing = True
        async def read(address):
            nonlocal presence_reads
            if address == 9:
                presence_reads += 1
                if missing and presence_reads > 1:
                    return 0
            return await original(address)
        bus.read = read
        async def sleep(delay):
            nonlocal missing
            self.assertEqual(delay, 30)
            self.assertTrue(startup.manager.suspended)
            missing = False
        auto = AutomaticRecovery(startup, sleep=sleep)
        self.assertEqual(await auto.start(), "normal")
        self.assertEqual(auto.retries, 1)
        self.assertEqual(switch.calls, [])
        self.assertEqual(bus.words[259], 220)

    async def test_automatic_recovery_after_failed_checkpoint_write(self):
        await self.provision_inventory()
        await self.seed_checkpoint("minimum")
        startup, bus, switch = self.strict_startup()
        from homeassistant.helpers.storage import write_utf8_file_atomic
        failed = True
        def fail_checkpoint(path, *args, **kwargs):
            if failed and str(path).endswith(".checkpoint"):
                raise WriteError("Temporary disk write failure")
            return write_utf8_file_atomic(path, *args, **kwargs)
        async def sleep(delay):
            nonlocal failed
            self.assertEqual(delay, 30)
            self.assertTrue(startup.manager.suspended)
            self.assertEqual((await startup.checkpoints.load()).stage, "minimum")
            failed = False
        with patch("homeassistant.helpers.storage.write_utf8_file_atomic",
                   side_effect=fail_checkpoint):
            auto = AutomaticRecovery(startup, sleep=sleep)
            self.assertEqual(await auto.start(), "normal")
        self.assertEqual(auto.retries, 1)
        self.assertIsNone(await startup.checkpoints.load())
        self.assertEqual(bus.words[259], 220)
        self.assertEqual(switch.calls, [])

    async def test_automatic_recovery_does_not_retry_corruption_or_changed_mode(self):
        for fault in ("corrupt", "mode"):
            with self.subTest(fault=fault):
                self.entry_id = "automatic_" + fault
                journals = await self.provision_inventory()
                await self.seed_checkpoint("minimum")
                if fault == "corrupt":
                    await asyncio.to_thread(journals.incidents.storage.path.write_bytes, b'{')
                startup, bus, switch = self.strict_startup()
                if fault == "mode":
                    bus.words[0] = 1
                async def sleep(delay):
                    raise AssertionError("Permanent fault must not schedule retry")
                auto = AutomaticRecovery(startup, sleep=sleep)
                self.assertEqual(await auto.start(), "intervention_required")
                self.assertTrue(startup.manager.suspended)
                self.assertIsNotNone(await startup.checkpoints.load())
                self.assertEqual(switch.calls, [])
                self.assertEqual(bus.words[259], 230)

    async def make_native_flow(self, bridge):
        issue = ir.async_get(bridge.hass).async_get_issue("airzone_flexa", bridge.issue_id)
        flow = await async_create_fix_flow(bridge.hass, bridge.issue_id, issue.data)
        flow.hass = bridge.hass
        flow.handler = "airzone_flexa"
        flow.flow_id = "test_flow"
        flow.context = {}
        return flow

    async def test_native_inventory_repair_retains_obligations_and_rotates_issue(self):
        _, startup, bus, switch, repair = await self.inventory_repair_fixture(obligations=True)
        bridge = RepairsBridge(startup.inventory.hass, self.entry_id, startup)
        bridge.publish("inventory_damage")
        old_id = bridge.issue_id
        before = await self.inventory_peer_bytes(repair)
        flow = await self.make_native_flow(bridge)
        form = await flow.async_step_init()
        self.assertEqual(form["type"], "form")
        self.assertEqual(form["description_placeholders"]["checkpoint"], "1")
        self.assertEqual(form["description_placeholders"]["incident"], "1")
        denied = await flow.async_step_confirm({"confirmed": False})
        self.assertEqual(denied["errors"]["confirmed"], "confirmation_required")
        result = await flow.async_step_confirm({"confirmed": True})
        self.assertEqual(result["type"], "create_entry")
        self.assertEqual(bridge.status, "inventory_repaired")
        self.assertNotEqual(bridge.issue_id, old_id)
        registry = ir.async_get(bridge.hass)
        self.assertIsNone(registry.async_get_issue("airzone_flexa", old_id))
        self.assertIsNotNone(registry.async_get_issue("airzone_flexa", bridge.issue_id))
        self.assertEqual(await self.inventory_peer_bytes(repair), before)
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)
        next_flow = await self.make_native_flow(bridge)
        await next_flow.async_step_init()
        self.assertEqual((await next_flow.async_step_confirm({"confirmed": True}))["type"],
                         "create_entry")
        self.assertEqual(bridge.status, "incident")
        self.assertFalse(registry.async_get_issue("airzone_flexa", bridge.issue_id).is_fixable)
        await bridge.close()

    async def test_native_incident_reconstruction_requires_followup_review(self):
        _, startup, bus, switch, repair = await self.lost_incident_fixture(checkpoint=True)
        bridge = RepairsBridge(startup.inventory.hass, self.entry_id, startup)
        bridge.publish("incident_journal_damage")
        flow = await self.make_native_flow(bridge)
        await flow.async_step_init()
        self.assertEqual((await flow.async_step_confirm({"confirmed": True}))["type"],
                         "create_entry")
        self.assertEqual(bridge.status, "incident_history_review")
        self.assertTrue(await startup.incidents.history_review_required())
        next_flow = await self.make_native_flow(bridge)
        await next_flow.async_step_init()
        self.assertEqual((await next_flow.async_step_confirm({"confirmed": True}))["type"],
                         "create_entry")
        self.assertEqual(bridge.status, "incident")
        self.assertIsNotNone(await startup.checkpoints.load())
        self.assertEqual(bus.words[259], 230)
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)
        await bridge.close()

    async def test_native_stale_flow_cannot_replace_changed_journal(self):
        path, startup, bus, switch, repair = await self.inventory_repair_fixture(kind="corrupt")
        bridge = RepairsBridge(startup.inventory.hass, self.entry_id, startup)
        bridge.publish("inventory_damage")
        flow = await self.make_native_flow(bridge)
        await flow.async_step_init()
        await asyncio.to_thread(path.write_bytes, b'{"changed":')
        result = await flow.async_step_confirm({"confirmed": True})
        self.assertEqual(result["type"], "abort")
        self.assertEqual(await asyncio.to_thread(path.read_bytes), b'{"changed":')
        self.assertTrue(startup.manager.suspended)
        self.assertEqual(switch.calls, [])
        self.assertIsNotNone(ir.async_get(bridge.hass).async_get_issue("airzone_flexa", bridge.issue_id))
        await bridge.close()

    async def test_native_transient_retry_rotates_issue_and_old_flow_is_refused(self):
        from custom_components.airzone_flexa.recovery import TemporaryRecoveryError
        await self.provision_inventory()
        await self.seed_checkpoint("minimum")
        startup, bus, switch = self.strict_startup()
        startup.manager.retry_delay = .001
        original = bus.read

        async def fail(address):
            if address == 258:
                raise TransportError("Transient maximum read failure")
            return await original(address)

        bus.read = fail
        with self.assertRaises(TemporaryRecoveryError):
            await startup.run()
        bridge = RepairsBridge(startup.inventory.hass, self.entry_id, startup)
        bridge.publish("retry_exhausted")
        old_id = bridge.issue_id
        first = await self.make_native_flow(bridge)
        stale = await self.make_native_flow(bridge)
        await first.async_step_init()
        await stale.async_step_init()
        self.assertEqual((await first.async_step_confirm({"confirmed": True}))["type"],
                         "create_entry")
        self.assertEqual(bridge.status, "temporary_failure")
        self.assertNotEqual(bridge.issue_id, old_id)
        issue = ir.async_get(bridge.hass).async_get_issue("airzone_flexa", bridge.issue_id)
        self.assertTrue(issue.is_fixable)
        self.assertIsNotNone(await startup.checkpoints.load())
        self.assertTrue(startup.manager.suspended)
        attempt = startup.attempt_id
        self.assertEqual((await stale.async_step_confirm({"confirmed": True}))["type"], "abort")
        self.assertEqual(startup.attempt_id, attempt)
        bus.read = original
        fresh = await self.make_native_flow(bridge)
        await fresh.async_step_init()
        self.assertEqual((await fresh.async_step_confirm({"confirmed": True}))["type"],
                         "create_entry")
        self.assertEqual(bridge.status, "normal")
        self.assertIsNone(await startup.checkpoints.load())
        self.assertFalse(startup.manager.suspended)
        self.assertEqual(switch.calls, [])
        await bridge.close()

    async def test_native_retry_clears_issue_only_after_verified_startup(self):
        await self.provision_inventory()
        await self.seed_checkpoint("minimum")
        startup, bus, switch = self.strict_startup()
        original = bus.read
        async def fail(address):
            if address == 0:
                raise TransportError("Temporary failure")
            return await original(address)
        bus.read = fail
        with self.assertRaises(Exception):
            await startup.run()
        bridge = RepairsBridge(startup.inventory.hass, self.entry_id, startup)
        bridge.publish("retry_exhausted")
        issue_id = bridge.issue_id
        flow = await self.make_native_flow(bridge)
        await flow.async_step_init()
        bus.read = original
        self.assertEqual((await flow.async_step_confirm({"confirmed": True}))["type"],
                         "create_entry")
        self.assertIsNone(ir.async_get(bridge.hass).async_get_issue("airzone_flexa", issue_id))
        self.assertEqual(bridge.status, "normal")
        self.assertFalse(startup.manager.suspended)
        self.assertEqual(switch.calls, [])
        self.assertEqual(bus.words[259], 220)
        await bridge.close()

    async def test_native_old_issue_and_unloaded_bridge_refuse_action(self):
        _, startup, bus, switch, repair = await self.inventory_repair_fixture()
        bridge = RepairsBridge(startup.inventory.hass, self.entry_id, startup)
        bridge.publish("inventory_damage")
        old_id = bridge.issue_id
        flow = await self.make_native_flow(bridge)
        await flow.async_step_init()
        bridge.publish("intervention_required")
        self.assertNotEqual(bridge.issue_id, old_id)
        self.assertEqual((await flow.async_step_confirm({"confirmed": True}))["type"], "abort")
        self.assertTrue(startup.manager.suspended)
        bridge.publish("inventory_damage")
        flow = await self.make_native_flow(bridge)
        await flow.async_step_init()
        await bridge.close()
        self.assertEqual((await flow.async_step_confirm({"confirmed": True}))["type"], "abort")
        self.assertEqual(switch.calls, [])

    def native_settings_bridge(self, startup, switch):
        async def verify_power():
            return await switch.state() == "on"
        return RepairsBridge(startup.inventory.hass, self.entry_id, startup,
                             verify_settings_power=verify_power)

    async def test_native_settings_conflict_custom_and_final_confirmation(self):
        _, _, startup, bus, switch, repair = await self.conflict_fixture()
        bridge = self.native_settings_bridge(startup, switch)
        bridge.publish("conflicting_settings")
        flow = await self.make_native_flow(bridge)
        form = await flow.async_step_init()
        self.assertEqual(form["step_id"], "zone")
        self.assertIn("22.0", form["description_placeholders"]["checkpoint"])
        self.assertIn("24.0", form["description_placeholders"]["legacy"])
        self.assertIn("23.0", form["description_placeholders"]["live"])
        self.assertEqual((await flow.async_step_zone({"source": "4"}))["step_id"], "custom")
        invalid = await flow.async_step_custom({"target": 24.55, "enabled": True, "night": False})
        self.assertEqual(invalid["errors"]["base"], "invalid_settings")
        confirm = await flow.async_step_custom({"target": 24.5, "enabled": False, "night": True})
        self.assertEqual(confirm["step_id"], "confirm")
        self.assertIn("24.5", confirm["description_placeholders"]["settings"])
        self.assertEqual((await flow.async_step_confirm({"confirmed": False}))["errors"]["confirmed"],
                         "confirmation_required")
        self.assertEqual(bus.words[259], 230)
        self.assertEqual((await flow.async_step_confirm({"confirmed": True}))["type"], "create_entry")
        self.assertEqual(bus.words[259], 245)
        self.assertEqual(bus.words[256], 3)
        self.assertEqual(switch.calls, [])
        self.assertIsNone(bridge.issue_id)
        await bridge.close()

    async def test_native_settings_conflict_mixed_sources_for_two_zones(self):
        journals = await self.provision_inventory()
        zones = (1, 2)
        original = (ZoneSettings(1, 180, 300, 220, 1),
                    ZoneSettings(2, 180, 300, 210, 4))
        store = journals.inventory.open_journals(switch_id=self.switch_id, zones=zones).checkpoints
        checkpoint = RecoveryCheckpoint(self.controller_id, self.switch_id, 4, original)
        await store.save(checkpoint, expected=None)
        await journals.legacy.save([asdict(ZoneSettings(1, 180, 300, 240, 4)),
                                    asdict(ZoneSettings(2, 180, 300, 250, 1))])
        startup, bus, switch = self.strict_startup()
        startup.checkpoints = startup.inventory.open_journals(
            switch_id=self.switch_id, zones=zones).checkpoints
        bus.words.update({9: 3, 512: 4, 513: 180, 514: 300, 515: 230})
        self.assertEqual(await startup.run(), "conflicting_settings")
        bridge = self.native_settings_bridge(startup, switch)
        bridge.publish("conflicting_settings")
        flow = await self.make_native_flow(bridge)
        self.assertEqual((await flow.async_step_init())["description_placeholders"]["zone"], "1")
        self.assertEqual((await flow.async_step_zone({"source": "1"}))["description_placeholders"]["zone"], "2")
        confirm = await flow.async_step_zone({"source": "2"})
        self.assertIn("1: 22.0", confirm["description_placeholders"]["settings"])
        self.assertIn("2: 25.0", confirm["description_placeholders"]["settings"])
        self.assertEqual((await flow.async_step_confirm({"confirmed": True}))["type"], "create_entry")
        self.assertEqual((bus.words[259], bus.words[515]), (220, 250))
        self.assertEqual(switch.calls, [])
        await bridge.close()

    async def test_native_settings_preview_rejects_live_change(self):
        _, _, startup, bus, switch, repair = await self.conflict_fixture()
        bridge = self.native_settings_bridge(startup, switch)
        bridge.publish("conflicting_settings")
        flow = await self.make_native_flow(bridge)
        await flow.async_step_init()
        await flow.async_step_zone({"source": "3"})
        bus.words[259] = 231
        self.assertEqual((await flow.async_step_confirm({"confirmed": True}))["type"], "abort")
        self.assertEqual(bus.words[259], 231)
        self.assertTrue(startup.manager.suspended)
        self.assertIsNotNone(bridge.issue_id)
        self.assertEqual(switch.calls, [])
        await bridge.close()

    async def test_native_missing_settings_repair_resumes_saved_approval(self):
        _, startup, bus, switch, repair = await self.missing_repair_fixture()
        preview = await repair.preview(mode=4)
        original = bus.write
        async def fail(address, value):
            raise TransportError("Temporary failure")
        bus.write = fail
        with self.assertRaises(RepairError):
            await repair.apply(preview.incident_id, mode=4, settings=self.settings, confirmed=True)
        bus.write = original
        bridge = self.native_settings_bridge(startup, switch)
        bridge.publish("settings_damage")
        flow = await self.make_native_flow(bridge)
        form = await flow.async_step_init()
        self.assertEqual(form["step_id"], "resume")
        self.assertIn("22.0", form["description_placeholders"]["settings"])
        self.assertEqual((await flow.async_step_zone({"source": "4"}))["step_id"], "resume")
        self.assertEqual((await flow.async_step_resume({"confirmed": True}))["type"], "create_entry")
        self.assertEqual(bus.words[259], 220)
        self.assertEqual(switch.calls, [])
        self.assertIsNone(bridge.issue_id)
        await bridge.close()

    async def test_native_settings_flow_unavailable_without_verifier(self):
        _, _, startup, bus, switch, repair = await self.conflict_fixture()
        bridge = RepairsBridge(startup.inventory.hass, self.entry_id, startup)
        bridge.publish("conflicting_settings")
        issue = ir.async_get(bridge.hass).async_get_issue("airzone_flexa", bridge.issue_id)
        self.assertFalse(issue.is_fixable)
        flow = await self.make_native_flow(bridge)
        self.assertEqual((await flow.async_step_init())["type"], "abort")
        self.assertEqual(bus.words[259], 230)
        self.assertEqual(switch.calls, [])
        await bridge.close()

    def native_power_bridge(self, startup):
        async def verify_controller(owner):
            return owner is startup.manager.repair_owner
        return RepairsBridge(startup.inventory.hass, self.entry_id, startup,
                             verify_power_controller=verify_controller)

    async def test_native_power_journal_preserves_settings_and_followup_issue(self):
        raw = b'\xff{"pending":'
        path, startup, bus, switch, repair = await self.lost_power_fixture(raw=raw)
        checkpoint = await self.seed_checkpoint("minimum")
        legacy = [asdict(zone) for zone in self.settings]
        await startup.legacy.save(legacy)
        bridge = self.native_power_bridge(startup)
        bridge.publish("power_journal_damage")
        flow = await self.make_native_flow(bridge)
        form = await flow.async_step_init()
        self.assertEqual(form["step_id"], "confirm")
        info = form["description_placeholders"]
        self.assertEqual((info["switch"], info["state"], info["controller"],
                          info["present"], info["checkpoint"], info["legacy"]),
                         (self.switch_id, "on", "1", "1", "1", "1"))
        self.assertEqual((await flow.async_step_confirm({"confirmed": False}))["errors"]["confirmed"],
                         "confirmation_required")
        self.assertEqual(await asyncio.to_thread(path.read_bytes), raw)
        self.assertEqual((await flow.async_step_confirm({"confirmed": True}))["type"], "create_entry")
        self.assertEqual(bridge.status, "power_repaired")
        self.assertIsNotNone(bridge.issue_id)
        self.assertEqual(await startup.checkpoints.load(), checkpoint)
        self.assertEqual(await startup.legacy.load(), legacy)
        self.assertTrue((await startup.journal.raw_marker())["incoherent"])
        self.assertTrue(startup.manager.suspended)
        self.assertFalse(startup.power.switch_health.can_restart(30))
        self.assertEqual(bus.words[259], 230)
        self.assertEqual(switch.calls, [])
        await bridge.close()

    async def test_native_power_diagnosis_blocks_off_and_missing_zones_until_refresh(self):
        path, startup, bus, switch, repair = await self.lost_power_fixture()
        bridge = self.native_power_bridge(startup)
        bridge.publish("power_journal_damage")
        switch.enabled = False
        flow = await self.make_native_flow(bridge)
        form = await flow.async_step_init()
        self.assertEqual(form["step_id"], "check")
        self.assertEqual(form["description_placeholders"]["state"], "unknown")
        async def physical_state():
            return "on" if switch.enabled else "off"
        switch.state = physical_state
        form = await flow.async_step_check({})
        self.assertEqual(form["step_id"], "check")
        self.assertEqual(form["description_placeholders"]["state"], "off")
        self.assertEqual(form["description_placeholders"]["present"], "?")
        self.assertEqual((await flow.async_step_confirm({"confirmed": True}))["step_id"], "check")
        switch.enabled = True
        bus.words[9] = 0
        form = await flow.async_step_check({})
        self.assertEqual(form["step_id"], "check")
        self.assertEqual(form["description_placeholders"]["present"], "—")
        self.assertFalse(path.exists())
        bus.words[9] = 1
        self.assertEqual((await flow.async_step_check({}))["step_id"], "confirm")
        self.assertEqual((await flow.async_step_confirm({"confirmed": True}))["type"], "create_entry")
        self.assertEqual(switch.calls, [])
        await bridge.close()

    async def test_native_power_stale_diagnosis_refuses_changed_obligation_or_mode(self):
        for fault in ("settings", "mode"):
            with self.subTest(fault=fault):
                self.entry_id = "native_power_" + fault
                path, startup, bus, switch, repair = await self.lost_power_fixture()
                bridge = self.native_power_bridge(startup)
                bridge.publish("power_journal_damage")
                flow = await self.make_native_flow(bridge)
                self.assertEqual((await flow.async_step_init())["step_id"], "confirm")
                if fault == "settings":
                    await startup.legacy.save([asdict(zone) for zone in self.settings])
                else:
                    bus.words[0] = 0
                self.assertEqual((await flow.async_step_confirm({"confirmed": True}))["type"], "abort")
                self.assertFalse(path.exists())
                self.assertTrue(startup.manager.suspended)
                self.assertEqual(switch.calls, [])
                await bridge.close()

    async def test_native_power_journal_unknown_peer_is_not_empty(self):
        path, startup, bus, switch, repair = await self.lost_power_fixture()
        await asyncio.to_thread(startup.legacy.store.path.unlink)
        bridge = self.native_power_bridge(startup)
        bridge.publish("power_journal_damage")
        flow = await self.make_native_flow(bridge)
        form = await flow.async_step_init()
        self.assertEqual(form["step_id"], "check")
        self.assertEqual(form["description_placeholders"]["legacy"], "?")
        self.assertFalse(path.exists())
        self.assertEqual(switch.calls, [])
        await bridge.close()

    async def test_native_power_without_switch_stopped_mode(self):
        self.switch_id = None
        journals = await self.provision_inventory()
        await asyncio.to_thread(journals.power.store.path.unlink)
        hass = self.new_hass()
        inventory = self.inventory(hass)
        journals = inventory.open_journals(switch_id=None, zones=(1,))
        bus = Bus()
        bus.words[0] = 0
        startup = DurableStartup(CommandManager(bus), None, journals.power, None,
                                 journals.checkpoints, journals.legacy,
                                 journals.incidents, inventory=inventory)
        with self.assertRaises(StorageError):
            await startup.run()
        bridge = self.native_power_bridge(startup)
        bridge.publish("power_journal_damage")
        flow = await self.make_native_flow(bridge)
        form = await flow.async_step_init()
        self.assertEqual(form["step_id"], "confirm")
        self.assertEqual(form["description_placeholders"]["state"], "manual")
        self.assertEqual(form["description_placeholders"]["mode"], "0")
        self.assertEqual((await flow.async_step_confirm({"confirmed": True}))["type"], "create_entry")
        self.assertEqual(await journals.power.raw_marker(), {"pending": False, "switch_id": None})
        self.assertEqual(bus.words[0], 0)
        self.assertTrue(startup.manager.suspended)
        await bridge.close()

    async def test_native_power_missing_verifier_and_incident_routing(self):
        _, startup, bus, switch, repair = await self.lost_power_fixture()
        bridge = RepairsBridge(startup.inventory.hass, self.entry_id, startup)
        bridge.publish("power_journal_damage")
        issue = ir.async_get(bridge.hass).async_get_issue("airzone_flexa", bridge.issue_id)
        self.assertFalse(issue.is_fixable)
        flow = await self.make_native_flow(bridge)
        self.assertEqual((await flow.async_step_init())["type"], "abort")
        await bridge.close()
        await repair.preview()
        bridge = self.native_power_bridge(startup)
        self.assertEqual(await bridge._route("incident"), "power_journal_damage")
        self.assertEqual(switch.calls, [])
        await bridge.close()

    async def native_switch_fixture(self, *, checkpoint=False, incoherent=False):
        journals = await self.provision_inventory()
        if checkpoint:
            await self.seed_checkpoint("minimum")
        if incoherent:
            await journals.power.mark_incoherent(expected=await journals.power.raw_marker(),
                                                  verified=True)
        else:
            await journals.power.mark_pending(True)
        old_id = self.switch_id
        self.switch_id = "switch.replacement"
        startup, bus, switch = self.strict_startup()
        switch.entity_id = self.switch_id
        switch.enabled = False
        self.assertEqual(await startup.run(), "switch_intervention")
        bridge = self.native_power_bridge(startup)
        bridge.publish("switch_intervention")
        return old_id, startup, bus, switch, bridge

    async def test_native_switch_explicit_on_preserves_checkpoint_and_requalifies(self):
        old_id, startup, bus, switch, bridge = await self.native_switch_fixture(checkpoint=True)
        before = await startup.checkpoints.raw_checkpoint()
        flow = await self.make_native_flow(bridge)
        form = await flow.async_step_init()
        self.assertEqual(form["description_placeholders"]["old"], old_id)
        self.assertEqual(form["description_placeholders"]["new"], self.switch_id)
        self.assertEqual(switch.calls, [])
        denied = await flow.async_step_confirm({"action": "use_new_switch", "confirmed": False})
        self.assertEqual(denied["errors"]["confirmed"], "confirmation_required")
        self.assertEqual(switch.calls, [])
        result = await flow.async_step_confirm({"action": "use_new_switch", "confirmed": True})
        self.assertEqual(result["type"], "create_entry")
        self.assertEqual(switch.calls, [True])
        self.assertEqual(await startup.checkpoints.raw_checkpoint(), before)
        self.assertEqual(await startup.journal.raw_marker(),
                         {"pending": False, "switch_id": self.switch_id, "incoherent": True})
        self.assertFalse(startup.power.switch_health.can_restart(30))
        self.assertTrue(startup.manager.suspended)
        self.assertEqual(bus.words[259], 230)
        active = (await startup.incidents.snapshot())["active"]
        self.assertEqual(active["evidence"]["kind"], "conflicting_settings")
        self.assertEqual(active["evidence"]["checkpoint"], before)
        await bridge.close()
        startup, bus, switch = self.strict_startup()
        self.assertEqual(await startup.run(), "incident")
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)

    async def test_native_switch_manual_restoration_never_commands_switch(self):
        _, startup, bus, switch, bridge = await self.native_switch_fixture()
        flow = await self.make_native_flow(bridge)
        await flow.async_step_init()
        result = await flow.async_step_confirm(
            {"action": "power_restored_manually", "confirmed": True})
        self.assertEqual(result["type"], "create_entry")
        self.assertEqual(bridge.status, "switch_repaired")
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)
        next_flow = await self.make_native_flow(bridge)
        await next_flow.async_step_init()
        self.assertEqual((await next_flow.async_step_confirm({"confirmed": True}))["type"],
                         "create_entry")
        self.assertEqual(bridge.status, "degraded")
        self.assertFalse(startup.manager.suspended)
        self.assertFalse(startup.power.switch_health.can_restart(30))
        self.assertEqual(switch.calls, [])
        await bridge.close()

    async def test_native_switch_incoherent_marker_never_authorizes_on(self):
        _, startup, bus, switch, bridge = await self.native_switch_fixture(incoherent=True)
        flow = await self.make_native_flow(bridge)
        form = await flow.async_step_init()
        self.assertEqual(form["description_placeholders"]["pending"], "0")
        denied = await flow.async_step_confirm({"action": "use_new_switch", "confirmed": True})
        self.assertEqual(denied["errors"]["action"], "invalid_action")
        self.assertEqual((await flow.async_step_confirm(
            {"action": "power_restored_manually", "confirmed": True}))["type"], "create_entry")
        self.assertEqual(switch.calls, [])
        self.assertTrue((await startup.journal.raw_marker())["incoherent"])
        await bridge.close()

    async def test_native_switch_stale_identity_or_settings_refuses_on(self):
        for fault in ("identity", "settings"):
            with self.subTest(fault=fault):
                self.entry_id = "native_switch_" + fault
                self.switch_id = "switch.flexa"
                old_id, startup, bus, switch, bridge = await self.native_switch_fixture()
                flow = await self.make_native_flow(bridge)
                await flow.async_step_init()
                if fault == "identity":
                    switch.entity_id = "switch.other"
                else:
                    await startup.legacy.save([asdict(zone) for zone in self.settings])
                result = await flow.async_step_confirm({"action": "use_new_switch", "confirmed": True})
                self.assertEqual(result["type"], "abort")
                self.assertEqual(switch.calls, [])
                self.assertEqual(await startup.journal.raw_marker(),
                                 {"pending": True, "switch_id": old_id})
                self.assertTrue(startup.manager.suspended)
                await bridge.close()

    async def test_native_switch_resume_after_retirement_never_repeats_on(self):
        _, startup, bus, switch, bridge = await self.native_switch_fixture()
        flow = await self.make_native_flow(bridge)
        await flow.async_step_init()
        from homeassistant.helpers.storage import write_utf8_file_atomic
        def fail_transition(path, *args, **kwargs):
            if str(path).endswith(".incidents") and switch.calls:
                raise WriteError("Cannot finish switch repair")
            return write_utf8_file_atomic(path, *args, **kwargs)
        with patch("homeassistant.helpers.storage.write_utf8_file_atomic",
                   side_effect=fail_transition):
            self.assertEqual((await flow.async_step_confirm(
                {"action": "use_new_switch", "confirmed": True}))["type"], "abort")
        self.assertEqual(switch.calls, [True])
        self.assertTrue((await startup.journal.raw_marker())["incoherent"])
        await bridge.close()
        startup, bus, switch = self.strict_startup()
        switch.entity_id = self.switch_id
        self.assertEqual(await startup.run(), "incident")
        bridge = self.native_power_bridge(startup)
        self.assertEqual(await bridge._route("incident"), "switch_intervention")
        bridge.publish("switch_intervention")
        flow = await self.make_native_flow(bridge)
        await flow.async_step_init()
        denied = await flow.async_step_confirm({"action": "use_new_switch", "confirmed": True})
        self.assertEqual(denied["errors"]["action"], "invalid_action")
        self.assertEqual((await flow.async_step_confirm(
            {"action": "power_restored_manually", "confirmed": True}))["type"], "create_entry")
        self.assertEqual(switch.calls, [])
        await bridge.close()

    async def test_native_switch_removed_manual_path_without_switch(self):
        journals = await self.provision_inventory()
        await journals.power.mark_pending(True)
        self.switch_id = None
        hass = self.new_hass()
        inventory = self.inventory(hass)
        journals = inventory.open_journals(switch_id=None, zones=(1,))
        bus = Bus()
        startup = DurableStartup(CommandManager(bus), None, journals.power, None,
                                 journals.checkpoints, journals.legacy,
                                 journals.incidents, inventory=inventory)
        self.assertEqual(await startup.run(), "switch_intervention")
        bridge = self.native_power_bridge(startup)
        bridge.publish("switch_intervention")
        flow = await self.make_native_flow(bridge)
        form = await flow.async_step_init()
        self.assertEqual(form["description_placeholders"]["new"], "—")
        self.assertEqual((await flow.async_step_confirm(
            {"action": "power_restored_manually", "confirmed": True}))["type"], "create_entry")
        self.assertEqual(await journals.power.raw_marker(), {"pending": False, "switch_id": None})
        self.assertTrue(startup.manager.suspended)
        await bridge.close()

    async def prior_switch_settings_fixture(self):
        old_id, startup, bus, switch, bridge = await self.native_switch_fixture(checkpoint=True)
        original = await startup.checkpoints.raw_checkpoint()
        flow = await self.make_native_flow(bridge)
        await flow.async_step_init()
        self.assertEqual((await flow.async_step_confirm(
            {"action": "use_new_switch", "confirmed": True}))["type"], "create_entry")
        self.assertEqual(switch.calls, [True])
        await bridge.close()
        startup, bus, switch = self.strict_startup()
        self.assertEqual(await startup.run(), "incident")
        return original, startup, bus, switch

    async def test_native_prior_switch_snapshot_is_selectable_without_new_power_command(self):
        original, startup, bus, switch = await self.prior_switch_settings_fixture()
        bridge = self.native_settings_bridge(startup, switch)
        bridge.publish(await bridge._route("incident"))
        flow = await self.make_native_flow(bridge)
        form = await flow.async_step_init()
        self.assertEqual(form["step_id"], "zone")
        self.assertEqual(form["description_placeholders"]["checkpoint_switch"], original["switch_id"])
        self.assertEqual(form["description_placeholders"]["current_switch"], self.switch_id)
        self.assertIn("22.0", form["description_placeholders"]["checkpoint"])
        self.assertEqual((await flow.async_step_zone({"source": "1"}))["step_id"], "confirm")
        self.assertEqual(bus.words[259], 230)
        self.assertEqual(switch.calls, [])
        self.assertEqual((await flow.async_step_confirm({"confirmed": True}))["type"], "create_entry")
        self.assertEqual(bus.words[259], 220)
        self.assertEqual(bus.words[256], 3)
        self.assertEqual(switch.calls, [])
        self.assertFalse(startup.manager.suspended)
        self.assertEqual(bridge.status, "degraded")
        self.assertFalse(startup.power.switch_health.can_restart(30))
        self.assertIsNone(await startup.checkpoints.raw_checkpoint())
        data = await startup.incidents.snapshot()
        self.assertIn(original, data["checkpoint_evidence"].values())
        await bridge.close()

    async def test_prior_switch_saved_approval_survives_interrupted_restore(self):
        original, startup, bus, switch = await self.prior_switch_settings_fixture()
        async def verify():
            return await switch.state() == "on"
        repair = ConflictingSettingsRepair(startup, (1,), verify)
        preview = await repair.preview(mode=4)
        self.assertTrue(preview.checkpoint_historical)
        self.assertEqual(preview.checkpoint, self.settings)
        async def fail(address, value):
            raise TransportError("Temporary restoration failure")
        bus.write = fail
        with self.assertRaises(RepairError):
            await repair.apply(preview.incident_id, mode=4, settings=preview.checkpoint,
                               confirmed=True, expected_preview=preview)
        self.assertEqual(await startup.checkpoints.raw_checkpoint(), original)
        self.assertEqual(switch.calls, [])
        startup, bus, switch = self.strict_startup()
        self.assertEqual(await startup.run(), "incident")
        repair = ConflictingSettingsRepair(startup, (1,), verify)
        resumed = await repair.preview(mode=4)
        self.assertEqual(resumed.approved, self.settings)
        self.assertEqual(resumed.incident_id, preview.incident_id)
        self.assertEqual(await repair.apply(resumed.incident_id, mode=4,
                         confirmed=True, expected_preview=resumed), "degraded")
        self.assertEqual(bus.words[259], 220)
        self.assertEqual(switch.calls, [])
        self.assertIsNone(await startup.checkpoints.raw_checkpoint())

    async def test_prior_switch_candidate_rejects_mode_and_incompatible_limits(self):
        _, startup, bus, switch = await self.prior_switch_settings_fixture()
        bridge = self.native_settings_bridge(startup, switch)
        bridge.publish("conflicting_settings")
        bus.words[0] = 1
        flow = await self.make_native_flow(bridge)
        form = await flow.async_step_init()
        self.assertEqual(form["description_placeholders"]["checkpoint"], "—")
        self.assertEqual((await flow.async_step_zone({"source": "1"}))["errors"]["source"], "invalid_source")
        bus.words[0] = 4
        bus.words[257] = 190
        flow = await self.make_native_flow(bridge)
        form = await flow.async_step_init()
        self.assertEqual(form["description_placeholders"]["checkpoint"], "—")
        self.assertEqual((await flow.async_step_zone({"source": "1"}))["errors"]["source"], "invalid_source")
        self.assertEqual(bus.words[259], 230)
        self.assertEqual(switch.calls, [])
        await bridge.close()

    async def test_prior_switch_stale_live_values_refuse_historical_approval(self):
        original, startup, bus, switch = await self.prior_switch_settings_fixture()
        bridge = self.native_settings_bridge(startup, switch)
        bridge.publish("conflicting_settings")
        flow = await self.make_native_flow(bridge)
        await flow.async_step_init()
        await flow.async_step_zone({"source": "1"})
        bus.words[259] = 231
        self.assertEqual((await flow.async_step_confirm({"confirmed": True}))["type"], "abort")
        self.assertEqual(await startup.checkpoints.raw_checkpoint(), original)
        self.assertEqual(bus.words[259], 231)
        self.assertTrue(startup.manager.suspended)
        self.assertEqual(switch.calls, [])
        await bridge.close()

    async def test_prior_switch_removed_routes_to_explicit_review_without_switch(self):
        journals = await self.provision_inventory()
        original = await self.seed_checkpoint("minimum")
        await journals.power.mark_pending(True)
        self.switch_id = None
        hass = self.new_hass()
        inventory = self.inventory(hass)
        journals = inventory.open_journals(switch_id=None, zones=(1,))
        bus = Bus()
        bus.words.update({256: 6, 259: 230})
        manager = CommandManager(bus)
        startup = DurableStartup(manager, None, journals.power, None,
                                 journals.checkpoints, journals.legacy,
                                 journals.incidents, inventory=inventory)
        self.assertEqual(await startup.run(), "switch_intervention")
        bridge = self.native_power_bridge(startup)
        bridge.publish("switch_intervention")
        flow = await self.make_native_flow(bridge)
        await flow.async_step_init()
        self.assertEqual((await flow.async_step_confirm(
            {"action": "power_restored_manually", "confirmed": True}))["type"], "create_entry")
        await bridge.close()
        async def verify():
            return True
        repair = ConflictingSettingsRepair(startup, (1,), verify)
        preview = await repair.preview(mode=4)
        self.assertTrue(preview.checkpoint_historical)
        self.assertEqual(preview.checkpoint, self.settings)
        self.assertIsNone(preview.current_switch)
        self.assertEqual(await repair.apply(preview.incident_id, mode=4,
                         settings=preview.checkpoint, confirmed=True,
                         expected_preview=preview), "normal")
        self.assertEqual(bus.words[259], 220)
        self.assertIn(original.export(), (await journals.incidents.snapshot())[
                      "checkpoint_evidence"].values())

    async def test_prior_switch_snapshot_with_current_power_marker_needs_review(self):
        journals = await self.provision_inventory()
        original = await self.seed_checkpoint("minimum")
        self.switch_id = "switch.replacement"
        # Current electrical identity independently confirmed; prior snapshot
        # remains untouched and there is no existing settings incident.
        await journals.power.store.async_save(
            {"pending": False, "switch_id": self.switch_id, "incoherent": True})
        startup, bus, switch = self.strict_startup()
        self.assertEqual(await startup.run(), "conflicting_settings")
        self.assertTrue(startup.manager.suspended)
        self.assertEqual(bus.words[259], 230)
        self.assertEqual(switch.calls, [])
        async def verify():
            return await switch.state() == "on"
        repair = ConflictingSettingsRepair(startup, (1,), verify)
        preview = await repair.preview(mode=4)
        self.assertEqual(preview.checkpoint, self.settings)
        self.assertTrue(preview.checkpoint_historical)
        self.assertEqual(await repair.apply(preview.incident_id, mode=4,
                         settings=preview.checkpoint, confirmed=True), "degraded")
        self.assertEqual(bus.words[259], 220)
        self.assertIn(original.export(), (await startup.incidents.snapshot())[
                      "checkpoint_evidence"].values())
        self.assertEqual(switch.calls, [])

    async def approved_settings_before_electrical_failure(self):
        checkpoint, legacy, startup, bus, switch, repair = await self.conflict_fixture()
        preview = await repair.preview(mode=4)
        async def fail(address, value):
            raise TransportError("Interrupted approved settings restoration")
        bus.write = fail
        with self.assertRaises(RepairError):
            await repair.apply(preview.incident_id, mode=4,
                               settings=preview.checkpoint, confirmed=True)
        record = await startup.incidents.snapshot()
        self.assertEqual(record["active"]["incident_id"], preview.incident_id)
        self.assertIn(preview.incident_id, record["repairs"])
        return startup, record

    async def test_multiple_incidents_switch_priority_preserves_approval_across_restart(self):
        startup, original = await self.approved_settings_before_electrical_failure()
        await startup.journal.mark_pending(True)
        self.switch_id = "switch.replacement"
        startup, bus, switch = self.strict_startup()
        switch.entity_id = self.switch_id
        switch.enabled = False
        self.assertEqual(await startup.run(), "switch_intervention")
        bridge = self.native_power_bridge(startup)
        bridge.publish("switch_intervention")
        flow = await self.make_native_flow(bridge)
        self.assertEqual((await flow.async_step_init())["step_id"], "confirm")
        paused = await startup.incidents.snapshot()
        self.assertEqual(paused["deferred"], [original["active"]])
        self.assertEqual(paused["repairs"], original["repairs"])
        await bridge.close()
        startup, bus, switch = self.strict_startup()
        switch.entity_id = self.switch_id
        switch.enabled = False
        self.assertEqual(await startup.run(), "switch_intervention")
        bridge = self.native_power_bridge(startup)
        bridge.publish("switch_intervention")
        flow = await self.make_native_flow(bridge)
        await flow.async_step_init()
        self.assertEqual((await flow.async_step_confirm(
            {"action": "use_new_switch", "confirmed": True}))["type"], "create_entry")
        promoted = await startup.incidents.snapshot()
        self.assertEqual(promoted["active"], original["active"])
        self.assertEqual(promoted["repairs"], original["repairs"])
        self.assertNotIn("deferred", promoted)
        self.assertEqual(switch.calls, [True])
        self.assertTrue(startup.manager.suspended)
        await bridge.close()
        startup, bus, switch = self.strict_startup()
        self.assertEqual(await startup.run(), "incident")
        bridge = self.native_settings_bridge(startup, switch)
        bridge.publish(await bridge._route("incident"))
        flow = await self.make_native_flow(bridge)
        self.assertEqual((await flow.async_step_init())["step_id"], "resume")
        self.assertEqual((await flow.async_step_resume({"confirmed": True}))["type"], "create_entry")
        self.assertEqual(bus.words[259], 220)
        self.assertEqual(switch.calls, [])
        self.assertFalse(startup.manager.suspended)
        self.assertEqual(bridge.status, "degraded")
        self.assertFalse(startup.power.switch_health.can_restart(30))
        await bridge.close()

    async def test_multiple_incidents_missing_power_promotes_existing_approval(self):
        startup, original = await self.approved_settings_before_electrical_failure()
        await asyncio.to_thread(startup.journal.store.path.unlink)
        startup, bus, switch = self.strict_startup()
        with self.assertRaises(StorageError):
            await startup.run()
        bridge = self.native_power_bridge(startup)
        bridge.publish("power_journal_damage")
        flow = await self.make_native_flow(bridge)
        self.assertEqual((await flow.async_step_init())["step_id"], "confirm")
        self.assertEqual((await startup.incidents.snapshot())["deferred"], [original["active"]])
        self.assertEqual((await flow.async_step_confirm({"confirmed": True}))["type"], "create_entry")
        self.assertEqual(bridge.status, "incident")
        self.assertEqual((await startup.incidents.snapshot())["active"], original["active"])
        self.assertEqual((await startup.incidents.snapshot())["repairs"], original["repairs"])
        self.assertEqual(switch.calls, [])
        await bridge.close()
        startup, bus, switch = self.strict_startup()
        self.assertEqual(await startup.run(), "incident")
        bridge = self.native_settings_bridge(startup, switch)
        bridge.publish(await bridge._route("incident"))
        flow = await self.make_native_flow(bridge)
        self.assertEqual((await flow.async_step_init())["step_id"], "resume")
        self.assertEqual((await flow.async_step_resume({"confirmed": True}))["type"], "create_entry")
        self.assertEqual(bridge.status, "degraded")
        self.assertEqual(bus.words[259], 220)
        self.assertEqual(switch.calls, [])
        await bridge.close()

    async def test_multiple_incidents_failed_promotion_keeps_both_and_resumes(self):
        startup, original = await self.approved_settings_before_electrical_failure()
        await asyncio.to_thread(startup.journal.store.path.unlink)
        startup, bus, switch = self.strict_startup()
        with self.assertRaises(StorageError):
            await startup.run()
        bridge = self.native_power_bridge(startup)
        bridge.publish("power_journal_damage")
        flow = await self.make_native_flow(bridge)
        await flow.async_step_init()
        from homeassistant.helpers.storage import write_utf8_file_atomic
        def fail_promotion(path, *args, **kwargs):
            if str(path).endswith(".incidents") and startup.journal.store.path.exists():
                raise WriteError("Cannot promote settings incident")
            return write_utf8_file_atomic(path, *args, **kwargs)
        with patch("homeassistant.helpers.storage.write_utf8_file_atomic",
                   side_effect=fail_promotion):
            self.assertEqual((await flow.async_step_confirm({"confirmed": True}))["type"], "abort")
        paused = await startup.incidents.snapshot()
        self.assertEqual(paused["active"]["reason"], "invalid_power")
        self.assertEqual(paused["deferred"], [original["active"]])
        self.assertEqual(paused["repairs"], original["repairs"])
        await bridge.close()
        startup, bus, switch = self.strict_startup()
        self.assertEqual(await startup.run(), "incident")
        bridge = self.native_power_bridge(startup)
        bridge.publish(await bridge._route("incident"))
        flow = await self.make_native_flow(bridge)
        self.assertEqual((await flow.async_step_init())["step_id"], "confirm")
        self.assertEqual((await flow.async_step_confirm({"confirmed": True}))["type"], "create_entry")
        self.assertEqual((await startup.incidents.snapshot())["active"], original["active"])
        self.assertTrue(startup.manager.suspended)
        self.assertEqual(switch.calls, [])
        await bridge.close()

    async def test_clean_switch_change_preserves_approved_settings_and_requires_manual_verification(self):
        startup, original = await self.approved_settings_before_electrical_failure()
        old_marker = await startup.journal.raw_marker()
        self.assertFalse(old_marker["pending"])
        self.switch_id = "switch.replacement"
        startup, bus, switch = self.strict_startup()
        switch.entity_id = self.switch_id
        self.assertEqual(await startup.run(), "switch_intervention")
        with self.assertRaises(RuntimeError):
            await startup.journal.mark_pending(True)
        self.assertEqual(await startup.journal.raw_marker(), old_marker)
        bridge = self.native_power_bridge(startup)
        bridge.publish("switch_intervention")
        flow = await self.make_native_flow(bridge)
        form = await flow.async_step_init()
        self.assertEqual(form["description_placeholders"]["pending"], "0")
        self.assertEqual((await startup.incidents.snapshot())["deferred"], [original["active"]])
        denied = await flow.async_step_confirm({"action": "use_new_switch", "confirmed": True})
        self.assertEqual(denied["errors"]["action"], "invalid_action")
        self.assertEqual((await flow.async_step_confirm(
            {"action": "power_restored_manually", "confirmed": True}))["type"], "create_entry")
        self.assertEqual(switch.calls, [])
        self.assertEqual((await startup.incidents.snapshot())["active"], original["active"])
        self.assertEqual((await startup.incidents.snapshot())["repairs"], original["repairs"])
        self.assertTrue((await startup.journal.raw_marker())["incoherent"])
        await bridge.close()
        startup, bus, switch = self.strict_startup()
        self.assertEqual(await startup.run(), "incident")
        bridge = self.native_settings_bridge(startup, switch)
        bridge.publish(await bridge._route("incident"))
        flow = await self.make_native_flow(bridge)
        self.assertEqual((await flow.async_step_init())["step_id"], "resume")
        self.assertEqual((await flow.async_step_resume({"confirmed": True}))["type"], "create_entry")
        self.assertEqual(bus.words[259], 220)
        self.assertEqual(switch.calls, [])
        self.assertEqual(bridge.status, "degraded")
        self.assertFalse(startup.power.switch_health.can_restart(30))
        await bridge.close()

    async def test_new_switch_after_no_switch_requires_explicit_identity_verification(self):
        self.switch_id = None
        await self.provision_inventory()
        self.switch_id = "switch.replacement"
        startup, bus, switch = self.strict_startup()
        switch.entity_id = self.switch_id
        self.assertEqual(await startup.run(), "switch_intervention")
        bridge = self.native_power_bridge(startup)
        bridge.publish("switch_intervention")
        flow = await self.make_native_flow(bridge)
        form = await flow.async_step_init()
        self.assertEqual(form["description_placeholders"]["old"], "—")
        self.assertEqual(form["description_placeholders"]["pending"], "0")
        denied = await flow.async_step_confirm({"action": "use_new_switch", "confirmed": True})
        self.assertEqual(denied["errors"]["action"], "invalid_action")
        self.assertEqual((await flow.async_step_confirm(
            {"action": "power_restored_manually", "confirmed": True}))["type"], "create_entry")
        self.assertEqual(bridge.status, "switch_repaired")
        self.assertEqual(switch.calls, [])
        self.assertEqual(await startup.journal.raw_marker(),
                         {"pending": False, "switch_id": self.switch_id, "incoherent": True})
        await bridge.close()
        startup, bus, switch = self.strict_startup()
        self.assertEqual(await startup.run(), "degraded")
        self.assertFalse(startup.power.switch_health.can_restart(30))
        self.assertEqual(switch.calls, [])

    async def test_clean_switch_removal_needs_no_command_and_preserves_history_hold(self):
        journals = await self.provision_inventory()
        await asyncio.to_thread(journals.incidents.storage.path.unlink)
        startup, bus, switch = self.strict_startup()
        with self.assertRaises(StorageError):
            await startup.run()
        repair = IncidentJournalRepair(startup)
        preview = await repair.preview()
        await repair.apply(preview.token, confirmed=True)
        self.assertTrue(await startup.incidents.history_review_required())
        self.switch_id = None
        hass = self.new_hass()
        inventory = self.inventory(hass)
        journals = inventory.open_journals(switch_id=None, zones=(1,))
        bus = Bus()
        startup = DurableStartup(CommandManager(bus), None, journals.power, None,
                                 journals.checkpoints, journals.legacy,
                                 journals.incidents, inventory=inventory)
        self.assertEqual(await startup.run(), "switch_intervention")
        bridge = self.native_power_bridge(startup)
        bridge.publish("switch_intervention")
        flow = await self.make_native_flow(bridge)
        self.assertEqual((await flow.async_step_init())["step_id"], "confirm")
        self.assertEqual((await flow.async_step_confirm(
            {"action": "power_restored_manually", "confirmed": True}))["type"], "create_entry")
        self.assertEqual(await startup.journal.raw_marker(),
                         {"pending": False, "switch_id": None})
        self.assertEqual(bridge.status, "incident_history_review")
        self.assertTrue(await startup.incidents.history_review_required())
        self.assertTrue(startup.manager.suspended)
        await bridge.close()

    async def test_matching_unconfirmed_on_keeps_priority_over_saved_approval(self):
        startup, original = await self.approved_settings_before_electrical_failure()
        await startup.journal.mark_pending(True)
        startup, bus, switch = self.strict_startup()
        switch.enabled = False
        original_set_power = switch.set_power
        async def unconfirmed(enabled):
            switch.calls.append(enabled)
            raise OSError("Temporary ON failure")
        switch.set_power = unconfirmed
        self.assertEqual(await startup.run(), "power_recovery_required")
        self.assertTrue(startup.retryable)
        self.assertTrue(await startup.journal.pending())
        self.assertEqual((await startup.incidents.snapshot())["active"], original["active"])
        self.assertEqual((await startup.incidents.snapshot())["repairs"], original["repairs"])
        self.assertEqual(bus.words[259], 230)
        self.assertEqual(switch.calls, [True] * 3)
        switch.set_power = original_set_power
        self.assertEqual(await startup.retry(), "incident")
        self.assertFalse(await startup.journal.pending())
        self.assertEqual((await startup.incidents.snapshot())["active"], original["active"])
        self.assertEqual(switch.calls, [True] * 4)

    async def test_old_settings_preview_rejected_after_electrical_repair(self):
        startup, original = await self.approved_settings_before_electrical_failure()
        startup, bus, switch = self.strict_startup()
        self.assertEqual(await startup.run(), "incident")
        async def verify():
            return await switch.state() == "on"
        repair = ConflictingSettingsRepair(startup, (1,), verify)
        old = await repair.preview(mode=4)
        self.assertEqual(old.approved, self.settings)
        await asyncio.to_thread(startup.journal.store.path.unlink)
        startup, bus, switch = self.strict_startup()
        with self.assertRaises(StorageError):
            await startup.run()
        bridge = self.native_power_bridge(startup)
        bridge.publish("power_journal_damage")
        flow = await self.make_native_flow(bridge)
        self.assertEqual((await flow.async_step_init())["step_id"], "confirm")
        self.assertEqual((await flow.async_step_confirm({"confirmed": True}))["type"],
                         "create_entry")
        await bridge.close()
        startup, bus, switch = self.strict_startup()
        self.assertEqual(await startup.run(), "incident")
        repair = ConflictingSettingsRepair(startup, (1,), verify)
        current = await repair.preview(mode=4)
        self.assertEqual(current.incident_id, old.incident_id)
        self.assertEqual(current.approved, old.approved)
        self.assertNotEqual(current.electrical_revision, old.electrical_revision)
        with self.assertRaises(RepairError):
            await repair.apply(old.incident_id, mode=4, confirmed=True,
                               expected_preview=old)
        self.assertEqual(bus.words[259], 230)
        self.assertEqual((await startup.incidents.snapshot())["repairs"],
                         original["repairs"])
        self.assertEqual(await repair.apply(current.incident_id, mode=4,
                         confirmed=True, expected_preview=current), "degraded")
        self.assertEqual(bus.words[259], 220)
        self.assertEqual(switch.calls, [])

    async def test_incompatible_conflict_approval_can_be_explicitly_replaced(self):
        startup, original = await self.approved_settings_before_electrical_failure()
        startup, bus, switch = self.strict_startup()
        self.assertEqual(await startup.run(), "incident")
        bus.words[0] = 1
        bridge = self.native_settings_bridge(startup, switch)
        bridge.publish("conflicting_settings")
        flow = await self.make_native_flow(bridge)
        self.assertEqual((await flow.async_step_init())["step_id"], "zone")
        form = await flow.async_step_zone({"source": "3"})
        self.assertEqual(form["step_id"], "reapprove")
        self.assertEqual(form["description_placeholders"]["old_mode"], "4")
        self.assertEqual((await startup.incidents.snapshot())["repairs"], original["repairs"])
        self.assertEqual((await flow.async_step_reapprove({"confirmed": False}))["errors"]["confirmed"],
                         "confirmation_required")
        self.assertEqual((await flow.async_step_reapprove({"confirmed": True}))["type"],
                         "create_entry")
        data = await startup.incidents.snapshot()
        incident_id = original["active"]["incident_id"]
        self.assertEqual(data["approval_history"][incident_id], [original["repairs"][incident_id]])
        self.assertEqual(data["repairs"][incident_id]["mode"], 1)
        self.assertEqual(bus.words[0], 1)
        self.assertEqual(switch.calls, [])
        self.assertIsNone(data["active"])
        await bridge.close()

    async def test_incompatible_missing_settings_approval_survives_failed_replacement(self):
        _, startup, bus, switch, repair = await self.missing_repair_fixture()
        first = await repair.preview(mode=4)
        async def fail(address, value):
            raise TransportError("Interrupted restoration")
        bus.write = fail
        with self.assertRaises(RepairError):
            await repair.apply(first.incident_id, mode=4, settings=self.settings, confirmed=True)
        original = await startup.incidents.snapshot()
        startup, bus, switch = self.strict_startup()
        with self.assertRaises(StorageError):
            await startup.run()
        bus.words[257] = 190
        async def verify():
            return await switch.state() == "on"
        repair = MissingSettingsRepair(startup, (1,), verify)
        preview = await repair.preview(mode=4)
        self.assertEqual(preview.superseded, (4, self.settings))
        self.assertIsNone(preview.approved)
        with self.assertRaises(RepairError):
            await repair.apply(preview.incident_id, mode=4, settings=preview.settings,
                               confirmed=True)
        from homeassistant.helpers.storage import write_utf8_file_atomic
        def fail_approval(path, *args, **kwargs):
            if str(path).endswith(".incidents"):
                raise WriteError("Cannot persist replacement approval")
            return write_utf8_file_atomic(path, *args, **kwargs)
        with patch("homeassistant.helpers.storage.write_utf8_file_atomic", side_effect=fail_approval):
            with self.assertRaises(StorageError):
                await repair.apply(preview.incident_id, mode=4, settings=preview.settings,
                                   confirmed=True, expected_preview=preview)
        self.assertEqual(await startup.incidents.snapshot(), original)
        self.assertEqual(bus.words[259], 230)
        self.assertEqual(switch.calls, [])
        self.assertEqual(await repair.apply(preview.incident_id, mode=4, settings=preview.settings,
                         confirmed=True, expected_preview=preview), "normal")
        data = await startup.incidents.snapshot()
        self.assertEqual(data["approval_history"][preview.incident_id],
                         [original["repairs"][preview.incident_id]])
        self.assertEqual(data["repairs"][preview.incident_id]["settings"][0]["minimum"], 190)
        self.assertEqual(switch.calls, [])

    async def test_concurrent_retry_confirmations_attempt_power_only_once(self):
        startup, original = await self.approved_settings_before_electrical_failure()
        await startup.journal.mark_pending(True)
        startup, bus, switch = self.strict_startup()
        switch.enabled = False
        original_set_power = switch.set_power
        async def unconfirmed(enabled):
            switch.calls.append(enabled)
            raise OSError("Temporary ON failure")
        switch.set_power = unconfirmed
        self.assertEqual(await startup.run(), "power_recovery_required")
        bridge = RepairsBridge(startup.inventory.hass, self.entry_id, startup)
        bridge.publish("power_recovery_required")
        old_id = bridge.issue_id
        first = await self.make_native_flow(bridge)
        second = await self.make_native_flow(bridge)
        await first.async_step_init()
        await second.async_step_init()
        attempt = startup.attempt_id
        results = await asyncio.gather(
            first.async_step_confirm({"confirmed": True}),
            second.async_step_confirm({"confirmed": True}))
        self.assertCountEqual([r["type"] for r in results], ["create_entry", "abort"])
        self.assertEqual(startup.attempt_id, attempt + 1)
        self.assertEqual(switch.calls, [True] * 6)
        self.assertNotEqual(bridge.issue_id, old_id)
        self.assertEqual(bridge.status, "power_recovery_required")
        self.assertTrue(await startup.journal.pending())
        self.assertEqual((await startup.incidents.snapshot())["repairs"], original["repairs"])
        self.assertEqual(bus.words[259], 230)
        switch.set_power = original_set_power
        fresh = await self.make_native_flow(bridge)
        await fresh.async_step_init()
        self.assertEqual((await fresh.async_step_confirm({"confirmed": True}))["type"],
                         "create_entry")
        self.assertEqual(switch.calls, [True] * 7)
        self.assertEqual(bridge.status, "incident")
        self.assertTrue(startup.manager.suspended)
        self.assertFalse(await startup.journal.pending())
        self.assertEqual((await startup.incidents.snapshot())["active"], original["active"])
        await bridge.close()

    async def test_retry_preview_superseded_by_independent_startup_attempt(self):
        startup, original = await self.approved_settings_before_electrical_failure()
        await startup.journal.mark_pending(True)
        startup, bus, switch = self.strict_startup()
        switch.enabled = False
        async def unconfirmed(enabled):
            switch.calls.append(enabled)
            raise OSError("Temporary ON failure")
        switch.set_power = unconfirmed
        self.assertEqual(await startup.run(), "power_recovery_required")
        bridge = RepairsBridge(startup.inventory.hass, self.entry_id, startup)
        bridge.publish("power_recovery_required")
        old = await self.make_native_flow(bridge)
        await old.async_step_init()
        self.assertEqual(await startup.retry(), "power_recovery_required")
        attempt = startup.attempt_id
        self.assertEqual((await old.async_step_confirm({"confirmed": True}))["type"], "abort")
        self.assertEqual(startup.attempt_id, attempt)
        self.assertEqual(switch.calls, [True] * 6)
        self.assertTrue(await startup.journal.pending())
        self.assertEqual((await startup.incidents.snapshot())["repairs"], original["repairs"])
        await bridge.close()

    async def test_concurrent_settings_confirmations_keep_only_first_approval(self):
        _, _, startup, bus, switch, repair = await self.conflict_fixture()
        bridge = self.native_settings_bridge(startup, switch)
        bridge.publish("conflicting_settings")
        first = await self.make_native_flow(bridge)
        second = await self.make_native_flow(bridge)
        await first.async_step_init()
        await second.async_step_init()
        await first.async_step_zone({"source": "1"})
        await second.async_step_zone({"source": "2"})
        entered, release = asyncio.Event(), asyncio.Event()
        original_write = bus.write
        async def delayed(address, value):
            entered.set()
            await release.wait()
            await original_write(address, value)
        bus.write = delayed
        task = asyncio.create_task(first.async_step_confirm({"confirmed": True}))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            competing = asyncio.create_task(second.async_step_confirm({"confirmed": True}))
            await asyncio.sleep(0)
            self.assertFalse(competing.done())
        finally:
            release.set()
        self.assertEqual((await task)["type"], "create_entry")
        self.assertEqual((await competing)["type"], "abort")
        data = await startup.incidents.snapshot()
        self.assertEqual(len(data["repairs"]), 1)
        self.assertEqual(next(iter(data["repairs"].values()))["settings"],
                         [asdict(z) for z in self.settings])
        self.assertEqual(bus.words[259], 220)
        self.assertEqual(switch.calls, [])
        self.assertIsNone(data["active"])
        await bridge.close()

    async def test_concurrent_switch_confirmations_send_only_one_on(self):
        _, startup, bus, switch, bridge = await self.native_switch_fixture(checkpoint=True)
        first = await self.make_native_flow(bridge)
        second = await self.make_native_flow(bridge)
        await first.async_step_init()
        await second.async_step_init()
        results = await asyncio.gather(
            first.async_step_confirm({"action": "use_new_switch", "confirmed": True}),
            second.async_step_confirm({"action": "use_new_switch", "confirmed": True}))
        self.assertCountEqual([r["type"] for r in results], ["create_entry", "abort"])
        self.assertEqual(switch.calls, [True])
        self.assertFalse(await startup.journal.pending())
        self.assertTrue(startup.manager.suspended)
        self.assertIsNotNone(await startup.checkpoints.raw_checkpoint())
        self.assertEqual(bus.words[259], 230)
        await bridge.close()

    async def test_switch_priority_fault_matrix_preserves_settings_approval(self):
        from homeassistant.helpers.storage import write_utf8_file_atomic
        # The five durable writes are deferral, archive, power evidence,
        # retirement of the electrical marker, and promotion of settings.
        for fail_at in range(1, 6):
            with self.subTest(fail_at=fail_at):
                self.entry_id = f"switch_priority_fault_{fail_at}"
                self.switch_id = "switch.flexa"
                startup, original = await self.approved_settings_before_electrical_failure()
                await startup.journal.mark_pending(True)
                old_marker = await startup.journal.raw_marker()
                self.switch_id = "switch.replacement"
                startup, bus, switch = self.strict_startup()
                switch.entity_id = self.switch_id
                switch.enabled = False
                self.assertEqual(await startup.run(), "switch_intervention")
                bridge = self.native_power_bridge(startup)
                bridge.publish("switch_intervention")
                writes = []
                def fail_transition(path, *args, **kwargs):
                    if str(path).endswith((".incidents", ".power")):
                        writes.append(Path(path).suffix)
                        if len(writes) == fail_at:
                            raise WriteError("Injected electrical transition failure")
                    return write_utf8_file_atomic(path, *args, **kwargs)
                flow = await self.make_native_flow(bridge)
                with patch("homeassistant.helpers.storage.write_utf8_file_atomic",
                           side_effect=fail_transition):
                    result = await flow.async_step_init()
                    if result["type"] == "form":
                        result = await flow.async_step_confirm(
                            {"action": "use_new_switch", "confirmed": True})
                    self.assertEqual(result["type"], "abort")
                self.assertEqual(len(writes), fail_at)
                self.assertEqual(writes, [".incidents", ".incidents", ".incidents",
                                          ".power", ".incidents"][:fail_at])
                paused = await startup.incidents.snapshot()
                self.assertEqual(paused["repairs"], original["repairs"])
                self.assertEqual(paused.get("deferred", []),
                                 [] if fail_at == 1 else [original["active"]])
                if fail_at == 1:
                    self.assertEqual(paused["active"], original["active"])
                else:
                    self.assertEqual(paused["active"]["reason"], "switch_changed")
                self.assertEqual(switch.calls, [] if fail_at <= 3 else [True])
                self.assertEqual(bus.words[259], 230)
                self.assertTrue(startup.manager.suspended)
                marker = await startup.journal.raw_marker()
                if fail_at <= 4:
                    self.assertEqual(marker, old_marker)
                else:
                    self.assertEqual(marker, {"pending": False, "switch_id": self.switch_id,
                                              "incoherent": True})
                # Preserve the physical switch state across a simulated HA restart.
                physical_on = switch.enabled
                commands_before = list(switch.calls)
                await bridge.close()
                startup, bus, switch = self.strict_startup()
                switch.entity_id = self.switch_id
                switch.enabled = physical_on
                status = await startup.run()
                self.assertEqual(status, "switch_intervention" if fail_at <= 4 else "incident")
                bridge = self.native_power_bridge(startup)
                bridge.publish(await bridge._route(status))
                flow = await self.make_native_flow(bridge)
                self.assertEqual((await flow.async_step_init())["step_id"], "confirm")
                action = "power_restored_manually" if fail_at == 5 else "use_new_switch"
                self.assertEqual((await flow.async_step_confirm(
                    {"action": action, "confirmed": True}))["type"], "create_entry")
                self.assertEqual(commands_before + switch.calls, [True])
                promoted = await startup.incidents.snapshot()
                self.assertEqual(promoted["active"], original["active"])
                self.assertEqual(promoted["repairs"], original["repairs"])
                self.assertNotIn("deferred", promoted)
                self.assertEqual(promoted["electrical_revision"], 1)
                self.assertEqual(len(promoted["power_evidence"]), 1)
                self.assertIn(old_marker, promoted["power_evidence"].values())
                self.assertTrue(startup.manager.suspended)
                await bridge.close()
                startup, bus, switch = self.strict_startup()
                self.assertEqual(await startup.run(), "incident")
                bridge = self.native_settings_bridge(startup, switch)
                bridge.publish(await bridge._route("incident"))
                flow = await self.make_native_flow(bridge)
                self.assertEqual((await flow.async_step_init())["step_id"], "resume")
                self.assertEqual((await flow.async_step_resume({"confirmed": True}))["type"],
                                 "create_entry")
                self.assertEqual(bridge.status, "degraded")
                self.assertEqual(bus.words[259], 220)
                self.assertEqual(switch.calls, [])
                self.assertFalse(startup.power.switch_health.can_restart(30))
                self.assertFalse(startup.manager.suspended)
                await bridge.close()

    async def test_power_journal_priority_fault_matrix_preserves_original_evidence(self):
        from homeassistant.helpers.storage import write_utf8_file_atomic
        for damage in ("missing", "corrupt"):
            for fail_at in range(1, 5):
                with self.subTest(damage=damage, fail_at=fail_at):
                    self.entry_id = f"power_priority_{damage}_{fail_at}"
                    startup, original = await self.approved_settings_before_electrical_failure()
                    path = startup.journal.store.path
                    raw = b'{"pending":'
                    if damage == "missing":
                        await asyncio.to_thread(path.unlink)
                    else:
                        await asyncio.to_thread(path.write_bytes, raw)
                    startup, bus, switch = self.strict_startup()
                    with self.assertRaises(StorageError):
                        await startup.run()
                    bridge = self.native_power_bridge(startup)
                    bridge.publish("power_journal_damage")
                    writes = []
                    def fail_transition(path, *args, **kwargs):
                        if str(path).endswith((".incidents", ".power")):
                            writes.append(Path(path).suffix)
                            if len(writes) == fail_at:
                                raise WriteError("Injected journal reconstruction failure")
                        return write_utf8_file_atomic(path, *args, **kwargs)
                    flow = await self.make_native_flow(bridge)
                    with patch("homeassistant.helpers.storage.write_utf8_file_atomic",
                               side_effect=fail_transition):
                        result = await flow.async_step_init()
                        if result["type"] == "form":
                            result = await flow.async_step_confirm({"confirmed": True})
                        self.assertEqual(result["type"], "abort")
                    self.assertEqual(writes, [".incidents", ".incidents", ".power",
                                              ".incidents"][:fail_at])
                    paused = await startup.incidents.snapshot()
                    self.assertEqual(paused["repairs"], original["repairs"])
                    self.assertEqual(paused.get("deferred", []),
                                     [] if fail_at == 1 else [original["active"]])
                    if fail_at <= 3:
                        if damage == "missing":
                            self.assertFalse(path.exists())
                        else:
                            self.assertEqual(await asyncio.to_thread(path.read_bytes), raw)
                    else:
                        self.assertTrue((await startup.journal.raw_marker())["incoherent"])
                    self.assertTrue(startup.manager.suspended)
                    self.assertEqual(switch.calls, [])
                    self.assertEqual(bus.words[259], 230)
                    await bridge.close()
                    startup, bus, switch = self.strict_startup()
                    if fail_at <= 3:
                        with self.assertRaises(StorageError):
                            await startup.run()
                        status = "power_journal_damage"
                    else:
                        status = await startup.run()
                        self.assertEqual(status, "incident")
                    bridge = self.native_power_bridge(startup)
                    bridge.publish(await bridge._route(status))
                    flow = await self.make_native_flow(bridge)
                    self.assertEqual((await flow.async_step_init())["step_id"], "confirm")
                    self.assertEqual((await flow.async_step_confirm({"confirmed": True}))["type"],
                                     "create_entry")
                    promoted = await startup.incidents.snapshot()
                    self.assertEqual(promoted["active"], original["active"])
                    self.assertEqual(promoted["repairs"], original["repairs"])
                    self.assertNotIn("deferred", promoted)
                    self.assertEqual(promoted["electrical_revision"], 1)
                    archived = [a for a in promoted["archives"] if a["reason"] == "invalid_power"]
                    self.assertEqual(len(archived), 1)
                    evidence = archived[0]["evidence"]["damage"]
                    self.assertEqual(evidence["kind"], damage)
                    if damage == "corrupt":
                        self.assertEqual(base64.b64decode(evidence["bytes"]), raw)
                    self.assertEqual(switch.calls, [])
                    self.assertTrue(startup.manager.suspended)
                    await bridge.close()
                    startup, bus, switch = self.strict_startup()
                    self.assertEqual(await startup.run(), "incident")
                    bridge = self.native_settings_bridge(startup, switch)
                    bridge.publish(await bridge._route("incident"))
                    flow = await self.make_native_flow(bridge)
                    self.assertEqual((await flow.async_step_init())["step_id"], "resume")
                    self.assertEqual((await flow.async_step_resume({"confirmed": True}))["type"],
                                     "create_entry")
                    self.assertEqual(bus.words[259], 220)
                    self.assertEqual(switch.calls, [])
                    self.assertEqual(bridge.status, "degraded")
                    self.assertFalse(startup.manager.suspended)
                    await bridge.close()

    async def test_settings_transition_fault_matrix_after_electrical_priority(self):
        from homeassistant.helpers.storage import write_utf8_file_atomic
        # A settings incident opened before the electrical failure, but not
        # yet approved. Exercise every durable write after its promotion.
        for fail_at in range(1, 8):
            with self.subTest(fail_at=fail_at):
                self.entry_id = f"settings_priority_fault_{fail_at}"
                self.switch_id = "switch.flexa"
                checkpoint, legacy, startup, bus, switch, repair = await self.conflict_fixture()
                preview = await repair.preview(mode=4)
                original = (await startup.incidents.snapshot())["active"]
                await asyncio.to_thread(startup.journal.store.path.unlink)
                startup, bus, switch = self.strict_startup()
                with self.assertRaises(StorageError):
                    await startup.run()
                bridge = self.native_power_bridge(startup)
                bridge.publish("power_journal_damage")
                flow = await self.make_native_flow(bridge)
                await flow.async_step_init()
                self.assertEqual((await flow.async_step_confirm({"confirmed": True}))["type"],
                                 "create_entry")
                self.assertEqual(switch.calls, [])
                await bridge.close()
                startup, bus, switch = self.strict_startup()
                self.assertEqual(await startup.run(), "incident")
                bridge = self.native_settings_bridge(startup, switch)
                bridge.publish(await bridge._route("incident"))
                flow = await self.make_native_flow(bridge)
                self.assertEqual((await flow.async_step_init())["step_id"], "zone")
                await flow.async_step_zone({"source": "1"})
                writes = []
                def fail_transition(path, *args, **kwargs):
                    if str(path).endswith((".incidents", ".checkpoint", ".restoration")):
                        writes.append(Path(path).suffix)
                        if len(writes) == fail_at:
                            raise WriteError("Injected settings transition failure")
                    return write_utf8_file_atomic(path, *args, **kwargs)
                with patch("homeassistant.helpers.storage.write_utf8_file_atomic",
                           side_effect=fail_transition):
                    self.assertEqual((await flow.async_step_confirm({"confirmed": True}))["type"],
                                     "abort")
                self.assertEqual(writes, ([".incidents"] * 4 +
                    [".restoration", ".checkpoint", ".incidents"])[:fail_at])
                paused = await startup.incidents.snapshot()
                self.assertEqual(paused["active"], original)
                self.assertEqual(paused["electrical_revision"], 1)
                self.assertNotIn("deferred", paused)
                self.assertEqual(preview.incident_id in paused["repairs"], fail_at > 4)
                self.assertEqual(bus.words[259], 230 if fail_at <= 4 else 220)
                self.assertEqual(switch.calls, [])
                self.assertTrue(startup.manager.suspended)
                physical_words = dict(bus.words)
                await bridge.close()
                startup, bus, switch = self.strict_startup()
                bus.words.update(physical_words)
                self.assertEqual(await startup.run(), "incident")
                bridge = self.native_settings_bridge(startup, switch)
                bridge.publish(await bridge._route("incident"))
                flow = await self.make_native_flow(bridge)
                form = await flow.async_step_init()
                if fail_at <= 4:
                    self.assertEqual(form["step_id"], "zone")
                    await flow.async_step_zone({"source": "1"})
                    result = await flow.async_step_confirm({"confirmed": True})
                else:
                    self.assertEqual(form["step_id"], "resume")
                    result = await flow.async_step_resume({"confirmed": True})
                self.assertEqual(result["type"], "create_entry")
                self.assertEqual(bridge.status, "degraded")
                self.assertEqual(bus.words[259], 220)
                self.assertEqual(switch.calls, [])
                self.assertFalse(startup.manager.suspended)
                final = await startup.incidents.snapshot()
                self.assertIsNone(final["active"])
                self.assertEqual(final["repairs"][preview.incident_id]["settings"],
                                 [asdict(z) for z in self.settings])
                self.assertEqual(final["checkpoint_evidence"][preview.incident_id],
                                 checkpoint.export())
                self.assertEqual(final["legacy_evidence"][preview.incident_id], legacy)
                self.assertEqual(len([a for a in final["archives"]
                                      if a["reason"] == "invalid_power"]), 1)
                self.assertFalse(startup.power.switch_health.can_restart(30))
                await bridge.close()

    async def test_missing_settings_fault_matrix_after_matching_pending_on(self):
        from homeassistant.helpers.storage import write_utf8_file_atomic
        for fail_at in range(1, 6):
            with self.subTest(fail_at=fail_at):
                self.entry_id = f"missing_settings_priority_{fail_at}"
                self.switch_id = "switch.flexa"
                journals, startup, bus, switch, repair = await self.missing_repair_fixture(
                    ("checkpoint", "restoration"))
                preview = await repair.preview(mode=4)
                original = (await startup.incidents.snapshot())["active"]
                # The pending marker represents an existing electrical obligation,
                # not a new OFF authorization. Inject it only in the test store.
                await startup.journal.store.async_save(
                    {"pending": True, "switch_id": self.switch_id})
                startup, bus, switch = self.strict_startup()
                switch.enabled = False
                with self.assertRaises(StorageError):
                    await startup.run()
                self.assertEqual(switch.calls, [True])
                self.assertFalse(await startup.journal.pending())
                bridge = self.native_settings_bridge(startup, switch)
                bridge.publish("settings_damage")
                flow = await self.make_native_flow(bridge)
                await flow.async_step_init()
                await flow.async_step_zone({"source": "4"})
                await flow.async_step_custom({"target": 22.0, "enabled": False, "night": True})
                writes = []
                def fail_transition(path, *args, **kwargs):
                    if str(path).endswith((".incidents", ".checkpoint", ".restoration")):
                        writes.append(Path(path).suffix)
                        if len(writes) == fail_at:
                            raise WriteError("Injected settings reconstruction failure")
                    return write_utf8_file_atomic(path, *args, **kwargs)
                with patch("homeassistant.helpers.storage.write_utf8_file_atomic",
                           side_effect=fail_transition):
                    self.assertEqual((await flow.async_step_confirm({"confirmed": True}))["type"],
                                     "abort")
                self.assertEqual(writes, [".incidents", ".incidents", ".checkpoint",
                                          ".restoration", ".incidents"][:fail_at])
                paused = await startup.incidents.snapshot()
                self.assertEqual(paused["active"], original)
                self.assertEqual(preview.incident_id in paused["repairs"], fail_at > 2)
                self.assertEqual(bus.words[259], 230 if fail_at <= 2 else 220)
                self.assertEqual(switch.calls, [True])
                self.assertTrue(startup.manager.suspended)
                physical_words = dict(bus.words)
                await bridge.close()
                startup, bus, switch = self.strict_startup()
                bus.words.update(physical_words)
                if fail_at <= 4:
                    with self.assertRaises(StorageError):
                        await startup.run()
                else:
                    self.assertEqual(await startup.run(), "incident")
                bridge = self.native_settings_bridge(startup, switch)
                bridge.publish("settings_damage")
                flow = await self.make_native_flow(bridge)
                form = await flow.async_step_init()
                if fail_at <= 2:
                    self.assertEqual(form["step_id"], "zone")
                    await flow.async_step_zone({"source": "4"})
                    await flow.async_step_custom({"target": 22.0, "enabled": False, "night": True})
                    result = await flow.async_step_confirm({"confirmed": True})
                else:
                    self.assertEqual(form["step_id"], "resume")
                    result = await flow.async_step_resume({"confirmed": True})
                self.assertEqual(result["type"], "create_entry")
                self.assertEqual(bridge.status, "normal")
                self.assertEqual(bus.words[259], 220)
                self.assertEqual(switch.calls, [])
                self.assertFalse(startup.manager.suspended)
                final = await startup.incidents.snapshot()
                self.assertIsNone(final["active"])
                self.assertEqual(final["archives"], [original])
                self.assertIn(preview.incident_id, final["repairs"])
                self.assertFalse(await startup.journal.pending())
                await bridge.close()

    async def test_global_diagnosis_independent_mixed_faults_and_exact_evidence(self):
        journals = await self.provision_inventory()
        await journals.power.mark_pending(True)
        checkpoint = await self.seed_checkpoint("minimum")
        await journals.legacy.save([asdict(z) for z in self.settings])
        await asyncio.to_thread(journals.incidents.storage.path.unlink)
        bad = b'\xff{"phase":'
        manifest = self.inventory(self.hass)._store("inventory").path
        await asyncio.to_thread(manifest.write_bytes, bad)
        # Keep a valid foreign envelope at the restoration path.
        foreign = json.dumps({"version": 99, "key": journals.legacy.store.key,
                              "data": {"settings": None}}).encode()
        await asyncio.to_thread(journals.legacy.store.path.write_bytes, foreign)
        startup, bus, switch = self.strict_startup()
        startup.manager.suspend(reason="startup")
        inspector = GlobalRecoveryInspector(startup)
        before = {name: await asyncio.to_thread(store.path.read_bytes)
                  for name, store in inspector.stores.items() if store.path.exists()}
        diagnosis = await inspector.inspect()
        records = {j.name: j for j in diagnosis.journals}
        self.assertEqual({name: j.status for name, j in records.items()},
            {"inventory": "malformed", "power": "readable", "checkpoint": "readable",
             "restoration": "incompatible", "incidents": "missing"})
        self.assertTrue(diagnosis.matching_pending_on)
        self.assertEqual(records["checkpoint"].detail, "settings_present")
        self.assertEqual(records["inventory"].raw, bad)
        self.assertEqual(records["restoration"].raw, foreign)
        self.assertEqual(records["power"].raw, before["power"])
        self.assertEqual(records["checkpoint"].raw, before["checkpoint"])
        self.assertIsNone(records["incidents"].raw)
        self.assertIsNotNone(diagnosis.token)
        self.assertEqual((await inspector.inspect()).token, diagnosis.token)
        after = {name: await asyncio.to_thread(store.path.read_bytes)
                 for name, store in inspector.stores.items() if store.path.exists()}
        self.assertEqual(before, after)
        await asyncio.to_thread(manifest.write_bytes, b'{')
        self.assertNotEqual((await inspector.inspect()).token, diagnosis.token)
        self.assertEqual(switch.calls, [])
        self.assertEqual(bus.words[259], 230)
        self.assertTrue(startup.manager.suspended)

    async def test_global_diagnosis_total_loss_and_unreadable_or_oversized_file(self):
        startup, bus, switch = self.strict_startup()
        startup.manager.suspend(reason="startup")
        inspector = GlobalRecoveryInspector(startup)
        diagnosis = await inspector.inspect()
        self.assertEqual([j.status for j in diagnosis.journals], ["missing"] * 5)
        self.assertIsNone(diagnosis.matching_pending_on)
        self.assertIsNotNone(diagnosis.token)
        self.assertFalse((self.directory / ".storage").exists())
        path = inspector.stores["power"].path
        await asyncio.to_thread(path.mkdir, parents=True)
        unreadable = await inspector.inspect()
        self.assertEqual(unreadable.journals[1].status, "inaccessible")
        self.assertIsNone(unreadable.token)
        await asyncio.to_thread(path.rmdir)
        await asyncio.to_thread(path.write_bytes, b'x' * (MAX_DIAGNOSTIC_BYTES + 1))
        oversized = await inspector.inspect()
        self.assertEqual(oversized.journals[1].status, "oversized")
        self.assertIsNone(oversized.token)
        self.assertIsNone(oversized.matching_pending_on)
        self.assertEqual(path.stat().st_size, MAX_DIAGNOSTIC_BYTES + 1)
        self.assertEqual(switch.calls, [])
        self.assertEqual(bus.words[259], 230)

    async def test_global_diagnosis_identity_and_payload_validation(self):
        journals = await self.provision_inventory()
        await journals.power.mark_pending(True)
        await self.seed_checkpoint("minimum")
        await journals.legacy.save([asdict(z) for z in self.settings])
        self.switch_id = "switch.replacement"
        startup, bus, switch = self.strict_startup()
        startup.manager.suspend(reason="startup")
        inspector = GlobalRecoveryInspector(startup)
        diagnosis = await inspector.inspect()
        records = {j.name: j for j in diagnosis.journals}
        self.assertEqual(records["power"].detail, "different_switch_pending")
        self.assertFalse(diagnosis.matching_pending_on)
        self.assertEqual(records["checkpoint"].detail, "historical_switch")
        self.assertEqual(records["restoration"].detail, "settings_present")
        self.assertEqual(records["incidents"].detail, "no_active_incident")
        await journals.incidents.storage.async_save({"version": 1,
            "controller_id": "foreign", "active": None, "archives": []})
        await journals.legacy.save([{"zone": 1, "minimum": 180, "maximum": 300,
                                    "target": 310, "state": 1}])
        await journals.power.store.async_save({"pending": "yes", "switch_id": "switch.flexa"})
        diagnosis = await inspector.inspect()
        records = {j.name: j for j in diagnosis.journals}
        self.assertEqual(records["incidents"].detail, "foreign_controller")
        self.assertEqual(records["incidents"].status, "incompatible")
        self.assertEqual(records["restoration"].status, "invalid_payload")
        self.assertEqual(records["power"].status, "invalid_payload")
        self.assertIsNone(diagnosis.matching_pending_on)
        self.assertEqual(switch.calls, [])

    async def test_global_diagnosis_all_pairs_missing_or_malformed(self):
        from itertools import combinations, product
        names = ("inventory", *JOURNALS)
        await self.provision_inventory()
        startup, bus, switch = self.strict_startup()
        startup.manager.suspend(reason="startup")
        inspector = GlobalRecoveryInspector(startup)
        originals = {name: await asyncio.to_thread(store.path.read_bytes)
                     for name, store in inspector.stores.items()}
        for left, right in combinations(names, 2):
            for faults in product(("missing", "malformed"), repeat=2):
                with self.subTest(left=left, right=right, faults=faults):
                    expected = dict.fromkeys(names, "readable")
                    for name, fault in zip((left, right), faults):
                        path = inspector.stores[name].path
                        if fault == "missing":
                            await asyncio.to_thread(path.unlink)
                        else:
                            await asyncio.to_thread(path.write_bytes, b'{')
                        expected[name] = fault
                    try:
                        diagnosis = await inspector.inspect()
                        self.assertEqual({j.name: j.status for j in diagnosis.journals}, expected)
                        self.assertIsNotNone(diagnosis.token)
                    finally:
                        for name in (left, right):
                            await asyncio.to_thread(inspector.stores[name].path.write_bytes,
                                                    originals[name])
        self.assertEqual(switch.calls, [])
        self.assertEqual(bus.words[259], 230)
        self.assertTrue(startup.manager.suspended)

    async def test_global_archive_total_loss_is_independent_and_survives_restart(self):
        startup, bus, switch = self.strict_startup()
        startup.manager.suspend(reason="startup")
        archive = GlobalRecoveryRecord(startup)
        diagnosis = await archive.inspector.inspect()
        with self.assertRaises(RepairError):
            await archive.archive(diagnosis.token)
        self.assertFalse(archive.store.path.exists())
        record = await archive.archive(diagnosis.token, confirmed=True)
        self.assertEqual(record["phase"], "archived")
        self.assertEqual([j["status"] for j in record["evidence"]], ["missing"] * 5)
        self.assertTrue(all(j["bytes"] is None for j in record["evidence"]))
        self.assertEqual([p.name for p in archive.store.path.parent.iterdir()],
                         [archive.store.path.name])
        startup, bus, switch = self.strict_startup()
        self.assertEqual(await startup.run(), "global_recovery")
        self.assertEqual(await GlobalRecoveryRecord(startup).load(), record)
        with self.assertRaises(StorageError):
            await startup.inventory.provision_new(switch_id=self.switch_id,
                                                   confirmed_new=True)
        self.assertTrue(startup.manager.suspended)
        self.assertEqual(switch.calls, [])
        self.assertEqual(bus.words[259], 230)

    async def test_global_archive_exact_bytes_stale_and_duplicate_refused(self):
        journals = await self.provision_inventory()
        await self.seed_checkpoint("minimum")
        raw = b'\xff{"repairs":'
        await asyncio.to_thread(journals.incidents.storage.path.write_bytes, raw)
        await asyncio.to_thread(journals.legacy.store.path.unlink)
        startup, bus, switch = self.strict_startup()
        startup.manager.suspend(reason="startup")
        archive = GlobalRecoveryRecord(startup)
        old = await archive.inspector.inspect()
        await asyncio.to_thread(journals.incidents.storage.path.write_bytes, b'{')
        with self.assertRaises(RepairError):
            await archive.archive(old.token, confirmed=True)
        self.assertFalse(archive.store.path.exists())
        await asyncio.to_thread(journals.incidents.storage.path.write_bytes, raw)
        current = await archive.inspector.inspect()
        record = await archive.archive(current.token, confirmed=True)
        for observation, evidence in zip(current.journals, record["evidence"]):
            self.assertEqual(evidence["digest"], observation.digest)
            self.assertEqual(None if evidence["bytes"] is None else
                base64.b64decode(evidence["bytes"]), observation.raw)
        with self.assertRaises(RepairError):
            await archive.archive(current.token, confirmed=True)
        self.assertEqual(await archive.load(), record)
        self.assertEqual(await asyncio.to_thread(journals.incidents.storage.path.read_bytes), raw)
        self.assertFalse(journals.legacy.store.path.exists())
        self.assertEqual(switch.calls, [])
        self.assertEqual(bus.words[259], 230)

    async def test_global_archive_failed_write_and_concurrent_confirmation(self):
        from homeassistant.helpers.storage import write_utf8_file_atomic
        journals = await self.provision_inventory()
        await asyncio.to_thread(journals.incidents.storage.path.unlink)
        startup, bus, switch = self.strict_startup()
        startup.manager.suspend(reason="startup")
        archive = GlobalRecoveryRecord(startup)
        diagnosis = await archive.inspector.inspect()
        def fail_archive(path, *args, **kwargs):
            if str(path).endswith(".global_recovery"):
                raise WriteError("Cannot persist global archive")
            return write_utf8_file_atomic(path, *args, **kwargs)
        with patch("homeassistant.helpers.storage.write_utf8_file_atomic",
                   side_effect=fail_archive):
            with self.assertRaises(StorageError):
                await archive.archive(diagnosis.token, confirmed=True)
        self.assertIsNone(await archive.load())
        results = await asyncio.gather(
            archive.archive(diagnosis.token, confirmed=True),
            GlobalRecoveryRecord(startup).archive(diagnosis.token, confirmed=True),
            return_exceptions=True)
        self.assertEqual(sum(isinstance(r, dict) for r in results), 1)
        self.assertEqual(sum(isinstance(r, RepairError) for r in results), 1)
        self.assertFalse(journals.incidents.storage.path.exists())
        self.assertTrue(startup.manager.suspended)
        self.assertEqual(switch.calls, [])

    async def test_global_archive_blocks_narrow_repairs_even_after_peers_reappear(self):
        journals = await self.provision_inventory()
        checkpoint = await self.seed_checkpoint("minimum")
        await journals.legacy.save([asdict(z) for z in self.settings])
        path = journals.incidents.storage.path
        original = await asyncio.to_thread(path.read_bytes)
        await asyncio.to_thread(path.unlink)
        startup, bus, switch = self.strict_startup()
        startup.manager.suspend(reason="startup")
        archive = GlobalRecoveryRecord(startup)
        diagnosis = await archive.inspector.inspect()
        await archive.archive(diagnosis.token, confirmed=True)
        await asyncio.to_thread(path.write_bytes, original)
        startup, bus, switch = self.strict_startup()
        self.assertEqual(await startup.run(), "global_recovery")
        async def verify():
            return True
        with self.assertRaises(StorageError):
            await ConflictingSettingsRepair(startup, (1,), verify).preview(mode=4)
        with self.assertRaises(StorageError):
            await InventoryRepair(startup).preview()
        self.assertEqual(await startup.checkpoints.raw_checkpoint(), checkpoint.export())
        self.assertTrue(startup.manager.suspended)
        self.assertEqual(bus.words[259], 230)
        self.assertEqual(switch.calls, [])

    async def test_global_archive_keeps_matching_on_priority_and_rejects_tampering(self):
        journals = await self.provision_inventory()
        await journals.power.mark_pending(True)
        await asyncio.to_thread(journals.incidents.storage.path.unlink)
        startup, bus, switch = self.strict_startup()
        startup.manager.suspend(reason="startup")
        archive = GlobalRecoveryRecord(startup)
        record = await archive.archive((await archive.inspector.inspect()).token,
                                       confirmed=True)
        startup, bus, switch = self.strict_startup()
        switch.enabled = False
        self.assertEqual(await startup.run(), "global_recovery")
        self.assertEqual(switch.calls, [True])
        self.assertFalse(await startup.journal.pending())
        archive = GlobalRecoveryRecord(startup)
        self.assertEqual(await archive.load(), record)
        altered = await archive.load()
        altered["evidence"][1]["bytes"] = base64.b64encode(b"altered").decode()
        await archive.store.async_save(altered)
        with self.assertRaises(StorageError):
            await archive.load()
        self.assertEqual(await startup.retry(), "global_recovery")
        self.assertTrue(startup.manager.suspended)
        self.assertEqual(switch.calls, [True])
        self.assertEqual(bus.words[259], 230)

    async def global_power_fixture(self, *, pending=False):
        journals = await self.provision_inventory()
        if pending:
            await journals.power.mark_pending(True)
        else:
            await asyncio.to_thread(journals.power.store.path.unlink)
        await asyncio.to_thread(journals.incidents.storage.path.unlink)
        await asyncio.to_thread(journals.legacy.store.path.write_bytes, b'{')
        startup, bus, switch = self.strict_startup()
        switch.entity_id = self.switch_id
        startup.manager.suspend(reason="startup")
        archive = GlobalRecoveryRecord(startup)
        original = await archive.archive((await archive.inspector.inspect()).token,
                                         confirmed=True)
        async def verify(owner):
            return owner is startup.manager.repair_owner
        return startup, bus, switch, original, GlobalPowerRepair(startup, verify)

    async def test_global_manual_power_confirmation_independent_of_damaged_peers(self):
        startup, bus, switch, original, repair = await self.global_power_fixture()
        switch.enabled = False
        self.assertFalse((await repair.preview()).ready)
        switch.enabled = True
        preview = await repair.preview()
        self.assertTrue(preview.ready)
        self.assertEqual(preview.mode, 4)
        self.assertEqual(preview.power_detail, "file_absent")
        with self.assertRaises(RepairError):
            await repair.confirm(preview)
        self.assertEqual(await repair.record.load(), original)
        self.assertEqual(await repair.confirm(preview, confirmed=True), "global_recovery")
        result = await repair.record.load()
        self.assertEqual(result["phase"], "power_confirmed")
        self.assertEqual(result["evidence"], original["evidence"])
        self.assertEqual(result["power_confirmation"],
                         {"switch_id": self.switch_id, "state": "on", "present_zones": [1],
                          "mode": 4, "power_digest": None})
        self.assertFalse(startup.journal.store.path.exists())
        self.assertFalse(startup.incidents.storage.path.exists())
        self.assertEqual(await asyncio.to_thread(startup.legacy.store.path.read_bytes), b'{')
        self.assertEqual(switch.calls, [])
        self.assertEqual(bus.words[259], 230)
        self.assertTrue(startup.manager.suspended)
        startup, bus, switch = self.strict_startup()
        self.assertEqual(await startup.run(), "global_recovery")
        self.assertEqual(await GlobalRecoveryRecord(startup).load(), result)

    async def test_global_power_confirmation_refuses_stale_live_and_changed_evidence(self):
        startup, bus, switch, original, repair = await self.global_power_fixture()
        preview = await repair.preview()
        switch.entity_id = "switch.other"
        self.assertFalse((await repair.preview()).ready)
        with self.assertRaises(RepairError):
            await repair.confirm(preview, confirmed=True)
        switch.entity_id = self.switch_id
        bus.words[9] = 0
        self.assertFalse((await repair.preview()).ready)
        bus.words[9] = 1
        bus.words[0] = 1
        with self.assertRaises(RepairError):
            await repair.confirm(preview, confirmed=True)
        bus.words[0] = 4
        await startup.journal.store.create_missing(
            {"pending": False, "switch_id": self.switch_id})
        with self.assertRaises(RepairError):
            await repair.confirm(preview, confirmed=True)
        self.assertEqual(await repair.record.load(), original)
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)

    async def test_global_pending_on_must_finish_before_manual_confirmation(self):
        startup, bus, switch, original, repair = await self.global_power_fixture(pending=True)
        switch.enabled = False
        preview = await repair.preview()
        self.assertTrue(preview.pending_on)
        self.assertFalse(preview.ready)
        with self.assertRaises(RepairError):
            await repair.confirm(preview, confirmed=True)
        self.assertEqual(switch.calls, [])
        self.assertEqual(await startup.retry(), "global_recovery")
        self.assertEqual(switch.calls, [True])
        self.assertFalse(await startup.journal.pending())
        preview = await repair.preview()
        self.assertTrue(preview.ready)
        self.assertEqual(preview.power_detail, "clear")
        await repair.confirm(preview, confirmed=True)
        result = await repair.record.load()
        self.assertEqual(result["evidence"], original["evidence"])
        self.assertEqual(result["power_confirmation"]["power_digest"], preview.power_digest)
        self.assertEqual(switch.calls, [True])
        self.assertTrue(startup.manager.suspended)

    async def test_global_power_confirmation_without_switch_in_stopped_mode(self):
        self.switch_id = None
        hass = self.new_hass()
        inventory = self.inventory(hass)
        journals = inventory.open_journals(switch_id=None, zones=(1,))
        bus = Bus()
        bus.words[0] = 0
        startup = DurableStartup(CommandManager(bus), None, journals.power, None,
                                 journals.checkpoints, journals.legacy,
                                 journals.incidents, inventory=inventory)
        startup.manager.suspend(reason="startup")
        archive = GlobalRecoveryRecord(startup)
        await archive.archive((await archive.inspector.inspect()).token, confirmed=True)
        async def verify(owner):
            return owner is startup.manager.repair_owner
        repair = GlobalPowerRepair(startup, verify)
        preview = await repair.preview()
        self.assertTrue(preview.ready)
        self.assertEqual(preview.state, "manual")
        self.assertEqual(preview.mode, 0)
        await repair.confirm(preview, confirmed=True)
        self.assertEqual((await archive.load())["power_confirmation"]["mode"], 0)
        self.assertEqual(bus.words[0], 0)
        self.assertTrue(startup.manager.suspended)
        self.assertFalse(journals.power.store.path.exists())

    async def test_global_power_confirmation_failed_save_and_concurrent_retry(self):
        from homeassistant.helpers.storage import write_utf8_file_atomic
        startup, bus, switch, original, repair = await self.global_power_fixture()
        preview = await repair.preview()
        def fail_save(path, *args, **kwargs):
            if str(path).endswith(".global_recovery"):
                raise WriteError("Cannot persist electrical confirmation")
            return write_utf8_file_atomic(path, *args, **kwargs)
        with patch("homeassistant.helpers.storage.write_utf8_file_atomic",
                   side_effect=fail_save):
            with self.assertRaises(StorageError):
                await repair.confirm(preview, confirmed=True)
        self.assertEqual(await repair.record.load(), original)
        results = await asyncio.gather(
            repair.confirm(preview, confirmed=True),
            repair.confirm(preview, confirmed=True), return_exceptions=True)
        self.assertEqual(results.count("global_recovery"), 1)
        self.assertEqual(sum(isinstance(r, RepairError) for r in results), 1)
        self.assertEqual((await repair.record.load())["phase"], "power_confirmed")
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)

    async def test_global_power_confirmation_after_switch_identity_change_is_manual(self):
        journals = await self.provision_inventory()
        await journals.power.mark_pending(True)
        await asyncio.to_thread(journals.incidents.storage.path.unlink)
        self.switch_id = "switch.replacement"
        startup, bus, switch = self.strict_startup()
        switch.entity_id = self.switch_id
        startup.manager.suspend(reason="startup")
        archive = GlobalRecoveryRecord(startup)
        original = await archive.archive((await archive.inspector.inspect()).token, confirmed=True)
        async def verify(owner):
            return owner is startup.manager.repair_owner
        repair = GlobalPowerRepair(startup, verify)
        preview = await repair.preview()
        self.assertEqual(preview.power_detail, "different_switch_pending")
        self.assertTrue(preview.ready)
        await repair.confirm(preview, confirmed=True)
        self.assertEqual(await startup.journal.raw_marker(),
                         {"pending": True, "switch_id": "switch.flexa"})
        result = await archive.load()
        self.assertEqual(result["evidence"], original["evidence"])
        self.assertEqual(result["power_confirmation"]["switch_id"], self.switch_id)
        self.assertEqual(switch.calls, [])
        self.assertEqual(await startup.retry(), "global_recovery")
        self.assertTrue(startup.manager.suspended)

    async def global_reconstruction_fixture(self):
        startup, bus, switch = self.strict_startup()
        switch.entity_id = self.switch_id
        startup.manager.suspend(reason="startup")
        archive = GlobalRecoveryRecord(startup)
        original = await archive.archive((await archive.inspector.inspect()).token,
                                         confirmed=True)
        async def verify(owner):
            return owner is startup.manager.repair_owner
        power = GlobalPowerRepair(startup, verify)
        await power.confirm(await power.preview(), confirmed=True)
        return startup, bus, switch, original, GlobalJournalReconstruction(startup, verify)

    async def test_global_reconstruction_total_loss_creates_provisional_journals(self):
        startup, bus, switch, original, repair = await self.global_reconstruction_fixture()
        preview = await repair.preview()
        self.assertEqual(preview.actions, tuple((name, "write")
                         for name in ("inventory", *JOURNALS)))
        with self.assertRaises(RepairError):
            await repair.reconstruct(preview)
        self.assertEqual(await repair.reconstruct(preview, confirmed=True), "global_recovery")
        result = await repair.record.load()
        self.assertEqual(result["phase"], "reconstructed")
        self.assertEqual(result["evidence"], original["evidence"])
        self.assertEqual((await self.disk_data("inventory"))["global_recovery_id"],
                         original["recovery_id"])
        self.assertEqual(await startup.journal.raw_marker(),
                         {"pending": False, "switch_id": self.switch_id, "incoherent": True})
        self.assertIsNone(await startup.checkpoints.raw_checkpoint())
        self.assertIsNone(await startup.legacy.load())
        self.assertTrue(await startup.incidents.history_review_required())
        self.assertTrue(startup.manager.suspended)
        self.assertEqual(switch.calls, [])
        self.assertEqual(bus.words[259], 230)
        startup, bus, switch = self.strict_startup()
        self.assertEqual(await startup.run(), "global_recovery")
        # Even loss of the independent record cannot make the provisional
        # manifest ready or permit automatic settings replay.
        await asyncio.to_thread(GlobalRecoveryRecord(startup).store.path.unlink)
        with self.assertRaises(StorageError):
            await startup.retry()
        self.assertTrue(startup.manager.suspended)
        self.assertEqual(switch.calls, [])

    async def test_global_reconstruction_preserves_surviving_approval_and_checkpoint(self):
        startup, original = await self.approved_settings_before_electrical_failure()
        checkpoint_path = startup.checkpoints.store.path
        incident_path = startup.incidents.storage.path
        checkpoint_bytes = await asyncio.to_thread(checkpoint_path.read_bytes)
        incident_bytes = await asyncio.to_thread(incident_path.read_bytes)
        await asyncio.to_thread(startup.journal.store.path.write_bytes, b'{')
        await asyncio.to_thread(startup.legacy.store.path.unlink)
        startup, bus, switch = self.strict_startup()
        switch.entity_id = self.switch_id
        startup.manager.suspend(reason="startup")
        archive = GlobalRecoveryRecord(startup)
        await archive.archive((await archive.inspector.inspect()).token, confirmed=True)
        async def verify(owner):
            return owner is startup.manager.repair_owner
        power = GlobalPowerRepair(startup, verify)
        await power.confirm(await power.preview(), confirmed=True)
        repair = GlobalJournalReconstruction(startup, verify)
        preview = await repair.preview()
        self.assertEqual(dict(preview.actions)["checkpoint"], "preserve")
        self.assertEqual(dict(preview.actions)["incidents"], "preserve")
        await repair.reconstruct(preview, confirmed=True)
        self.assertEqual(await asyncio.to_thread(checkpoint_path.read_bytes), checkpoint_bytes)
        self.assertEqual(await asyncio.to_thread(incident_path.read_bytes), incident_bytes)
        self.assertEqual(await startup.incidents.snapshot(), original)
        self.assertEqual(switch.calls, [])
        self.assertEqual(bus.words[259], 230)

    async def test_global_reconstruction_refuses_unsupported_and_stale_peer(self):
        startup, bus, switch, original, repair = await self.global_reconstruction_fixture()
        preview = await repair.preview()
        await startup.checkpoints.store.create_missing({"checkpoint": None})
        with self.assertRaises(RepairError):
            await repair.reconstruct(preview, confirmed=True)
        self.assertEqual((await repair.record.load())["phase"], "power_confirmed")
        self.assertFalse(startup.journal.store.path.exists())
        self.assertFalse(repair.record.inspector.stores["inventory"].path.exists())
        await asyncio.to_thread(startup.checkpoints.store.path.unlink)
        preview = await repair.preview()
        switch.enabled = False
        with self.assertRaises(RepairError):
            await repair.reconstruct(preview, confirmed=True)
        self.assertEqual((await repair.record.load())["phase"], "power_confirmed")
        self.assertEqual(switch.calls, [])

    async def test_global_reconstruction_foreign_journal_refused_before_any_write(self):
        journals = await self.provision_inventory()
        await journals.incidents.storage.async_save({"version": 99,
            "controller_id": self.controller_id, "active": None, "archives": []})
        await asyncio.to_thread(journals.power.store.path.unlink)
        startup, bus, switch = self.strict_startup()
        switch.entity_id = self.switch_id
        startup.manager.suspend(reason="startup")
        archive = GlobalRecoveryRecord(startup)
        await archive.archive((await archive.inspector.inspect()).token, confirmed=True)
        async def verify(owner):
            return owner is startup.manager.repair_owner
        power = GlobalPowerRepair(startup, verify)
        await power.confirm(await power.preview(), confirmed=True)
        repair = GlobalJournalReconstruction(startup, verify)
        with self.assertRaises(RepairError):
            await repair.preview()
        self.assertEqual((await archive.load())["phase"], "power_confirmed")
        self.assertFalse(startup.journal.store.path.exists())
        self.assertEqual((await self.disk_data("incidents"))["version"], 99)
        self.assertEqual(switch.calls, [])

    async def test_global_reconstruction_fault_matrix_resumes_each_atomic_write(self):
        from homeassistant.helpers.storage import write_utf8_file_atomic
        expected = [".global_recovery", ".inventory", ".power", ".checkpoint",
                    ".restoration", ".incidents", ".global_recovery"]
        for fail_at in range(1, 8):
            with self.subTest(fail_at=fail_at):
                self.entry_id = f"global_rebuild_fault_{fail_at}"
                startup, bus, switch, original, repair = await self.global_reconstruction_fixture()
                preview = await repair.preview()
                writes = []
                def fail_transition(path, *args, **kwargs):
                    writes.append(Path(path).suffix)
                    if len(writes) == fail_at:
                        raise WriteError("Injected reconstruction failure")
                    return write_utf8_file_atomic(path, *args, **kwargs)
                with patch("homeassistant.helpers.storage.write_utf8_file_atomic",
                           side_effect=fail_transition):
                    with self.assertRaises(StorageError):
                        await repair.reconstruct(preview, confirmed=True)
                self.assertEqual(writes, expected[:fail_at])
                paused = await repair.record.load()
                self.assertEqual(paused["evidence"], original["evidence"])
                self.assertEqual(paused["phase"],
                                 "power_confirmed" if fail_at == 1 else "reconstructing")
                self.assertTrue(startup.manager.suspended)
                self.assertEqual(switch.calls, [])
                startup, bus, switch = self.strict_startup()
                switch.entity_id = self.switch_id
                self.assertEqual(await startup.run(), "global_recovery")
                async def verify(owner):
                    return owner is startup.manager.repair_owner
                repair = GlobalJournalReconstruction(startup, verify)
                preview = await repair.preview()
                await repair.reconstruct(preview, confirmed=True)
                result = await repair.record.load()
                self.assertEqual(result["phase"], "reconstructed")
                self.assertEqual(result["evidence"], original["evidence"])
                self.assertTrue(await startup.incidents.history_review_required())
                self.assertEqual((await self.disk_data("inventory"))["global_recovery_id"],
                                 original["recovery_id"])
                self.assertEqual(switch.calls, [])
                self.assertEqual(bus.words[259], 230)
                self.assertTrue(startup.manager.suspended)

    async def global_settings_fixture(self, *, saved_approval=False):
        if saved_approval:
            startup, original = await self.approved_settings_before_electrical_failure()
            await asyncio.to_thread(startup.journal.store.path.unlink)
            await asyncio.to_thread(startup.legacy.store.path.unlink)
        startup, bus, switch, original, reconstruction = await self.global_reconstruction_fixture()
        await reconstruction.reconstruct(await reconstruction.preview(), confirmed=True)
        async def verify(owner):
            return owner is startup.manager.repair_owner
        return startup, bus, switch, original, GlobalSettingsReview(startup, verify)

    async def test_global_settings_review_total_loss_requires_explicit_complete_approval(self):
        startup, bus, switch, original, review = await self.global_settings_fixture()
        before = await review.record.load()
        preview = await review.preview()
        self.assertEqual([c.source for c in preview.candidates], ["live"])
        self.assertTrue(preview.history_review)
        self.assertIsNone(preview.previous)
        with self.assertRaises(RepairError):
            await review.approve(preview, source="live")
        with self.assertRaises(RepairError):
            await review.approve(preview, source="custom", settings=(), confirmed=True)
        self.assertEqual(await review.record.load(), before)
        self.assertEqual(await review.approve(preview, source="custom",
            settings=self.settings, confirmed=True), "global_recovery")
        result = await review.record.load()
        self.assertEqual(result["phase"], "settings_approved")
        self.assertEqual(result["settings_approval"]["settings"], [asdict(z) for z in self.settings])
        self.assertEqual(result["evidence"], original["evidence"])
        self.assertEqual(bus.words[259], 230)
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)
        startup, bus, switch = self.strict_startup()
        self.assertEqual(await startup.run(), "global_recovery")
        self.assertEqual(await GlobalRecoveryRecord(startup).load(), result)

    async def test_global_settings_review_prefers_compatible_saved_approval(self):
        startup, bus, switch, original, review = await self.global_settings_fixture(saved_approval=True)
        peers = await startup.incidents.snapshot()
        preview = await review.preview()
        self.assertEqual(preview.preferred.source, "saved_approval")
        self.assertEqual(preview.previous.settings, self.settings)
        self.assertIn("incident_restoration", [c.source for c in preview.candidates])
        with self.assertRaises(RepairError):
            await review.approve(preview, source="live", confirmed=True)
        await review.approve(preview, source="saved_approval", confirmed=True)
        result = await review.record.load()
        self.assertEqual(result["settings_approval"]["previous_incident"], peers["active"]["incident_id"])
        self.assertFalse(result["settings_approval"]["reapproved"])
        self.assertEqual(await startup.incidents.snapshot(), peers)
        self.assertEqual(result["evidence"], original["evidence"])
        self.assertEqual(bus.words[259], 230)
        self.assertEqual(switch.calls, [])

    async def test_global_settings_review_incompatible_approval_requires_replacement(self):
        startup, bus, switch, original, review = await self.global_settings_fixture(saved_approval=True)
        peers = await startup.incidents.snapshot()
        bus.words[0] = 1
        preview = await review.preview()
        self.assertIsNotNone(preview.previous)
        self.assertFalse(preview.previous.compatible)
        self.assertIsNone(preview.preferred)
        with self.assertRaises(RepairError):
            await review.approve(preview, source="saved_approval", confirmed=True,
                                 replace_previous=True)
        with self.assertRaises(RepairError):
            await review.approve(preview, source="live", confirmed=True)
        await review.approve(preview, source="live", confirmed=True, replace_previous=True)
        result = await review.record.load()
        self.assertTrue(result["settings_approval"]["reapproved"])
        self.assertEqual(result["settings_approval"]["mode"], 1)
        self.assertEqual(await startup.incidents.snapshot(), peers)
        self.assertEqual(result["evidence"], original["evidence"])
        self.assertEqual(bus.words[0], 1)
        self.assertEqual(switch.calls, [])

    async def test_global_settings_review_stale_live_and_peer_refused(self):
        startup, bus, switch, original, review = await self.global_settings_fixture()
        preview = await review.preview()
        bus.words[259] = 231
        with self.assertRaises(RepairError):
            await review.approve(preview, source="live", confirmed=True)
        bus.words[259] = 230
        bus.words[0] = 0
        with self.assertRaises(RepairError):
            await review.preview()
        self.assertEqual(bus.words[0], 0)
        bus.words[0] = 4
        preview = await review.preview()
        await startup.legacy.save([asdict(z) for z in self.settings])
        with self.assertRaises(RepairError):
            await review.approve(preview, source="live", confirmed=True)
        self.assertEqual((await review.record.load())["phase"], "reconstructed")
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)

    async def test_global_settings_review_failed_save_and_concurrent_confirmation(self):
        from homeassistant.helpers.storage import write_utf8_file_atomic
        startup, bus, switch, original, review = await self.global_settings_fixture()
        preview = await review.preview()
        before = await review.record.load()
        def fail_save(path, *args, **kwargs):
            if str(path).endswith(".global_recovery"):
                raise WriteError("Cannot persist global settings approval")
            return write_utf8_file_atomic(path, *args, **kwargs)
        with patch("homeassistant.helpers.storage.write_utf8_file_atomic",
                   side_effect=fail_save):
            with self.assertRaises(StorageError):
                await review.approve(preview, source="live", confirmed=True)
        self.assertEqual(await review.record.load(), before)
        results = await asyncio.gather(
            review.approve(preview, source="live", confirmed=True),
            review.approve(preview, source="custom", settings=self.settings, confirmed=True),
            return_exceptions=True)
        self.assertEqual(results.count("global_recovery"), 1)
        self.assertEqual(sum(isinstance(r, RepairError) for r in results), 1)
        self.assertEqual((await review.record.load())["phase"], "settings_approved")
        self.assertEqual(bus.words[259], 230)
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)

    async def global_restoration_fixture(self, *, saved_approval=False):
        startup, bus, switch, original, review = await self.global_settings_fixture(
            saved_approval=saved_approval)
        preview = await review.preview()
        if saved_approval:
            await review.approve(preview, source="saved_approval", confirmed=True)
        else:
            await review.approve(preview, source="custom", settings=self.settings, confirmed=True)
        async def verify(owner):
            return owner is startup.manager.repair_owner
        return startup, bus, switch, original, GlobalSettingsRestoration(startup, verify)

    async def test_global_restoration_verifies_approval_without_retiring_peers(self):
        startup, bus, switch, original, restore = await self.global_restoration_fixture(
            saved_approval=True)
        peers = {name: await asyncio.to_thread(store.path.read_bytes)
                 for name, store in restore.record.inspector.stores.items()}
        before = await restore.record.load()
        preview = await restore.preview()
        self.assertEqual(preview.approved, self.settings)
        self.assertEqual(bus.words[259], 230)
        with self.assertRaises(RepairError):
            await restore.restore(preview)
        self.assertEqual(await restore.record.load(), before)
        self.assertEqual(await restore.restore(preview, confirmed=True), "global_recovery")
        result = await restore.record.load()
        self.assertEqual(result["phase"], "settings_verified")
        self.assertEqual(result["settings_approval"], before["settings_approval"])
        self.assertEqual(result["evidence"], original["evidence"])
        self.assertEqual(bus.words[259], 220)
        self.assertEqual(bus.words[256], 3)
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)
        self.assertEqual(peers, {name: await asyncio.to_thread(store.path.read_bytes)
                                for name, store in restore.record.inspector.stores.items()})
        startup, bus, switch = self.strict_startup()
        self.assertEqual(await startup.run(), "global_recovery")
        self.assertEqual(await GlobalRecoveryRecord(startup).load(), result)

    async def test_global_restoration_resume_after_partial_register_write(self):
        startup, bus, switch, original, restore = await self.global_restoration_fixture()
        preview = await restore.preview()
        before = await restore.record.load()
        write = bus.write
        calls = []
        async def fail_state(address, value):
            calls.append(address)
            if address == 256:
                raise TransportError("Interrupted state restoration")
            await write(address, value)
        bus.write = fail_state
        with self.assertRaises(RepairError):
            await restore.restore(preview, confirmed=True)
        self.assertEqual(calls, [259, 256])
        self.assertEqual(bus.words[259], 220)
        self.assertEqual(bus.words[256], 6)
        paused = await restore.record.load()
        self.assertEqual(paused["phase"], "settings_restoring")
        self.assertEqual(paused["settings_approval"], before["settings_approval"])
        self.assertEqual(switch.calls, [])
        words = dict(bus.words)
        startup, bus, switch = self.strict_startup()
        bus.words.update(words)
        switch.entity_id = self.switch_id
        self.assertEqual(await startup.run(), "global_recovery")
        async def verify(owner):
            return owner is startup.manager.repair_owner
        restore = GlobalSettingsRestoration(startup, verify)
        calls = []
        write = bus.write
        async def track(address, value):
            calls.append(address)
            await write(address, value)
        bus.write = track
        preview = await restore.preview()
        self.assertEqual(preview.phase, "settings_restoring")
        await restore.restore(preview, confirmed=True)
        self.assertEqual(calls, [256])
        self.assertEqual(bus.words[256], 3)
        self.assertEqual(bus.words[259], 220)
        self.assertEqual((await restore.record.load())["phase"], "settings_verified")
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)

    async def test_global_restoration_storage_failure_before_and_after_registers(self):
        from homeassistant.helpers.storage import write_utf8_file_atomic
        for fail_at in (1, 2):
            with self.subTest(fail_at=fail_at):
                self.entry_id = f"global_restore_save_{fail_at}"
                startup, bus, switch, original, restore = await self.global_restoration_fixture()
                preview = await restore.preview()
                writes = []
                def fail_save(path, *args, **kwargs):
                    if str(path).endswith(".global_recovery"):
                        writes.append(path)
                        if len(writes) == fail_at:
                            raise WriteError("Cannot persist restoration transition")
                    return write_utf8_file_atomic(path, *args, **kwargs)
                with patch("homeassistant.helpers.storage.write_utf8_file_atomic",
                           side_effect=fail_save):
                    with self.assertRaises(StorageError):
                        await restore.restore(preview, confirmed=True)
                paused = await restore.record.load()
                self.assertEqual(paused["phase"], "settings_approved" if fail_at == 1
                                 else "settings_restoring")
                self.assertEqual(bus.words[259], 230 if fail_at == 1 else 220)
                self.assertEqual(switch.calls, [])
                words = dict(bus.words)
                startup, bus, switch = self.strict_startup()
                bus.words.update(words)
                switch.entity_id = self.switch_id
                self.assertEqual(await startup.run(), "global_recovery")
                async def verify(owner):
                    return owner is startup.manager.repair_owner
                restore = GlobalSettingsRestoration(startup, verify)
                calls = []
                write = bus.write
                async def track(address, value):
                    calls.append(address)
                    await write(address, value)
                bus.write = track
                await restore.restore(await restore.preview(), confirmed=True)
                self.assertEqual(calls, [259, 256] if fail_at == 1 else [])
                self.assertEqual((await restore.record.load())["phase"], "settings_verified")
                self.assertEqual(bus.words[259], 220)
                self.assertEqual(switch.calls, [])
                self.assertTrue(startup.manager.suspended)

    async def test_global_restoration_refuses_changed_conditions_and_peer_mid_write(self):
        startup, bus, switch, original, restore = await self.global_restoration_fixture()
        preview = await restore.preview()
        bus.words[0] = 1
        with self.assertRaises(RepairError):
            await restore.restore(preview, confirmed=True)
        bus.words[0] = 4
        bus.words[258] = 290
        with self.assertRaises(RepairError):
            await restore.preview()
        bus.words[258] = 300
        switch.enabled = False
        with self.assertRaises(RepairError):
            await restore.restore(preview, confirmed=True)
        switch.enabled = True
        self.assertEqual((await restore.record.load())["phase"], "settings_approved")
        write = bus.write
        calls = []
        async def change_peer(address, value):
            calls.append(address)
            await write(address, value)
            if address == 259:
                await startup.legacy.save([asdict(z) for z in self.settings])
        bus.write = change_peer
        with self.assertRaises(RepairError):
            await restore.restore(await restore.preview(), confirmed=True)
        self.assertEqual(calls, [259])
        self.assertEqual(bus.words[256], 6)
        self.assertEqual((await restore.record.load())["phase"], "settings_restoring")
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)

    async def test_global_restoration_concurrent_confirmation_single_execution(self):
        startup, bus, switch, original, restore = await self.global_restoration_fixture()
        preview = await restore.preview()
        calls = []
        write = bus.write
        async def track(address, value):
            calls.append(address)
            await write(address, value)
        bus.write = track
        results = await asyncio.gather(
            restore.restore(preview, confirmed=True),
            restore.restore(preview, confirmed=True), return_exceptions=True)
        self.assertEqual(results.count("global_recovery"), 1)
        self.assertEqual(sum(isinstance(r, RepairError) for r in results), 1)
        self.assertEqual(calls, [259, 256])
        self.assertEqual((await restore.record.load())["phase"], "settings_verified")
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)

    async def global_retirement_fixture(self, *, saved_approval=False):
        startup, bus, switch, original, restore = await self.global_restoration_fixture(
            saved_approval=saved_approval)
        await restore.restore(await restore.preview(), confirmed=True)
        async def verify(owner):
            return owner is startup.manager.repair_owner
        return startup, bus, switch, original, GlobalObligationRetirement(startup, verify)

    async def test_global_retirement_preserves_original_approval_and_archives(self):
        startup, bus, switch, original, retirement = await self.global_retirement_fixture(
            saved_approval=True)
        peers = await startup.incidents.snapshot()
        iid = peers["active"]["incident_id"]
        preview = await retirement.preview()
        self.assertEqual(preview.resolved, (iid,))
        self.assertEqual(preview.retained, ())
        with self.assertRaises(RepairError):
            await retirement.retire(preview)
        await retirement.retire(preview, confirmed=True)
        result = await retirement.record.load()
        self.assertEqual(result["phase"], "obligations_reconciled")
        self.assertEqual(result["evidence"], original["evidence"])
        self.assertIsNone(await startup.checkpoints.raw_checkpoint())
        self.assertIsNone(await startup.legacy.load())
        final = await startup.incidents.snapshot()
        self.assertIsNone(final["active"])
        self.assertEqual(final["repairs"], peers["repairs"])
        self.assertIn(peers["active"], final["archives"])
        self.assertEqual(final["global_resolutions"][result["recovery_id"]]["incident_ids"], [iid])
        self.assertEqual((await self.disk_data("inventory"))["global_recovery_id"],
                         result["recovery_id"])
        self.assertTrue(startup.manager.suspended)
        self.assertEqual(bus.words[259], 220)
        self.assertEqual(switch.calls, [])

    async def test_global_retirement_total_loss_closes_only_history_review(self):
        startup, bus, switch, original, retirement = await self.global_retirement_fixture()
        preview = await retirement.preview()
        self.assertEqual(preview.history_review, original["recovery_id"])
        self.assertEqual(preview.resolved, ())
        await retirement.retire(preview, confirmed=True)
        final = await startup.incidents.snapshot()
        self.assertFalse(await startup.incidents.history_review_required())
        self.assertEqual(final["global_resolutions"][original["recovery_id"]]["history_review"],
                         original["recovery_id"])
        self.assertEqual(final["archives"][0]["incident_id"], original["recovery_id"])
        self.assertEqual((await retirement.record.load())["phase"], "obligations_reconciled")
        startup, bus, switch = self.strict_startup()
        self.assertEqual(await startup.run(), "global_recovery")
        self.assertTrue(startup.manager.suspended)
        self.assertEqual(switch.calls, [])

    async def test_global_retirement_unknown_incident_remains_open(self):
        journals = await self.provision_inventory()
        await journals.incidents.open("invalid_settings", {"kind": "unrecognized"})
        await asyncio.to_thread(journals.power.store.path.unlink)
        startup, bus, switch, original, retirement = await self.global_retirement_fixture()
        peers = await startup.incidents.snapshot()
        preview = await retirement.preview()
        self.assertEqual(preview.retained, (peers["active"]["incident_id"],))
        with self.assertRaises(RepairError):
            await retirement.retire(preview, confirmed=True)
        self.assertEqual(await startup.incidents.snapshot(), peers)
        self.assertEqual((await retirement.record.load())["phase"], "settings_verified")
        self.assertTrue(startup.manager.suspended)
        self.assertEqual(switch.calls, [])

    async def test_global_retirement_refuses_changed_live_and_peer(self):
        startup, bus, switch, original, retirement = await self.global_retirement_fixture()
        preview = await retirement.preview()
        bus.words[259] = 231
        with self.assertRaises(RepairError):
            await retirement.retire(preview, confirmed=True)
        bus.words[259] = 220
        await startup.legacy.save([asdict(z) for z in self.settings])
        with self.assertRaises(RepairError):
            await retirement.retire(preview, confirmed=True)
        self.assertEqual((await retirement.record.load())["phase"], "settings_verified")
        self.assertTrue(await startup.incidents.history_review_required())
        self.assertTrue(startup.manager.suspended)
        self.assertEqual(switch.calls, [])

    async def test_global_retirement_fault_matrix_preserves_archive_and_resumes(self):
        from homeassistant.helpers.storage import write_utf8_file_atomic
        # Saved approval fixture retains a real checkpoint; legacy was lost
        # and already reconstructed empty, so it requires no retirement write.
        expected = [".global_recovery", ".incidents", ".checkpoint", ".global_recovery"]
        for fail_at in range(1, 5):
            with self.subTest(fail_at=fail_at):
                self.entry_id = f"global_retire_fault_{fail_at}"
                startup, bus, switch, original, retirement = await self.global_retirement_fixture(
                    saved_approval=True)
                preview = await retirement.preview()
                writes = []
                def fail_save(path, *args, **kwargs):
                    writes.append(Path(path).suffix)
                    if len(writes) == fail_at:
                        raise WriteError("Cannot persist retirement transition")
                    return write_utf8_file_atomic(path, *args, **kwargs)
                with patch("homeassistant.helpers.storage.write_utf8_file_atomic",
                           side_effect=fail_save):
                    with self.assertRaises(StorageError):
                        await retirement.retire(preview, confirmed=True)
                self.assertEqual(writes, expected[:fail_at])
                paused = await retirement.record.load()
                self.assertEqual(paused["evidence"], original["evidence"])
                self.assertEqual(paused["phase"], "settings_verified" if fail_at == 1 else "retiring")
                self.assertTrue(startup.manager.suspended)
                words = dict(bus.words)
                startup, bus, switch = self.strict_startup()
                bus.words.update(words)
                switch.entity_id = self.switch_id
                self.assertEqual(await startup.run(), "global_recovery")
                async def verify(owner):
                    return owner is startup.manager.repair_owner
                retirement = GlobalObligationRetirement(startup, verify)
                await retirement.retire(await retirement.preview(), confirmed=True)
                final = await retirement.record.load()
                self.assertEqual(final["phase"], "obligations_reconciled")
                self.assertEqual(final["evidence"], original["evidence"])
                self.assertIsNone(await startup.checkpoints.raw_checkpoint())
                self.assertIsNone(await startup.incidents.current_incident())
                self.assertEqual(switch.calls, [])
                self.assertTrue(startup.manager.suspended)

    async def test_global_revision_mode_change_preserves_previous_approval(self):
        startup, bus, switch, original, restore = await self.global_restoration_fixture(
            saved_approval=True)
        before = await restore.record.load()
        peers = await startup.incidents.snapshot()
        old_preview = await restore.preview()
        bus.words[0] = 1
        async def verify(owner):
            return owner is startup.manager.repair_owner
        revision = GlobalSettingsRevision(startup, verify)
        preview = await revision.preview()
        self.assertTrue(preview.incompatible)
        self.assertEqual(preview.old_mode, 4)
        self.assertEqual(preview.mode, 1)
        with self.assertRaises(RepairError):
            await revision.revise(preview, source="live")
        await revision.revise(preview, source="live", confirmed=True)
        result = await revision.record.load()
        self.assertEqual(result["settings_revision"], 1)
        self.assertEqual(result["settings_history"], [{"revision": 0,
            "phase": "settings_approved", "approval": before["settings_approval"]}])
        self.assertEqual(result["settings_approval"]["previous_incident"],
                         peers["active"]["incident_id"])
        self.assertTrue(result["settings_approval"]["reapproved"])
        self.assertEqual(result["evidence"], original["evidence"])
        self.assertEqual(await startup.incidents.snapshot(), peers)
        self.assertEqual(bus.words[259], 230)
        self.assertEqual(switch.calls, [])
        with self.assertRaises(RepairError):
            await restore.restore(old_preview, confirmed=True)
        await restore.restore(await restore.preview(), confirmed=True)
        retirement = GlobalObligationRetirement(startup, verify)
        self.assertEqual((await retirement.preview()).retained, ())
        await retirement.retire(await retirement.preview(), confirmed=True)
        self.assertEqual((await retirement.record.load())["settings_history"],
                         result["settings_history"])
        self.assertEqual((await startup.incidents.snapshot())["repairs"], peers["repairs"])
        self.assertTrue(startup.manager.suspended)

    async def test_global_revision_after_partial_restore_and_restart(self):
        startup, bus, switch, original, restore = await self.global_restoration_fixture()
        preview = await restore.preview()
        write = bus.write
        async def fail_state(address, value):
            if address == 256:
                raise TransportError("Interrupted")
            await write(address, value)
        bus.write = fail_state
        with self.assertRaises(RepairError):
            await restore.restore(preview, confirmed=True)
        paused = await restore.record.load()
        words = dict(bus.words)
        startup, bus, switch = self.strict_startup()
        bus.words.update(words)
        bus.words[258] = 290
        switch.entity_id = self.switch_id
        self.assertEqual(await startup.run(), "global_recovery")
        async def verify(owner):
            return owner is startup.manager.repair_owner
        revision = GlobalSettingsRevision(startup, verify)
        preview = await revision.preview()
        self.assertTrue(preview.incompatible)
        self.assertEqual(preview.phase, "settings_restoring")
        with self.assertRaises(RepairError):
            await revision.revise(preview, source="custom", settings=self.settings, confirmed=True)
        chosen = (ZoneSettings(1, 180, 290, 225, 1),)
        await revision.revise(preview, source="custom", settings=chosen, confirmed=True)
        result = await revision.record.load()
        self.assertEqual(result["settings_history"][0]["approval"], paused["settings_approval"])
        self.assertEqual(bus.words[259], 220)
        restore = GlobalSettingsRestoration(startup, verify)
        await restore.restore(await restore.preview(), confirmed=True)
        self.assertEqual(bus.words[259], 225)
        self.assertEqual(bus.words[258], 290)
        self.assertEqual(switch.calls, [])

    async def test_global_revision_verified_drift_reopens_same_approval(self):
        startup, bus, switch, original, retirement = await self.global_retirement_fixture()
        old = await retirement.preview()
        before = await retirement.record.load()
        bus.words[259] = 231
        async def verify(owner):
            return owner is startup.manager.repair_owner
        revision = GlobalSettingsRevision(startup, verify)
        preview = await revision.preview()
        self.assertTrue(preview.can_reopen)
        self.assertFalse(preview.incompatible)
        with self.assertRaises(RepairError):
            await revision.revise(preview, source="live", confirmed=True)
        await revision.revise(preview, source="resume", confirmed=True)
        result = await revision.record.load()
        self.assertEqual(result["settings_approval"], before["settings_approval"])
        self.assertEqual(result["settings_revision"], 1)
        self.assertEqual(result["settings_history"], [])
        self.assertEqual(bus.words[259], 231)
        restore = GlobalSettingsRestoration(startup, verify)
        await restore.restore(await restore.preview(), confirmed=True)
        with self.assertRaises(RepairError):
            await retirement.retire(old, confirmed=True)
        self.assertEqual(bus.words[259], 220)
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)

    async def test_global_revision_refuses_compatible_or_stale_conditions(self):
        startup, bus, switch, original, restore = await self.global_restoration_fixture()
        async def verify(owner):
            return owner is startup.manager.repair_owner
        revision = GlobalSettingsRevision(startup, verify)
        preview = await revision.preview()
        self.assertFalse(preview.incompatible)
        with self.assertRaises(RepairError):
            await revision.revise(preview, source="live", confirmed=True)
        bus.words[0] = 1
        preview = await revision.preview()
        bus.words[0] = 4
        with self.assertRaises(RepairError):
            await revision.revise(preview, source="live", confirmed=True)
        bus.words[0] = 1
        preview = await revision.preview()
        await startup.legacy.save([asdict(z) for z in self.settings])
        with self.assertRaises(RepairError):
            await revision.revise(preview, source="live", confirmed=True)
        result = await revision.record.load()
        self.assertNotIn("settings_history", result)
        self.assertEqual(result["phase"], "settings_approved")
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)

    async def test_global_revision_atomic_failure_and_concurrent_confirmation(self):
        from homeassistant.helpers.storage import write_utf8_file_atomic
        startup, bus, switch, original, restore = await self.global_restoration_fixture()
        before = await restore.record.load()
        bus.words[0] = 1
        async def verify(owner):
            return owner is startup.manager.repair_owner
        revision = GlobalSettingsRevision(startup, verify)
        preview = await revision.preview()
        def fail_save(path, *args, **kwargs):
            if str(path).endswith(".global_recovery"):
                raise WriteError("Cannot persist revision")
            return write_utf8_file_atomic(path, *args, **kwargs)
        with patch("homeassistant.helpers.storage.write_utf8_file_atomic",
                   side_effect=fail_save):
            with self.assertRaises(StorageError):
                await revision.revise(preview, source="live", confirmed=True)
        self.assertEqual(await revision.record.load(), before)
        results = await asyncio.gather(
            revision.revise(preview, source="live", confirmed=True),
            revision.revise(preview, source="live", confirmed=True),
            return_exceptions=True)
        self.assertEqual(results.count("global_recovery"), 1)
        self.assertEqual(sum(isinstance(r, RepairError) for r in results), 1)
        first = await revision.record.load()
        bus.words[0] = 4
        await revision.revise(await revision.preview(), source="live", confirmed=True)
        second = await revision.record.load()
        self.assertEqual(second["settings_revision"], 2)
        self.assertEqual([item["approval"] for item in second["settings_history"]],
                         [before["settings_approval"], first["settings_approval"]])
        self.assertEqual(second["evidence"], original["evidence"])
        self.assertEqual(switch.calls, [])
        self.assertEqual(bus.words[259], 230)
        self.assertTrue(startup.manager.suspended)

    async def test_global_evidence_revision_recovers_lost_readable_peers_and_approval(self):
        startup, peers = await self.approved_settings_before_electrical_failure()
        await asyncio.to_thread(startup.journal.store.path.unlink)
        startup, bus, switch = self.strict_startup()
        switch.entity_id = self.switch_id
        startup.manager.suspend(reason="startup")
        archive = GlobalRecoveryRecord(startup)
        original = await archive.archive((await archive.inspector.inspect()).token, confirmed=True)
        async def verify(owner):
            return owner is startup.manager.repair_owner
        power = GlobalPowerRepair(startup, verify)
        await power.confirm(await power.preview(), confirmed=True)
        reconstruction = GlobalJournalReconstruction(startup, verify)
        old_preview = await reconstruction.preview()
        for store in (startup.checkpoints.store, startup.legacy.store, startup.incidents.storage):
            await asyncio.to_thread(store.path.unlink)
        revision = GlobalEvidenceRevision(startup)
        preview = await revision.preview()
        self.assertEqual(preview.recoverable_peers, ("checkpoint", "restoration", "incidents"))
        with self.assertRaises(RepairError):
            await revision.revise(preview)
        await revision.revise(preview, confirmed=True)
        result = await archive.load()
        self.assertEqual(result["phase"], "archived")
        self.assertEqual(result["evidence_history"][0]["evidence"], original["evidence"])
        self.assertIn("power_confirmation", result["evidence_history"][0])
        self.assertNotIn("power_confirmation", result)
        await power.confirm(await power.preview(), confirmed=True)
        with self.assertRaises(RepairError):
            await reconstruction.reconstruct(old_preview, confirmed=True)
        await reconstruction.reconstruct(await reconstruction.preview(), confirmed=True)
        self.assertEqual(await startup.incidents.snapshot(), peers)
        review = GlobalSettingsReview(startup, verify)
        self.assertEqual((await review.preview()).preferred.settings, self.settings)
        self.assertEqual(bus.words[259], 230)
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)

    async def test_global_evidence_revision_replacement_switch_requires_fresh_manual_proof(self):
        journals = await self.provision_inventory()
        await journals.power.mark_pending(True)
        await asyncio.to_thread(journals.incidents.storage.path.unlink)
        startup, bus, switch = self.strict_startup()
        startup.manager.suspend(reason="startup")
        archive = GlobalRecoveryRecord(startup)
        original = await archive.archive((await archive.inspector.inspect()).token, confirmed=True)
        self.switch_id = "switch.replacement"
        startup, bus, switch = self.strict_startup()
        switch.entity_id = self.switch_id
        self.assertEqual(await startup.run(), "global_recovery")
        revision = GlobalEvidenceRevision(startup)
        preview = await revision.preview()
        self.assertEqual(preview.old_switch, "switch.flexa")
        self.assertEqual(preview.new_switch, self.switch_id)
        self.assertFalse(preview.pending_on)
        await revision.revise(preview, confirmed=True)
        archive = GlobalRecoveryRecord(startup)
        result = await archive.load()
        self.assertEqual(result["evidence_history"], [original])
        self.assertEqual(result["scope"]["switch_id"], self.switch_id)
        async def verify(owner):
            return owner is startup.manager.repair_owner
        power = GlobalPowerRepair(startup, verify)
        preview = await power.preview()
        self.assertEqual(preview.power_detail, "different_switch_pending")
        self.assertEqual(preview.evidence_revision, 1)
        await power.confirm(preview, confirmed=True)
        self.assertEqual(await startup.journal.raw_marker(),
                         {"pending": True, "switch_id": "switch.flexa"})
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)

    async def test_global_evidence_revision_refuses_divergent_readable_peer(self):
        journals = await self.provision_inventory()
        await self.seed_checkpoint("minimum")
        await asyncio.to_thread(journals.power.store.path.unlink)
        startup, bus, switch = self.strict_startup()
        startup.manager.suspend(reason="startup")
        archive = GlobalRecoveryRecord(startup)
        original = await archive.archive((await archive.inspector.inspect()).token, confirmed=True)
        await startup.checkpoints.store.async_save({"checkpoint": None})
        revision = GlobalEvidenceRevision(startup)
        preview = await revision.preview()
        self.assertIn("checkpoint", preview.conflicts)
        with self.assertRaises(RepairError):
            await revision.revise(preview, confirmed=True)
        self.assertEqual(await archive.load(), original)
        self.assertIsNone(await startup.checkpoints.raw_checkpoint())
        self.assertTrue(startup.manager.suspended)
        self.assertEqual(switch.calls, [])

    async def test_global_evidence_revision_atomic_failure_and_aba_confirmation(self):
        from homeassistant.helpers.storage import write_utf8_file_atomic
        startup, bus, switch, original, reconstruction = await self.global_reconstruction_fixture()
        archive = GlobalRecoveryRecord(startup)
        before = await archive.load()
        power = startup.journal.store
        await power.create_missing({"pending": False, "switch_id": self.switch_id})
        revision = GlobalEvidenceRevision(startup)
        preview = await revision.preview()
        def fail_save(path, *args, **kwargs):
            if str(path).endswith(".global_recovery"):
                raise WriteError("Cannot persist evidence revision")
            return write_utf8_file_atomic(path, *args, **kwargs)
        with patch("homeassistant.helpers.storage.write_utf8_file_atomic",
                   side_effect=fail_save):
            with self.assertRaises(StorageError):
                await revision.revise(preview, confirmed=True)
        self.assertEqual(await archive.load(), before)
        results = await asyncio.gather(
            revision.revise(preview, confirmed=True),
            revision.revise(preview, confirmed=True), return_exceptions=True)
        self.assertEqual(results.count("global_recovery"), 1)
        self.assertEqual(sum(isinstance(r, RepairError) for r in results), 1)
        await asyncio.to_thread(power.path.unlink)
        await revision.revise(await revision.preview(), confirmed=True)
        result = await archive.load()
        self.assertEqual(result["token"], original["token"])
        self.assertEqual(len(result["evidence_history"]), 2)
        self.assertEqual(result["evidence_history"][0], before)
        await power.create_missing({"pending": False, "switch_id": self.switch_id})
        with self.assertRaises(RepairError):
            await revision.revise(preview, confirmed=True)
        self.assertEqual(await archive.load(), result)
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)

    async def test_global_retirement_recheck_after_partial_retirement_preserves_peers(self):
        from homeassistant.helpers.storage import write_utf8_file_atomic
        startup, bus, switch, original, retirement = await self.global_retirement_fixture(
            saved_approval=True)
        preview = await retirement.preview()
        def fail_checkpoint(path, *args, **kwargs):
            if str(path).endswith(".checkpoint"):
                raise WriteError("Interrupted retirement")
            return write_utf8_file_atomic(path, *args, **kwargs)
        with patch("homeassistant.helpers.storage.write_utf8_file_atomic",
                   side_effect=fail_checkpoint):
            with self.assertRaises(StorageError):
                await retirement.retire(preview, confirmed=True)
        paused = await retirement.record.load()
        self.assertEqual(paused["phase"], "retiring")
        self.assertIsNone(await startup.incidents.current_incident())
        peers = {name: await asyncio.to_thread(store.path.read_bytes)
                 for name, store in retirement.record.inspector.stores.items()}
        old = await retirement.preview()
        bus.words[259] = 231
        async def verify(owner):
            return owner is startup.manager.repair_owner
        engine = GlobalRetirementRecheck(startup, verify)
        with self.assertRaises(RepairError):
            await retirement.preview()
        preview = await engine.preview()
        self.assertEqual(preview.resume_phase, "retiring")
        await engine.recheck(preview, confirmed=True)
        result = await engine.record.load()
        self.assertEqual(result["phase"], "retiring")
        self.assertEqual(result["settings_approval"], paused["settings_approval"])
        self.assertEqual(result["settings_revision"], 1)
        self.assertEqual(peers, {name: await asyncio.to_thread(store.path.read_bytes)
                                for name, store in engine.record.inspector.stores.items()})
        self.assertEqual(bus.words[259], 220)
        with self.assertRaises(RepairError):
            await retirement.retire(old, confirmed=True)
        await retirement.retire(await retirement.preview(), confirmed=True)
        self.assertEqual((await retirement.record.load())["phase"], "obligations_reconciled")
        self.assertIsNone(await startup.checkpoints.raw_checkpoint())
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)

    async def test_global_retirement_recheck_after_reconciled_resumes_after_failed_save(self):
        from homeassistant.helpers.storage import write_utf8_file_atomic
        startup, bus, switch, original, retirement = await self.global_retirement_fixture()
        await retirement.retire(await retirement.preview(), confirmed=True)
        before = await retirement.record.load()
        peers = await startup.incidents.snapshot()
        bus.words[259] = 231
        async def verify(owner):
            return owner is startup.manager.repair_owner
        engine = GlobalRetirementRecheck(startup, verify)
        preview = await engine.preview()
        writes = []
        def fail_completion(path, *args, **kwargs):
            if str(path).endswith(".global_recovery"):
                writes.append(path)
                if len(writes) == 2:
                    raise WriteError("Interrupted recheck completion")
            return write_utf8_file_atomic(path, *args, **kwargs)
        with patch("homeassistant.helpers.storage.write_utf8_file_atomic",
                   side_effect=fail_completion):
            with self.assertRaises(StorageError):
                await engine.recheck(preview, confirmed=True)
        paused = await engine.record.load()
        self.assertEqual(paused["phase"], "retirement_rechecking")
        self.assertEqual(paused["retirement_resume_phase"], "obligations_reconciled")
        self.assertEqual(bus.words[259], 220)
        words = dict(bus.words)
        startup, bus, switch = self.strict_startup()
        bus.words.update(words)
        switch.entity_id = self.switch_id
        self.assertEqual(await startup.run(), "global_recovery")
        async def verify(owner):
            return owner is startup.manager.repair_owner
        engine = GlobalRetirementRecheck(startup, verify)
        calls = []
        write = bus.write
        async def track(address, value):
            calls.append(address)
            await write(address, value)
        bus.write = track
        await engine.recheck(await engine.preview(), confirmed=True)
        result = await engine.record.load()
        self.assertEqual(result["phase"], "obligations_reconciled")
        self.assertNotIn("retirement_resume_phase", result)
        self.assertEqual(result["settings_approval"], before["settings_approval"])
        self.assertEqual(result["evidence"], original["evidence"])
        self.assertEqual(await startup.incidents.snapshot(), peers)
        self.assertEqual(calls, [])
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)

    async def test_global_retirement_recheck_refuses_changed_mode_limits_and_peers(self):
        startup, bus, switch, original, retirement = await self.global_retirement_fixture()
        await retirement.retire(await retirement.preview(), confirmed=True)
        before = await retirement.record.load()
        async def verify(owner):
            return owner is startup.manager.repair_owner
        engine = GlobalRetirementRecheck(startup, verify)
        with self.assertRaises(RepairError):
            await engine.preview()
        bus.words[259] = 231
        preview = await engine.preview()
        bus.words[0] = 1
        with self.assertRaises(RepairError):
            await engine.recheck(preview, confirmed=True)
        bus.words[0] = 4
        bus.words[258] = 290
        with self.assertRaises(RepairError):
            await engine.preview()
        bus.words[258] = 300
        preview = await engine.preview()
        await startup.legacy.save([asdict(z) for z in self.settings])
        with self.assertRaises(RepairError):
            await engine.recheck(preview, confirmed=True)
        self.assertEqual(await engine.record.load(), before)
        self.assertEqual(bus.words[259], 231)
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)

    async def test_global_retirement_revision_after_partial_retirement_preserves_receipt(self):
        from homeassistant.helpers.storage import write_utf8_file_atomic
        startup, bus, switch, original, retirement = await self.global_retirement_fixture(
            saved_approval=True)
        def fail_checkpoint(path, *args, **kwargs):
            if str(path).endswith(".checkpoint"):
                raise WriteError("Interrupted retirement")
            return write_utf8_file_atomic(path, *args, **kwargs)
        with patch("homeassistant.helpers.storage.write_utf8_file_atomic",
                   side_effect=fail_checkpoint):
            with self.assertRaises(StorageError):
                await retirement.retire(await retirement.preview(), confirmed=True)
        before = await retirement.record.load()
        peers = await startup.incidents.snapshot()
        self.assertIsNone(peers["active"])
        old = await retirement.preview()
        bus.words[0] = 1
        async def verify(owner):
            return owner is startup.manager.repair_owner
        engine = GlobalRetirementRecheck(startup, verify)
        preview = await engine.revision_preview()
        self.assertEqual(preview.old_mode, 4)
        self.assertEqual(preview.mode, 1)
        chosen = (ZoneSettings(1, 180, 300, 240, 1),)
        with self.assertRaises(RepairError):
            await engine.revise(preview, source="custom", settings=chosen)
        await engine.revise(preview, source="custom", settings=chosen, confirmed=True)
        revised = await engine.record.load()
        self.assertEqual(revised["phase"], "retirement_rechecking")
        self.assertEqual(revised["retirement_approval"], before["settings_approval"])
        self.assertEqual(revised["settings_history"][0]["approval"], before["settings_approval"])
        self.assertEqual(bus.words[259], 220)
        self.assertEqual(await startup.incidents.snapshot(), peers)
        await engine.recheck(await engine.preview(), confirmed=True)
        self.assertEqual(bus.words[259], 240)
        self.assertEqual(bus.words[0], 1)
        self.assertEqual((await engine.record.load())["phase"], "retiring")
        with self.assertRaises(RepairError):
            await retirement.retire(old, confirmed=True)
        await retirement.retire(await retirement.preview(), confirmed=True)
        result = await engine.record.load()
        self.assertEqual(result["phase"], "obligations_reconciled")
        self.assertEqual(result["evidence"], original["evidence"])
        self.assertEqual(await startup.incidents.snapshot(), peers)
        self.assertIsNone(await startup.checkpoints.raw_checkpoint())
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)

    async def test_global_retirement_revision_after_reconciled_and_restart(self):
        startup, bus, switch, original, retirement = await self.global_retirement_fixture()
        await retirement.retire(await retirement.preview(), confirmed=True)
        before = await retirement.record.load()
        peers = await startup.incidents.snapshot()
        bus.words[258] = 290
        async def verify(owner):
            return owner is startup.manager.repair_owner
        engine = GlobalRetirementRecheck(startup, verify)
        chosen = (ZoneSettings(1, 180, 290, 225, 1),)
        await engine.revise(await engine.revision_preview(), source="custom",
                            settings=chosen, confirmed=True)
        revised = await engine.record.load()
        self.assertEqual(revised["retirement_resume_phase"], "obligations_reconciled")
        words = dict(bus.words)
        startup, bus, switch = self.strict_startup()
        bus.words.update(words)
        switch.entity_id = self.switch_id
        self.assertEqual(await startup.run(), "global_recovery")
        async def verify(owner):
            return owner is startup.manager.repair_owner
        engine = GlobalRetirementRecheck(startup, verify)
        self.assertEqual(await engine.record.load(), revised)
        await engine.recheck(await engine.preview(), confirmed=True)
        result = await engine.record.load()
        self.assertEqual(result["phase"], "obligations_reconciled")
        self.assertEqual(result["retirement_approval"], before["settings_approval"])
        self.assertEqual(result["settings_approval"]["settings"], [asdict(z) for z in chosen])
        self.assertEqual(await startup.incidents.snapshot(), peers)
        self.assertEqual(bus.words[259], 225)
        self.assertEqual(bus.words[258], 290)
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)

    async def test_global_retirement_revision_atomic_failure_and_repeated_changes(self):
        from homeassistant.helpers.storage import write_utf8_file_atomic
        startup, bus, switch, original, retirement = await self.global_retirement_fixture()
        await retirement.retire(await retirement.preview(), confirmed=True)
        before = await retirement.record.load()
        async def verify(owner):
            return owner is startup.manager.repair_owner
        engine = GlobalRetirementRecheck(startup, verify)
        with self.assertRaises(RepairError):
            await engine.revision_preview()
        bus.words[0] = 1
        preview = await engine.revision_preview()
        def fail_save(path, *args, **kwargs):
            if str(path).endswith(".global_recovery"):
                raise WriteError("Cannot persist late approval")
            return write_utf8_file_atomic(path, *args, **kwargs)
        with patch("homeassistant.helpers.storage.write_utf8_file_atomic", side_effect=fail_save):
            with self.assertRaises(StorageError):
                await engine.revise(preview, source="live", confirmed=True)
        self.assertEqual(await engine.record.load(), before)
        results = await asyncio.gather(
            engine.revise(preview, source="live", confirmed=True),
            engine.revise(preview, source="live", confirmed=True), return_exceptions=True)
        self.assertEqual(results.count("global_recovery"), 1)
        self.assertEqual(sum(isinstance(r, RepairError) for r in results), 1)
        first = await engine.record.load()
        bus.words[0] = 4
        await engine.revise(await engine.revision_preview(), source="live", confirmed=True)
        second = await engine.record.load()
        self.assertEqual(second["settings_revision"], 2)
        self.assertEqual(second["retirement_approval"], before["settings_approval"])
        self.assertEqual([item["approval"] for item in second["settings_history"]],
                         [before["settings_approval"], first["settings_approval"]])
        self.assertEqual(bus.words[259], 220)
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)

    async def test_late_peer_repair_preserves_saved_approval_and_resumes_restoration(self):
        startup, bus, switch, original, restore = await self.global_restoration_fixture(
            saved_approval=True)
        before = await restore.record.load()
        incident = await startup.incidents.snapshot()
        old_preview = await restore.preview()
        await asyncio.to_thread(startup.incidents.storage.path.unlink)
        await asyncio.to_thread(startup.checkpoints.store.path.write_bytes, b'{')
        async def verify(owner):
            return owner is startup.manager.repair_owner
        engine = GlobalLatePeerRepair(startup, verify)
        preview = await engine.preview()
        self.assertEqual(dict(preview.actions)["incidents"], "repair")
        self.assertEqual(dict(preview.actions)["checkpoint"], "repair")
        with self.assertRaises(RepairError):
            await engine.repair_peers(preview)
        await engine.repair_peers(preview, confirmed=True)
        result = await engine.record.load()
        self.assertEqual(result["phase"], "settings_approved")
        self.assertEqual(result["settings_approval"], before["settings_approval"])
        self.assertEqual(result["evidence"], original["evidence"])
        self.assertEqual(await startup.incidents.snapshot(), incident)
        self.assertEqual(len(result["peer_repair_history"]), 1)
        self.assertEqual(bus.words[259], 230)
        with self.assertRaises(RepairError):
            await restore.restore(old_preview, confirmed=True)
        await restore.restore(await restore.preview(), confirmed=True)
        self.assertEqual(bus.words[259], 220)
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)

    async def test_late_peer_repair_total_loss_after_retirement_keeps_receipt(self):
        startup, bus, switch, original, retirement = await self.global_retirement_fixture(
            saved_approval=True)
        await retirement.retire(await retirement.preview(), confirmed=True)
        before = await retirement.record.load()
        peers = await startup.incidents.snapshot()
        for store in retirement.record.inspector.stores.values():
            await asyncio.to_thread(store.path.unlink)
        async def verify(owner):
            return owner is startup.manager.repair_owner
        engine = GlobalLatePeerRepair(startup, verify)
        preview = await engine.preview()
        self.assertEqual(dict(preview.actions), {name: "repair" for name in
                         ("inventory", *JOURNALS)})
        await engine.repair_peers(preview, confirmed=True)
        result = await engine.record.load()
        self.assertEqual(result["phase"], "obligations_reconciled")
        self.assertEqual(result["settings_approval"], before["settings_approval"])
        self.assertEqual(await startup.incidents.snapshot(), peers)
        self.assertIsNone(await startup.checkpoints.raw_checkpoint())
        self.assertIsNone(await startup.legacy.load())
        self.assertTrue((await startup.journal.raw_marker())["incoherent"])
        self.assertEqual(bus.words[259], 220)
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)

    async def test_late_peer_repair_rejects_ambiguous_partial_retirement(self):
        from homeassistant.helpers.storage import write_utf8_file_atomic
        startup, bus, switch, original, retirement = await self.global_retirement_fixture(
            saved_approval=True)
        def fail_checkpoint(path, *args, **kwargs):
            if str(path).endswith(".checkpoint"):
                raise WriteError("Interrupted retirement")
            return write_utf8_file_atomic(path, *args, **kwargs)
        with patch("homeassistant.helpers.storage.write_utf8_file_atomic",
                   side_effect=fail_checkpoint):
            with self.assertRaises(StorageError):
                await retirement.retire(await retirement.preview(), confirmed=True)
        before = await retirement.record.load()
        await asyncio.to_thread(startup.checkpoints.store.path.unlink)
        async def verify(owner):
            return owner is startup.manager.repair_owner
        engine = GlobalLatePeerRepair(startup, verify)
        with self.assertRaisesRegex(RepairError, "Ambiguous"):
            await engine.preview()
        self.assertEqual(await engine.record.load(), before)
        self.assertFalse(startup.checkpoints.store.path.exists())
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)

    async def test_late_peer_repair_fault_matrix_resumes_durable_intent(self):
        from homeassistant.helpers.storage import write_utf8_file_atomic
        for fail_at in range(1, 5):
            with self.subTest(fail_at=fail_at):
                self.entry_id = f"late_peer_fault_{fail_at}"
                startup, bus, switch, original, restore = await self.global_restoration_fixture()
                before = await restore.record.load()
                await asyncio.to_thread(startup.journal.store.path.unlink)
                await asyncio.to_thread(startup.incidents.storage.path.write_bytes, b'{')
                async def verify(owner):
                    return owner is startup.manager.repair_owner
                engine = GlobalLatePeerRepair(startup, verify)
                preview = await engine.preview()
                writes = []
                def fail_save(path, *args, **kwargs):
                    writes.append(Path(path).suffix)
                    if len(writes) == fail_at:
                        raise WriteError("Interrupted late peer repair")
                    return write_utf8_file_atomic(path, *args, **kwargs)
                with patch("homeassistant.helpers.storage.write_utf8_file_atomic",
                           side_effect=fail_save):
                    with self.assertRaises(StorageError):
                        await engine.repair_peers(preview, confirmed=True)
                self.assertEqual(writes, [".global_recovery", ".power", ".incidents",
                                         ".global_recovery"][:fail_at])
                paused = await engine.record.load(allow_peer_repair=True)
                self.assertEqual(paused["settings_approval"], before["settings_approval"])
                if fail_at > 1:
                    with self.assertRaises(RepairError):
                        await engine.record.load()
                words = dict(bus.words)
                startup, bus, switch = self.strict_startup()
                bus.words.update(words)
                switch.entity_id = self.switch_id
                self.assertEqual(await startup.run(), "global_recovery")
                async def verify(owner):
                    return owner is startup.manager.repair_owner
                engine = GlobalLatePeerRepair(startup, verify)
                await engine.repair_peers(await engine.preview(), confirmed=True)
                result = await engine.record.load()
                self.assertEqual(result["phase"], "settings_approved")
                self.assertEqual(result["settings_approval"], before["settings_approval"])
                self.assertEqual(result["evidence"], original["evidence"])
                self.assertEqual(len(result["peer_repair_history"]), 1)
                self.assertTrue(await startup.incidents.history_review_required())
                self.assertEqual(switch.calls, [])
                self.assertEqual(bus.words[259], 230)
                self.assertTrue(startup.manager.suspended)

    async def test_late_peer_roll_forward_resolves_ambiguous_checkpoint(self):
        from homeassistant.helpers.storage import write_utf8_file_atomic
        startup, bus, switch, original, retirement = await self.global_retirement_fixture(
            saved_approval=True)
        def fail_checkpoint(path, *args, **kwargs):
            if str(path).endswith(".checkpoint"):
                raise WriteError("Interrupted retirement")
            return write_utf8_file_atomic(path, *args, **kwargs)
        with patch("homeassistant.helpers.storage.write_utf8_file_atomic",
                   side_effect=fail_checkpoint):
            with self.assertRaises(StorageError):
                await retirement.retire(await retirement.preview(), confirmed=True)
        before = await retirement.record.load()
        incidents = await startup.incidents.snapshot()
        self.assertIsNone(incidents["active"])
        await asyncio.to_thread(startup.checkpoints.store.path.unlink)
        async def verify(owner):
            return owner is startup.manager.repair_owner
        engine = GlobalLatePeerRepair(startup, verify)
        with self.assertRaisesRegex(RepairError, "Ambiguous"):
            await engine.preview()
        preview = await engine.preview(roll_forward=True)
        self.assertTrue(preview.roll_forward)
        self.assertEqual(dict(preview.actions)["checkpoint"], "repair")
        with self.assertRaises(RepairError):
            await engine.repair_peers(preview)
        bus.words[259] = 231
        with self.assertRaises(RepairError):
            await engine.repair_peers(preview, confirmed=True)
        self.assertEqual(await engine.record.load(), before)
        bus.words[259] = 220
        await engine.repair_peers(await engine.preview(roll_forward=True), confirmed=True)
        result = await engine.record.load()
        self.assertEqual(result["phase"], "retiring")
        self.assertEqual(result["settings_approval"], before["settings_approval"])
        self.assertEqual(result["peer_repair_history"][0]["advance"], [])
        self.assertEqual(await startup.incidents.snapshot(), incidents)
        self.assertIsNone(await startup.checkpoints.raw_checkpoint())
        await retirement.retire(await retirement.preview(), confirmed=True)
        self.assertEqual((await retirement.record.load())["phase"], "obligations_reconciled")
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)

    async def test_late_peer_roll_forward_archives_incident_before_missing_checkpoint(self):
        from homeassistant.helpers.storage import write_utf8_file_atomic
        for fail_at in range(1, 5):
            with self.subTest(fail_at=fail_at):
                self.entry_id = f"late_roll_forward_{fail_at}"
                startup, bus, switch, original, retirement = await self.global_retirement_fixture(
                    saved_approval=True)
                def fail_incident(path, *args, **kwargs):
                    if str(path).endswith(".incidents"):
                        raise WriteError("Interrupted before incident closure")
                    return write_utf8_file_atomic(path, *args, **kwargs)
                with patch("homeassistant.helpers.storage.write_utf8_file_atomic",
                           side_effect=fail_incident):
                    with self.assertRaises(StorageError):
                        await retirement.retire(await retirement.preview(), confirmed=True)
                before = await retirement.record.load()
                incident = await startup.incidents.snapshot()
                await asyncio.to_thread(startup.checkpoints.store.path.write_bytes, b'{')
                async def verify(owner):
                    return owner is startup.manager.repair_owner
                engine = GlobalLatePeerRepair(startup, verify)
                preview = await engine.preview(roll_forward=True)
                self.assertEqual(dict(preview.actions)["incidents"], "advance")
                self.assertEqual(dict(preview.actions)["checkpoint"], "repair")
                writes = []
                def fail_save(path, *args, **kwargs):
                    writes.append(Path(path).suffix)
                    if len(writes) == fail_at:
                        raise WriteError("Interrupted retirement continuation")
                    return write_utf8_file_atomic(path, *args, **kwargs)
                with patch("homeassistant.helpers.storage.write_utf8_file_atomic",
                           side_effect=fail_save):
                    with self.assertRaises(StorageError):
                        await engine.repair_peers(preview, confirmed=True)
                self.assertEqual(writes, [".global_recovery", ".incidents", ".checkpoint",
                                         ".global_recovery"][:fail_at])
                words = dict(bus.words)
                startup, bus, switch = self.strict_startup()
                bus.words.update(words)
                switch.entity_id = self.switch_id
                self.assertEqual(await startup.run(), "global_recovery")
                async def verify(owner):
                    return owner is startup.manager.repair_owner
                engine = GlobalLatePeerRepair(startup, verify)
                await engine.repair_peers(await engine.preview(roll_forward=True), confirmed=True)
                result = await engine.record.load()
                self.assertEqual(result["phase"], "retiring")
                self.assertEqual(result["settings_approval"], before["settings_approval"])
                self.assertEqual(result["evidence"], original["evidence"])
                receipt = result["peer_repair_history"][0]
                self.assertEqual(receipt["advance"], ["incidents"])
                self.assertEqual(set(receipt["results"]), {"incidents", "checkpoint"})
                final = await startup.incidents.snapshot()
                self.assertIsNone(final["active"])
                self.assertIn(incident["active"], final["archives"])
                self.assertEqual(final["repairs"], incident["repairs"])
                self.assertIsNone(await startup.checkpoints.raw_checkpoint())
                retirement = GlobalObligationRetirement(startup, verify)
                await retirement.retire(await retirement.preview(), confirmed=True)
                self.assertEqual((await retirement.record.load())["phase"], "obligations_reconciled")
                self.assertEqual(switch.calls, [])
                self.assertTrue(startup.manager.suspended)

    async def test_late_peer_roll_forward_all_peers_lost_during_retirement(self):
        from homeassistant.helpers.storage import write_utf8_file_atomic
        startup, bus, switch, original, retirement = await self.global_retirement_fixture(
            saved_approval=True)
        def fail_incident(path, *args, **kwargs):
            if str(path).endswith(".incidents"):
                raise WriteError("Interrupted retirement")
            return write_utf8_file_atomic(path, *args, **kwargs)
        with patch("homeassistant.helpers.storage.write_utf8_file_atomic",
                   side_effect=fail_incident):
            with self.assertRaises(StorageError):
                await retirement.retire(await retirement.preview(), confirmed=True)
        before = await retirement.record.load()
        incident = await startup.incidents.snapshot()
        for store in retirement.record.inspector.stores.values():
            await asyncio.to_thread(store.path.unlink)
        async def verify(owner):
            return owner is startup.manager.repair_owner
        engine = GlobalLatePeerRepair(startup, verify)
        preview = await engine.preview(roll_forward=True)
        self.assertEqual(dict(preview.actions), {name: "repair" for name in
                         ("inventory", *JOURNALS)})
        await engine.repair_peers(preview, confirmed=True)
        result = await engine.record.load()
        self.assertEqual(result["settings_approval"], before["settings_approval"])
        self.assertEqual(result["evidence"], original["evidence"])
        final = await startup.incidents.snapshot()
        self.assertIsNone(final["active"])
        self.assertIn(incident["active"], final["archives"])
        self.assertEqual(final["repairs"], incident["repairs"])
        self.assertIsNone(await startup.checkpoints.raw_checkpoint())
        self.assertIsNone(await startup.legacy.load())
        self.assertTrue((await startup.journal.raw_marker())["incoherent"])
        await retirement.retire(await retirement.preview(), confirmed=True)
        self.assertEqual((await retirement.record.load())["phase"], "obligations_reconciled")
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)

    async def active_roll_forward_fixture(self):
        from homeassistant.helpers.storage import write_utf8_file_atomic
        startup, bus, switch, original, retirement = await self.global_retirement_fixture(
            saved_approval=True)
        def fail_checkpoint(path, *args, **kwargs):
            if str(path).endswith(".checkpoint"):
                raise WriteError("Interrupted retirement")
            return write_utf8_file_atomic(path, *args, **kwargs)
        with patch("homeassistant.helpers.storage.write_utf8_file_atomic",
                   side_effect=fail_checkpoint):
            with self.assertRaises(StorageError):
                await retirement.retire(await retirement.preview(), confirmed=True)
        await asyncio.to_thread(startup.checkpoints.store.path.unlink)
        async def verify(owner):
            return owner is startup.manager.repair_owner
        engine = GlobalLatePeerRepair(startup, verify)
        with patch("homeassistant.helpers.storage.write_utf8_file_atomic",
                   side_effect=fail_checkpoint):
            with self.assertRaises(StorageError):
                await engine.repair_peers(await engine.preview(roll_forward=True), confirmed=True)
        before = await engine.record.load(allow_peer_repair=True)
        self.assertIn("advance", before["peer_repair"])
        return startup, bus, switch, original, before, GlobalActivePeerSettings(startup, verify)

    async def test_active_peer_compatible_drift_restores_same_approval(self):
        startup, bus, switch, original, before, engine = await self.active_roll_forward_fixture()
        incidents = await startup.incidents.snapshot()
        bus.words[259] = 231
        preview = await engine.settings_preview()
        self.assertFalse(preview.incompatible)
        with self.assertRaises(RepairError):
            await engine.approve_settings(preview, source="live", confirmed=True)
        await engine.approve_settings(preview, source="resume", confirmed=True)
        pending = await engine.record.load(allow_peer_repair=True)
        self.assertTrue(pending["peer_settings_recheck"])
        self.assertEqual(pending["settings_approval"], before["settings_approval"])
        self.assertEqual(pending["peer_repair"], before["peer_repair"])
        with self.assertRaises(RepairError):
            await engine.preview()
        await engine.restore_settings(await engine.settings_preview(), confirmed=True)
        self.assertEqual(bus.words[259], 220)
        self.assertEqual(await startup.incidents.snapshot(), incidents)
        self.assertFalse(startup.checkpoints.store.path.exists())
        await engine.repair_peers(await engine.preview(), confirmed=True)
        result = await engine.record.load()
        self.assertEqual(result["phase"], "retiring")
        self.assertEqual(result["evidence"], original["evidence"])
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)

    async def test_active_peer_incompatible_mode_revision_preserves_retirement_receipt(self):
        startup, bus, switch, original, before, engine = await self.active_roll_forward_fixture()
        incidents = await startup.incidents.snapshot()
        bus.words[0] = 1
        preview = await engine.settings_preview()
        self.assertTrue(preview.incompatible)
        chosen = (ZoneSettings(1, 180, 300, 240, 1),)
        await engine.approve_settings(preview, source="custom", settings=chosen, confirmed=True)
        pending = await engine.record.load(allow_peer_repair=True)
        self.assertEqual(pending["retirement_approval"], before["settings_approval"])
        self.assertEqual(pending["settings_history"][0]["approval"], before["settings_approval"])
        self.assertEqual(pending["peer_repair"], before["peer_repair"])
        self.assertEqual(bus.words[259], 220)
        words = dict(bus.words)
        startup, bus, switch = self.strict_startup()
        bus.words.update(words)
        switch.entity_id = self.switch_id
        self.assertEqual(await startup.run(), "global_recovery")
        async def verify(owner):
            return owner is startup.manager.repair_owner
        engine = GlobalActivePeerSettings(startup, verify)
        await engine.restore_settings(await engine.settings_preview(), confirmed=True)
        await engine.repair_peers(await engine.preview(), confirmed=True)
        result = await engine.record.load()
        self.assertEqual(result["settings_approval"]["settings"], [asdict(z) for z in chosen])
        self.assertEqual(result["retirement_approval"], before["settings_approval"])
        self.assertEqual(await startup.incidents.snapshot(), incidents)
        self.assertEqual(bus.words[259], 240)
        self.assertEqual(bus.words[0], 1)
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)

    async def test_active_peer_settings_failed_completion_resumes_without_writes(self):
        from homeassistant.helpers.storage import write_utf8_file_atomic
        startup, bus, switch, original, before, engine = await self.active_roll_forward_fixture()
        bus.words[259] = 231
        await engine.approve_settings(await engine.settings_preview(), source="resume", confirmed=True)
        pending = await engine.record.load(allow_peer_repair=True)
        def fail_save(path, *args, **kwargs):
            if str(path).endswith(".global_recovery"):
                raise WriteError("Interrupted settings verification")
            return write_utf8_file_atomic(path, *args, **kwargs)
        with patch("homeassistant.helpers.storage.write_utf8_file_atomic", side_effect=fail_save):
            with self.assertRaises(StorageError):
                await engine.restore_settings(await engine.settings_preview(), confirmed=True)
        self.assertEqual(await engine.record.load(allow_peer_repair=True), pending)
        self.assertEqual(bus.words[259], 220)
        words = dict(bus.words)
        startup, bus, switch = self.strict_startup()
        bus.words.update(words)
        switch.entity_id = self.switch_id
        self.assertEqual(await startup.run(), "global_recovery")
        async def verify(owner):
            return owner is startup.manager.repair_owner
        engine = GlobalActivePeerSettings(startup, verify)
        calls = []
        write = bus.write
        async def track(address, value):
            calls.append(address)
            await write(address, value)
        bus.write = track
        await engine.restore_settings(await engine.settings_preview(), confirmed=True)
        self.assertEqual(calls, [])
        await engine.repair_peers(await engine.preview(), confirmed=True)
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)

    async def test_active_peer_settings_refuses_changed_evidence(self):
        startup, bus, switch, original, before, engine = await self.active_roll_forward_fixture()
        bus.words[259] = 231
        preview = await engine.settings_preview()
        await engine.approve_settings(preview, source="resume", confirmed=True)
        pending = await engine.record.load(allow_peer_repair=True)
        preview = await engine.settings_preview()
        await asyncio.to_thread(startup.journal.store.path.unlink)
        with self.assertRaises(RepairError):
            await engine.restore_settings(preview, confirmed=True)
        self.assertEqual(await engine.record.load(allow_peer_repair=True), pending)
        self.assertEqual(bus.words[259], 231)
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)

    async def test_active_safety_repair_breaks_settings_and_power_dependency(self):
        startup, bus, switch, original, before, engine = await self.active_roll_forward_fixture()
        incidents = await startup.incidents.snapshot()
        bus.words[259] = 231
        await engine.approve_settings(await engine.settings_preview(), source="resume", confirmed=True)
        pending = await engine.record.load(allow_peer_repair=True)
        old_preview = await engine.settings_preview()
        await asyncio.to_thread(startup.journal.store.path.unlink)
        with self.assertRaises(RepairError):
            await engine.restore_settings(old_preview, confirmed=True)
        async def verify(owner):
            return owner is startup.manager.repair_owner
        safety = GlobalActiveSafetyRepair(startup, verify)
        preview = await safety.safety_preview()
        self.assertEqual(preview.names, ("power",))
        with self.assertRaises(RepairError):
            await safety.repair_safety(preview)
        await safety.repair_safety(preview, confirmed=True)
        repaired = await engine.record.load(allow_peer_repair=True)
        self.assertTrue(repaired["peer_settings_recheck"])
        self.assertEqual(repaired["settings_approval"], pending["settings_approval"])
        self.assertEqual({key: value for key, value in repaired["peer_repair"].items()
                          if key != "safety_repairs"}, pending["peer_repair"])
        self.assertTrue((await startup.journal.raw_marker())["incoherent"])
        self.assertEqual(bus.words[259], 231)
        self.assertEqual(switch.calls, [])
        with self.assertRaises(RepairError):
            await engine.restore_settings(old_preview, confirmed=True)
        await engine.restore_settings(await engine.settings_preview(), confirmed=True)
        await engine.repair_peers(await engine.preview(), confirmed=True)
        final = await engine.record.load()
        self.assertEqual(final["phase"], "retiring")
        self.assertEqual(final["evidence"], original["evidence"])
        self.assertEqual(len(final["peer_repair_history"][0]["safety_repairs"]), 1)
        self.assertEqual(await startup.incidents.snapshot(), incidents)
        self.assertEqual(bus.words[259], 220)
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)

    async def test_active_safety_repair_resumes_after_all_persisted_transitions(self):
        from homeassistant.helpers.storage import write_utf8_file_atomic
        for fail_at in range(1, 5):
            with self.subTest(fail_at=fail_at):
                self.entry_id = f"active_safety_{fail_at}"
                startup, bus, switch, original, before, engine = await self.active_roll_forward_fixture()
                bus.words[259] = 231
                await engine.approve_settings(await engine.settings_preview(), source="resume", confirmed=True)
                pending = await engine.record.load(allow_peer_repair=True)
                inventory = engine.record.inspector.stores["inventory"]
                await asyncio.to_thread(inventory.path.write_bytes, b'{')
                await asyncio.to_thread(startup.journal.store.path.unlink)
                async def verify(owner):
                    return owner is startup.manager.repair_owner
                safety = GlobalActiveSafetyRepair(startup, verify)
                preview = await safety.safety_preview()
                self.assertEqual(preview.names, ("inventory", "power"))
                writes = []
                def fail_save(path, *args, **kwargs):
                    writes.append(Path(path).suffix)
                    if len(writes) == fail_at:
                        raise WriteError("Interrupted safety repair")
                    return write_utf8_file_atomic(path, *args, **kwargs)
                with patch("homeassistant.helpers.storage.write_utf8_file_atomic",
                           side_effect=fail_save):
                    with self.assertRaises(StorageError):
                        await safety.repair_safety(preview, confirmed=True)
                self.assertEqual(writes, [".global_recovery", ".inventory", ".power",
                                         ".global_recovery"][:fail_at])
                words = dict(bus.words)
                startup, bus, switch = self.strict_startup()
                bus.words.update(words)
                switch.entity_id = self.switch_id
                self.assertEqual(await startup.run(), "global_recovery")
                async def verify(owner):
                    return owner is startup.manager.repair_owner
                safety = GlobalActiveSafetyRepair(startup, verify)
                await safety.repair_safety(await safety.safety_preview(), confirmed=True)
                final = await safety.record.load(allow_peer_repair=True)
                self.assertEqual(final["settings_approval"], pending["settings_approval"])
                self.assertTrue(final["peer_settings_recheck"])
                receipt = final["peer_repair"]["safety_repairs"][0]
                self.assertEqual(set(receipt["results"]), {"inventory", "power"})
                self.assertEqual(receipt["evidence"][0]["status"], "malformed")
                self.assertTrue((await startup.journal.raw_marker())["incoherent"])
                self.assertEqual(bus.words[259], 231)
                self.assertEqual(switch.calls, [])
                self.assertTrue(startup.manager.suspended)
                engine = GlobalActivePeerSettings(startup, verify)
                await engine.restore_settings(await engine.settings_preview(), confirmed=True)
                await engine.repair_peers(await engine.preview(), confirmed=True)
                self.assertEqual(bus.words[259], 220)
                self.assertEqual(switch.calls, [])

    async def test_active_safety_repair_repeated_damage_and_stale_confirmations(self):
        startup, bus, switch, original, before, engine = await self.active_roll_forward_fixture()
        async def verify(owner):
            return owner is startup.manager.repair_owner
        safety = GlobalActiveSafetyRepair(startup, verify)
        await asyncio.to_thread(startup.journal.store.path.unlink)
        old = await safety.safety_preview()
        await safety.repair_safety(old, confirmed=True)
        first = await safety.record.load(allow_peer_repair=True)
        await asyncio.to_thread(startup.journal.store.path.unlink)
        with self.assertRaises(RepairError):
            await safety.repair_safety(old, confirmed=True)
        await safety.repair_safety(await safety.safety_preview(), confirmed=True)
        second = await safety.record.load(allow_peer_repair=True)
        self.assertEqual(len(second["peer_repair"]["safety_repairs"]), 2)
        self.assertEqual(second["peer_repair"]["safety_repairs"][0],
                         first["peer_repair"]["safety_repairs"][0])
        self.assertEqual(second["settings_approval"], before["settings_approval"])
        await engine.repair_peers(await engine.preview(), confirmed=True)
        self.assertEqual(len((await engine.record.load())["peer_repair_history"][0]
                             ["safety_repairs"]), 2)
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)

    async def test_active_safety_repair_refuses_pending_on_and_other_changed_peers(self):
        startup, bus, switch, original, before, engine = await self.active_roll_forward_fixture()
        async def verify(owner):
            return owner is startup.manager.repair_owner
        safety = GlobalActiveSafetyRepair(startup, verify)
        inventory = safety.record.inspector.stores["inventory"]
        await asyncio.to_thread(inventory.path.unlink)
        # Inject a matching pending marker as a disk fault, not a power operation.
        await startup.journal.store.async_save({"pending": True, "switch_id": self.switch_id})
        with self.assertRaises(RepairError):
            await safety.safety_preview()
        self.assertEqual(await safety.record.load(allow_peer_repair=True), before)
        self.assertTrue((await startup.journal.raw_marker())["pending"])
        self.assertFalse(inventory.path.exists())
        self.assertEqual(switch.calls, [])
        await startup.journal.store.async_save({"pending": False, "switch_id": self.switch_id,
                                                "incoherent": True})
        # Another peer's new damage is not covered by this safety-only path.
        await asyncio.to_thread(startup.incidents.storage.path.unlink)
        with self.assertRaises(RepairError):
            await safety.safety_preview()
        self.assertEqual(await safety.record.load(allow_peer_repair=True), before)
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)

    async def test_active_damage_revision_restores_incident_receipt_after_settings_recheck(self):
        startup, bus, switch, original, before, engine = await self.active_roll_forward_fixture()
        incidents = await startup.incidents.snapshot()
        bus.words[259] = 231
        await engine.approve_settings(await engine.settings_preview(), source="resume", confirmed=True)
        pending = await engine.record.load(allow_peer_repair=True)
        old_preview = await engine.settings_preview()
        await asyncio.to_thread(startup.incidents.storage.path.unlink)
        await asyncio.to_thread(startup.legacy.store.path.write_bytes, b'{')
        async def verify(owner):
            return owner is startup.manager.repair_owner
        damage = GlobalActiveDamageRevision(startup, verify)
        preview = await damage.damage_preview()
        self.assertEqual(preview.names, ("restoration", "incidents"))
        with self.assertRaises(RepairError):
            await damage.revise_damage(preview)
        await damage.revise_damage(preview, confirmed=True)
        revised = await engine.record.load(allow_peer_repair=True)
        self.assertEqual(revised["peer_repair"]["evidence"], pending["peer_repair"]["evidence"])
        self.assertEqual(revised["settings_approval"], pending["settings_approval"])
        self.assertTrue(revised["peer_settings_recheck"])
        self.assertFalse(startup.incidents.storage.path.exists())
        self.assertEqual(bus.words[259], 231)
        with self.assertRaises(RepairError):
            await engine.restore_settings(old_preview, confirmed=True)
        await engine.restore_settings(await engine.settings_preview(), confirmed=True)
        await engine.repair_peers(await engine.preview(), confirmed=True)
        result = await engine.record.load()
        self.assertEqual(await startup.incidents.snapshot(), incidents)
        self.assertIsNone(await startup.legacy.load())
        self.assertIsNone(await startup.checkpoints.raw_checkpoint())
        self.assertEqual(result["evidence"], original["evidence"])
        self.assertEqual(set(result["peer_repair_history"][0]["results"]),
                         {"incidents", "restoration", "checkpoint"})
        self.assertEqual(bus.words[259], 220)
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)

    async def test_active_damage_revision_combines_safety_loss_and_restart(self):
        startup, bus, switch, original, before, engine = await self.active_roll_forward_fixture()
        incidents = await startup.incidents.snapshot()
        bus.words[259] = 231
        await engine.approve_settings(await engine.settings_preview(), source="resume", confirmed=True)
        await asyncio.to_thread(startup.journal.store.path.unlink)
        await asyncio.to_thread(startup.incidents.storage.path.write_bytes, b'{')
        async def verify(owner):
            return owner is startup.manager.repair_owner
        damage = GlobalActiveDamageRevision(startup, verify)
        preview = await damage.damage_preview()
        self.assertEqual(preview.names, ("incidents",))
        self.assertEqual(preview.safety_damage, ("power",))
        await damage.revise_damage(preview, confirmed=True)
        persisted = await damage.record.load(allow_peer_repair=True)
        words = dict(bus.words)
        startup, bus, switch = self.strict_startup()
        bus.words.update(words)
        switch.entity_id = self.switch_id
        self.assertEqual(await startup.run(), "global_recovery")
        async def verify(owner):
            return owner is startup.manager.repair_owner
        safety = GlobalActiveSafetyRepair(startup, verify)
        self.assertEqual(await safety.record.load(allow_peer_repair=True), persisted)
        await safety.repair_safety(await safety.safety_preview(), confirmed=True)
        engine = GlobalActivePeerSettings(startup, verify)
        await engine.restore_settings(await engine.settings_preview(), confirmed=True)
        await engine.repair_peers(await engine.preview(), confirmed=True)
        result = await engine.record.load()
        self.assertEqual(await startup.incidents.snapshot(), incidents)
        self.assertEqual(len(result["peer_repair_history"][0]["damage_revisions"]), 1)
        self.assertEqual(len(result["peer_repair_history"][0]["safety_repairs"]), 1)
        self.assertTrue((await startup.journal.raw_marker())["incoherent"])
        self.assertEqual(bus.words[259], 220)
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)

    async def test_active_damage_revision_atomic_failure_and_repeated_corruption(self):
        from homeassistant.helpers.storage import write_utf8_file_atomic
        startup, bus, switch, original, before, engine = await self.active_roll_forward_fixture()
        incidents = await startup.incidents.snapshot()
        async def verify(owner):
            return owner is startup.manager.repair_owner
        damage = GlobalActiveDamageRevision(startup, verify)
        await asyncio.to_thread(startup.checkpoints.store.path.write_bytes, b'{')
        preview = await damage.damage_preview()
        self.assertEqual(preview.names, ("checkpoint",))
        def fail_save(path, *args, **kwargs):
            if str(path).endswith(".global_recovery"):
                raise WriteError("Cannot persist damage revision")
            return write_utf8_file_atomic(path, *args, **kwargs)
        with patch("homeassistant.helpers.storage.write_utf8_file_atomic", side_effect=fail_save):
            with self.assertRaises(StorageError):
                await damage.revise_damage(preview, confirmed=True)
        self.assertEqual(await damage.record.load(allow_peer_repair=True), before)
        results = await asyncio.gather(damage.revise_damage(preview, confirmed=True),
            damage.revise_damage(preview, confirmed=True), return_exceptions=True)
        self.assertEqual(results.count("global_recovery"), 1)
        self.assertEqual(sum(isinstance(r, RepairError) for r in results), 1)
        first = await damage.record.load(allow_peer_repair=True)
        await asyncio.to_thread(startup.checkpoints.store.path.write_bytes, b'broken')
        with self.assertRaises(RepairError):
            await damage.revise_damage(preview, confirmed=True)
        await damage.revise_damage(await damage.damage_preview(), confirmed=True)
        second = await damage.record.load(allow_peer_repair=True)
        self.assertEqual(second["peer_repair"]["damage_revisions"][0],
                         first["peer_repair"]["damage_revisions"][0])
        self.assertEqual(len(second["peer_repair"]["damage_revisions"]), 2)
        await engine.repair_peers(await engine.preview(), confirmed=True)
        self.assertEqual(await startup.incidents.snapshot(), incidents)
        self.assertIsNone(await startup.checkpoints.raw_checkpoint())
        self.assertEqual(bus.words[259], 220)
        self.assertEqual(switch.calls, [])

    async def test_active_damage_revision_refuses_unrelated_readable_divergence(self):
        startup, bus, switch, original, before, engine = await self.active_roll_forward_fixture()
        async def verify(owner):
            return owner is startup.manager.repair_owner
        damage = GlobalActiveDamageRevision(startup, verify)
        await asyncio.to_thread(startup.incidents.storage.path.unlink)
        preview = await damage.damage_preview()
        await startup.legacy.save([asdict(z) for z in self.settings])
        with self.assertRaises(RepairError):
            await damage.revise_damage(preview, confirmed=True)
        self.assertEqual(await damage.record.load(allow_peer_repair=True), before)
        self.assertFalse(startup.incidents.storage.path.exists())
        self.assertEqual(bus.words[259], 220)
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)

    async def pending_safety_revision_fixture(self):
        from homeassistant.helpers.storage import write_utf8_file_atomic
        startup, bus, switch, original, before, engine = await self.active_roll_forward_fixture()
        bus.words[259] = 231
        await engine.approve_settings(await engine.settings_preview(), source="resume", confirmed=True)
        inventory = engine.record.inspector.stores["inventory"]
        await asyncio.to_thread(inventory.path.write_bytes, b'{')
        await asyncio.to_thread(startup.journal.store.path.unlink)
        async def verify(owner):
            return owner is startup.manager.repair_owner
        safety = GlobalActiveSafetyRepair(startup, verify)
        def fail_power(path, *args, **kwargs):
            if str(path).endswith(".power"):
                raise WriteError("Interrupted safety repair")
            return write_utf8_file_atomic(path, *args, **kwargs)
        with patch("homeassistant.helpers.storage.write_utf8_file_atomic", side_effect=fail_power):
            with self.assertRaises(StorageError):
                await safety.repair_safety(await safety.safety_preview(), confirmed=True)
        pending = await safety.record.load(allow_peer_repair=True)
        return startup, bus, switch, original, pending, safety

    async def test_pending_safety_revision_repeated_loss_and_incident_loss(self):
        startup, bus, switch, original, pending, safety = await self.pending_safety_revision_fixture()
        incidents = await startup.incidents.snapshot()
        old_preview = await safety.safety_preview()
        inventory = safety.record.inspector.stores["inventory"]
        await asyncio.to_thread(inventory.path.unlink)
        await asyncio.to_thread(startup.incidents.storage.path.write_bytes, b'{')
        with self.assertRaises(RepairError):
            await safety.safety_preview()
        preview = await safety.revision_preview()
        self.assertEqual(preview.changed, ("inventory", "incidents"))
        self.assertEqual(preview.selected, ("inventory", "power"))
        self.assertEqual(preview.non_safety, ("incidents",))
        with self.assertRaises(RepairError):
            await safety.revise_safety(preview)
        await safety.revise_safety(preview, confirmed=True)
        revised = await safety.record.load(allow_peer_repair=True)
        self.assertEqual(revised["peer_repair"]["safety_repair"]["evidence"],
                         pending["peer_repair"]["safety_repair"]["evidence"])
        self.assertEqual(revised["settings_approval"], pending["settings_approval"])
        self.assertTrue(revised["peer_settings_recheck"])
        with self.assertRaises(RepairError):
            await safety.repair_safety(old_preview, confirmed=True)
        words = dict(bus.words)
        startup, bus, switch = self.strict_startup()
        bus.words.update(words)
        switch.entity_id = self.switch_id
        self.assertEqual(await startup.run(), "global_recovery")
        async def verify(owner):
            return owner is startup.manager.repair_owner
        safety = GlobalActiveSafetyRepair(startup, verify)
        await safety.repair_safety(await safety.safety_preview(), confirmed=True)
        self.assertEqual(bus.words[259], 231)
        self.assertTrue((await startup.journal.raw_marker())["incoherent"])
        self.assertEqual(switch.calls, [])
        engine = GlobalActivePeerSettings(startup, verify)
        await engine.restore_settings(await engine.settings_preview(), confirmed=True)
        await engine.repair_peers(await engine.preview(), confirmed=True)
        result = await engine.record.load()
        self.assertEqual(result["evidence"], original["evidence"])
        self.assertEqual(await startup.incidents.snapshot(), incidents)
        receipt = result["peer_repair_history"][0]
        self.assertEqual(len(receipt["damage_revisions"]), 1)
        self.assertEqual(len(receipt["safety_repairs"][0]["revisions"]), 1)
        self.assertEqual(bus.words[259], 220)
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)

    async def test_pending_safety_revision_atomic_and_concurrent_confirmations(self):
        from homeassistant.helpers.storage import write_utf8_file_atomic
        startup, bus, switch, original, pending, safety = await self.pending_safety_revision_fixture()
        await asyncio.to_thread(startup.journal.store.path.write_bytes, b'{')
        preview = await safety.revision_preview()
        self.assertEqual(preview.changed, ("power",))
        def fail_save(path, *args, **kwargs):
            if str(path).endswith(".global_recovery"):
                raise WriteError("Interrupted revision")
            return write_utf8_file_atomic(path, *args, **kwargs)
        with patch("homeassistant.helpers.storage.write_utf8_file_atomic", side_effect=fail_save):
            with self.assertRaises(StorageError):
                await safety.revise_safety(preview, confirmed=True)
        self.assertEqual(await safety.record.load(allow_peer_repair=True), pending)
        results = await asyncio.gather(safety.revise_safety(preview, confirmed=True),
            safety.revise_safety(preview, confirmed=True), return_exceptions=True)
        self.assertEqual(results.count("global_recovery"), 1)
        self.assertEqual(sum(isinstance(r, RepairError) for r in results), 1)
        first = await safety.record.load(allow_peer_repair=True)
        await asyncio.to_thread(startup.journal.store.path.write_bytes, b'broken')
        await safety.revise_safety(await safety.revision_preview(), confirmed=True)
        second = await safety.record.load(allow_peer_repair=True)
        revisions = second["peer_repair"]["safety_repair"]["revisions"]
        self.assertEqual(len(revisions), 2)
        self.assertEqual(revisions[0], first["peer_repair"]["safety_repair"]["revisions"][0])
        await safety.repair_safety(await safety.safety_preview(), confirmed=True)
        self.assertTrue((await startup.journal.raw_marker())["incoherent"])
        self.assertEqual(bus.words[259], 231)
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)

    async def test_pending_safety_revision_refuses_pending_on_and_readable_divergence(self):
        startup, bus, switch, original, pending, safety = await self.pending_safety_revision_fixture()
        await asyncio.to_thread(startup.incidents.storage.path.unlink)
        preview = await safety.revision_preview()
        await startup.journal.store.create_missing({"pending": True, "switch_id": self.switch_id})
        with self.assertRaises(RepairError):
            await safety.revise_safety(preview, confirmed=True)
        self.assertEqual(await safety.record.load(allow_peer_repair=True), pending)
        self.assertTrue((await startup.journal.raw_marker())["pending"])
        await asyncio.to_thread(startup.journal.store.path.unlink)
        await startup.legacy.save([asdict(z) for z in self.settings])
        with self.assertRaises(RepairError):
            await safety.revision_preview()
        self.assertEqual(await safety.record.load(allow_peer_repair=True), pending)
        self.assertEqual(bus.words[259], 231)
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)

    async def test_pending_safety_revision_adds_new_safety_target(self):
        from homeassistant.helpers.storage import write_utf8_file_atomic
        startup, bus, switch, original, before, engine = await self.active_roll_forward_fixture()
        await asyncio.to_thread(startup.journal.store.path.unlink)
        async def verify(owner):
            return owner is startup.manager.repair_owner
        safety = GlobalActiveSafetyRepair(startup, verify)
        def fail_power(path, *args, **kwargs):
            if str(path).endswith(".power"):
                raise WriteError("Interrupted safety repair")
            return write_utf8_file_atomic(path, *args, **kwargs)
        with patch("homeassistant.helpers.storage.write_utf8_file_atomic", side_effect=fail_power):
            with self.assertRaises(StorageError):
                await safety.repair_safety(await safety.safety_preview(), confirmed=True)
        await asyncio.to_thread(safety.record.inspector.stores["inventory"].path.unlink)
        preview = await safety.revision_preview()
        self.assertEqual(preview.changed, ("inventory",))
        self.assertEqual(preview.selected, ("inventory", "power"))
        await safety.revise_safety(preview, confirmed=True)
        await safety.repair_safety(await safety.safety_preview(), confirmed=True)
        result = await safety.record.load(allow_peer_repair=True)
        receipt = result["peer_repair"]["safety_repairs"][0]
        self.assertEqual(receipt["names"], ["power"])
        self.assertEqual(set(receipt["results"]), {"inventory", "power"})
        await engine.repair_peers(await engine.preview(), confirmed=True)
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)

    async def test_readable_conflict_review_retains_displaced_checkpoint_as_candidate(self):
        journals = await self.provision_inventory()
        await self.seed_checkpoint("minimum")
        await asyncio.to_thread(journals.power.store.path.unlink)
        startup, bus, switch = self.strict_startup()
        switch.entity_id = self.switch_id
        startup.manager.suspend(reason="startup")
        archive = GlobalRecoveryRecord(startup)
        original = await archive.archive((await archive.inspector.inspect()).token, confirmed=True)
        await startup.checkpoints.store.async_save({"checkpoint": None})
        revision = GlobalEvidenceRevision(startup)
        preview = await revision.conflict_preview()
        self.assertEqual(len(preview.conflicts), 1)
        self.assertEqual(preview.conflicts[0].name, "checkpoint")
        self.assertTrue(preview.conflicts[0].allowed)
        with self.assertRaises(RepairError):
            await revision.review_conflicts(preview)
        await revision.review_conflicts(preview, confirmed=True)
        result = await archive.load()
        self.assertEqual(result["evidence_history"], [original])
        self.assertEqual(result["conflict_review"][0]["previous_digest"],
                         preview.conflicts[0].previous_digest)
        self.assertIsNone(await startup.checkpoints.raw_checkpoint())
        async def verify(owner):
            return owner is startup.manager.repair_owner
        power = GlobalPowerRepair(startup, verify)
        await power.confirm(await power.preview(), confirmed=True)
        reconstruction = GlobalJournalReconstruction(startup, verify)
        await reconstruction.reconstruct(await reconstruction.preview(), confirmed=True)
        review = GlobalSettingsReview(startup, verify)
        settings = await review.preview()
        archived = next(c for c in settings.candidates if c.source == "archived_checkpoint_1")
        self.assertEqual(archived.settings, self.settings)
        self.assertTrue(archived.compatible)
        await review.approve(settings, source=archived.source, confirmed=True)
        self.assertEqual((await archive.load())["settings_approval"]["source"], archived.source)
        self.assertEqual(bus.words[259], 230)
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)

    async def test_readable_conflict_review_accepts_additive_incident_without_losing_approval(self):
        startup, original_incidents = await self.approved_settings_before_electrical_failure()
        await asyncio.to_thread(startup.journal.store.path.unlink)
        startup, bus, switch = self.strict_startup()
        switch.entity_id = self.switch_id
        startup.manager.suspend(reason="startup")
        archive = GlobalRecoveryRecord(startup)
        original = await archive.archive((await archive.inspector.inspect()).token, confirmed=True)
        # Add a new historical incident without changing any saved approval.
        changed = await startup.incidents.snapshot()
        changed["archives"].append({"incident_id": "extra-history",
            "reason": "invalid_settings", "evidence": {"kind": "missing_settings"}})
        await startup.incidents.storage.async_save(changed)
        revision = GlobalEvidenceRevision(startup)
        preview = await revision.conflict_preview()
        self.assertEqual(preview.conflicts[0].name, "incidents")
        self.assertTrue(preview.conflicts[0].allowed)
        await revision.review_conflicts(preview, confirmed=True)
        self.assertEqual(await startup.incidents.snapshot(), changed)
        async def verify(owner):
            return owner is startup.manager.repair_owner
        power = GlobalPowerRepair(startup, verify)
        await power.confirm(await power.preview(), confirmed=True)
        reconstruction = GlobalJournalReconstruction(startup, verify)
        await reconstruction.reconstruct(await reconstruction.preview(), confirmed=True)
        review = GlobalSettingsReview(startup, verify)
        candidate = await review.preview()
        self.assertEqual(candidate.preferred.settings, self.settings)
        self.assertEqual(candidate.preferred.incident_id, original_incidents["active"]["incident_id"])
        self.assertEqual((await archive.load())["evidence_history"], [original])
        self.assertEqual(switch.calls, [])
        self.assertEqual(bus.words[259], 230)

    async def test_readable_conflict_review_refuses_removed_or_changed_approval(self):
        startup, original_incidents = await self.approved_settings_before_electrical_failure()
        await asyncio.to_thread(startup.journal.store.path.unlink)
        startup, bus, switch = self.strict_startup()
        startup.manager.suspend(reason="startup")
        archive = GlobalRecoveryRecord(startup)
        original = await archive.archive((await archive.inspector.inspect()).token, confirmed=True)
        iid = original_incidents["active"]["incident_id"]
        changed = await startup.incidents.snapshot()
        changed["repairs"].pop(iid)
        await startup.incidents.storage.async_save(changed)
        revision = GlobalEvidenceRevision(startup)
        preview = await revision.conflict_preview()
        self.assertFalse(preview.conflicts[0].allowed)
        with self.assertRaises(RepairError):
            await revision.review_conflicts(preview, confirmed=True)
        self.assertEqual(await archive.load(), original)
        changed = await startup.incidents.snapshot()
        changed["repairs"][iid] = {"mode": 4,
            "settings": [asdict(ZoneSettings(1, 180, 300, 240, 1))]}
        await startup.incidents.storage.async_save(changed)
        preview = await revision.conflict_preview()
        self.assertFalse(preview.conflicts[0].allowed)
        with self.assertRaises(RepairError):
            await revision.review_conflicts(preview, confirmed=True)
        self.assertEqual(await archive.load(), original)
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)

    async def test_readable_conflict_review_atomic_stale_and_concurrent_confirmation(self):
        from homeassistant.helpers.storage import write_utf8_file_atomic
        journals = await self.provision_inventory()
        await self.seed_checkpoint("minimum")
        await asyncio.to_thread(journals.power.store.path.unlink)
        startup, bus, switch = self.strict_startup()
        startup.manager.suspend(reason="startup")
        archive = GlobalRecoveryRecord(startup)
        original = await archive.archive((await archive.inspector.inspect()).token, confirmed=True)
        await startup.checkpoints.store.async_save({"checkpoint": None})
        revision = GlobalEvidenceRevision(startup)
        preview = await revision.conflict_preview()
        def fail_save(path, *args, **kwargs):
            if str(path).endswith(".global_recovery"):
                raise WriteError("Cannot persist conflict review")
            return write_utf8_file_atomic(path, *args, **kwargs)
        with patch("homeassistant.helpers.storage.write_utf8_file_atomic", side_effect=fail_save):
            with self.assertRaises(StorageError):
                await revision.review_conflicts(preview, confirmed=True)
        self.assertEqual(await archive.load(), original)
        await startup.legacy.save([asdict(z) for z in self.settings])
        with self.assertRaises(RepairError):
            await revision.review_conflicts(preview, confirmed=True)
        preview = await revision.conflict_preview()
        results = await asyncio.gather(revision.review_conflicts(preview, confirmed=True),
            revision.review_conflicts(preview, confirmed=True), return_exceptions=True)
        self.assertEqual(results.count("global_recovery"), 1)
        self.assertEqual(sum(isinstance(r, RepairError) for r in results), 1)
        self.assertEqual((await archive.load())["evidence_history"], [original])
        self.assertEqual(switch.calls, [])
        self.assertTrue(startup.manager.suspended)

    async def global_release_fixture(self, *, saved_approval=False):
        startup, bus, switch, original, retirement = await self.global_retirement_fixture(
            saved_approval=saved_approval)
        await retirement.retire(await retirement.preview(), confirmed=True)
        async def verify(owner):
            return owner is startup.manager.repair_owner
        return startup, bus, switch, original, GlobalRecoveryRelease(startup, verify)

    async def test_global_release_returns_to_degraded_and_preserves_complete_archive(self):
        startup, bus, switch, original, release = await self.global_release_fixture(
            saved_approval=True)
        before = await release.record.load()
        incident = await startup.incidents.snapshot()
        preview = await release.preview()
        self.assertEqual(preview.expected_status, "degraded")
        with self.assertRaises(RepairError):
            await release.release(preview)
        self.assertEqual(await release.release(preview, confirmed=True), "degraded")
        self.assertFalse(startup.manager.suspended)
        self.assertFalse(await startup.inventory.global_recovery_active())
        self.assertIsNone(await release.record.load())
        self.assertEqual(await release._archive_store(before).async_load(),
                         {**before, "phase": "releasing"})
        self.assertEqual(await startup.incidents.snapshot(), incident)
        self.assertTrue(startup.inventory.is_ready_manifest(await self.disk_data("inventory")))
        self.assertTrue((await startup.journal.raw_marker())["incoherent"])
        self.assertFalse(startup.power.switch_health.can_restart(startup.power.clock()))
        self.assertEqual(bus.words[259], 220)
        self.assertEqual(switch.calls, [])
        startup, bus, switch = self.strict_startup()
        self.assertEqual(await startup.run(), "degraded")
        self.assertFalse(startup.manager.suspended)
        self.assertEqual(switch.calls, [])

    async def test_global_release_refuses_stale_settings_or_new_pending_on(self):
        startup, bus, switch, original, release = await self.global_release_fixture()
        before = await release.record.load()
        preview = await release.preview()
        bus.words[259] = 231
        with self.assertRaises(RepairError):
            await release.release(preview, confirmed=True)
        bus.words[259] = 220
        await startup.journal.store.async_save({"pending": True, "switch_id": self.switch_id})
        with self.assertRaises(RepairError):
            await release.release(preview, confirmed=True)
        self.assertEqual(await release.record.load(), before)
        self.assertIsNone(await release._archive_store(before).async_load())
        self.assertTrue(startup.manager.suspended)
        self.assertEqual(switch.calls, [])

    async def test_global_release_resumes_after_interrupted_archive_or_manifest(self):
        from homeassistant.helpers.storage import write_utf8_file_atomic
        for fail_at in range(1, 4):
            with self.subTest(fail_at=fail_at):
                self.entry_id = f"release_fault_{fail_at}"
                startup, bus, switch, original, release = await self.global_release_fixture()
                before = await release.record.load()
                writes = []
                def fail_save(path, *args, **kwargs):
                    writes.append(str(path))
                    if len(writes) == fail_at:
                        raise WriteError("Interrupted final release")
                    return write_utf8_file_atomic(path, *args, **kwargs)
                with patch("homeassistant.helpers.storage.write_utf8_file_atomic",
                           side_effect=fail_save):
                    with self.assertRaises(StorageError):
                        await release.release(await release.preview(), confirmed=True)
                self.assertEqual(len(writes), fail_at)
                self.assertTrue(await startup.inventory.global_recovery_active())
                self.assertTrue(startup.manager.suspended)
                words = dict(bus.words)
                startup, bus, switch = self.strict_startup()
                bus.words.update(words)
                switch.entity_id = self.switch_id
                self.assertEqual(await startup.run(), "global_recovery")
                async def verify(owner):
                    return owner is startup.manager.repair_owner
                release = GlobalRecoveryRelease(startup, verify)
                self.assertEqual(await release.release(await release.preview(), confirmed=True),
                                 "degraded")
                self.assertEqual(await release._archive_store(before).async_load(),
                                 {**before, "phase": "releasing"})
                self.assertFalse(startup.manager.suspended)
                self.assertEqual(switch.calls, [])

    async def test_global_release_resumes_after_active_hold_removal_failure(self):
        startup, bus, switch, original, release = await self.global_release_fixture()
        before = await release.record.load()
        # Last step fails after both the archive and ready manifest are durable.
        with patch.object(VerifiedStore, "remove_expected",
                          side_effect=StorageError("Interrupted active hold removal")):
            with self.assertRaises(StorageError):
                await release.release(await release.preview(), confirmed=True)
        self.assertTrue(startup.manager.suspended)
        self.assertTrue(await startup.inventory.global_recovery_active())
        self.assertTrue(startup.inventory.is_ready_manifest(await self.disk_data("inventory")))
        self.assertEqual(await release._archive_store(before).async_load(),
                         {**before, "phase": "releasing"})
        words = dict(bus.words)
        startup, bus, switch = self.strict_startup()
        bus.words.update(words)
        switch.entity_id = self.switch_id
        self.assertEqual(await startup.run(), "global_recovery")
        async def verify(owner):
            return owner is startup.manager.repair_owner
        release = GlobalRecoveryRelease(startup, verify)
        preview = await release.preview()
        self.assertTrue(preview.inventory_ready)
        self.assertTrue(preview.archived)
        self.assertEqual(await release.release(preview, confirmed=True), "degraded")
        self.assertFalse(startup.manager.suspended)
        self.assertEqual(switch.calls, [])

    def runtime_config(self, *, switch_id=None):
        return RuntimeConfig(self.controller_id, "127.0.0.1", (1,), switch_id)

    def runtime_bus(self):
        class RuntimeBus(Bus):
            def __init__(self):
                super().__init__()
                self.reads = []
                self.writes = []
                self.closed = False
            async def read(self, address):
                self.reads.append((address, 1))
                return await super().read(address)
            async def read_burst(self, address, count):
                self.reads.append((address, count))
                return tuple(self.words.get(address + i, 0) for i in range(count))
            async def write(self, address, value):
                self.writes.append((address, value))
                await super().write(address, value)
            def close(self):
                self.closed = True
        return RuntimeBus()

    async def wait_runtime(self, runtime, *, samples=False):
        async with asyncio.timeout(3):
            while runtime.bridge.status is None or (samples and 266 not in runtime.poller.samples):
                await asyncio.sleep(.01)

    async def test_native_runtime_normal_burst_polling_and_unload(self):
        await self.inventory(self.hass).provision_new(switch_id=None, confirmed_new=True)
        bus = self.runtime_bus()
        runtime = AirzoneRuntime(self.hass, self.entry_id, self.runtime_config(),
                                 transport=bus, poll_interval=.01)
        await runtime.start()
        try:
            await self.wait_runtime(runtime, samples=True)
            self.assertEqual(runtime.bridge.status, "normal")
            self.assertFalse(runtime.manager.suspended)
            self.assertEqual(bus.reads[:5], [(9, 1), (0, 9), (10, 11), (21, 4), (256, 11)])
            self.assertEqual(bus.writes, [])
            self.assertEqual(runtime.poller.snapshot()[259].value, 220)
        finally:
            await runtime.close()
        reads = list(bus.reads)
        await asyncio.sleep(.03)
        self.assertEqual(bus.reads, reads)
        self.assertTrue(bus.closed)
        self.assertTrue(runtime.manager.suspended)
        self.assertTrue(runtime.bridge.closed)
        self.assertTrue(runtime.statistics.closed)
        self.assertFalse(runtime.presence.started)
        self.assertGreater((await self.disk_data("statistics"))["successes"], 0)

    async def test_native_runtime_missing_inventory_never_provisions_or_polls(self):
        bus = self.runtime_bus()
        runtime = AirzoneRuntime(self.hass, self.entry_id, self.runtime_config(),
                                 transport=bus, poll_interval=.01)
        await runtime.start()
        try:
            await self.wait_runtime(runtime)
            self.assertEqual(runtime.bridge.status, "intervention_required")
            self.assertTrue(runtime.manager.suspended)
            self.assertIsNotNone(runtime.bridge.issue_id)
            self.assertEqual(bus.reads, [])
            self.assertEqual(bus.writes, [])
            for suffix in ("inventory", *JOURNALS):
                self.assertFalse(runtime.inventory._store(suffix).path.exists())
        finally:
            await runtime.close()
        self.assertTrue(bus.closed)

    async def test_native_runtime_config_entry_setup_and_unload(self):
        await self.inventory(self.hass).provision_new(switch_id=None, confirmed_new=True)
        entry = SimpleNamespace(entry_id=self.entry_id, unique_id=self.controller_id,
            data={"controller_id": self.controller_id, "host": "127.0.0.1", "zones": [1]},
            runtime_data=None)
        bus = self.runtime_bus()
        # Save the class before replacing its module binding.
        cls = AirzoneRuntime
        def factory(hass, entry_id, config):
            return cls(hass, entry_id, config, transport=bus, poll_interval=.01)
        from unittest.mock import AsyncMock
        entries = SimpleNamespace(async_forward_entry_setups=AsyncMock(),
                                  async_unload_platforms=AsyncMock(return_value=True))
        with patch.object(self.hass, "config_entries", entries), patch(
                "custom_components.airzone_flexa.runtime.AirzoneRuntime", side_effect=factory):
            self.assertTrue(await async_setup_entry(self.hass, entry))
            runtime = entry.runtime_data
            try:
                await self.wait_runtime(runtime, samples=True)
                self.assertEqual(runtime.bridge.status, "normal")
                entries.async_forward_entry_setups.assert_awaited_once_with(entry, ["climate", "select", "sensor", "binary_sensor", "button"])
            finally:
                self.assertTrue(await async_unload_entry(self.hass, entry))
            entries.async_unload_platforms.assert_awaited_once_with(entry, ["climate", "select", "sensor", "binary_sensor", "button"])
        self.assertIsNone(entry.runtime_data)
        self.assertTrue(bus.closed)

    async def test_native_runtime_config_rejects_unbound_identity_and_unit_polling(self):
        entry = SimpleNamespace(entry_id=self.entry_id, unique_id="other",
            data={"controller_id": self.controller_id, "host": "127.0.0.1", "zones": [1]})
        from homeassistant.exceptions import ConfigEntryNotReady
        with self.assertRaises(ConfigEntryNotReady):
            await async_setup_entry(self.hass, entry)
        entry.unique_id = self.controller_id
        entry.data["read_mode"] = "invalid"
        with self.assertRaises(ConfigEntryNotReady):
            await async_setup_entry(self.hass, entry)
        self.assertFalse(self.inventory(self.hass)._store("inventory").path.exists())

    def bound_runtime_config(self):
        host = "192.168.1.94"
        return RuntimeConfig(endpoint_identity(host, 502, 1), host, (1,))

    async def test_native_installation_authorization_is_consumed_once(self):
        config = self.bound_runtime_config()
        self.assertTrue(binding_valid(config))
        with self.assertRaises(ValueError):
            await authorize_new(self.hass, config)
        token = await authorize_new(self.hass, config, confirmed=True)
        self.assertTrue(await provision_once(self.hass, self.entry_id, config, token))
        inventory = JournalInventory(self.hass, self.entry_id, controller_id=config.controller_id)
        await inventory.validate()
        self.assertFalse(await provision_once(self.hass, self.entry_id, config, token))
        with self.assertRaises(StorageError):
            await provision_once(self.hass, "different_entry", config, token)
        for suffix in ("inventory", *JOURNALS):
            await asyncio.to_thread(inventory._store(suffix).path.unlink)
        self.assertFalse(await provision_once(self.hass, self.entry_id, config, token))
        self.assertFalse(inventory._store("inventory").path.exists())

    async def test_native_installation_interrupted_provisioning_never_restarts(self):
        config = self.bound_runtime_config()
        token = await authorize_new(self.hass, config, confirmed=True)
        with patch.object(JournalInventory, "provision_new",
                          side_effect=StorageError("Interrupted initialization")):
            with self.assertRaises(StorageError):
                await provision_once(self.hass, self.entry_id, config, token)
        self.assertFalse(await provision_once(self.hass, self.entry_id, config, token))
        self.assertFalse(self.inventory(self.hass)._store("inventory").path.exists())

    async def test_native_installation_connection_validation_is_read_only(self):
        bus = self.runtime_bus()
        await validate_connection(bus, (1,))
        self.assertEqual(bus.reads, [(9, 1), (0, 1)])
        self.assertEqual(bus.writes, [])
        with self.assertRaises(ValueError):
            await validate_connection(bus, (1, 2))
        bus.words[0] = 2
        with self.assertRaises(ValueError):
            await validate_connection(bus, (1,))
        self.assertEqual(bus.writes, [])
        self.assertFalse(binding_valid(self.runtime_config()))

    async def test_native_configuration_flow_creates_bound_one_use_authority(self):
        from unittest.mock import AsyncMock, Mock
        flow = AirzoneFlexaConfigFlow()
        flow.hass = self.hass
        flow.async_set_unique_id = AsyncMock()
        flow._abort_if_unique_id_configured = Mock()
        flow.async_create_entry = Mock(side_effect=lambda **kw: kw)
        flow.async_show_form = Mock(side_effect=lambda **kw: kw)
        bus = self.runtime_bus()
        data = {"host": "192.168.1.94", "port": 502, "device_id": 1,
                "zones": ["1"], "confirmed_new": False}
        with patch("custom_components.airzone_flexa.config_flow.create_transport", return_value=bus):
            result = await flow.async_step_user(data)
            self.assertEqual(result["errors"], {"confirmed_new": "confirmation_required"})
            self.assertEqual(bus.reads, [])
            result = await flow.async_step_user({**data, "confirmed_new": True})
        config = RuntimeConfig.from_entry(SimpleNamespace(
            unique_id=result["data"]["controller_id"], data=result["data"]))
        self.assertTrue(binding_valid(config))
        self.assertTrue(bus.closed)
        self.assertEqual(bus.writes, [])
        self.assertTrue(await provision_once(self.hass, self.entry_id, config,
                                            result["data"]["provision_token"]))
        self.assertFalse(await provision_once(self.hass, self.entry_id, config,
                                             result["data"]["provision_token"]))

    async def native_climate_fixture(self):
        from custom_components.airzone_flexa.climate import AirzoneZone
        from custom_components.airzone_flexa.select import AirzoneSystemMode
        await self.inventory(self.hass).provision_new(switch_id=None, confirmed_new=True)
        bus = self.runtime_bus()
        bus.words[266] = 234
        bus.words[256] = 0x806
        bus.words[0] = 0x8004
        runtime = AirzoneRuntime(self.hass, self.entry_id, self.runtime_config(),
                                 transport=bus, poll_interval=.01)
        await runtime.start()
        self.addAsyncCleanup(runtime.close)
        await self.wait_runtime(runtime, samples=True)
        return runtime, bus, AirzoneZone(runtime, 1), AirzoneSystemMode(runtime)

    async def test_native_climate_uses_burst_samples_without_optimistic_state(self):
        from homeassistant.components.climate import HVACMode
        runtime, bus, climate, mode = await self.native_climate_fixture()
        self.assertTrue(climate.available)
        self.assertEqual(climate.hvac_mode, HVACMode.AUTO)
        self.assertEqual(climate.native_temperature_unit, "°C")
        self.assertEqual(climate.native_current_temperature, 23.4)
        self.assertEqual(climate.native_target_temperature, 22.0)
        self.assertEqual((climate.min_temp, climate.max_temp), (18.0, 30.0))
        self.assertEqual(mode.current_option, "heat")
        self.assertEqual(bus.reads[:5], [(9, 1), (0, 9), (10, 11), (21, 4), (256, 11)])
        await climate.async_set_temperature(temperature=22.5)
        self.assertEqual(bus.words[259], 225)
        self.assertEqual(climate.native_target_temperature, 22.5)
        self.assertEqual(bus.writes, [(259, 225)])
        self.assertTrue(climate.available)

    async def test_native_climate_zone_and_global_commands_preserve_unrelated_bits(self):
        from homeassistant.components.climate import HVACMode
        runtime, bus, climate, mode = await self.native_climate_fixture()
        await climate.async_turn_off()
        self.assertEqual(bus.words[256], 0x802)
        self.assertEqual(climate.hvac_mode, HVACMode.OFF)
        self.assertEqual(bus.words[0], 0x8004)
        await climate.async_set_preset_mode("sleep")
        self.assertEqual(bus.words[256], 0x803)
        await climate.async_turn_on()
        self.assertEqual(bus.words[256], 0x807)
        await mode.async_select_option("cool")
        self.assertEqual(bus.words[0], 0x8001)
        self.assertEqual(mode.current_option, "cool")
        self.assertEqual(climate.hvac_mode, HVACMode.AUTO)

    async def test_native_climate_invalid_or_blocked_commands_never_write(self):
        from homeassistant.exceptions import HomeAssistantError
        from homeassistant.components.climate import HVACMode
        runtime, bus, climate, mode = await self.native_climate_fixture()
        for value in (17.5, 30.5, 22.1, float("nan")):
            with self.assertRaises(HomeAssistantError):
                await climate.async_set_temperature(temperature=value)
        with self.assertRaises(HomeAssistantError):
            await climate.async_set_hvac_mode(HVACMode.HEAT)
        runtime.manager.suspend(reason="startup")
        self.assertFalse(climate.available)
        self.assertFalse(mode.available)
        with self.assertRaises(HomeAssistantError):
            await climate.async_turn_on()
        with self.assertRaises(HomeAssistantError):
            await mode.async_select_option("off")
        self.assertEqual(bus.writes, [])

    async def test_native_climate_missing_or_stale_zone_samples_disable_control(self):
        from custom_components.airzone_flexa.poller import Sample
        from homeassistant.exceptions import HomeAssistantError
        runtime, bus, climate, mode = await self.native_climate_fixture()
        now = asyncio.get_running_loop().time()
        runtime.poller.samples[259] = Sample(None, now)
        self.assertTrue(climate.available)
        self.assertEqual(climate.native_target_temperature, 22.0)
        self.assertTrue(climate.extra_state_attributes["data_stale"])
        self.assertFalse(climate.extra_state_attributes["control_ready"])
        with self.assertRaises(HomeAssistantError):
            await climate.async_set_temperature(temperature=23)
        self.assertEqual(bus.writes, [])
        runtime.poller.last_good[259] = Sample(220, now - 1000)
        self.assertFalse(climate.available)
        self.assertIsNone(climate.native_target_temperature)
        runtime.poller._record(259, 220, now)
        runtime.poller._record(9, 0, now)
        self.assertFalse(climate.available)
        with self.assertRaises(HomeAssistantError):
            await climate.async_turn_off()
        self.assertEqual(bus.writes, [])

    async def test_native_platforms_create_one_climate_per_zone_and_one_global_mode(self):
        from custom_components.airzone_flexa.climate import async_setup_entry as setup_climate
        from custom_components.airzone_flexa.select import async_setup_entry as setup_select
        config = RuntimeConfig(self.controller_id, "127.0.0.1", (1, 3, 6))
        runtime = AirzoneRuntime(self.hass, self.entry_id, config, transport=self.runtime_bus())
        self.addAsyncCleanup(runtime.close)
        entry = SimpleNamespace(runtime_data=runtime)
        climates, modes = [], []
        await setup_climate(self.hass, entry, climates.extend)
        await setup_select(self.hass, entry, modes.extend)
        self.assertEqual([entity.zone for entity in climates], [1, 3, 6])
        self.assertEqual(len({entity.unique_id for entity in climates}), 3)
        self.assertEqual(len(modes), 1)
        self.assertTrue(all(not entity.should_poll for entity in [*climates, *modes]))
        self.assertTrue(all(not entity.available for entity in [*climates, *modes]))

    async def test_native_global_recovery_guided_end_to_end(self):
        startup, bus, switch = self.strict_startup()
        switch.entity_id = self.switch_id
        startup.manager.suspend(reason="startup")
        bridge = self.native_power_bridge(startup)
        self.addAsyncCleanup(bridge.close)
        bridge.publish(await bridge._route("intervention_required"))
        self.assertEqual(bridge.status, "global_recovery")
        registry = ir.async_get(bridge.hass)
        for action in ("archive", "power", "reconstruct", "approve", "restore", "retire", "release"):
            with self.subTest(action=action):
                old_id = bridge.issue_id
                self.assertTrue(registry.async_get_issue("airzone_flexa", old_id).is_fixable)
                flow = await self.make_native_flow(bridge)
                form = await flow.async_step_init()
                self.assertEqual(form["step_id"], "action")
                form = await flow.async_step_action({"action": action})
                if action == "approve":
                    self.assertEqual(form["step_id"], "source")
                    form = await flow.async_step_source({"source": "custom"})
                    self.assertEqual(form["step_id"], "custom")
                    form = await flow.async_step_custom({"zone_1_target": 22.0,
                        "zone_1_enabled": True, "zone_1_night": False})
                self.assertEqual(form["step_id"], "confirm")
                self.assertEqual((await flow.async_step_confirm({"confirmed": False}))["errors"],
                                 {"confirmed": "confirmation_required"})
                result = await flow.async_step_confirm({"confirmed": True})
                self.assertEqual(result["type"], "create_entry")
                self.assertNotEqual(bridge.issue_id, old_id)
                self.assertIsNone(registry.async_get_issue("airzone_flexa", old_id))
                if action != "release":
                    self.assertTrue(startup.manager.suspended)
                    self.assertEqual(bridge.status, "global_recovery")
        self.assertEqual(bridge.status, "degraded")
        self.assertIsNone(bridge.issue_id)
        self.assertFalse(startup.manager.suspended)
        self.assertEqual(bus.words[259], 220)
        self.assertEqual(switch.calls, [])

    async def test_native_global_recovery_stale_issue_and_compatible_approval(self):
        startup, bus, switch, original, review = await self.global_settings_fixture(saved_approval=True)
        bridge = self.native_power_bridge(startup)
        self.addAsyncCleanup(bridge.close)
        bridge.publish("global_recovery")
        old_id = bridge.issue_id
        first = await self.make_native_flow(bridge)
        second = await self.make_native_flow(bridge)
        for flow in (first, second):
            flow.context["source"] = "repair_test"
            await flow.async_step_init()
            form = await flow.async_step_action({"action": "approve"})
            self.assertEqual(form["step_id"], "source")
            self.assertEqual((await flow.async_step_source({"source": "live"}))["errors"],
                             {"source": "invalid_source"})
            form = await flow.async_step_source({"source": "saved_approval"})
            self.assertEqual(form["step_id"], "confirm")
            self.assertEqual(flow.source, "repair_test")
            self.assertEqual(flow.selected_settings_source, "saved_approval")
        self.assertEqual((await first.async_step_confirm({"confirmed": True}))["type"], "create_entry")
        self.assertNotEqual(bridge.issue_id, old_id)
        self.assertEqual((await second.async_step_confirm({"confirmed": True}))["type"], "abort")
        record = await review.record.load()
        self.assertEqual(record["settings_approval"]["source"], "saved_approval")
        self.assertEqual(bus.words[259], 230)
        self.assertEqual(switch.calls, [])

    async def test_native_global_recovery_pending_on_precedes_archive_review(self):
        startup, bus, switch, original, repair = await self.global_power_fixture(pending=True)
        # Simulate the outstanding power obligation, not an already ON switch.
        switch.enabled = False
        bridge = self.native_power_bridge(startup)
        self.addAsyncCleanup(bridge.close)
        bridge.publish("global_recovery")
        flow = await self.make_native_flow(bridge)
        await flow.async_step_init()
        self.assertEqual(flow.actions, ("retry_on",))
        self.assertEqual((await flow.async_step_action({"action": "power"}))["errors"],
                         {"action": "invalid_source"})
        form = await flow.async_step_action({"action": "retry_on"})
        self.assertEqual(form["step_id"], "confirm")
        self.assertEqual((await flow.async_step_confirm({"confirmed": True}))["type"], "create_entry")
        self.assertEqual(switch.calls, [True])
        self.assertFalse(await startup.journal.pending())
        self.assertEqual(bridge.status, "global_recovery")
        self.assertEqual(await repair.record.load(), original)

    async def test_native_global_recovery_lost_record_remains_blocked(self):
        startup, bus, switch, original, reconstruction = await self.global_reconstruction_fixture()
        await reconstruction.reconstruct(await reconstruction.preview(), confirmed=True)
        await asyncio.to_thread(reconstruction.record.store.path.unlink)
        bridge = self.native_power_bridge(startup)
        self.addAsyncCleanup(bridge.close)
        bridge.publish(await bridge._route("intervention_required"))
        self.assertEqual(bridge.status, "global_blocked")
        self.assertFalse(ir.async_get(bridge.hass).async_get_issue(
            "airzone_flexa", bridge.issue_id).is_fixable)
        self.assertIsNone(await reconstruction.record.load())
        self.assertTrue(startup.manager.suspended)
        self.assertEqual(switch.calls, [])

    async def test_native_diagnostic_platforms_are_passive_and_redacted(self):
        from custom_components.airzone_flexa.sensor import async_setup_entry as sensors_setup
        from custom_components.airzone_flexa.binary_sensor import async_setup_entry as binary_setup
        from custom_components.airzone_flexa.diagnostics import async_get_config_entry_diagnostics
        runtime, bus, climate, mode = await self.native_climate_fixture()
        entry = SimpleNamespace(runtime_data=runtime, data={"provision_token": "secret"})
        sensors, binary = [], []
        await sensors_setup(self.hass, entry, sensors.extend)
        await binary_setup(self.hass, entry, binary.extend)
        before = list(bus.reads)
        values = {s.key: s.native_value for s in sensors if hasattr(s, "key")}
        self.assertEqual(values["status"], "normal")
        self.assertEqual(values["presence_bitmap"], 1)
        self.assertGreaterEqual(values["operations"], 3)
        self.assertEqual(values["errors"], 0)
        self.assertEqual(values["success_rate"], 100)
        self.assertEqual(values["tacto_losses"], 0)
        from custom_components.airzone_flexa.binary_sensor import TactoPresence, ZoneFlag
        from custom_components.airzone_flexa.sensor import ZoneRegister
        self.assertEqual(len(binary), 4)
        self.assertEqual(len(sensors), 9 + 1 + 24 + 6)
        presence = next(entity for entity in binary if isinstance(entity, TactoPresence))
        self.assertTrue(presence.is_on)
        flags = {entity._attr_translation_key: entity for entity in binary
                 if isinstance(entity, ZoneFlag)}
        self.assertEqual({key: entity.is_on for key, entity in flags.items()},
                         {"zone_enabled": True, "zone_night": False,
                          "zone_schedules_disabled": True})
        registers = {entity._attr_translation_key: entity for entity in sensors
                     if isinstance(entity, ZoneRegister)}
        self.assertEqual({key: entity.native_value for key, entity in registers.items()},
                         {"zone_state_word": 0x806,
                          "zone_master_word": bus.words.get(260, 0),
                          "zone_minimum": 18.0, "zone_maximum": 30.0,
                          "zone_target": 22.0, "zone_current": 23.4})
        self.assertTrue(all(entity.available for entity in (*flags.values(), *registers.values())))
        report = await async_get_config_entry_diagnostics(self.hass, entry)
        encoded = json.dumps(report)
        for private in (self.controller_id, self.entry_id, "127.0.0.1", "secret"):
            self.assertNotIn(private, encoded)
        self.assertEqual(bus.reads, before)
        self.assertEqual(bus.writes, [])
        runtime.manager.suspend(reason="startup")
        for entity in binary:
            self.assertFalse(entity.available)
            self.assertIsNone(entity.is_on)
        for entity in registers.values():
            self.assertFalse(entity.available)
            self.assertIsNone(entity.native_value)
        self.assertTrue(sensors[0].available)
        self.assertEqual(bus.reads, before)
        self.assertEqual(bus.writes, [])

    async def test_native_notification_transitions_deduplicated_and_failure_isolated(self):
        from custom_components.airzone_flexa.supervision import TransitionNotifications
        from unittest.mock import AsyncMock
        runtime, bus, climate, mode = await self.native_climate_fixture()
        notifications = TransitionNotifications(self.hass, "notify.mobile_app_test")
        self.addAsyncCleanup(notifications.close)
        send = AsyncMock(side_effect=[OSError("unavailable"), None, None])
        # ServiceRegistry uses slots; patch the class method, not the instance.
        with patch.object(type(self.hass.services), "async_call", send):
            notifications.start()
            notifications.observe(runtime)
            runtime.presence.tracker.observe(0)
            notifications.observe(runtime)
            notifications.observe(runtime)
            await asyncio.wait_for(notifications.queue.join(), 1)
            runtime.presence.tracker.observe(1)
            notifications.observe(runtime)
            notifications.observe(runtime)
            await asyncio.wait_for(notifications.queue.join(), 1)
            self.assertEqual(send.await_count, 2)
            self.assertIn("loss confirmed", send.await_args_list[0].args[2]["message"])
            self.assertIn("returned", send.await_args_list[1].args[2]["message"])
            self.assertTrue(runtime.control_available)
            self.assertEqual(bus.writes, [])
            await notifications.close()
        self.assertIsNone(notifications.task)

    async def test_native_notifications_are_optional_and_service_is_restricted(self):
        from custom_components.airzone_flexa.supervision import (
            TransitionNotifications, valid_notification_service)
        for value in ("", "notify.mobile_app_phone"):
            self.assertTrue(valid_notification_service(value))
        for value in ("switch.turn_off", "notify.notify", "notify.mobile_app_", "bad"):
            self.assertFalse(valid_notification_service(value))
        notifications = TransitionNotifications(self.hass, "")
        notifications.start()
        self.assertIsNone(notifications.task)
        await notifications.close()

    async def test_native_diagnostic_statistics_survive_runtime_restart(self):
        from custom_components.airzone_flexa.sensor import AirzoneDiagnostic
        runtime, bus, climate, mode = await self.native_climate_fixture()
        before = AirzoneDiagnostic(runtime, "operations").native_value
        self.assertGreater(before, 0)
        await runtime.close()
        fresh = AirzoneRuntime(self.hass, self.entry_id, self.runtime_config(),
                               transport=self.runtime_bus(), poll_interval=.01)
        self.addAsyncCleanup(fresh.close)
        await fresh.start()
        await self.wait_runtime(fresh, samples=True)
        self.assertGreater(AirzoneDiagnostic(fresh, "operations").native_value, before)
        self.assertEqual(AirzoneDiagnostic(fresh, "errors").native_value, 0)

    async def manual_native_fixture(self):
        self.switch_id = None
        hass = self.new_hass()
        inventory = self.inventory(hass)
        await inventory.provision_new(switch_id=None, confirmed_new=True)
        journals = inventory.open_journals(switch_id=None, zones=(1,))
        bus = self.runtime_bus()
        manager = CommandManager(bus)
        async def sleep(seconds):
            await asyncio.sleep(0)
        executor = MaintenanceExecutor(manager, journals.legacy, sleep=sleep)
        recovery = DurableRecovery(manager, None, executor, (1,),
            journals.checkpoints, journals.power, controller_id=self.controller_id,
            switch_id=None, sleep=sleep)
        checkpoint = await recovery.prepare_manual(self.settings, approved_mode=4)
        startup = DurableStartup(manager, None, journals.power, recovery,
            journals.checkpoints, journals.legacy, journals.incidents, inventory=inventory)
        self.assertEqual(await startup.run(), "await_manual_confirmation")
        bridge = self.native_power_bridge(startup)
        self.addAsyncCleanup(bridge.close)
        bridge.publish("await_manual_confirmation")
        return startup, bus, checkpoint, bridge

    async def test_native_manual_recovery_confirms_and_restores_without_switch(self):
        startup, bus, checkpoint, bridge = await self.manual_native_fixture()
        bus.words[259] = 230
        flow = await self.make_native_flow(bridge)
        form = await flow.async_step_init()
        self.assertEqual(form["step_id"], "confirm")
        self.assertIn("22.0", form["description_placeholders"]["settings"])
        self.assertEqual((await flow.async_step_confirm({"action": "restore",
            "confirmed": False}))["errors"], {"confirmed": "confirmation_required"})
        self.assertEqual(bus.writes, [])
        result = await flow.async_step_confirm({"action": "restore", "confirmed": True})
        self.assertEqual(result["type"], "create_entry")
        self.assertEqual(bridge.status, "normal")
        self.assertIsNone(await startup.checkpoints.load())
        self.assertEqual(bus.words[259], 220)
        self.assertFalse(startup.manager.suspended)

    async def test_native_manual_cancel_only_when_saved_settings_match(self):
        startup, bus, checkpoint, bridge = await self.manual_native_fixture()
        bus.words[259] = 230
        flow = await self.make_native_flow(bridge)
        await flow.async_step_init()
        result = await flow.async_step_confirm({"action": "cancel", "confirmed": True})
        self.assertEqual(result["type"], "abort")
        self.assertEqual(await startup.checkpoints.load(), checkpoint)
        self.assertTrue(startup.manager.suspended)
        self.assertEqual(bus.writes, [])
        bus.words[259] = 220
        bus.words[256] = checkpoint.settings[0].state
        flow = await self.make_native_flow(bridge)
        await flow.async_step_init()
        result = await flow.async_step_confirm({"action": "cancel", "confirmed": True})
        self.assertEqual(result["type"], "create_entry")
        self.assertEqual(bridge.status, "normal")
        self.assertEqual(bus.writes, [])

    async def test_native_legacy_and_interrupted_preparation_review_without_cut(self):
        for status in ("legacy_recovery", "interrupted_preparation"):
            with self.subTest(status=status):
                self.entry_id = status
                journals = await self.provision_inventory()
                if status == "legacy_recovery":
                    await journals.legacy.save([asdict(z) for z in self.settings])
                else:
                    await self.seed_checkpoint("prepared")
                startup, bus, switch = self.strict_startup()
                self.assertEqual(await startup.run(), status)
                bridge = self.native_settings_bridge(startup, switch)
                self.addAsyncCleanup(bridge.close)
                bridge.publish(status)
                flow = await self.make_native_flow(bridge)
                form = await flow.async_step_init()
                self.assertEqual(form["step_id"], "zone")
                source = "2" if status == "legacy_recovery" else "1"
                form = await flow.async_step_zone({"source": source})
                self.assertEqual(form["step_id"], "confirm")
                self.assertEqual((await flow.async_step_confirm({"confirmed": True}))["type"],
                                 "create_entry")
                self.assertEqual(bridge.status, "normal")
                self.assertIsNone(await startup.checkpoints.load())
                self.assertIsNone(await startup.legacy.load())
                self.assertEqual(bus.words[259], 220)
                self.assertEqual(switch.calls, [])
                self.assertFalse(startup.manager.suspended)

    async def test_native_notifications_use_home_assistant_french_language(self):
        from custom_components.airzone_flexa.supervision import TransitionNotifications
        from unittest.mock import AsyncMock
        runtime, bus, climate, mode = await self.native_climate_fixture()
        self.hass.config.language = "fr"
        notifications = TransitionNotifications(self.hass, "notify.mobile_app_test")
        self.addAsyncCleanup(notifications.close)
        send = AsyncMock()
        with patch.object(type(self.hass.services), "async_call", send):
            notifications.start()
            notifications.observe(runtime)
            runtime.presence.tracker.observe(0)
            notifications.observe(runtime)
            await asyncio.wait_for(notifications.queue.join(), 1)
            self.assertEqual(send.await_count, 1)
            self.assertIn("perte du Tacto confirmée", send.await_args.args[2]["message"])
            await notifications.close()
