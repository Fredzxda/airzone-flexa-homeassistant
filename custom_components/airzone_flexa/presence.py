"""Individual Tacto observations from the confirmed presence bitmap."""
from dataclasses import dataclass, replace
import time

from .registers import presence_mask, present_zones


@dataclass(frozen=True)
class ZonePresence:
    state: str = "unknown"
    last_confirmed: bool | None = None
    last_confirmed_at: float | None = None
    loss_count: int = 0
    last_loss_at: float | None = None
    last_return_at: float | None = None
    last_loss_duration: float | None = None
    open_loss_at: float | None = None


HISTORY_LIMIT = 100


@dataclass(frozen=True)
class LossEvent:
    number: int
    lost_at: float
    returned_at: float | None = None


class PresenceTracker:
    def __init__(self, zones, *, clock=time.time):
        self.zones = tuple(sorted(set(zones)))
        if not presence_mask(self.zones):
            raise ValueError("No configured zones")
        self.clock = clock
        self.records = {z: ZonePresence() for z in self.zones}
        self.maintenance = False
        self.events = {z: () for z in self.zones}

    def observe(self, word, *, maintenance=False):
        if maintenance:
            self.maintenance = True
            self.records = {z: replace(r, state="maintenance")
                            for z, r in self.records.items()}
            return
        if word is None:
            self.records = {z: replace(r, state="unknown")
                            for z, r in self.records.items()}
            return
        present = present_zones(word)
        now = self.clock()
        for z, old in self.records.items():
            found = z in present
            changes = dict(state="present" if found else "absent",
                           last_confirmed=found, last_confirmed_at=now)
            if not found and old.last_confirmed is True and not self.maintenance:
                changes.update(loss_count=old.loss_count + 1,
                               last_loss_at=now, open_loss_at=now)
                self.events[z] = (*self.events[z], LossEvent(old.loss_count + 1, now))[-HISTORY_LIMIT:]
            if found and old.last_confirmed is False:
                changes["last_return_at"] = now
                if old.open_loss_at is not None:
                    events = self.events[z]
                    if events and events[-1].number == old.loss_count and events[-1].returned_at is None:
                        self.events[z] = (*events[:-1], replace(events[-1], returned_at=now))
                    changes.update(last_loss_duration=max(0, now-old.open_loss_at),
                                   open_loss_at=None)
            self.records[z] = replace(old, **changes)
        self.maintenance = False

    def snapshot(self):
        return dict(self.records)

    @property
    def missing(self):
        return tuple(z for z, r in self.records.items() if r.state == "absent")

    @property
    def present(self):
        return tuple(z for z, r in self.records.items() if r.state == "present")
