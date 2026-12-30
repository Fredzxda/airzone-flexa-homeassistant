"""Production Modbus transport + native runtime + real HA journals over TCP."""
import asyncio
import sys
from tempfile import TemporaryDirectory
from dataclasses import replace
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.airzone_flexa.climate import AirzoneZone
from custom_components.airzone_flexa.button import MaintenanceRequest
from custom_components.airzone_flexa.repairs import async_create_fix_flow
from custom_components.airzone_flexa.select import AirzoneSystemMode
from custom_components.airzone_flexa.diagnostics import async_get_config_entry_diagnostics
from custom_components.airzone_flexa.journal_inventory import JournalInventory
from custom_components.airzone_flexa.modbus_client import ModbusTransport, create_transport
from custom_components.airzone_flexa.command_manager import TransportError
from custom_components.airzone_flexa.power import PowerError
from custom_components.airzone_flexa.recovery_checkpoint import RecoveryCheckpoint
from custom_components.airzone_flexa.restoration import ZoneSettings
from custom_components.airzone_flexa.runtime import AirzoneRuntime, RuntimeConfig
from tests.fixtures.flexa_tcp import FlexaTCP


class TCPRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.hass = HomeAssistant(directory.name)
        self.addCleanup(self.hass.import_executor.shutdown)
        self.server = await FlexaTCP().start()
        self.addAsyncCleanup(self.server.close)
        self.config = RuntimeConfig("test-controller", "127.0.0.1",
                                    tuple(range(1, 7)), port=self.server.port)
        self.entry_id = "tcp_test"
        self.inventory = JournalInventory(self.hass, self.entry_id,
                                          controller_id=self.config.controller_id)

    async def until(self, condition, *, timeout=15):
        async with asyncio.timeout(timeout):
            while not condition():
                await asyncio.sleep(.01)

    def trace(self, phase, runtime):
        print(f"\n[system phase] {phase}; status={runtime.bridge.status}; "
              f"suspensions={sorted(runtime.manager.suspension_reasons)}; "
              f"requests={len(self.server.requests)}; "
              f"power_events={self.server.power_events}; "
              f"connections={len(self.server.connections)}",
              file=sys.stderr, flush=True)

    async def runtime(self, *, provision=True, electrical=False):
        if provision:
            await self.inventory.provision_new(switch_id=self.config.switch_id,
                                               confirmed_new=True)
        # Ordinary tests retain the production 200 ms gap. Electrical tests
        # retain real TCP, but shorten pacing/settle delays to cover all stages.
        transport = (create_transport(self.config.host, port=self.config.port, gap=.005,
                     modbus_backend=self.config.modbus_backend, transport_mode=self.config.transport_mode)
                     if electrical else None)
        runtime = AirzoneRuntime(self.hass, self.entry_id, self.config,
                                 transport=transport, poll_interval=.02)
        self.addAsyncCleanup(runtime.close)
        if electrical:
            runtime.test_delays = []
            async def fast_sleep(seconds):
                runtime.test_delays.append(seconds)
                await asyncio.sleep(0)
            runtime.power.sleep = fast_sleep
            runtime.recovery.sleep = fast_sleep
            runtime.recovery.executor.sleep = fast_sleep
            # A simulated controller boots immediately. Never spend the
            # production three-minute return window on a failed test.
            runtime.recovery.wait_seconds = 10
        await runtime.start()
        return runtime

    async def ready(self, runtime):
        await self.until(lambda: all(runtime.zone_available(z) for z in self.config.zones))
        self.assertEqual(runtime.bridge.status, "normal")

    async def test_configured_inter_operation_delay_bounds_and_defaults(self):
        from custom_components.airzone_flexa.read_mode import normalize_gap_ms
        self.assertEqual(self.config.inter_operation_delay_ms, 200)
        for value in (200, 500.0, 1000):
            self.assertEqual(normalize_gap_ms(value), int(value))
        for value in (True, False, 0, 199, 1001, 200.5, "500", None,
                      float("nan"), float("inf")):
            with self.subTest(value=value), self.assertRaises(ValueError):
                normalize_gap_ms(value)
        for value in (0, 199, 1001, 200.5, True):
            with self.subTest(value=value), self.assertRaises(ValueError):
                replace(self.config, inter_operation_delay_ms=value)
        self.config = replace(self.config, inter_operation_delay_ms=500)
        runtime = await self.runtime()
        self.assertEqual(runtime.transport.gap, .5)
        self.assertAlmostEqual(runtime.poller.read_timeout, 4.3)
        await self.ready(runtime)
        self.assertTrue(all(b.time - a.time >= .495
                            for a, b in zip(self.server.requests, self.server.requests[1:])))
        diagnostic = await async_get_config_entry_diagnostics(
            self.hass, SimpleNamespace(runtime_data=runtime))
        self.assertEqual(diagnostic["configuration"]["inter_operation_delay_ms"], 500)

    async def test_six_zone_polling_wire_addresses_and_real_pacing(self):
        runtime = await self.runtime()
        await self.ready(runtime)
        expected = [(3, 9, 1), (3, 0, 9), (3, 10, 11), (3, 21, 4)] + [(3, z * 256, 11) for z in range(1, 7)]
        requests = self.server.requests
        self.assertEqual([(r.function, r.address, r.argument) for r in requests], expected)
        self.assertTrue(all(r.unit == 1 for r in requests))
        # Requests are paced after completion. Allow 5 ms measurement margin.
        for first, second in zip(requests, requests[1:]):
            self.assertGreaterEqual(second.time - first.time, .195)
        for z in range(1, 7):
            entity = AirzoneZone(runtime, z)
            self.assertTrue(entity.available)
            self.assertEqual(entity.native_target_temperature, (210 + z * 5) / 10)
            self.assertEqual(entity.native_current_temperature, (200 + z * 3) / 10)
        before = len(requests)
        await async_get_config_entry_diagnostics(self.hass, SimpleNamespace(runtime_data=runtime))
        self.assertEqual(len(requests), before)
        await runtime.close()
        await asyncio.sleep(.3)
        self.assertEqual(len(requests), before)

    async def test_concurrent_zone_commands_and_shared_mode_verified_on_wire(self):
        runtime = await self.runtime()
        await self.ready(runtime)
        entities = [AirzoneZone(runtime, z) for z in range(1, 7)]
        await asyncio.gather(*(entity.async_set_temperature(temperature=22 + i * .5)
                               for i, entity in enumerate(entities)))
        for i, entity in enumerate(entities):
            self.assertEqual(self.server.words[256 * (i + 1) + 3], 220 + i * 5)
            self.assertEqual(entity.native_target_temperature, 22 + i * .5)
        await entities[-1].async_turn_off()
        self.assertEqual(self.server.words[1536], 0x802)
        await AirzoneSystemMode(runtime).async_select_option("cool")
        self.assertEqual(self.server.words[0], 0x8001)
        writes = [r for r in self.server.requests if r.function == 6]
        self.assertTrue(all(r.address in {0, 1536, *(z * 256 + 3 for z in range(1, 7))}
                            for r in writes))
        self.assertTrue(all(b.time - a.time >= .195
                            for a, b in zip(self.server.requests, self.server.requests[1:])))

    async def test_missing_tacto_returns_without_unit_fallback_or_other_zone_loss(self):
        runtime = await self.runtime()
        await self.ready(runtime)
        entity = AirzoneZone(runtime, 6)
        self.server.presence(range(1, 6))
        runtime.poller.next_health = 0
        await self.until(lambda: not entity.available)
        self.assertTrue(runtime.zone_available(1))
        self.assertEqual(runtime.presence.tracker.records[6].loss_count, 1)
        before = len(self.server.requests)
        with self.assertRaises(HomeAssistantError):
            await entity.async_turn_on()
        self.assertEqual(len(self.server.requests), before)
        self.server.presence(range(1, 7))
        runtime.poller.next_health = 0
        await self.until(lambda: entity.available)
        self.assertEqual(runtime.presence.tracker.records[6].loss_count, 1)
        self.assertIsNotNone(runtime.presence.tracker.records[6].last_return_at)
        self.assertFalse(any(r.function == 6 for r in self.server.requests))
        self.assertTrue(all(r.argument == 11 for r in self.server.requests
                            if r.function == 3 and r.address >= 256))

    async def test_rejected_burst_invalidates_only_zone_and_never_falls_back(self):
        runtime = await self.runtime()
        await self.ready(runtime)
        from custom_components.airzone_flexa.sensor import ZoneRegister
        from custom_components.airzone_flexa.binary_sensor import ZoneFlag
        from custom_components.airzone_flexa.registers import ZONE_MASTER, ENABLED_MASK
        master = ZoneRegister(runtime, 6, "zone_master_word", ZONE_MASTER)
        enabled = ZoneFlag(runtime, 6, "zone_enabled", ENABLED_MASK)
        self.assertEqual(master.native_value, 0)
        self.assertTrue(enabled.is_on)
        before = len(self.server.requests)
        self.assertTrue(master.available)
        self.assertTrue(enabled.available)
        self.assertEqual(len(self.server.requests), before)
        self.server.reject_bursts.add(1536)
        runtime.poller.due[1536] = 0
        await self.until(lambda: not runtime.zone_available(6))
        self.assertTrue(master.available)
        self.assertEqual(master.native_value, 0)
        self.assertTrue(master.extra_state_attributes["data_stale"])
        entity = AirzoneZone(runtime, 6)
        self.assertTrue(entity.available)
        self.assertTrue(entity.extra_state_attributes["data_stale"])
        with self.assertRaises(HomeAssistantError):
            await entity.async_turn_on()
        self.assertFalse(enabled.available)
        self.assertIsNone(enabled.is_on)
        self.assertIsNone(runtime.sample(1540))
        self.assertTrue(runtime.zone_available(5))
        self.assertTrue(all(r.argument == 11 for r in self.server.requests
                            if r.function == 3 and r.address >= 256))
        self.server.reject_bursts.clear()
        runtime.poller.due[1536] = 0
        await self.until(lambda: runtime.zone_available(6))
        self.assertTrue(master.available)
        self.assertTrue(enabled.is_on)
        self.assertGreaterEqual(runtime.manager.statistics.cumulative_snapshot()["errors_by_address"][1536], 1)

    async def test_transport_disconnect_reconnect_and_unverified_write(self):
        runtime = await self.runtime()
        await self.ready(runtime)
        self.server.online = False
        runtime.poller.next_health = 0
        await self.until(lambda: not runtime.zone_available(1))
        self.assertEqual(runtime.poller.health.state, "communication_lost")
        entity = AirzoneZone(runtime, 1)
        self.assertTrue(entity.available)
        self.assertTrue(entity.extra_state_attributes["data_stale"])
        self.assertFalse(runtime.maintenance_available)
        self.assertIn(21, runtime.poller.last_good)
        self.assertNotIn(21, runtime.poller.due)
        old_sample = runtime.poller.last_good[259]
        # An expired display value cannot be renewed by a failed probe.
        runtime.poller.last_good[259] = replace(old_sample, timestamp=old_sample.timestamp - 61)
        self.assertFalse(entity.available)
        self.server.online = True
        runtime.poller.next_health = 0
        await self.ready(runtime)
        self.assertTrue(entity.available)
        self.assertFalse(entity.extra_state_attributes["data_stale"])
        # Readback differs even though the simulator acknowledges FC06.
        self.server.ignore_writes.add(259)
        old = self.server.words[259]
        result = await runtime.manager.execute(259, value=245, max_attempts=1,
                                                timeout=4, presence_mask=1)
        self.assertNotEqual(result.status, "confirmed")
        self.assertEqual(self.server.words[259], old)
        self.assertEqual(AirzoneZone(runtime, 1).native_target_temperature, old / 10)

    async def test_existing_runtime_restart_persists_statistics_and_never_provisions(self):
        first = await self.runtime()
        await self.ready(first)
        successes = first.manager.statistics.cumulative.successes
        await first.close()
        fresh = await self.runtime(provision=False)
        await self.ready(fresh)
        self.assertGreater(fresh.manager.statistics.cumulative.successes, successes)
        self.assertFalse(any(r.function == 6 for r in self.server.requests))
        await fresh.close()
        await asyncio.to_thread(self.inventory._store("power").path.unlink)
        blocked = await self.runtime(provision=False)
        await self.until(lambda: blocked.bridge.status is not None)
        self.assertTrue(blocked.manager.suspended)
        self.assertFalse(blocked.control_available)
        self.assertFalse(self.inventory._store("power").path.exists())
        self.assertFalse(any(r.function == 6 for r in self.server.requests))

    async def electrical_fixture(self, *, initial="on", on_failure=False):
        """Actual HA service registry and EntityPowerSwitch, no service mock."""
        self.config = replace(self.config, switch_id="switch.flexa_simulator")
        await self.inventory.provision_new(switch_id=self.config.switch_id,
                                           confirmed_new=True)
        journals = self.inventory.open_journals(switch_id=self.config.switch_id,
                                                zones=self.config.zones)
        self.hass.states.async_set(self.config.switch_id, initial)
        self.electrical_calls = []
        self.electrical_evidence = []
        self.on_failure = on_failure

        async def service(call):
            enabled = call.service == "turn_on"
            self.electrical_calls.append(enabled)
            marker = await journals.power.raw_marker()
            checkpoint = await journals.checkpoints.load()
            self.electrical_evidence.append((enabled, marker, checkpoint))
            self.assertEqual(call.data["entity_id"], self.config.switch_id)
            if not enabled:
                self.assertTrue(marker["pending"])
                self.assertEqual(marker["switch_id"], self.config.switch_id)
                self.assertEqual(checkpoint.stage, "power_started")
            if enabled and self.on_failure:
                raise HomeAssistantError("Simulated unavailable switch")
            self.server.set_power(enabled)
            self.hass.states.async_set(self.config.switch_id, "on" if enabled else "off")

        self.hass.services.async_register("switch", "turn_on", service)
        self.hass.services.async_register("switch", "turn_off", service)
        settings = tuple(ZoneSettings(z, self.server.words[z * 256 + 1],
            self.server.words[z * 256 + 2], self.server.words[z * 256 + 3],
            self.server.words[z * 256]) for z in self.config.zones)
        return journals, settings

    async def seed_started_checkpoint(self, journals, settings):
        checkpoint = RecoveryCheckpoint(self.config.controller_id,
            self.config.switch_id, 4, settings)
        await journals.checkpoints.save(checkpoint, expected=None)
        started = checkpoint.advance("power_started")
        await journals.checkpoints.save(started, expected=checkpoint)
        await journals.power.mark_pending(True)
        return started

    def assert_restored(self, settings):
        for z in settings:
            base = z.zone * 256
            self.assertEqual(self.server.words[base + 3], z.target)
            self.assertEqual(self.server.words[base] & 5, z.state & 5)
            self.assertEqual(self.server.words[base] & ~5, z.state & ~5)
            self.assertEqual(self.server.words[base + 1], z.minimum)
            self.assertEqual(self.server.words[base + 2], z.maximum)

    async def test_prepared_checkpoint_after_restart_can_be_recovered_by_button(self):
        with patch("custom_components.airzone_flexa.runtime.binding_valid", return_value=True):
            journals, settings = await self.electrical_fixture()
            checkpoint = RecoveryCheckpoint(self.config.controller_id,
                self.config.switch_id, 4, settings)
            await journals.checkpoints.save(checkpoint, expected=None)
            self.server.presence(())
            runtime = await self.runtime(provision=False, electrical=True)
            await self.until(lambda: runtime.bridge.status == "interrupted_preparation")
            runtime.poller.health_interval = .2
            runtime.guard.stable_after = .1
            runtime.prepared_next_probe = 0
            button = MaintenanceRequest(runtime)
            await self.until(lambda: button.available and not runtime.startup.lock.locked())
            self.assertEqual(self.electrical_calls, [])
            self.assertFalse(runtime.control_available)
            self.assertFalse(any(r.function == 6 for r in self.server.requests))
            self.assertEqual(await journals.checkpoints.load(), checkpoint)
            await button.async_press()
            self.assertFalse(button.available)
            async with asyncio.timeout(30):
                await asyncio.shield(runtime.maintenance_task)
            self.assertEqual(self.electrical_calls, [False, True])
            self.assertEqual(self.electrical_evidence[0][2], checkpoint.advance("power_started"))
            self.assert_restored(settings)
            self.assertFalse(await journals.power.pending())
            self.assertIsNone(await journals.checkpoints.load())
            await self.ready(runtime)

    async def test_four_zone_prepared_recovery_retries_post_power_exception_without_second_cut(self):
        self.config = replace(self.config, zones=(1, 2, 3, 4))
        with patch("custom_components.airzone_flexa.runtime.binding_valid", return_value=True):
            journals, settings = await self.electrical_fixture()
            checkpoint = RecoveryCheckpoint(self.config.controller_id,
                self.config.switch_id, 4, settings)
            await journals.checkpoints.save(checkpoint, expected=None)
            self.server.presence(())
            runtime = await self.runtime(provision=False, electrical=True)
            await self.until(lambda: runtime.bridge.status == "interrupted_preparation")
            runtime.poller.health_interval = .2
            runtime.guard.stable_after = .1
            runtime.manager.retry_delay = .01
            runtime.automatic.delays = (.5,)
            runtime.prepared_next_probe = 0
            failures = []
            original = self.server._respond

            def respond(unit, function, address, argument):
                if (self.server.power_events == [False, True]
                        and function == 3 and address == 258 and len(failures) < 6):
                    failures.append(address)
                    return bytes((0x83, 3))
                return original(unit, function, address, argument)

            self.server._respond = respond
            button = MaintenanceRequest(runtime)
            await self.until(lambda: button.available and not runtime.startup.lock.locked())
            states = []
            unsubscribe = runtime.subscribe(lambda: states.append(runtime.bridge.status))
            self.addCleanup(unsubscribe)
            await button.async_press()
            await self.until(lambda: runtime.bridge.status == "waiting_retry")
            self.assertEqual(failures, [258] * 6)
            self.assertEqual((await journals.checkpoints.load()).stage, "power_restored")
            self.assertEqual(self.electrical_calls, [False, True])
            self.assertFalse(runtime.control_available)
            self.assertFalse(any(r.function == 6 for r in self.server.requests))
            await self.ready(runtime)
            self.assertIn("recovering", states)
            self.assertIn("waiting_retry", states)
            self.assertIn("normal", states)
            self.assertEqual(runtime.automatic.retries, 1)
            self.assertEqual(self.electrical_calls, [False, True])
            self.assertEqual(self.server.power_events, [False, True])
            self.assertFalse(await journals.power.pending())
            self.assertIsNone(await journals.checkpoints.load())
            self.assert_restored(settings)
            self.assertFalse(runtime.manager.suspended)
            self.assertTrue(all(AirzoneZone(runtime, z).available for z in self.config.zones))

    async def blocked_recovery_fixture(self, *, waiting=False):
        """Persist a post-power obligation and reach waiting or exhausted retry."""
        self.config = replace(self.config, zones=(1, 2, 3, 4))
        journals, settings = await self.electrical_fixture()
        checkpoint = RecoveryCheckpoint(self.config.controller_id,
            self.config.switch_id, 4, settings)
        await journals.checkpoints.save(checkpoint, expected=None)
        started = checkpoint.advance("power_started")
        await journals.checkpoints.save(started, expected=checkpoint)
        restored = started.advance("power_restored")
        await journals.checkpoints.save(restored, expected=started)
        self.server.presence(self.config.zones)
        for z in self.config.zones:
            self.server.words[z * 256 + 3] = 230
            self.server.words[z * 256] &= ~5
        original = self.server._respond

        def respond(unit, function, address, argument):
            if function == 3 and address == 258:
                return bytes((0x83, 3))
            return original(unit, function, address, argument)

        self.server._respond = respond
        runtime = await self.runtime(provision=False, electrical=True)
        runtime.manager.retry_delay = .01
        runtime.automatic.delays = (30,) if waiting else (.05,)
        runtime.poller.health_interval = .2
        await self.until(lambda: runtime.bridge.status == (
            "waiting_retry" if waiting else "retry_exhausted"))
        self.assertEqual(await journals.checkpoints.load(), restored)
        self.assertEqual(runtime.automatic.retries, 0 if waiting else 1)
        self.assertFalse(runtime.control_available)
        self.assertEqual(self.electrical_calls, [])
        return runtime, journals, settings, restored, original

    async def test_abandon_blocked_restoration_archives_and_resumes_without_cut(self):
        from custom_components.airzone_flexa.button import AbandonRestoration
        from custom_components.airzone_flexa.verified_store import VerifiedStore
        with patch("custom_components.airzone_flexa.runtime.binding_valid", return_value=True):
            runtime, journals, settings, checkpoint, original = await self.blocked_recovery_fixture()
            button = AbandonRestoration(runtime)
            self.assertTrue(button.available)
            # Persistent register error is intentionally left in place at admission.
            await button.async_press()
            self.assertIsNone(await journals.checkpoints.load())
            archive = VerifiedStore(self.hass, 1,
                f"airzone_flexa.{runtime.entry_id}.abandoned.{checkpoint.recovery_id}")
            self.assertEqual(await archive.async_load(), {
                "reason": "operator_abandoned", "checkpoint": checkpoint.export()})
            self.assertFalse(button.available)
            self.assertEqual(self.electrical_calls, [])
            self.assertFalse(any(r.function == 6 for r in self.server.requests))
            self.server._respond = original
            await self.ready(runtime)
            self.assertFalse(runtime.manager.suspended)
            self.assertEqual(self.server.words[259], 230)
            await runtime.close()
            fresh = await self.runtime(provision=False, electrical=True)
            await self.ready(fresh)
            self.assertEqual(self.server.words[259], 230)
            self.assertEqual(self.electrical_calls, [])

    async def test_abandon_refuses_pending_electrical_obligation(self):
        with patch("custom_components.airzone_flexa.runtime.binding_valid", return_value=True):
            runtime, journals, settings, checkpoint, original = await self.blocked_recovery_fixture()
            async with runtime.startup.lock:
                await journals.power.mark_pending(True)
            with self.assertRaises(HomeAssistantError):
                await runtime.async_abandon_restoration()
            self.assertEqual(await journals.checkpoints.load(), checkpoint)
            self.assertTrue(await journals.power.pending())
            self.assertFalse(runtime.control_available)
            self.assertEqual(self.electrical_calls, [])

    async def test_abandon_waiting_retry_cancels_timer_without_stopping_runtime(self):
        with patch("custom_components.airzone_flexa.runtime.binding_valid", return_value=True):
            runtime, journals, settings, checkpoint, original = await self.blocked_recovery_fixture(
                waiting=True)
            task = runtime.automatic.task
            self.assertTrue(runtime.automatic.waiting)
            self.assertTrue(runtime.abandon_restoration_available)
            await runtime.async_abandon_restoration()
            self.assertTrue(task.cancelled())
            self.assertIsNone(await journals.checkpoints.load())
            self.assertFalse(runtime.task.done())
            self.server._respond = original
            await self.ready(runtime)
            self.assertFalse(runtime.task.done())
            self.assertEqual(runtime.automatic.retries, 0)
            self.assertFalse(any(r.function == 6 for r in self.server.requests))
            self.assertEqual(self.electrical_calls, [])

    async def test_abandon_archive_failure_keeps_checkpoint_and_allows_retry(self):
        from custom_components.airzone_flexa.verified_store import VerifiedStore, TemporaryStorageError
        with patch("custom_components.airzone_flexa.runtime.binding_valid", return_value=True):
            runtime, journals, settings, checkpoint, original = await self.blocked_recovery_fixture(
                waiting=True)
            archive_key = f"airzone_flexa.{runtime.entry_id}.abandoned.{checkpoint.recovery_id}"
            original_save = VerifiedStore.async_save

            async def fail_archive(store, payload):
                if store.key == archive_key:
                    raise TemporaryStorageError("Injected archive write failure")
                await original_save(store, payload)

            with patch.object(VerifiedStore, "async_save", fail_archive):
                with self.assertRaises(TemporaryStorageError):
                    await runtime.async_abandon_restoration()
            self.assertEqual(await journals.checkpoints.load(), checkpoint)
            self.assertIn("startup", runtime.manager.suspension_reasons)
            self.assertFalse(runtime.control_available)
            self.assertEqual(runtime.bridge.status, "settings_recovery_required")
            self.assertTrue(runtime.abandon_restoration_available)
            self.assertFalse(runtime.task.done())
            self.assertEqual(self.electrical_calls, [])
            self.assertIsNone(await VerifiedStore(self.hass, 1, archive_key).async_load())
            await runtime.async_abandon_restoration()
            self.assertIsNone(await journals.checkpoints.load())
            self.assertEqual((await VerifiedStore(self.hass, 1, archive_key).async_load())[
                "checkpoint"], checkpoint.export())
            self.server._respond = original
            await self.ready(runtime)
            self.assertFalse(runtime.task.done())
            self.assertEqual(self.electrical_calls, [])
            self.assertFalse(any(r.function == 6 for r in self.server.requests))

    async def test_blocked_supervision_passive_reads_and_freshness(self):
        from custom_components.airzone_flexa.sensor import AirzoneDiagnostic
        with patch("custom_components.airzone_flexa.runtime.binding_valid", return_value=True):
            runtime, journals, settings, checkpoint, original = await self.blocked_recovery_fixture()
            sensor = AirzoneDiagnostic(runtime, "presence_bitmap")
            await self.until(lambda: sensor.native_value == 15)
            self.assertEqual(runtime.bridge.status, "retry_exhausted")
            self.assertFalse(runtime.control_available)
            self.assertFalse(any(AirzoneZone(runtime, z).available for z in self.config.zones))
            epoch = runtime.manager.maintenance_epoch
            before = len(self.server.requests)
            operations = runtime.manager.statistics.cumulative_snapshot()["operations"]["read.success"]
            await self.until(lambda: len(self.server.requests) >= before + 2)
            await self.until(lambda: runtime.manager.pending == 0)
            self.assertTrue(all(r.function == 3 and r.address in (0, 9)
                                for r in self.server.requests[before:]))
            self.assertGreater(runtime.manager.statistics.cumulative_snapshot()["operations"]["read.success"], operations)
            self.assertEqual(runtime.manager.maintenance_epoch, epoch)
            self.assertEqual(await journals.checkpoints.load(), checkpoint)
            with self.assertRaises(HomeAssistantError):
                await AirzoneZone(runtime, 1).async_set_temperature(temperature=22)
            self.assertFalse(any(r.function == 6 for r in self.server.requests))
            self.assertEqual(self.electrical_calls, [])
            async with runtime.startup.lock:
                runtime.blocked_probe_at -= 3 * runtime.poller.health_interval
                self.assertIsNone(sensor.native_value)

    async def test_blocked_supervision_refuses_unconfirmed_power_and_incoherent_marker(self):
        with patch("custom_components.airzone_flexa.runtime.binding_valid", return_value=True):
            runtime, journals, settings, checkpoint, original = await self.blocked_recovery_fixture()
            await self.until(lambda: runtime.diagnostic_presence() == 15)
            self.hass.states.async_set(self.config.switch_id, "unavailable")
            await self.until(lambda: runtime.diagnostic_presence() is None)
            before = len(self.server.requests)
            await asyncio.sleep(.5)
            self.assertEqual(len(self.server.requests), before)
            async with runtime.startup.lock:
                marker = await journals.power.raw_marker()
                await journals.power.mark_incoherent(expected=marker, verified=True)
                self.hass.states.async_set(self.config.switch_id, "on")
            await asyncio.sleep(.5)
            self.assertEqual(len(self.server.requests), before)
            self.assertIsNone(runtime.diagnostic_presence())
            self.assertEqual(await journals.checkpoints.load(), checkpoint)
            self.assertFalse(runtime.control_available)
            self.assertEqual(self.electrical_calls, [])

    async def test_blocked_recovery_repair_survives_supervision_and_rotates_after_failure(self):
        from custom_components.airzone_flexa.repair_settings import RepairError
        with patch("custom_components.airzone_flexa.runtime.binding_valid", return_value=True):
            runtime, journals, settings, checkpoint, original = await self.blocked_recovery_fixture()
            await self.until(lambda: runtime.diagnostic_presence() == 15)
            bridge = runtime.bridge
            old = bridge.issue_id
            preview = await bridge.preview(old, "retry_exhausted")
            before = len(self.server.requests)
            await self.until(lambda: len(self.server.requests) >= before + 2)
            await self.until(lambda: not runtime.startup.lock.locked())
            self.assertEqual(runtime.manager.maintenance_epoch, preview.maintenance_epoch)
            self.assertTrue(await bridge.apply(old, "retry_exhausted", confirmed=True, preview=preview))
            self.assertEqual(bridge.status, "temporary_failure")
            self.assertNotEqual(bridge.issue_id, old)
            self.assertEqual(await journals.checkpoints.load(), checkpoint)
            self.assertFalse(runtime.control_available)
            with self.assertRaises(RepairError):
                await bridge.apply(old, "retry_exhausted", confirmed=True, preview=preview)
            self.server._respond = original
            await self.until(lambda: not runtime.startup.lock.locked())
            fresh = bridge.issue_id
            preview = await bridge.preview(fresh, "temporary_failure")
            self.assertTrue(await bridge.apply(fresh, "temporary_failure", confirmed=True, preview=preview))
            await self.ready(runtime)
            self.assert_restored(settings)
            self.assertIsNone(await journals.checkpoints.load())
            self.assertEqual(self.electrical_calls, [])
            self.assertFalse(runtime.manager.suspended)

    async def test_blocked_recovery_restart_preserves_checkpoint_and_never_cuts(self):
        with patch("custom_components.airzone_flexa.runtime.binding_valid", return_value=True):
            runtime, journals, settings, checkpoint, original = await self.blocked_recovery_fixture()
            await runtime.close()
            self.assertEqual(await journals.checkpoints.load(), checkpoint)
            self.server._respond = original
            fresh = await self.runtime(provision=False, electrical=True)
            await self.ready(fresh)
            self.assert_restored(settings)
            self.assertIsNone(await journals.checkpoints.load())
            self.assertEqual(self.electrical_calls, [])
            self.assertFalse(fresh.manager.suspended)

    async def test_four_zone_resume_limits_presence_reads_on_real_tcp(self):
        self.config = replace(self.config, zones=(1, 2, 3, 4))
        journals, settings = await self.electrical_fixture()
        checkpoint = RecoveryCheckpoint(self.config.controller_id,
            self.config.switch_id, 4, settings)
        await journals.checkpoints.save(checkpoint, expected=None)
        started = checkpoint.advance("power_started")
        await journals.checkpoints.save(started, expected=checkpoint)
        restored = started.advance("power_restored")
        await journals.checkpoints.save(restored, expected=started)
        self.server.presence(self.config.zones)
        for z in self.config.zones:
            self.server.words[z * 256 + 3] = 230
            self.server.words[z * 256] &= ~5
        runtime = await self.runtime(provision=False, electrical=True)
        await runtime.automatic.task
        # The scheduler can begin ordinary polling immediately after recovery.
        # Count only requests up to the final validation of the last zone limit.
        requests = self.server.requests
        last_limit = max(i for i, request in enumerate(requests)
                         if request.function == 3 and request.address == 1026
                         and request.argument == 1)
        self.assertEqual(sum(r.function == 3 and r.address == 9
                             for r in requests[:last_limit+1]), 28)
        self.assert_restored(settings)
        self.assertEqual(self.electrical_calls, [])
        self.assertIsNone(await journals.checkpoints.load())
        await self.ready(runtime)

    async def test_prepared_button_requires_zero_presence_mode_and_switch(self):
        with patch("custom_components.airzone_flexa.runtime.binding_valid", return_value=True):
            journals, settings = await self.electrical_fixture()
            checkpoint = RecoveryCheckpoint(self.config.controller_id,
                self.config.switch_id, 4, settings)
            await journals.checkpoints.save(checkpoint, expected=None)
            runtime = await self.runtime(provision=False, electrical=True)
            await self.until(lambda: runtime.bridge.status == "interrupted_preparation")
            runtime.poller.health_interval = .2
            runtime.guard.stable_after = .1
            runtime.prepared_next_probe = 0
            button = MaintenanceRequest(runtime)
            await asyncio.sleep(.6)
            self.assertFalse(button.available)  # all zones returned
            self.server.presence(())
            self.server.words[0] = 1
            await asyncio.sleep(.6)
            self.assertFalse(button.available)  # contradictory mode
            self.server.words[0] = 4
            self.hass.states.async_set(self.config.switch_id, "unavailable")
            await asyncio.sleep(.6)
            self.assertFalse(button.available)  # unqualified switch
            with self.assertRaises(HomeAssistantError):
                await button.async_press()
            self.assertEqual(self.electrical_calls, [])
            self.assertEqual(await journals.checkpoints.load(), checkpoint)
            self.assertFalse(any(r.function == 6 for r in self.server.requests))
            self.assertFalse(runtime.control_available)

    async def test_real_switch_service_fresh_recovery_and_six_zone_restoration(self):
        journals, settings = await self.electrical_fixture()
        runtime = await self.runtime(provision=False, electrical=True)
        await self.ready(runtime)
        # Production qualification timing, on real passive samples. Do not
        # speed up the 30-second electrical gate or manufacture probe evidence.
        self.assertFalse(runtime.guard.can_restart(runtime.power.clock()))
        with self.assertRaises(PowerError):
            runtime.power.require_restart_allowed()
        self.assertEqual(self.electrical_calls, [])
        self.trace("waiting for real switch qualification", runtime)
        await self.until(lambda: runtime.guard.can_restart(runtime.power.clock()), timeout=50)
        self.trace("switch qualified", runtime)
        self.assertGreaterEqual(runtime.power.clock() - runtime.guard.on_since, 30)
        self.assertGreaterEqual(runtime.guard.good_reads, 2)
        mode, saved = runtime.confirmed.snapshot(max_age=60)
        self.assertEqual((mode, saved), (4, settings))
        # Loopback cannot be enrolled as a production physical endpoint.
        # Bypass only that identity predicate in the isolated simulator.
        self.trace("starting durable recovery", runtime)
        try:
            with patch("custom_components.airzone_flexa.runtime.binding_valid", return_value=True):
                button = MaintenanceRequest(runtime)
                await self.until(lambda: button.available and runtime.manager.pending == 0)
                await button.async_press()
                self.assertFalse(button.available)
                with self.assertRaises(HomeAssistantError):
                    await button.async_press()
                async with asyncio.timeout(30):
                    await asyncio.shield(runtime.maintenance_task)
        finally:
            self.trace("durable recovery returned or failed", runtime)
        self.assertEqual(self.electrical_calls, [False, True])
        self.assertEqual(self.server.power_events, [False, True])
        self.assertEqual(self.electrical_evidence[0][2].settings, settings)
        self.assertFalse(await journals.power.pending())
        self.assertIsNone(await journals.checkpoints.load())
        self.assert_restored(settings)
        self.assertIn(5, runtime.test_delays)
        self.assertIn(10, runtime.test_delays)
        self.assertGreaterEqual(runtime.test_delays.count(30), 2)
        self.assertFalse(runtime.guard.can_restart(runtime.power.clock()))
        self.trace("waiting for fresh ordinary samples", runtime)
        await self.ready(runtime)
        self.trace("ordinary control resumed", runtime)
        self.assertFalse(runtime.manager.suspended)
        self.assertTrue(all(r.loss_count == 0 for r in runtime.presence.tracker.records.values()))

    async def test_tmodbus_manual_recovery_restores_all_settings(self):
        self.config = replace(self.config, modbus_backend="tmodbus")
        journals, settings = await self.electrical_fixture()
        runtime = await self.runtime(provision=False, electrical=True)
        await self.ready(runtime)
        runtime.poller.health_interval = .2
        runtime.guard.stable_after = .1
        runtime.poller.next_health = 0
        await self.until(lambda: runtime.guard.can_restart(runtime.power.clock()))
        with patch("custom_components.airzone_flexa.runtime.binding_valid", return_value=True):
            button = MaintenanceRequest(runtime)
            await self.until(lambda: button.available and runtime.manager.pending == 0)
            await button.async_press()
            self.assertFalse(button.available)
            async with asyncio.timeout(30):
                await asyncio.shield(runtime.maintenance_task)
        self.assertEqual(self.electrical_calls, [False, True])
        self.assertEqual(self.electrical_evidence[0][2].settings, settings)
        self.assertFalse(await journals.power.pending())
        self.assertIsNone(await journals.checkpoints.load())
        self.assert_restored(settings)
        await self.ready(runtime)

    async def test_interrupted_electrical_startup_restores_on_only(self):
        journals, settings = await self.electrical_fixture(initial="off")
        checkpoint = await self.seed_started_checkpoint(journals, settings)
        self.server.set_power(False)
        self.server.power_events.clear()
        runtime = await self.runtime(provision=False, electrical=True)
        await self.ready(runtime)
        self.assertEqual(self.electrical_calls, [True])
        self.assertEqual(self.server.power_events, [True])
        self.assertTrue(self.electrical_evidence[0][1]["pending"])
        self.assertEqual(self.electrical_evidence[0][2], checkpoint)
        self.assert_restored(settings)
        self.assertFalse(await journals.power.pending())
        self.assertIsNone(await journals.checkpoints.load())
        self.assertEqual(runtime.bridge.status, "normal")
        self.assertFalse(runtime.guard.can_restart(runtime.power.clock()))

    async def test_unconfirmed_on_degraded_then_passive_requalification(self):
        journals, settings = await self.electrical_fixture(initial="unavailable", on_failure=True)
        await self.seed_started_checkpoint(journals, settings)
        # Physical controller is reachable, but the switch cannot confirm ON.
        # Startup must restore settings without a second cut and persist
        # electrical incoherence rather than incorrectly qualify the switch.
        for zone in self.config.zones:
            self.server.words[zone * 256 + 3] = 230
            self.server.words[zone * 256] &= ~5
        runtime = await self.runtime(provision=False, electrical=True)
        await self.until(lambda: all(runtime.zone_available(z) for z in self.config.zones))
        self.assertEqual(runtime.bridge.status, "degraded")
        self.assertEqual(self.electrical_calls, [True, True, True])
        self.assertEqual(self.server.power_events, [])
        self.assertTrue((await journals.power.raw_marker())["incoherent"])
        self.assert_restored(settings)
        self.assertIsNone(await journals.checkpoints.load())
        with self.assertRaises(PowerError):
            runtime.power.require_restart_allowed()
        start = len(self.server.requests)
        self.hass.states.async_set(self.config.switch_id, "on")
        self.on_failure = False
        await self.until(lambda: runtime.guard.state == "on")
        self.assertFalse(runtime.guard.can_restart(runtime.power.clock()))
        await self.until(lambda: runtime.bridge.status == "normal", timeout=50)
        self.assertGreaterEqual(runtime.power.clock() - runtime.guard.on_since, 30)
        self.assertGreaterEqual(runtime.guard.good_reads, 2)
        self.assertTrue(runtime.guard.can_restart(runtime.power.clock()))
        self.assertFalse((await journals.power.raw_marker()).get("incoherent", False))
        self.assertEqual(self.electrical_calls, [True, True, True])
        self.assertTrue(all(r.function == 3 and
            ((r.address, r.argument) in {(9, 1), (0, 9), (10, 11), (21, 4)} or
             (r.address in {z * 256 for z in self.config.zones} and r.argument == 11))
             for r in self.server.requests[start:]))

    async def test_transport_reopens_after_peer_closes_existing_tcp_connection(self):
        transport = ModbusTransport("127.0.0.1", port=self.server.port, gap=.2)
        self.addCleanup(transport.close)
        self.assertEqual(await transport.read(9), 63)
        self.assertEqual(len(self.server.connections), 1)
        self.server.set_power(False)
        await self.until(lambda: not transport.client.connected, timeout=5)
        await self.until(lambda: not self.server.connections, timeout=5)
        self.server.set_power(True)
        # There must be no connection before an owned request is made.
        await asyncio.sleep(.3)
        self.assertFalse(transport.client.connected)
        self.assertEqual(len(self.server.connections), 0)
        self.assertEqual(await transport.read(9), 63)
        self.assertEqual(len(self.server.connections), 1)
        transport.close()
        await self.until(lambda: not self.server.connections, timeout=5)

    async def test_native_maintenance_no_switch_prepares_before_manual_confirmation(self):
        with patch("custom_components.airzone_flexa.runtime.binding_valid", return_value=True):
            runtime = await self.runtime()
            await self.ready(runtime)
            button = MaintenanceRequest(runtime)
            self.assertTrue(button.available)
            await button.async_press()
            self.assertFalse(button.available)
            async with asyncio.timeout(5):
                await asyncio.shield(runtime.maintenance_task)
            self.assertEqual(runtime.bridge.status, "await_manual_confirmation")
            self.assertTrue(runtime.manager.suspended)
            checkpoint = await runtime.journals.checkpoints.load()
            self.assertEqual(checkpoint.stage, "prepared")
            self.assertIsNone(checkpoint.switch_id)
            self.assertEqual(tuple(z.zone for z in checkpoint.settings), self.config.zones)
            self.assertEqual(self.server.power_events, [])
            self.assertFalse(any(r.function == 6 for r in self.server.requests))
            with self.assertRaises(HomeAssistantError):
                await button.async_press()
            # Unload/reload must retain the manual request and never cut.
            await runtime.close()
            fresh = await self.runtime(provision=False)
            await self.until(lambda: fresh.bridge.status is not None)
            self.assertEqual(fresh.bridge.status, "await_manual_confirmation")
            self.assertEqual(await fresh.journals.checkpoints.load(), checkpoint)
            self.assertEqual(self.server.power_events, [])
            self.assertTrue(fresh.manager.suspended)

    async def test_native_maintenance_rejects_stale_snapshot_and_stopped_mode(self):
        with patch("custom_components.airzone_flexa.runtime.binding_valid", return_value=True):
            runtime = await self.runtime()
            await self.ready(runtime)
            button = MaintenanceRequest(runtime)
            value, _ = runtime.confirmed.values[259]
            runtime.confirmed.values[259] = (value, 0)
            with self.assertRaises(HomeAssistantError):
                await button.async_press()
            self.assertIsNone(await runtime.journals.checkpoints.load())
            self.assertTrue(runtime.control_available)
            await AirzoneSystemMode(runtime).async_select_option("off")
            self.assertFalse(button.available)
            with self.assertRaises(HomeAssistantError):
                await button.async_press()
            self.assertIsNone(await runtime.journals.checkpoints.load())
            self.assertEqual(self.server.power_events, [])

    async def test_opt_in_confirmed_all_zone_absence_triggers_one_recovery(self):
        with patch("custom_components.airzone_flexa.runtime.binding_valid", return_value=True):
            journals, settings = await self.electrical_fixture()
            runtime = await self.runtime(provision=False, electrical=True)
            await self.ready(runtime)
            runtime.auto_absence_enabled = True
            # Policy thresholds are tested at 120 s in TU. Here accelerate
            # existing probes only; the TCP/HA/journal path remains real.
            runtime.poller.health_interval = .2
            runtime.poller.health.loss_after = .6
            runtime.guard.stable_after = .1
            runtime.poller.next_health = 0
            await self.until(lambda: runtime.guard.can_restart(runtime.power.clock()))
            self.server.presence(range(1, 6))
            runtime.poller.next_health = 0
            await self.until(lambda: runtime.poller.present == (1, 2, 3, 4, 5))
            await asyncio.sleep(.8)
            self.assertEqual(self.electrical_calls, [])
            self.server.presence(())
            runtime.poller.next_health = 0
            await self.until(lambda: runtime.maintenance_task is not None, timeout=5)
            async with asyncio.timeout(30):
                await asyncio.shield(runtime.maintenance_task)
            self.assertEqual(self.electrical_calls, [False, True])
            self.assert_restored(settings)
            self.assertIsNone(await journals.checkpoints.load())
            await self.ready(runtime)

    async def test_automatic_absence_recovery_retries_silent_pre_cut_mode(self):
        # Reproduce the production incident at the exact durable boundary:
        # presence is confirmed zero, the checkpoint is saved, then FC03(0)
        # receives no response. A retry must recover without a second cut.
        with patch("custom_components.airzone_flexa.runtime.binding_valid", return_value=True):
            journals, settings = await self.electrical_fixture()
            runtime = await self.runtime(provision=False, electrical=True)
            await self.ready(runtime)
            runtime.auto_absence_enabled = True
            runtime.poller.health_interval = .2
            runtime.poller.health.loss_after = .6
            runtime.guard.stable_after = .1
            runtime.poller.next_health = 0
            runtime.manager.retry_delay = .01
            await self.until(lambda: runtime.guard.can_restart(runtime.power.clock()))
            store = runtime.recovery.store
            original_save = store.save
            preflight_start = None
            mode_reads = []

            async def save(checkpoint, *, expected):
                nonlocal preflight_start
                await original_save(checkpoint, expected=expected)
                # The executor also saves None when retiring the journal.
                if checkpoint is None:
                    return
                if checkpoint.stage == "prepared" and expected is None:
                    preflight_start = len(self.server.requests)
                    self.server.silent_next.add((3, 0))
                elif checkpoint.stage == "power_started" and preflight_start is not None:
                    mode_reads.extend(r for r in self.server.requests[preflight_start:]
                                      if r.function == 3 and r.address == 0
                                      and r.argument == 1)

            with patch.object(store, "save", side_effect=save):
                self.server.presence(())
                runtime.poller.next_health = 0
                await self.until(lambda: runtime.maintenance_task is not None, timeout=5)
                async with asyncio.timeout(30):
                    await asyncio.shield(runtime.maintenance_task)

            self.assertIsNotNone(preflight_start)
            self.assertNotIn((3, 0), self.server.silent_next)
            self.assertGreaterEqual(len(mode_reads), 2)
            self.assertEqual(self.electrical_calls, [False, True])
            self.assert_restored(settings)
            self.assertFalse(await journals.power.pending())
            self.assertIsNone(await journals.checkpoints.load())
            await self.ready(runtime)

    async def test_manual_button_recovers_confirmed_absence_with_auto_disabled(self):
        with patch("custom_components.airzone_flexa.runtime.binding_valid", return_value=True):
            journals, settings = await self.electrical_fixture()
            runtime = await self.runtime(provision=False, electrical=True)
            await self.ready(runtime)
            runtime.poller.health_interval = .2
            runtime.poller.health.loss_after = .4
            runtime.guard.stable_after = .1
            runtime.poller.next_health = 0
            await self.until(lambda: runtime.guard.can_restart(runtime.power.clock()))
            # Explicit recovery must not depend on an automatic candidate.
            runtime.absence_recovery.armed = False
            self.server.presence(())
            runtime.poller.next_health = 0
            await self.until(lambda: runtime.poller.health.tripped)
            button = MaintenanceRequest(runtime)
            await self.until(lambda: button.available)
            self.assertFalse(runtime.auto_absence_enabled)
            self.assertIsNone(runtime.absence_recovery.candidate)
            self.assertFalse(runtime.control_available)
            self.assertEqual(self.electrical_calls, [])
            diagnostic = await async_get_config_entry_diagnostics(
                self.hass, SimpleNamespace(runtime_data=runtime))
            self.assertTrue(diagnostic["runtime"]["manual_absence_recovery_available"])
            # Stale settings must not be used by the explicit button.
            value, timestamp = runtime.confirmed.values[259]
            runtime.confirmed.values[259] = (value, 0)
            self.assertFalse(button.available)
            with self.assertRaises(HomeAssistantError):
                await button.async_press()
            self.assertEqual(self.electrical_calls, [])
            runtime.confirmed.values[259] = (value, timestamp)
            await button.async_press()
            self.assertFalse(button.available)
            async with asyncio.timeout(30):
                await asyncio.shield(runtime.maintenance_task)
            self.assertEqual(self.electrical_calls, [False, True])
            self.assertEqual(self.electrical_evidence[0][2].settings, settings)
            self.assert_restored(settings)
            self.assertIsNone(await journals.checkpoints.load())
            await self.ready(runtime)

    async def test_disabled_or_unconfirmed_absence_never_cuts_power(self):
        with patch("custom_components.airzone_flexa.runtime.binding_valid", return_value=True):
            journals, settings = await self.electrical_fixture()
            runtime = await self.runtime(provision=False, electrical=True)
            await self.ready(runtime)
            runtime.poller.health_interval = .2
            runtime.poller.health.loss_after = .4
            runtime.guard.stable_after = .1
            runtime.poller.next_health = 0
            await self.until(lambda: runtime.guard.can_restart(runtime.power.clock()))
            self.server.presence(())
            runtime.poller.next_health = 0
            await self.until(lambda: runtime.poller.health.tripped, timeout=5)
            self.assertIsNone(runtime.maintenance_task)
            self.assertEqual(self.electrical_calls, [])
            diagnostic = await async_get_config_entry_diagnostics(
                self.hass, SimpleNamespace(runtime_data=runtime))
            recovery = diagnostic["runtime"]["automatic_absence_recovery"]
            self.assertFalse(recovery["enabled"])
            self.assertEqual(recovery["last_admission_result"], "disabled")
            self.server.presence(range(1, 7))
            runtime.poller.next_health = 0
            await self.ready(runtime)
            runtime.auto_absence_enabled = True
            self.server.online = False
            runtime.poller.next_health = 0
            await self.until(lambda: runtime.poller.health.tripped, timeout=20)
            self.assertEqual(runtime.poller.health.state, "communication_lost")
            self.assertFalse(MaintenanceRequest(runtime).available)
            self.assertIsNone(runtime.maintenance_task)
            self.assertEqual(self.electrical_calls, [])
            self.assertIsNone(await journals.checkpoints.load())

    async def test_system_bursts_and_clock_sync_over_tcp(self):
        from datetime import datetime
        from custom_components.airzone_flexa.clock_sync import encode_clock
        for address in range(1, 25):
            if address != 9:
                self.server.words[address] = address + 100
        self.server.words[4] = 0x8000
        runtime = await self.runtime()
        await self.ready(runtime)
        self.assertEqual(runtime.sample(20), 120)
        self.assertEqual(runtime.sample(24), 124)
        self.assertEqual(runtime.sample(9), 63)
        self.server.reject_bursts.add(10)
        runtime.poller.due[10] = 0
        await self.until(lambda: runtime.sample(20) is None)
        self.assertTrue(runtime.zone_available(1))
        self.assertIsNotNone(runtime.sample(24))
        self.assertFalse(any(r.function == 3 and 10 <= r.address <= 20
                             and r.argument == 1 for r in self.server.requests))
        now = datetime(2026, 12, 7, 4, 15)
        with patch("custom_components.airzone_flexa.runtime.binding_valid", return_value=True):
            with patch.object(runtime, "local_now", return_value=now):
                await self.until(lambda: runtime.clock_sync.completed)
                self.assertEqual(self.server.words[4], 0x8000 | encode_clock(now))
                await asyncio.sleep(.2)
                writes = [r for r in self.server.requests if r.function == 6 and r.address == 4]
                self.assertEqual(len(writes), 1)

    async def test_fc04_periodic_polling_mixed_bursts_and_write_readback(self):
        for backend in ("pymodbus", "tmodbus"):
            with self.subTest(backend=backend):
                self.config = replace(self.config, read_only_fc04=True, modbus_backend=backend)
                before = len(self.server.requests)
                runtime = await self.runtime(provision=backend == "pymodbus")
                await self.ready(runtime)
                requests = self.server.requests[before:]
                self.assertEqual([(r.function, r.address, r.argument) for r in requests],
                    [(4, 9, 1), (3, 0, 9), (3, 10, 11), (3, 21, 4)] +
                    [(3, z * 256, 11) for z in range(1, 7)])
                for address in (0, 4, 20, 259, 257, 258):
                    with self.assertRaises(ValueError):
                        await runtime.manager.execute(address, input_register=True)
                with self.assertRaises(ValueError):
                    await runtime.manager.execute(9, input_register=True, value=15)
                with self.assertRaises(ValueError):
                    await runtime.manager.execute(9, input_register=True, count=2)
                result = await runtime.manager.execute(259, value=245, max_attempts=1)
                self.assertEqual(result.status, "confirmed")
                self.assertEqual(self.server.words[259], 245)
                self.assertTrue(all(r.address == 9 for r in self.server.requests[before:]
                                    if r.function == 4))
                self.assertEqual(runtime.manager.transport.function_codes["fc04.success"], 1)
                await runtime.close()
                self.server.words[259] = 220
