"""Read strategy configuration shared by config flow and runtime."""
READ_UNIT = "unit"
READ_BURST = "burst"
DEFAULT_READ_MODE = READ_BURST
READ_MODES = (READ_UNIT, READ_BURST)
CONF_READ_MODE = "read_mode"

TRANSPORT_TCP = "tcp"
TRANSPORT_RTU_TCP = "rtu_over_tcp"
TRANSPORT_MODES = (TRANSPORT_TCP, TRANSPORT_RTU_TCP)
DEFAULT_TRANSPORT = TRANSPORT_TCP

BACKEND_PYMODBUS = "pymodbus"
BACKEND_TMODBUS = "tmodbus"
MODBUS_BACKENDS = (BACKEND_PYMODBUS, BACKEND_TMODBUS)
DEFAULT_BACKEND = BACKEND_PYMODBUS

# Minimum pause after completion of each Modbus exchange, including errors.
DEFAULT_GAP_MS = 200
MIN_GAP_MS = 200
MAX_GAP_MS = 1000


def normalize_gap_ms(value):
    """HA numeric selectors can return integral floats; never truncate input."""
    if (type(value) not in (int, float)
            or not MIN_GAP_MS <= value <= MAX_GAP_MS
            or value != int(value)):
        raise ValueError("Invalid Modbus inter-operation delay")
    return int(value)
