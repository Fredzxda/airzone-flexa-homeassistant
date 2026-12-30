"""Bounded automatic retry of existing startup obligations.

No independent Modbus polling or new recovery/cut request. Runtime owns
this task, feeds it startup/failed-recovery entry points and drains it on unload.
"""
import asyncio
import math

from .retry_fault import TransientRecoveryFailure


class AutomaticRecovery:
    def __init__(self, startup, *, delays=(30, 60, 120, 240, 300),
                 sleep=asyncio.sleep):
        delays = tuple(delays)
        if not delays or any(not math.isfinite(d) or d <= 0 for d in delays):
            raise ValueError("Invalid retry delays")
        if any(a > b for a, b in zip(delays, delays[1:])):
            raise ValueError("Retry delays must not decrease")
        self.startup = startup
        self.manager = startup.manager
        self.delays = delays
        self.sleep = sleep
        self.task = None
        self.closed = False
        self.waiting = False
        self.status = "idle"
        self.last_error = None
        self.retries = 0

    def start(self):
        """One task for startup or a failed durable recovery, never a new cut.

        Explicitly starting again after exhaustion is a runtime/user decision.
        Do not call start on every ordinary presence observation.
        """
        if self.closed:
            raise RuntimeError("Automatic recovery closed")
        if self.task is None or self.task.done():
            self.retries = 0
            self.startup.recovery_executed = False
            self.last_error = None
            self.task = asyncio.create_task(self._run())
        return self.task

    async def _attempt(self, expected=None):
        self.status = "recovering"
        self.last_error = None
        try:
            if expected is None:
                return await self.startup.run()
            return await self.startup.retry(expected_attempt=expected)
        except Exception as err:
            self.last_error = err
            return ("temporary_failure" if isinstance(err, TransientRecoveryFailure)
                    else "intervention_required")

    async def _run(self):
        result = await self._attempt()
        for delay in self.delays:
            self.status = result
            if (self.closed or result in ("normal", "degraded", "retry_superseded")
                    or not self.startup.retryable):
                return result
            if "startup" not in self.manager.suspension_reasons:
                return result
            attempt = self.startup.attempt_id
            epoch = self.manager.maintenance_epoch
            self.status = "waiting_retry"
            self.waiting = True
            try:
                await self.sleep(delay)
            finally:
                self.waiting = False
            if self.closed:
                self.status = "stopped"
                return self.status
            # A user repair or another startup attempt supersedes the timer.
            # Health-only observations do not change the maintenance epoch.
            if (self.startup.attempt_id != attempt
                    or self.manager.maintenance_epoch != epoch
                    or self.startup.lock.locked()
                    or self.manager.maintenance_owner is not None
                    or "startup" not in self.manager.suspension_reasons
                    or self.manager.suspension_reasons - {"startup", "manual", "maintenance", "health"}):
                self.status = "retry_superseded"
                return self.status
            self.retries += 1
            result = await self._attempt(expected=attempt)
        self.status = result
        if self.startup.retryable and result not in ("normal", "degraded", "retry_superseded"):
            self.status = "retry_exhausted"
        return self.status

    async def close(self):
        """Cancel a waiting timer, but drain an active recovery before unload."""
        self.closed = True
        if self.task is not None:
            if self.waiting:
                self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
        self.status = "stopped"
