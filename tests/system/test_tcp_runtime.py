"""Production Modbus transport + native runtime + real HA journals over TCP."""
import asyncio
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.airzone_flexa.climate import AirzoneZone
from custom_components.airzone_flexa.select import AirzoneSystemMode
from custom_components.airzone_flexa.diagnostics import async_get_config_entry_diagnostics
from custom_components.airzone_flexa.journal_inventory import JournalInventory
from custom_components.airzone_flexa.modbus_client import ModbusTransport
from custom_components.airzone_flexa.command_manager import TransportError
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

    async def runtime(self, *, provision=True):
        if provision:
            await self.inventory.provision_new(switch_id=None, confirmed_new=True)
        # Production defaults: real 200 ms gap, no mock transport or storage.
        runtime = AirzoneRuntime(self.hass, self.entry_id, self.config,
                                 poll_interval=.02)
        self.addAsyncCleanup(runtime.close)
        await runtime.start()
        return runtime

    async def ready(self, runtime):
        await self.until(lambda: all(runtime.zone_available(z) for z in self.config.zones))
        self.assertEqual(runtime.bridge.status, "normal")

    async def test_six_zone_polling_wire_addresses_and_real_pacing(self):
        runtime = await self.runtime()
        await self.ready(runtime)
        expected = [(3, 9, 1), (3, 0, 1)] + [(3, z * 256, 11) for z in range(1, 7)]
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
        self.server.reject_bursts.add(1536)
        runtime.poller.due[1536] = 0
        await self.until(lambda: not runtime.zone_available(6))
        self.assertTrue(runtime.zone_available(5))
        self.assertTrue(all(r.argument == 11 for r in self.server.requests
                            if r.function == 3 and r.address >= 256))
        self.server.reject_bursts.clear()
        runtime.poller.due[1536] = 0
        await self.until(lambda: runtime.zone_available(6))
        self.assertEqual(runtime.manager.statistics.cumulative_snapshot()["errors_by_address"][1536], 1)

    async def test_transport_disconnect_reconnect_and_unverified_write(self):
        runtime = await self.runtime()
        await self.ready(runtime)
        self.server.online = False
        runtime.poller.next_health = 0
        await self.until(lambda: not runtime.zone_available(1))
        self.assertEqual(runtime.poller.health.state, "communication_lost")
        self.server.online = True
        runtime.poller.next_health = 0
        await self.ready(runtime)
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
