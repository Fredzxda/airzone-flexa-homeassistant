"""Register definitions for legacy Airzone Flexa 1.x."""

SYSTEM_MODE = 0
SYSTEM_CLOCK = 4
ZONE_PRESENCE = 9
MODE_MASK = 0x01FF
CLOCK_MASK = 0x3FFF
NIGHT_MASK = 0x0001
SCHEDULE_DISABLED_MASK = 0x0002
ENABLED_MASK = 0x0004
ZONE_STATE = 0
ZONE_MIN = 1
ZONE_MAX = 2
ZONE_TARGET = 3
ZONE_MASTER = 4
ZONE_CURRENT = 10


def zone_address(zone: int, offset: int) -> int:
    """Return register address; caller validates configured zone membership."""
    if not 1 <= zone <= 16 or not 0 <= offset < 256:
        raise ValueError('Invalid zone or offset')
    return zone * 256 + offset


def decode_temperature(word: int) -> float:
    """Decode a signed 16-bit temperature in tenths of a degree."""
    if not 0 <= word <= 65535:
        raise ValueError('Invalid register word')
    return (word - 65536 if word & 0x8000 else word) / 10


def masked_value(current: int, value: int, mask: int) -> int:
    """Replace selected bits, preserving the rest."""
    if any(not 0 <= x <= 65535 for x in (current, value, mask)):
        raise ValueError('Invalid register word or mask')
    return (current & ~mask) | (value & mask)
