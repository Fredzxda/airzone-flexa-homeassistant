import asyncio
import unittest

from custom_components.airzone_flexa.command_manager import CommandManager
from custom_components.airzone_flexa.power import PowerController, PowerError


class Switch:
    def __init__(self):
        self.value = "on"
        self.calls = []
        self.fail_on = False

    async def state(self):
        return self.value

    async def set_power(self, enabled):
        self.calls.append(enabled)
        if enabled and self.fail_on:
            raise PowerError("failed")
        self.value = "on" if enabled else "off"


class Journal:
    def __init__(self):
        self.pending = False

    async def mark_pending(self, pending):
        self.pending = pending


class PowerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.manager = CommandManager(None)
        self.switch = Switch()
        self.journal = Journal()
        self.power = PowerController(self.manager, self.switch, self.journal,
                                     sleep=lambda _: asyncio.sleep(0))

    async def test_restart(self):
        await self.power.restart()
        self.assertEqual(self.switch.calls, [False, True])
        self.assertFalse(self.journal.pending)
        self.assertFalse(self.manager.suspended)

    async def test_initial_off_refused(self):
        self.switch.value = "off"
        with self.assertRaises(PowerError):
            await self.power.restart()
        self.assertEqual(self.switch.calls, [])

    async def test_failed_restore_keeps_marker_and_suspension(self):
        self.switch.fail_on = True
        with self.assertRaises(PowerError):
            await self.power.restart()
        self.assertTrue(self.journal.pending)
        self.assertTrue(self.manager.suspended)
        self.switch.fail_on = False
        await self.power.recover_interrupted()
        self.assertFalse(self.journal.pending)
        self.assertFalse(self.manager.suspended)

    async def test_health_suspension_preserved(self):
        self.manager.suspend(reason="health")
        await self.power.restart()
        self.assertEqual(self.manager.suspension_reasons, {"health"})

    async def test_startup_and_intervention_block_new_power_even_without_guard(self):
        for reason in ("startup", "intervention"):
            with self.subTest(reason=reason):
                self.manager.suspend(reason=reason)
                with self.assertRaises(PowerError):
                    self.power.reserve_restart()
                with self.assertRaises(PowerError):
                    await self.power.restart()
                self.assertEqual(self.switch.calls, [])
                self.assertFalse(self.journal.pending)
                self.manager.resume(reason=reason)
