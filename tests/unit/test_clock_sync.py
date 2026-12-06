from datetime import datetime, timedelta
import unittest

from custom_components.airzone_flexa.clock_sync import (
    DailyClockSync, encode_clock, clock_matches)
from custom_components.airzone_flexa.command_manager import CommandManager
from tests.fixtures.recovery import Bus


class ClockPolicyTests(unittest.TestCase):
    def test_encoding_tolerance_and_week_rollover(self):
        now = datetime(2026, 12, 7, 4, 15)
        self.assertEqual(encode_clock(now), 1 | (4 << 3) | (15 << 8))
        self.assertTrue(clock_matches(0xC000 | encode_clock(now), now))
        self.assertTrue(clock_matches(encode_clock(now - timedelta(minutes=2)), now))
        self.assertFalse(clock_matches(encode_clock(now - timedelta(minutes=3)), now))
        self.assertFalse(clock_matches(0, now))
        midnight = datetime(2026, 12, 7)
        self.assertTrue(clock_matches(encode_clock(midnight - timedelta(minutes=1)), midnight))

    def test_daily_window_and_bounded_retry(self):
        policy = DailyClockSync()
        now = datetime(2026, 12, 7, 4, 15)
        self.assertFalse(policy.due(now - timedelta(minutes=1)))
        self.assertTrue(policy.due(now))
        policy.record(now, confirmed=False)
        self.assertFalse(policy.due(now + timedelta(seconds=30)))
        self.assertTrue(policy.due(now + timedelta(minutes=1)))
        policy.record(now + timedelta(minutes=1), confirmed=True)
        self.assertFalse(policy.due(now + timedelta(minutes=2)))
        self.assertTrue(policy.due(now + timedelta(days=1)))


class ClockTransactionTests(unittest.IsolatedAsyncioTestCase):
    async def test_preserve_high_bits_and_recompute_at_verification(self):
        bus = Bus()
        bus.words[4] = 0xC000
        manager = CommandManager(bus)
        now = datetime(2026, 12, 7, 4, 15)
        times = iter((now, now + timedelta(minutes=1)))
        result = await manager.synchronize_clock(lambda: next(times))
        self.assertEqual(result.status, "confirmed")
        self.assertEqual(bus.words[4], 0xC000 | encode_clock(now))
        result = await manager.synchronize_clock(lambda: now)
        self.assertEqual(result.status, "confirmed")
        manager.suspend(reason="startup")
        self.assertEqual((await manager.synchronize_clock(lambda: now)).status, "suspended")
