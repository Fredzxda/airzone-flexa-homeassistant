"""Passive switch supervision; never suspend ordinary Modbus commands."""
import math


class SwitchHealth:
    def __init__(self, *, configured, stable_after=30, notify_after=120,
                 recovery_reads=2, max_sample_gap=30):
        if min(stable_after, notify_after, max_sample_gap) <= 0 or recovery_reads < 2:
            raise ValueError("Invalid switch health timing")
        self.configured = configured
        self.stable_after = stable_after
        self.notify_after = notify_after
        self.recovery_reads = recovery_reads
        self.max_sample_gap = max_sample_gap
        self.state = "unknown"
        self.on_since = None
        self.bad_since = None
        self.last_probe = None
        self.good_reads = 0
        self.last_time = None
        self.degraded = False
        self.reported = False
        self.events = []
        self.clear = False
        self.switch_revision = 0
        self.power_operation = False
        self.persisted_incoherence = False
        self._electrically_qualified = False

    def _time(self, now):
        if not math.isfinite(now) or (self.last_time is not None and now < self.last_time):
            raise ValueError("Invalid observation time")
        self.last_time = now

    def observe_switch(self, now, state):
        self._time(now)
        if not self.configured:
            return
        state = state if state in ("on", "off") else "unknown"
        if state != self.state:
            self._electrically_qualified = False
            self.switch_revision += 1
            self.state = state
            self.on_since = now if state == "on" else None
            self.good_reads = 0
        if state != "on" and not self.power_operation:
            self.degraded = True
        self._evaluate(now)

    def observe_probe(self, now, *, confirmed):
        self._time(now)
        if not self.configured:
            return
        if self.last_probe is not None and now <= self.last_probe:
            raise ValueError("Duplicate or stale probe")
        if self.last_probe is None or now - self.last_probe > self.max_sample_gap:
            self.good_reads = 0
        self.last_probe = now
        self.good_reads = self.good_reads + 1 if confirmed is True and self.state == "on" else 0
        self._evaluate(now)

    def invalidate(self, now):
        self._time(now)
        self._electrically_qualified = False
        self.last_probe = None
        self.good_reads = 0
        self.clear = False

    def tick(self, now, *, obligations_clear):
        self._time(now)
        self.clear = obligations_clear is True
        self._evaluate(now)

    def _evaluate(self, now):
        if not self.configured or self.power_operation:
            return
        if self.state != "on":
            if self.bad_since is None:
                self.bad_since = now
            if not self.reported and now - self.bad_since >= self.notify_after:
                self.reported = True
                self.events.append("switch_degraded")
        elif not self.degraded:
            self.bad_since = None
        if self.ready(now):
            self._electrically_qualified = True
        if self.degraded and self.ready(now):
            self.degraded = False
            self.bad_since = None
            if self.reported:
                self.events.append("switch_recovered")
            self.reported = False

    def begin_power_operation(self, now):
        self._time(now)
        if self.power_operation:
            raise RuntimeError("Power operation already active")
        self.power_operation = True
        self.invalidate(now)

    def end_power_operation(self, now, state):
        self._time(now)
        self.power_operation = False
        self.invalidate(now)
        self.on_since = None
        self.state = "unknown"
        self.switch_revision += 1
        self.observe_switch(now, state)

    def evidence_ready(self, now):
        return bool(self.configured and not self.power_operation and self.state == "on"
                    and self.on_since is not None and now - self.on_since >= self.stable_after
                    and self.last_probe is not None and 0 <= now - self.last_probe <= self.max_sample_gap
                    and self.good_reads >= self.recovery_reads)

    def ready(self, now):
        return self.clear and not self.persisted_incoherence and self.evidence_ready(now)

    def hold_incoherence(self, now):
        self._time(now)
        self._electrically_qualified = False
        self.persisted_incoherence = True
        self.degraded = True
        self.clear = False

    def release_incoherence(self, now):
        self._time(now)
        self.persisted_incoherence = False
        self._evaluate(now)

    def electrically_qualified(self):
        """Latched electrical evidence, not permission to dispatch a cut.

        Isolated or stale Modbus observations and temporary operational
        obligations do not revoke established switch evidence. A switch
        transition, explicit invalidation or durable incoherence does.
        """
        return bool(self.configured and self._electrically_qualified
                    and self.state == "on" and not self.power_operation
                    and not self.persisted_incoherence and not self.degraded)

    def can_restart(self, now):
        return not self.degraded and self.ready(now)

    def drain_events(self):
        events = tuple(self.events)
        self.events.clear()
        return events
