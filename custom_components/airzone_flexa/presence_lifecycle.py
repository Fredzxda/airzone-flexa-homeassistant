"""Persistence policy for presence observations and power boundaries."""
import asyncio
import time


class PresenceLifecycle:
    def __init__(self, tracker, store, *, interval=300, clock=time.monotonic):
        if interval <= 0 or store.tracker is not tracker:
            raise ValueError("Invalid presence lifecycle")
        self.tracker = tracker
        self.store = store
        self.interval = interval
        self.clock = clock
        self.lock = asyncio.Lock()
        self.started = False
        self.last_saved = None
        self.signature = None

    def _signature(self):
        return (self.tracker.maintenance, tuple(
            (z, r.last_confirmed, r.loss_count, r.open_loss_at,
             r.last_return_at) for z, r in self.tracker.records.items()))

    async def start(self):
        async with self.lock:
            if self.started:
                raise RuntimeError("Presence lifecycle already started")
            await self.store.load()
            self.signature = self._signature()
            self.last_saved = self.clock()
            self.started = True

    async def _flush(self, *, force=False):
        if not self.started:
            raise RuntimeError("Presence lifecycle not started")
        signature = self._signature()
        if (force or signature != self.signature
                or self.clock() - self.last_saved >= self.interval):
            await self.store.flush()
            self.signature = signature
            self.last_saved = self.clock()

    async def after_step(self):
        async with self.lock:
            await self._flush()

    async def before_power(self):
        async with self.lock:
            if not self.started:
                raise RuntimeError("Presence lifecycle not started")
            self.tracker.observe(None, maintenance=True)
            await self._flush(force=True)

    async def close(self):
        async with self.lock:
            if self.started:
                await self._flush(force=True)
                self.started = False
