"""Bounded in-memory statistics for logical transport operations and commands."""
from collections import Counter
from time import monotonic, time


class Statistics:
    def __init__(self):
        self.started = monotonic()
        self.since = time()
        self.operations = Counter()
        self.commands = Counter()
        self.errors_by_address = Counter()
        self.latency_sum = 0.0
        self.latency_max = 0.0
        self.successes = 0
        self.entity_duration_sum = 0.0
        self.entity_duration_max = 0.0
        self.entity_duration_count = 0

    def operation(self, kind, address, outcome, elapsed):
        self.operations[kind, outcome] += 1
        if outcome == "success":
            self.successes += 1
            self.latency_sum += elapsed
            self.latency_max = max(self.latency_max, elapsed)
        elif outcome == "error":
            self.errors_by_address[address] += 1

    def command(self, kind, status, attempts, elapsed=None):
        if kind == "entity_write" and elapsed is not None:
            self.entity_duration_sum += elapsed
            self.entity_duration_max = max(self.entity_duration_max, elapsed)
            self.entity_duration_count += 1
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
            "entity_command_mean_seconds": self.entity_duration_sum / self.entity_duration_count if self.entity_duration_count else None,
            "entity_command_max_seconds": self.entity_duration_max if self.entity_duration_count else None,
            "entity_command_duration_count": self.entity_duration_count,
            "mean_success_seconds": self.latency_sum / self.successes if self.successes else None,
            "max_success_seconds": self.latency_max if self.successes else None,
        }

    def export(self):
        """JSON-compatible cumulative counters, not derived averages."""
        return {
            "since": self.since,
            "operations": [[k, s, n] for (k, s), n in self.operations.items()],
            "commands": [[k, s, n] for (k, s), n in self.commands.items()],
            "errors_by_address": dict(self.errors_by_address),
            "latency_sum": self.latency_sum,
            "latency_max": self.latency_max,
            "successes": self.successes,
            "entity_duration_sum": self.entity_duration_sum,
            "entity_duration_max": self.entity_duration_max,
            "entity_duration_count": self.entity_duration_count,
        }

    @classmethod
    def restore(cls, data):
        result = cls()
        result.since = data["since"]
        result.operations.update({(k, s): n for k, s, n in data["operations"]})
        result.commands.update({(k, s): n for k, s, n in data["commands"]})
        result.errors_by_address.update({int(k): n for k, n in data["errors_by_address"].items()})
        result.latency_sum = data["latency_sum"]
        result.latency_max = data["latency_max"]
        result.successes = data["successes"]
        result.entity_duration_sum = data.get("entity_duration_sum", 0.0)
        result.entity_duration_max = data.get("entity_duration_max", 0.0)
        result.entity_duration_count = data.get("entity_duration_count", 0)
        return result


class PersistentStatistics:
    """Two scopes; existing snapshot API continues to return session metrics."""
    def __init__(self):
        self.session = Statistics()
        self.cumulative = Statistics()
        self.revision = 0

    def operation(self, *args):
        self.session.operation(*args)
        self.cumulative.operation(*args)
        self.revision += 1

    def command(self, *args):
        self.session.command(*args)
        self.cumulative.command(*args)
        self.revision += 1

    def snapshot(self):
        return self.session.snapshot()

    def cumulative_snapshot(self):
        result = self.cumulative.snapshot()
        result.pop("uptime_seconds")
        result["since"] = self.cumulative.since
        return result

    def reset(self):
        self.session = Statistics()
        self.cumulative = Statistics()
        self.revision += 1


class MeteredTransport:
    """Measure calls, including pacing and connection overhead, not wire RTT."""
    def __init__(self, transport, statistics):
        self.transport = transport
        self.statistics = statistics
        self.function_codes = Counter()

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
            fc = {"read": "03", "read_burst": "03", "read_input": "04", "write": "06"}[kind]
            self.function_codes[f"fc{fc}.{outcome}"] += 1
            self.statistics.operation("read" if kind == "read_input" else kind,
                                      address, outcome, monotonic() - start)

    async def read(self, address):
        return await self._call("read", address)

    async def read_input(self, address):
        return await self._call("read_input", address)

    async def read_burst(self, address, count):
        return await self._call("read_burst", address, count)

    async def write(self, address, value):
        await self._call("write", address, value)
