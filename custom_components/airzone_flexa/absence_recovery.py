"""One automatic attempt per bounded, confirmed all-zone absence."""
from dataclasses import dataclass


@dataclass(frozen=True)
class AbsenceCandidate:
    since: float
    epoch: int
    mode: int
    settings: tuple


class AbsenceRecovery:
    def __init__(self):
        self.epoch = None
        self.last = None
        self.last_valid = None
        self.armed = False
        self.candidate = None
        self.consumed = False
        self.missed_probes = 0
        self.zero_reads = 0
        self.reason = "awaiting_full_presence"

    def _disarm(self, reason):
        self.armed = False
        self.candidate = None
        self.zero_reads = 0
        self.reason = reason

    def observe(self, now, word, *, mask, epoch, max_gap, snapshot):
        """Keep at most one isolated missing probe between valid observations.

        Unknown is never absence evidence. A subsequent valid zero and a
        second consecutive zero are required before admission. Long gaps,
        two consecutive failures and maintenance epochs invalidate evidence.
        Freeze fresh settings only at the first valid all-absent observation.
        """
        if epoch != self.epoch:
            self._disarm("awaiting_full_presence")
            self.consumed = False
            self.last_valid = None
            self.missed_probes = 0
        elif (self.last is None or not 0 < now - self.last <= max_gap
                or (self.last_valid is not None
                    and now - self.last_valid > 2 * max_gap)):
            self._disarm("probe_gap")
            self.last_valid = None
            self.missed_probes = 0
        self.epoch = epoch
        self.last = now
        if word is None:
            self.missed_probes += 1
            self.zero_reads = 0
            if self.missed_probes > 1:
                self._disarm("consecutive_probe_failures")
            elif self.armed or self.candidate is not None:
                self.reason = "awaiting_valid_probe"
            return

        self.last_valid = now
        self.missed_probes = 0
        present = word & mask
        # Track consecutive valid zeros independently of automatic arming.
        # Explicit recovery may be requested even when auto admission failed.
        self.zero_reads = self.zero_reads + 1 if not present else 0
        if present == mask:
            self.armed = True
            self.candidate = None
            self.consumed = False
            self.zero_reads = 0
            self.reason = "armed"
        elif present:
            self.candidate = None
            self.zero_reads = 0
            # A partial return cannot rearm a consumed episode.
            if self.consumed:
                self.armed = False
            self.reason = "partial_presence"
        elif self.consumed:
            self.reason = "attempt_consumed"
        elif self.armed and self.candidate is None:
            self.armed = False
            try:
                mode, settings = snapshot()
                if mode not in (1, 3, 4):
                    self.reason = "invalid_operating_mode"
                    return
            except (ValueError, KeyError):
                self.reason = "missing_or_stale_settings"
                return
            self.candidate = AbsenceCandidate(now, epoch, mode, settings)
            self.reason = "confirming_absence"
        elif self.candidate is not None:
            self.reason = "confirming_absence"

    def eligible(self, now, *, epoch, delay, max_gap):
        candidate = self.candidate
        if (candidate is None or self.consumed or candidate.epoch != epoch
                or self.last is None or not 0 <= now - self.last <= max_gap
                or self.missed_probes or self.zero_reads < 2
                or now - candidate.since < delay):
            return None
        return candidate

    def consume(self, candidate):
        if self.consumed or self.candidate != candidate:
            raise RuntimeError("Absence authorization superseded")
        self.consumed = True
        self.reason = "attempt_consumed"
