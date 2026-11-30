import unittest
from custom_components.airzone_flexa.presence import PresenceTracker, HISTORY_LIMIT
from custom_components.airzone_flexa.presence_history import export_history, restore_history


class EventTests(unittest.TestCase):
    def test_multiple_losses_and_reload(self):
        now = [100]
        tracker = PresenceTracker((1, 6), clock=lambda: now[0])
        tracker.observe(33)
        tracker.observe(1)
        now[0] = 115
        tracker.observe(33)
        now[0] = 130
        tracker.observe(1)
        restored = PresenceTracker((1, 6), clock=lambda: now[0])
        restore_history(restored, export_history(tracker))
        now[0] = 145
        restored.observe(33)
        self.assertEqual([(e.lost_at, e.returned_at) for e in restored.events[6]],
                         [(100, 115), (130, 145)])
        self.assertEqual(restored.events[1], ())

    def test_bounded_history_keeps_total(self):
        tracker = PresenceTracker((1,))
        tracker.observe(1)
        for _ in range(HISTORY_LIMIT + 2):
            tracker.observe(0)
            tracker.observe(1)
        self.assertEqual(len(tracker.events[1]), HISTORY_LIMIT)
        self.assertEqual(tracker.events[1][0].number, 3)
        self.assertEqual(tracker.records[1].loss_count, HISTORY_LIMIT + 2)

    def test_v1_open_loss_migration(self):
        tracker = PresenceTracker((1,))
        tracker.observe(1)
        tracker.observe(0)
        data = export_history(tracker)
        data["version"] = 1
        del data["events"]
        restored = PresenceTracker((1,))
        restore_history(restored, data)
        restored.observe(1)
        self.assertEqual(len(restored.events[1]), 1)
        self.assertIsNotNone(restored.events[1][0].returned_at)

    def test_invalid_event_rejected(self):
        tracker = PresenceTracker((1,))
        tracker.observe(1)
        tracker.observe(0)
        data = export_history(tracker)
        data["events"]["1"][0]["number"] = 0
        with self.assertRaises(ValueError):
            restore_history(tracker, data)
