import unittest
from types import SimpleNamespace
import asyncio
from custom_components.airzone_flexa.switch_health import SwitchHealth
from custom_components.airzone_flexa.switch_reconciliation import SwitchReconciliation


class Journal:
    switch_id = "switch.flexa"
    def __init__(self):
        self.marker = {"pending": False, "incoherent": True, "switch_id": self.switch_id}
        self.fail = False
        self.after_clear = lambda: None
    async def raw_marker(self):
        return dict(self.marker)
    async def clear_incoherent(self, *, expected, verified):
        assert expected == self.marker and verified is True
        if self.fail:
            raise OSError("storage failure")
        self.marker = {"pending": False, "switch_id": self.switch_id}
        self.after_clear()
    async def mark_incoherent(self, *, expected, verified):
        assert expected == self.marker and verified is True
        self.marker["incoherent"] = True


class ReconciliationTests(unittest.IsolatedAsyncioTestCase):
    def setup_case(self):
        self.guard = SwitchHealth(configured=True)
        self.guard.observe_switch(0, "off")
        self.guard.tick(120, obligations_clear=False)
        self.guard.observe_switch(121, "on")
        self.guard.observe_probe(136, confirmed=True)
        self.guard.observe_probe(151, confirmed=True)
        self.now = 151
        self.journal = Journal()
        self.clear = True
        async def obligations():
            return self.clear
        async def state():
            return self.guard.state
        self.power = SimpleNamespace(lock=asyncio.Lock(), switch_health=self.guard,
            clock=lambda: self.now, switch=SimpleNamespace(state=state),
            manager=SimpleNamespace(maintenance_owner=None, suspension_reasons=set()))
        return SwitchReconciliation(self.power, self.journal, obligations)

    async def test_clear_before_recovery_event(self):
        r = self.setup_case()
        self.assertTrue(await r.step())
        self.assertFalse(self.journal.marker.get("incoherent", False))
        self.assertTrue(self.guard.can_restart(self.now))
        self.assertEqual(self.guard.drain_events(), ("switch_degraded", "switch_recovered"))

    async def test_obligations_block(self):
        r = self.setup_case()
        self.clear = False
        self.assertFalse(await r.step())
        self.assertTrue(self.journal.marker["incoherent"])
        self.assertFalse(self.guard.can_restart(self.now))

    async def test_storage_failure_blocks(self):
        r = self.setup_case()
        self.journal.fail = True
        with self.assertRaises(OSError):
            await r.step()
        self.assertFalse(self.guard.can_restart(self.now))
        self.assertNotIn("switch_recovered", self.guard.drain_events())

    async def test_switch_change_during_save(self):
        r = self.setup_case()
        self.journal.after_clear = lambda: self.guard.observe_switch(self.now, "off")
        self.assertFalse(await r.step())
        self.assertTrue(self.journal.marker["incoherent"])
        self.assertFalse(self.guard.can_restart(self.now))

    async def test_stale_evidence_blocks(self):
        r = self.setup_case()
        self.now = 182
        self.assertFalse(await r.step())
        self.assertTrue(self.journal.marker["incoherent"])

    async def test_changed_switch_blocks(self):
        r = self.setup_case()
        self.journal.marker["switch_id"] = "switch.old"
        self.assertFalse(await r.step())
        self.assertFalse(self.guard.can_restart(self.now))
