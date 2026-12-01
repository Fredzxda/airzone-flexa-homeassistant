"""Restricted settings repair: no power operations or temporary stages."""
from dataclasses import asdict
from .registers import (ZONE_PRESENCE, SYSTEM_MODE, MODE_MASK, ZONE_MIN, ZONE_MAX,
                        ZONE_TARGET, ZONE_STATE, ENABLED_MASK, NIGHT_MASK,
                        zone_address, presence_mask)
from .restoration import plan, restoration_writes, ZoneSettings


class RepairError(Exception):
    pass


class SettingsRepair:
    def __init__(self, manager, zones, verify_power, *, timeout=12):
        self.manager = manager
        self.zones = tuple(sorted(set(zones)))
        self.mask = presence_mask(self.zones)
        if not self.mask or timeout <= 0:
            raise ValueError("Invalid repair configuration")
        self.verify_power = verify_power
        self.timeout = timeout

    async def _read(self, owner, address, mask=0):
        result = await self.manager.execute(address, owner=owner, presence_mask=mask,
                                            timeout=self.timeout, max_attempts=1)
        if result.status != "confirmed" or result.value is None:
            raise RepairError(f"Unconfirmed register {address}")
        return result.value

    async def _guard(self, owner, mode):
        if owner is None or owner is not self.manager.repair_owner:
            raise RepairError("Exclusive repair authorization required")
        if type(mode) is not int or mode not in (1, 3, 4):
            raise RepairError("Unsupported repair mode")
        if await self.verify_power() is not True:
            raise RepairError("Power or controller identity unconfirmed")
        if await self._read(owner, ZONE_PRESENCE) & self.mask != self.mask:
            raise RepairError("Configured zones missing")
        if await self._read(owner, SYSTEM_MODE) & MODE_MASK != mode:
            raise RepairError("Operating mode changed")

    async def _validate(self, owner, settings, mode):
        await self._guard(owner, mode)
        for z in settings:
            await self._validate_limits(owner, z)

    async def _validate_limits(self, owner, z):
        for offset, expected in ((ZONE_MIN, z.minimum), (ZONE_MAX, z.maximum)):
            if await self._read(owner, zone_address(z.zone, offset), presence_mask((z.zone,))) != expected:
                raise RepairError("Zone limits changed")

    async def restore(self, settings, *, owner, mode):
        settings = tuple(settings)
        if any(not isinstance(z, ZoneSettings) or any(type(v) is not int for v in asdict(z).values()) for z in settings):
            raise ValueError("Invalid settings")
        plan(settings)
        if tuple(sorted(z.zone for z in settings)) != self.zones:
            raise ValueError("Incomplete configured-zone settings")
        await self._validate(owner, settings, mode)
        writes = restoration_writes(settings)
        by_zone = {z.zone: z for z in settings}
        for write in writes:
            await self._guard(owner, mode)
            if write.offset == ZONE_TARGET:
                await self._validate_limits(owner, by_zone[write.zone])
            result = await self.manager.execute(write.address, value=write.value,
                mask=write.mask, presence_mask=write.presence, owner=owner,
                timeout=self.timeout, max_attempts=1)
            if result.status != "confirmed":
                raise RepairError(f"Restoration failed at {write.address}")
        await self._guard(owner, mode)
        for write in writes:
            if await self._read(owner, write.address, write.presence) & write.mask != write.value & write.mask:
                raise RepairError(f"Verification failed at {write.address}")
        await self._validate(owner, settings, mode)
        return True

    async def read_live(self, *, owner, mode):
        """Read a candidate for explicit abandonment; never write or clear journals."""
        await self._guard(owner, mode)
        settings = []
        for zone in self.zones:
            words = []
            for offset in (ZONE_MIN, ZONE_MAX, ZONE_TARGET, ZONE_STATE):
                words.append(await self._read(owner, zone_address(zone, offset), presence_mask((zone,))))
            settings.append(ZoneSettings(zone, *words))
        await self._validate(owner, settings, mode)
        for write in restoration_writes(settings):
            if await self._read(owner, write.address, write.presence) & write.mask != write.value & write.mask:
                raise RepairError("Live settings changed")
        await self._guard(owner, mode)
        return tuple(settings)
