"""Flexa clock encoding and daily bounded synchronization policy."""
from datetime import timedelta

from .registers import CLOCK_MASK


def encode_clock(now):
    return now.isoweekday() | (now.hour << 3) | (now.minute << 8)


def clock_matches(word, now, *, tolerance=2):
    day = word & 7
    hour = (word >> 3) & 31
    minute = (word >> 8) & 63
    if not 1 <= day <= 7 or hour >= 24 or minute >= 60:
        return False
    # Compare weekly minutes cyclically, including midnight/week rollover.
    expected = (now.isoweekday() - 1) * 1440 + now.hour * 60 + now.minute
    actual = (day - 1) * 1440 + hour * 60 + minute
    difference = (actual - expected + 5040) % 10080 - 5040
    return abs(difference) <= tolerance


class DailyClockSync:
    """One successful check per local day; up to 3 attempts in 04:15–04:25."""
    def __init__(self):
        self.day = None
        self.attempts = 0
        self.completed = False
        self.next_attempt = None

    def due(self, now):
        if now.date() != self.day:
            self.day = now.date()
            self.attempts = 0
            self.completed = False
            self.next_attempt = None
        return (now.hour == 4 and 15 <= now.minute < 25
                and not self.completed and self.attempts < 3
                and (self.next_attempt is None or now >= self.next_attempt))

    def record(self, now, *, confirmed):
        self.attempts += 1
        self.completed = confirmed
        self.next_attempt = now + timedelta(minutes=1)
