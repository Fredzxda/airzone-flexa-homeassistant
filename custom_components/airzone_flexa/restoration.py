"""Pure restoration planning; execution requires an exclusive maintenance owner."""
from dataclasses import dataclass

from .registers import (
    ENABLED_MASK, NIGHT_MASK, ZONE_STATE, ZONE_MIN, ZONE_MAX,
    ZONE_TARGET, zone_address, presence_mask,
)


@dataclass(frozen=True)
class ZoneSettings:
    zone: int
    minimum: int
    maximum: int
    target: int
    state: int

    def __post_init__(self):
        zone_address(self.zone, ZONE_STATE)
        if not 0 <= self.minimum < self.maximum <= 65535:
            raise ValueError("Invalid zone limits")
        if not self.minimum <= self.target <= self.maximum:
            raise ValueError("Target outside saved limits")
        if not 0 <= self.state <= 65535:
            raise ValueError("Invalid zone state")


@dataclass(frozen=True)
class Write:
    zone: int
    offset: int
    value: int
    mask: int = 65535

    @property
    def address(self):
        return zone_address(self.zone, self.offset)

    @property
    def presence(self):
        return presence_mask((self.zone,))


@dataclass(frozen=True)
class Stage:
    name: str
    writes: tuple[Write, ...]
    settle_seconds: float = 0


def plan(settings):
    """Use each zone's saved limits; preserve unrelated state bits."""
    zones = tuple(sorted(settings, key=lambda item: item.zone))
    if not zones or len({z.zone for z in zones}) != len(zones):
        raise ValueError("Expected distinct configured zones")
    return (
        Stage("enable", tuple(Write(z.zone, ZONE_STATE, ENABLED_MASK, ENABLED_MASK)
                              for z in zones), 10),
        Stage("minimum", tuple(Write(z.zone, ZONE_TARGET, z.minimum)
                               for z in zones), 30),
        Stage("maximum", tuple(Write(z.zone, ZONE_TARGET, z.maximum)
                               for z in zones), 30),
        Stage("restore_target", tuple(Write(z.zone, ZONE_TARGET, z.target)
                                      for z in zones)),
        Stage("restore_state", tuple(Write(z.zone, ZONE_STATE, z.state,
                                           ENABLED_MASK | NIGHT_MASK)
                                     for z in zones)),
    )


def restoration_writes(settings):
    """Compensation plan, also suitable for retry without power cycling."""
    stages = plan(settings)
    return stages[-2].writes + stages[-1].writes
