"""Health protection driven by independent, periodic presence probes."""
from .registers import present_zones


class HealthGuard:
    """Track consecutive unhealthy observations, not individual zone errors.

    The coordinator must supply monotonic timestamps and regular probes.
    This guard owns only its own suspension reason.
    """

    def __init__(self, manager, *, loss_after=120.0, recovery_reads=2,
                 max_sample_gap=30.0, configured_mask=63):
        if loss_after <= 0 or recovery_reads < 2 or max_sample_gap <= 0:
            raise ValueError("Invalid health settings")
        if not 1 <= configured_mask <= 63:
            raise ValueError("Invalid configured zone mask")
        self.configured_mask = configured_mask
        self.manager = manager
        self.loss_after = loss_after
        self.recovery_reads = recovery_reads
        self.max_sample_gap = max_sample_gap
        self.last_sample = None
        self.loss_since = None
        self.good_reads = 0
        self.state = "unknown"
        self.tripped = False

    def observe(self, now: float, presence: int | None):
        """None means communication failure; zero supported bits means no zones."""
        if self.last_sample is not None and now <= self.last_sample:
            raise ValueError("Health samples must advance monotonically")
        if self.last_sample is not None and now - self.last_sample > self.max_sample_gap:
            self.loss_since = None
            self.good_reads = 0
        self.last_sample = now
        healthy = presence is not None and bool(present_zones(presence & self.configured_mask))
        if healthy:
            self.loss_since = None
            self.good_reads += 1
            if self.tripped and self.good_reads >= self.recovery_reads:
                self.manager.resume(reason="health")
                self.tripped = False
            self.state = "recovering" if self.tripped else "healthy"
        else:
            self.good_reads = 0
            self.state = "communication_lost" if presence is None else "zones_lost"
            if self.loss_since is None:
                self.loss_since = now
            if not self.tripped and now - self.loss_since >= self.loss_after:
                self.manager.suspend(reason="health")
                self.tripped = True
        return self.state
