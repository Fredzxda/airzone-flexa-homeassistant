"""Home Assistant storage lifecycle; runtime owner must call start and close."""
import asyncio
from datetime import timedelta

from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store

from .statistics import Statistics


class StatisticsStore:
    def __init__(self, hass, entry_id, statistics):
        self.hass = hass
        self.statistics = statistics
        self.store = Store(hass, 1, f"airzone_flexa.{entry_id}.statistics")
        self.lock = asyncio.Lock()
        self.saved_revision = -1
        self.unsubscribe = []
        self.closed = False

    async def start(self):
        """Load before any polling or commands begin."""
        data = await self.store.async_load()
        if data is not None:
            self.statistics.cumulative = Statistics.restore(data)
        self.saved_revision = self.statistics.revision
        self.unsubscribe.append(async_track_time_interval(
            self.hass, self._periodic, timedelta(minutes=5)))
        self.unsubscribe.append(self.hass.bus.async_listen_once(
            EVENT_HOMEASSISTANT_STOP, self._stop))

    async def _periodic(self, _now):
        await self.flush()

    async def _stop(self, _event):
        await self.flush()

    async def flush(self):
        async with self.lock:
            revision = self.statistics.revision
            if revision != self.saved_revision:
                await self.store.async_save(self.statistics.cumulative.export())
                self.saved_revision = revision

    async def reset(self):
        self.statistics.reset()
        await self.flush()

    async def close(self):
        """Call after producers stop; unsubscribe and flush pending changes."""
        if not self.closed:
            self.closed = True
            for unsubscribe in self.unsubscribe:
                unsubscribe()
            self.unsubscribe.clear()
        await self.flush()
