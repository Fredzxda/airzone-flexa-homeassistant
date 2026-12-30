import asyncio
import unittest

from custom_components.airzone_flexa.automatic_recovery import AutomaticRecovery
from custom_components.airzone_flexa.recovery import TemporaryRecoveryError
from custom_components.airzone_flexa.maintenance import Failure
from custom_components.airzone_flexa.power import PowerError
import test_durable_startup


class AutomaticRecoveryTests(unittest.IsolatedAsyncioTestCase):
    setup_case = test_durable_startup.StartupTests.setup_case

    def coordinator(self, startup):
        self.delays = []
        async def sleep(delay):
            self.delays.append(delay)
        return AutomaticRecovery(startup, sleep=sleep)

    async def test_transient_live_failure_then_success(self):
        startup = self.setup_case("minimum")
        self.recovery.resume.side_effect = [TemporaryRecoveryError("Unavailable"), []]
        auto = self.coordinator(startup)
        self.assertEqual(await auto.start(), "normal")
        self.assertEqual(self.delays, [30])
        self.assertEqual(auto.retries, 1)
        self.power.recover_interrupted.assert_not_awaited()

    async def test_missing_communication_is_bounded(self):
        startup = self.setup_case("minimum")
        self.recovery.resume.side_effect = TemporaryRecoveryError("Unavailable")
        auto = self.coordinator(startup)
        self.assertEqual(await auto.start(), "retry_exhausted")
        self.assertEqual(self.delays, [30, 60, 120, 240, 300])
        self.assertEqual(self.recovery.resume.await_count, 6)
        self.assertTrue(self.manager.suspended)

    async def test_confirmed_mismatch_and_unexpected_error_do_not_retry(self):
        for fault in ([Failure(259, 220, 230, "verification_mismatch")],
                      RuntimeError("Unexpected")):
            with self.subTest(fault=fault):
                startup = self.setup_case("minimum")
                if isinstance(fault, Exception):
                    self.recovery.resume.side_effect = fault
                else:
                    self.recovery.resume.return_value = fault
                auto = self.coordinator(startup)
                await auto.start()
                self.assertEqual(self.delays, [])
                self.assertEqual(self.recovery.resume.await_count, 1)
                self.assertTrue(self.manager.suspended)

    async def test_unavailable_verification_can_retry(self):
        startup = self.setup_case("verify")
        self.recovery.resume.side_effect = [[Failure(259, 220, None,
            "verification_unavailable")], []]
        auto = self.coordinator(startup)
        self.assertEqual(await auto.start(), "normal")
        self.assertEqual(self.delays, [30])

    async def test_pending_on_retry_never_creates_new_recovery(self):
        startup = self.setup_case(pending=True)
        async def restore():
            if self.power.recover_interrupted.await_count == 1:
                raise PowerError("Unavailable")
            self.marker["pending"] = False
        self.power.recover_interrupted.side_effect = restore
        auto = self.coordinator(startup)
        self.assertEqual(await auto.start(), "normal")
        self.assertEqual(self.delays, [30])
        self.assertEqual(self.power.recover_interrupted.await_count, 2)
        self.recovery.resume.assert_not_awaited()

    async def test_explicit_intervention_never_auto_retries(self):
        startup = self.setup_case("prepared")
        auto = self.coordinator(startup)
        self.assertEqual(await auto.start(), "interrupted_preparation")
        self.assertEqual(self.delays, [])
        self.recovery.resume.assert_not_awaited()
        self.power.recover_interrupted.assert_not_awaited()

    async def test_timer_superseded_by_explicit_retry(self):
        startup = self.setup_case("minimum")
        self.recovery.resume.side_effect = [TemporaryRecoveryError("Unavailable"), []]
        async def sleep(delay):
            self.assertEqual(await startup.retry(), "normal")
        auto = AutomaticRecovery(startup, sleep=sleep)
        self.assertEqual(await auto.start(), "retry_superseded")
        self.assertEqual(self.recovery.resume.await_count, 2)
        self.assertEqual(auto.retries, 0)

    async def test_close_cancels_wait_and_deduplicates_task(self):
        startup = self.setup_case("minimum")
        self.recovery.resume.side_effect = TemporaryRecoveryError("Unavailable")
        entered = asyncio.Event()
        async def sleep(delay):
            entered.set()
            await asyncio.Event().wait()
        auto = AutomaticRecovery(startup, sleep=sleep)
        task = auto.start()
        self.assertIs(auto.start(), task)
        await asyncio.wait_for(entered.wait(), 2)
        await auto.close()
        self.assertTrue(task.done())
        self.assertEqual(auto.status, "stopped")
        self.assertTrue(self.manager.suspended)
        self.assertEqual(self.recovery.resume.await_count, 1)
        with self.assertRaises(RuntimeError):
            auto.start()

    async def test_close_drains_inflight_attempt(self):
        startup = self.setup_case("minimum")
        entered, release = asyncio.Event(), asyncio.Event()
        async def resume():
            entered.set()
            await release.wait()
            self.manager.resume(reason="maintenance")
            return []
        self.recovery.resume.side_effect = resume
        auto = self.coordinator(startup)
        task = auto.start()
        await asyncio.wait_for(entered.wait(), 2)
        close = asyncio.create_task(auto.close())
        try:
            await asyncio.sleep(0)
            self.assertFalse(close.done())
            self.assertFalse(task.done())
        finally:
            release.set()
            await asyncio.wait_for(close, 2)
        self.assertEqual(await task, "normal")
        self.assertEqual(self.delays, [])

    async def test_actual_recovery_marker_distinguishes_clean_startup(self):
        startup = self.setup_case()
        auto = self.coordinator(startup)
        self.assertEqual(await auto.start(), "normal")
        self.assertFalse(startup.recovery_executed)
        self.checkpoints.load.return_value = None
        self.marker["pending"] = True
        self.assertEqual(await auto.start(), "normal")
        self.assertTrue(startup.recovery_executed)
        self.assertEqual(await auto.start(), "normal")
        self.assertFalse(startup.recovery_executed)
