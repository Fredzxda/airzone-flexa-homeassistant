"""Register definitions for legacy Airzone Flexa 1.x."""

MAX_ZONES = 6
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
    if not 1 <= zone <= MAX_ZONES or not 0 <= offset < 256:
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


def presence_mask(zones):
    """Encode configured zone numbers, including nonconsecutive zones."""
    mask = 0
    for zone in zones:
        if not 1 <= zone <= MAX_ZONES:
            raise ValueError("Invalid zone")
        mask |= 1 << (zone - 1)
    return mask


def present_zones(word: int) -> tuple[int, ...]:
    """Decode supported zone bits without interpreting reserved bits."""
    if not 0 <= word <= 65535:
        raise ValueError("Invalid register word")
    return tuple(z for z in range(1, MAX_ZONES + 1) if word & (1 << (z - 1)))


# Only established consultative words; unknown words and mixed blocks stay FC03.
READ_ONLY_REGISTERS = frozenset({ZONE_PRESENCE} | {
    zone_address(zone, offset) for zone in range(1, MAX_ZONES + 1)
    for offset in (ZONE_MASTER, ZONE_CURRENT)
})


def input_register_allowed(address):
    return type(address) is int and address in READ_ONLY_REGISTERS
