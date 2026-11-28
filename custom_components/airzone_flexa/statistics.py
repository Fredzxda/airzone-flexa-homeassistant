"""Bounded in-memory statistics for logical transport operations and commands."""
from collections import Counter
from time import monotonic


class Statistics:
    def __init__(self):
        self.started = monotonic()
        self.operations = Counter()
        self.commands = Counter()
        self.errors_by_address = Counter()
        self.latency_sum = 0.0
        self.latency_max = 0.0
        self.successes = 0

    def operation(self, kind, address, outcome, elapsed):
        self.operations[kind, outcome] += 1
        if outcome == "success":
            self.successes += 1
            self.latency_sum += elapsed
            self.latency_max = max(self.latency_max, elapsed)
        elif outcome == "error":
            self.errors_by_address[address] += 1

    def command(self, kind, status, attempts):
        self.commands[kind, status] += 1
        if status == "confirmed" and attempts > 1:
            self.commands[kind, "recovered"] += 1

    def snapshot(self):
        errors = sum(n for (_, outcome), n in self.operations.items()
                     if outcome == "error")
        total = self.successes + errors
        return {
            "uptime_seconds": monotonic() - self.started,
            "operations": {f"{k}.{s}": n for (k, s), n in self.operations.items()},
            "commands": {f"{k}.{s}": n for (k, s), n in self.commands.items()},
            "errors_by_address": dict(self.errors_by_address),
            "success_rate": self.successes / total if total else None,
            "mean_success_seconds": self.latency_sum / self.successes if self.successes else None,
            "max_success_seconds": self.latency_max if self.successes else None,
        }


class MeteredTransport:
    """Measure calls, including pacing and connection overhead, not wire RTT."""
    def __init__(self, transport, statistics):
        self.transport = transport
        self.statistics = statistics

    async def _call(self, kind, address, *args):
        import asyncio
        start = monotonic()
        outcome = "error"
        try:
            result = await getattr(self.transport, kind)(address, *args)
            outcome = "success"
            return result
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        finally:
            self.statistics.operation(kind, address, outcome, monotonic() - start)

    async def read(self, address):
        return await self._call("read", address)

    async def write(self, address, value):
        await self._call("write", address, value)
