"""Last confirmed ordinary settings, separate from availability and recovery journals."""
import time
from .registers import (ZONE_STATE, ZONE_MIN, ZONE_MAX, ZONE_TARGET,
                        SYSTEM_MODE, MODE_MASK, presence_mask, zone_address)
from .restoration import ZoneSettings


class ConfirmedSettings:
    def __init__(self, zones, *, clock=time.time):
        self.zones = tuple(sorted(set(zones)))
        if not presence_mask(self.zones):
            raise ValueError("No configured zones")
        self.addresses = {SYSTEM_MODE} | {
            zone_address(z, offset) for z in self.zones
            for offset in (ZONE_MIN, ZONE_MAX, ZONE_TARGET, ZONE_STATE)}
        self.clock = clock
        self.values = {}
        self.revision = 0

    def record(self, address, value):
        if address not in self.addresses or value is None:
            return
        if type(value) is not int or not 0 <= value <= 65535:
            raise ValueError("Invalid register word")
        self.values[address] = (value, self.clock())
        self.revision += 1

    def snapshot(self, *, max_age):
        now = self.clock()
        def read(address):
            value, timestamp = self.values[address]
            if not 0 <= now - timestamp <= max_age:
                raise ValueError("Stale confirmed settings")
            return value
        try:
            mode = read(SYSTEM_MODE) & MODE_MASK
            settings = tuple(ZoneSettings(z, *(read(zone_address(z, offset))
                             for offset in (ZONE_MIN, ZONE_MAX, ZONE_TARGET, ZONE_STATE)))
                             for z in self.zones)
        except KeyError as exc:
            raise ValueError("Incomplete confirmed settings") from exc
        return mode, settings

    def export(self):
        return {"zones": list(self.zones), "values": {
            str(a): [v, t] for a, (v, t) in self.values.items()}}

    def restore(self, data):
        import math
        if data["zones"] != list(self.zones):
            raise ValueError("Configured zones changed")
        values = {}
        for key, pair in data["values"].items():
            address = int(key)
            value, timestamp = pair
            if (address not in self.addresses or type(value) is not int
                    or not 0 <= value <= 65535 or type(timestamp) not in (int, float)
                    or not math.isfinite(timestamp) or timestamp < 0):
                raise ValueError("Invalid confirmed settings")
            values[address] = (value, timestamp)
        self.values = values
        self.revision += 1
