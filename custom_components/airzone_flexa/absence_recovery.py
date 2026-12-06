"""One automatic attempt per continuously confirmed all-zone absence."""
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
        self.armed = False
        self.candidate = None
        self.consumed = False

    def observe(self, now, word, *, mask, epoch, max_gap, snapshot):
        """Called only for existing presence probes; no independent polling.

        Never use settings loaded from disk alone to initiate a cut. A full
        live observation in this epoch must precede the loss. Freeze a
        complete fresh snapshot at the first zero observation.
        """
        if (epoch != self.epoch or self.last is None
                or not 0 < now - self.last <= max_gap):
            self.armed = False
            self.candidate = None
            self.consumed = False
        self.epoch = epoch
        self.last = now
        if word is None:
            self.armed = False
            self.candidate = None
            return
        present = word & mask
        if present == mask:
            self.armed = True
            self.candidate = None
            self.consumed = False
        elif present:
            self.candidate = None
            # A partial return is not sufficient to authorize a new episode.
            if self.consumed:
                self.armed = False
        elif self.armed and not self.consumed and self.candidate is None:
            self.armed = False
            try:
                mode, settings = snapshot()
                if mode not in (1, 3, 4):
                    return
            except (ValueError, KeyError):
                return
            self.candidate = AbsenceCandidate(now, epoch, mode, settings)

    def eligible(self, now, *, epoch, delay, max_gap):
        candidate = self.candidate
        if (candidate is None or self.consumed or candidate.epoch != epoch
                or self.last is None or not 0 <= now - self.last <= max_gap
                or now - candidate.since < delay):
            return None
        return candidate

    def consume(self, candidate):
        if self.consumed or self.candidate != candidate:
            raise RuntimeError("Absence authorization superseded")
        self.consumed = True
