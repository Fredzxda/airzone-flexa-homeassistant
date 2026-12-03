"""Exercise actual command manager, power controller and switch guard together."""
import asyncio
import unittest
from custom_components.airzone_flexa.command_manager import CommandManager
from custom_components.airzone_flexa.power import PowerController, PowerError
from custom_components.airzone_flexa.switch_health import SwitchHealth
from test_power import Switch, Journal


class PowerSwitchHealthTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.manager = CommandManager(None)
        self.switch = Switch()
        self.journal = Journal()
        self.guard = SwitchHealth(configured=True)
        self.now = 30
        self.power = PowerController(self.manager, self.switch, self.journal,
            switch_health=self.guard, clock=lambda: self.now,
            sleep=lambda _: asyncio.sleep(0))

    def ready(self):
        self.guard.observe_switch(0, "on")
        self.guard.observe_probe(15, confirmed=True)
        self.guard.observe_probe(30, confirmed=True)
        self.guard.tick(30, obligations_clear=True)

    async def test_unready_no_cut(self):
        with self.assertRaises(PowerError):
            await self.power.restart()
        self.assertEqual(self.switch.calls, [])
        self.assertFalse(self.journal.pending)
        self.assertFalse(self.manager.suspended)

    async def test_ready_cut(self):
        self.ready()
        await self.power.restart()
        self.assertEqual(self.switch.calls, [False, True])
        self.assertFalse(self.manager.suspended)

    async def test_degraded_no_cut(self):
        self.ready()
        self.guard.observe_switch(30, "unknown")
        with self.assertRaises(PowerError):
            await self.power.restart()
        self.assertEqual(self.switch.calls, [])
        self.assertFalse(self.manager.suspended)

    async def test_restore_bypasses_gate(self):
        self.journal.pending = True
        self.switch.value = "off"
        await self.power.recover_interrupted()
        self.assertEqual(self.switch.calls, [True])
        self.assertFalse(self.journal.pending)

    async def test_gate_changes_during_drain(self):
        self.ready()
        original = self.manager.drain
        async def drain():
            await original()
            self.guard.observe_switch(30, "unknown")
        self.manager.drain = drain
        with self.assertRaises(PowerError):
            await self.power.restart()
        self.assertEqual(self.switch.calls, [])
        self.assertFalse(self.manager.suspended)

    async def test_failed_marker_clear_keeps_suspension(self):
        self.ready()
        original = self.journal.mark_pending
        async def mark(pending):
            if not pending:
                raise OSError("storage failure")
            await original(pending)
        self.journal.mark_pending = mark
        with self.assertRaises(OSError):
            await self.power.restart()
        self.assertTrue(self.journal.pending)
        self.assertTrue(self.manager.suspended)

    async def test_reservation_survives_maintenance_invalidation(self):
        self.ready()
        token = self.power.reserve_restart()
        owner = self.manager.begin_maintenance()
        self.guard.invalidate(30)
        await self.power.restart(owner=owner, reservation=token)
        self.assertEqual(self.switch.calls, [False, True])
        with self.assertRaises(PowerError):
            await self.power.restart(owner=owner, reservation=token)
        self.manager.end_maintenance(owner, resolved=True)

    async def test_reservation_revoked_even_if_switch_returns(self):
        self.ready()
        token = self.power.reserve_restart()
        owner = self.manager.begin_maintenance()
        self.guard.observe_switch(30, "unknown")
        self.guard.observe_switch(30, "on")
        with self.assertRaises(PowerError):
            await self.power.restart(owner=owner, reservation=token)
        self.assertEqual(self.switch.calls, [])
        self.manager.end_maintenance(owner, resolved=True)

    async def test_expired_reservation(self):
        self.ready()
        token = self.power.reserve_restart()
        owner = self.manager.begin_maintenance()
        self.now = 60
        with self.assertRaises(PowerError):
            await self.power.restart(owner=owner, reservation=token)
        self.assertEqual(self.switch.calls, [])
        self.manager.end_maintenance(owner, resolved=True)

    async def test_cancelled_reservation(self):
        self.ready()
        token = self.power.reserve_restart()
        self.power.cancel_reservation(token)
        with self.assertRaises(PowerError):
            await self.power.restart(reservation=token)
        self.assertEqual(self.switch.calls, [])

    async def test_switch_changes_during_marker_save(self):
        self.ready()
        original = self.journal.mark_pending
        async def mark(pending):
            await original(pending)
            if pending:
                self.guard.observe_switch(30, "unknown")
        self.journal.mark_pending = mark
        with self.assertRaises(PowerError):
            await self.power.restart()
        self.assertNotIn(False, self.switch.calls)
        self.assertFalse(self.journal.pending)

    async def test_preparation_statistics(self):
        self.ready()
        token = self.power.reserve_restart()
        owner = self.manager.begin_maintenance()
        self.now = 34
        await self.power.restart(owner=owner, reservation=token)
        self.assertEqual(self.power.preparation_last, 4)
        self.assertEqual(self.power.preparation_count, 1)
        self.assertEqual(self.power.preparation_total, 4)
        self.assertEqual(self.power.preparation_max, 4)
        self.manager.end_maintenance(owner, resolved=True)

    async def test_expected_switch_events(self):
        self.ready()
        original = self.switch.set_power
        async def set_power(enabled):
            await original(enabled)
            self.guard.observe_switch(self.now, self.switch.value)
            self.guard.tick(self.now, obligations_clear=False)
        self.switch.set_power = set_power
        await self.power.restart()
        self.assertFalse(self.guard.power_operation)
        self.assertFalse(self.guard.degraded)
        self.assertEqual(self.guard.drain_events(), ())
        self.assertFalse(self.guard.can_restart(self.now))

    async def test_failed_restore_reopens_supervision(self):
        self.ready()
        self.switch.fail_on = True
        with self.assertRaises(PowerError):
            await self.power.restart()
        self.assertFalse(self.guard.power_operation)
        self.assertTrue(self.guard.degraded)
        self.assertFalse(self.guard.can_restart(self.now))
