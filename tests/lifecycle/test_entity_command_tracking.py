import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from homeassistant.exceptions import HomeAssistantError
from custom_components.airzone_flexa.runtime import AirzoneRuntime
from custom_components.airzone_flexa.command_manager import Result
from custom_components.airzone_flexa.statistics import PersistentStatistics
from custom_components.airzone_flexa.poller import Sample
from custom_components.airzone_flexa.registers import ZONE_STATE, zone_address


class RuntimeHarness:
    command = AirzoneRuntime.command
    command_attributes = AirzoneRuntime.command_attributes

    def __init__(self):
        self.address = zone_address(2, ZONE_STATE)
        self.control_available = True
        self.command_pending = {}
        self.command_last = {}
        self.command_latest = {}
        self.command_uncertain = {}
        self.command_revision = 0
        self.manager = SimpleNamespace(generation=0, statistics=PersistentStatistics(),
                                       execute=AsyncMock())
        self.poller = SimpleNamespace(read_mode="burst", due={},
            last_good={self.address: Sample(0, asyncio.get_running_loop().time())},
            _record=self.record)
        self.publications = []

    def zone_available(self, zone):
        return True

    def record(self, address, value, timestamp):
        self.poller.last_good[address] = Sample(value, timestamp)

    def publish_state(self):
        self.publications.append(self.command_attributes(2))


class EntityCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_expired_keeps_confirmed_value_and_clears_pending(self):
        runtime = RuntimeHarness()
        gate = asyncio.Event()

        async def execute(*args, **kwargs):
            self.assertEqual(kwargs["timeout"], 120)
            await gate.wait()
            return Result("expired", None, 4)

        runtime.manager.execute.side_effect = execute
        task = asyncio.create_task(runtime.command(runtime.address, value=4, mask=4, zone=2))
        await asyncio.sleep(0)
        self.assertTrue(runtime.command_attributes(2)["command_pending"])
        self.assertEqual(runtime.poller.last_good[runtime.address].value, 0)
        gate.set()
        with self.assertRaises(HomeAssistantError):
            await task
        attrs = runtime.command_attributes(2)
        self.assertFalse(attrs["command_pending"])
        self.assertTrue(attrs["command_uncertain"])
        self.assertEqual(attrs["last_command_status"], "expired")
        self.assertEqual(runtime.poller.last_good[runtime.address].value, 0)
        self.assertEqual(runtime.poller.due[runtime.address], 0)
        runtime.record(runtime.address, 4, asyncio.get_running_loop().time() + 1)
        self.assertFalse(runtime.command_attributes(2)["command_uncertain"])

    async def test_confirmed_updates_value_and_clears_pending(self):
        runtime = RuntimeHarness()
        runtime.manager.execute.return_value = Result("confirmed", 4, 2)
        await runtime.command(runtime.address, value=4, mask=4, zone=2)
        self.assertTrue(runtime.publications[0]["command_pending"])
        self.assertFalse(runtime.publications[-1]["command_pending"])
        self.assertEqual(runtime.poller.last_good[runtime.address].value, 4)
        self.assertEqual(runtime.command_attributes(2)["last_command_attempts"], 2)


    async def test_superseded_command_cannot_clear_new_pending(self):
        runtime = RuntimeHarness()
        old_gate = asyncio.Event()
        new_gate = asyncio.Event()

        async def execute(*args, **kwargs):
            if kwargs["value"] == 4:
                await old_gate.wait()
                return Result("superseded", None, 1)
            await new_gate.wait()
            return Result("confirmed", 0, 1)

        runtime.manager.execute.side_effect = execute
        old = asyncio.create_task(runtime.command(runtime.address, value=4, mask=4, zone=2))
        await asyncio.sleep(0)
        new = asyncio.create_task(runtime.command(runtime.address, value=0, mask=4, zone=2))
        await asyncio.sleep(0)
        old_gate.set()
        with self.assertRaises(HomeAssistantError):
            await old
        attrs = runtime.command_attributes(2)
        self.assertTrue(attrs["command_pending"])
        self.assertEqual(attrs["command_requested"][0]["value"], 0)
        new_gate.set()
        await new
        self.assertFalse(runtime.command_attributes(2)["command_pending"])
        self.assertEqual(runtime.command_attributes(2)["last_command_status"], "confirmed")
        self.assertEqual(runtime.poller.last_good[runtime.address].value, 0)
