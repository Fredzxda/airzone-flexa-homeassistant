"""Resume durable obligations before starting ordinary polling."""
from .restoration import ZoneSettings, plan


class StartupRecovery:
    def __init__(self, manager, power, power_journal, executor, zones):
        self.manager = manager
        self.power = power
        self.power_journal = power_journal
        self.executor = executor
        self.zones = tuple(sorted(set(zones)))

    async def run(self):
        # Must run before producers are started. Fail closed on storage errors.
        self.manager.suspend(reason="startup")
        try:
            await self.manager.drain()
            pending = await self.power_journal.pending()
            if pending:
                if self.power is None:
                    raise RuntimeError("Pending power obligation without configured switch")
                await self.power.recover_interrupted()
            saved = await self.executor.journal.load()
            if saved is None:
                self.manager.resume(reason="startup")
                return []
            settings = tuple(ZoneSettings(**item) for item in saved)
            plan(settings)
            if tuple(sorted(z.zone for z in settings)) != self.zones:
                raise RuntimeError("Saved zones do not match configuration")
            # A user-disabled switch must not be energized for settings alone.
            if self.power is not None and await self.power.switch.state() != "on":
                raise RuntimeError("Power not confirmed; settings recovery deferred")
            self.manager.suspend(reason="maintenance")
            self.manager.resume(reason="startup")
            _, failures = await self.executor.run(settings, retry_only=True)
            return failures
        except BaseException:
            self.manager.suspend(reason="startup")
            raise
