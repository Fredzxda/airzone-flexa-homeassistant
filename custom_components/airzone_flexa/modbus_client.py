"""Paced register transport using pymodbus 3.10+ API."""
import asyncio
import logging
from collections import Counter

from pymodbus import FramerType

from pymodbus.client import AsyncModbusTcpClient
from pymodbus.exceptions import ModbusException

from .command_manager import TransportError
from .registers import input_register_allowed
from .read_mode import DEFAULT_TRANSPORT, TRANSPORT_MODES, TRANSPORT_RTU_TCP

_LOGGER = logging.getLogger(__name__)


class ModbusTransport:
    """Owned exclusively by the command manager."""

    def __init__(self, host: str, *, port=502, device_id=1,
                 timeout=3.0, gap=0.2, transport_mode=DEFAULT_TRANSPORT,
                 detailed_diagnostics=False):
        if transport_mode not in TRANSPORT_MODES or type(detailed_diagnostics) is not bool:
            raise ValueError("Invalid transport configuration")
        self.events = Counter()
        self.transport_mode = transport_mode
        extra = {}
        if transport_mode == TRANSPORT_RTU_TCP:
            extra["framer"] = FramerType.RTU
        if detailed_diagnostics:
            extra["trace_packet"] = self._trace_packet
        # The command manager is the only reconnect/retry owner. An
        # autonomous pymodbus reconnect can race the next paced request
        # after a physical power cut and leave an unowned TCP connection.
        self.client = AsyncModbusTcpClient(host, port=port, timeout=timeout,
                                           retries=0, reconnect_delay=0, **extra)
        self.device_id = device_id
        self.timeout = timeout
        self.gap = gap
        self.next_request = 0.0

    def _trace_packet(self, sending, data):
        # Opt-in local debug logging; no packet bodies in downloadable diagnostics.
        _LOGGER.debug("Modbus %s %s (%d bytes): %s", self.transport_mode,
                      "TX" if sending else "RX", len(data), data[:512].hex(" "))
        return data

    async def _request(self, method, address, **kwargs):
        loop = asyncio.get_running_loop()
        await asyncio.sleep(max(0, self.next_request - loop.time()))
        stage = "connect"
        try:
            async with asyncio.timeout(self.timeout):
                if not self.client.connected:
                    self.events["connect_attempt"] += 1
                    if not await self.client.connect():
                        raise TransportError("Connection failed")
                    self.events["connect_success"] += 1
                stage = "request"
                response = await method(address, device_id=self.device_id, **kwargs)
                if response is None:
                    self.events["no_response"] += 1
                    raise TransportError("No Modbus response")
                if response.isError():
                    code = getattr(response, "exception_code", None)
                    key = f"exception_{code:02x}" if type(code) is int and 0 <= code <= 255 else "modbus_error_response"
                    self.events[key] += 1
                    raise TransportError("Modbus error response")
                return response
        except asyncio.CancelledError:
            self.client.close()
            raise
        except (ModbusException, OSError, TimeoutError, TransportError) as exc:
            if stage == "connect":
                self.events["connect_failure"] += 1
            if isinstance(exc, TimeoutError):
                self.events[f"{stage}_timeout"] += 1
            elif isinstance(exc, OSError):
                self.events[f"{stage}_socket_error"] += 1
            elif isinstance(exc, ModbusException):
                self.events["modbus_io_error"] += 1
            self.client.close()
            self.events["close_after_error"] += 1
            raise TransportError(str(exc)) from exc
        finally:
            self.next_request = loop.time() + self.gap

    async def read(self, address: int) -> int:
        response = await self._request(self.client.read_holding_registers,
                                       address, count=1)
        return self._words(response, 1)[0]

    async def read_input(self, address: int) -> int:
        if not input_register_allowed(address):
            raise ValueError("FC04 address not whitelisted")
        response = await self._request(self.client.read_input_registers, address, count=1)
        return self._words(response, 1)[0]

    async def read_burst(self, address: int, count: int) -> tuple[int, ...]:
        if type(count) is not int or type(address) is not int or not 2 <= count <= 125 or not 0 <= address <= 65536 - count:
            raise ValueError("Invalid burst range")
        response = await self._request(self.client.read_holding_registers,
                                       address, count=count)
        return self._words(response, count)

    def _words(self, response, count):
        registers = getattr(response, "registers", None)
        if not isinstance(registers, (list, tuple)) or len(registers) != count or any(type(w) is not int or not 0 <= w <= 65535 for w in registers):
            self.events["invalid_register_payload"] += 1
            self.client.close()
            self.events["close_after_error"] += 1
            raise TransportError("Invalid register response")
        return tuple(registers)

    async def write(self, address: int, value: int) -> None:
        await self._request(self.client.write_register, address, value=value)

    def close(self):
        self.client.close()


def create_transport(host, *, modbus_backend="pymodbus", **kwargs):
    """Keep the original PyModbus implementation as the comparison baseline."""
    from .read_mode import BACKEND_PYMODBUS, BACKEND_TMODBUS
    if modbus_backend == BACKEND_PYMODBUS:
        return ModbusTransport(host, **kwargs)
    if modbus_backend == BACKEND_TMODBUS:
        from .tmodbus_client import TModbusTransport
        return TModbusTransport(host, **kwargs)
    raise ValueError("Invalid Modbus backend")


async def async_close_transport(transport):
    """Drain asynchronous backends before reloading or changing endpoints."""
    closer = getattr(transport, "async_close", None)
    if closer is None:
        transport.close()
    else:
        await closer()
