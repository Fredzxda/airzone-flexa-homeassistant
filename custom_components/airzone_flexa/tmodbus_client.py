"""Experimental TModbus transport via modbus-connection, with exclusive ownership.

Use the same FC03/FC06 operations, request deadline and post-exchange gap
as the original PyModbus adapter. Do not retry or fall back here: the
CommandManager owns verification, retries and maintenance admission.
"""
import asyncio
import logging
from collections import Counter

from modbus_connection import (
    ModbusError, ModbusExceptionError, ModbusProtocolError, ModbusDesyncError,
    ModbusSerialParams, ModbusTcpParams,
)
from modbus_connection.tmodbus import ModbusConnection

from .command_manager import TransportError
from .registers import input_register_allowed
from .read_mode import DEFAULT_TRANSPORT, TRANSPORT_MODES, TRANSPORT_RTU_TCP

_LOGGER = logging.getLogger(__name__)


class TModbusTransport:
    def __init__(self, host: str, *, port=502, device_id=1,
                 timeout=3.0, gap=0.2, transport_mode=DEFAULT_TRANSPORT,
                 detailed_diagnostics=False):
        if transport_mode not in TRANSPORT_MODES or type(detailed_diagnostics) is not bool:
            raise ValueError("Invalid transport configuration")
        if transport_mode == TRANSPORT_RTU_TCP:
            # Match HA's socket-carried serial representation. This does
            # not configure the physical UART on the external gateway.
            socket_host = f"[{host}]" if ":" in host else host
            params = ModbusSerialParams(
                device=f"socket://{socket_host}:{port}", baudrate=115200, framer="rtu")
        else:
            params = ModbusTcpParams(host=host, port=port)
        self.connection = ModbusConnection(params, timeout=timeout, message_spacing=0.0)
        self.unit = self.connection.for_unit(device_id)
        self.transport_mode = transport_mode
        self.device_id = device_id
        self.timeout = timeout
        self.gap = gap
        self.next_request = 0.0
        self.events = Counter()
        self.detailed_diagnostics = detailed_diagnostics
        self._disconnect_task = None
        self._disconnect_failed = False
        self._close_task = None
        self._closed = False

    async def _disconnect(self):
        try:
            # This also drains a shielded in-flight connect attempt in
            # modbus-connection. Never start another request until it ends.
            await self.connection.disconnect()
        except (ModbusError, OSError):
            self.events["disconnect_failure"] += 1
            self._disconnect_failed = True
            _LOGGER.warning("TModbus link teardown failed; reload required", exc_info=True)

    def _schedule_disconnect(self):
        if self._disconnect_task is None or self._disconnect_task.done():
            self._disconnect_task = asyncio.create_task(self._disconnect())
        return self._disconnect_task

    def _words(self, registers, count):
        if (not isinstance(registers, (list, tuple)) or len(registers) != count
                or any(type(w) is not int or not 0 <= w <= 65535 for w in registers)):
            self.events["invalid_register_payload"] += 1
            raise TransportError("Invalid register response")
        return tuple(registers)

    async def _request(self, operation, address, *, count=None, value=None):
        loop = asyncio.get_running_loop()
        if self._closed:
            raise TransportError("TModbus transport is closed")
        if self._disconnect_task is not None:
            await asyncio.shield(self._disconnect_task)
        if self._disconnect_failed:
            raise TransportError("Previous TModbus link teardown failed; reload required")
        await asyncio.sleep(max(0, self.next_request - loop.time()))
        if self._closed:
            raise TransportError("TModbus transport is closed")
        stage = "connect"
        try:
            async with asyncio.timeout(self.timeout):
                if not self.connection.connected:
                    self.events["connect_attempt"] += 1
                    await self.connection.connect()
                    self.events["connect_success"] += 1
                stage = "request"
                if self.detailed_diagnostics:
                    _LOGGER.debug("TModbus %s %s address=%d count=%s",
                                  self.transport_mode, operation, address, count)
                if operation == "read":
                    result = self._words(
                        await self.unit.read_holding_registers(address, count), count)
                elif operation == "read_input":
                    result = self._words(
                        await self.unit.read_input_registers(address, count), count)
                else:
                    await self.unit.write_register(address, value)
                    result = None
                if self.detailed_diagnostics:
                    _LOGGER.debug("TModbus %s %s address=%d confirmed",
                                  self.transport_mode, operation, address)
                return result
        except asyncio.CancelledError:
            self.events["cancelled"] += 1
            # Do not let a CommandManager timeout cancel the link cleanup.
            # The next operation and the runtime unload both await it.
            self._schedule_disconnect()
            raise
        except (ModbusError, OSError, TimeoutError, TransportError) as exc:
            if stage == "connect":
                self.events["connect_failure"] += 1
            if isinstance(exc, ModbusExceptionError):
                code = exc.exception_code
                key = (f"exception_{int(code):02x}" if isinstance(code, int)
                       and 0 <= code <= 255 else "modbus_error_response")
                self.events[key] += 1
            elif isinstance(exc, TimeoutError):
                self.events[f"{stage}_timeout"] += 1
            elif isinstance(exc, ModbusDesyncError):
                self.events["modbus_desync_error"] += 1
            elif isinstance(exc, ModbusProtocolError):
                self.events["modbus_protocol_error"] += 1
            elif isinstance(exc, OSError):
                self.events[f"{stage}_socket_error"] += 1
            elif isinstance(exc, ModbusError):
                self.events["modbus_io_error"] += 1
            self.events["close_after_error"] += 1
            await asyncio.shield(self._schedule_disconnect())
            raise TransportError(str(exc)) from exc
        finally:
            self.next_request = loop.time() + self.gap

    async def read(self, address: int) -> int:
        return (await self._request("read", address, count=1))[0]

    async def read_input(self, address: int) -> int:
        if not input_register_allowed(address):
            raise ValueError("FC04 address not whitelisted")
        return (await self._request("read_input", address, count=1))[0]

    async def read_burst(self, address: int, count: int) -> tuple[int, ...]:
        if (type(count) is not int or type(address) is not int
                or not 2 <= count <= 125 or not 0 <= address <= 65536 - count):
            raise ValueError("Invalid burst range")
        return await self._request("read", address, count=count)

    async def write(self, address: int, value: int) -> None:
        await self._request("write", address, value=value)

    async def _close(self):
        if self._disconnect_task is not None:
            await asyncio.shield(self._disconnect_task)
        try:
            await self.connection.close()
        except (ModbusError, OSError) as exc:
            raise TransportError("TModbus transport close failed") from exc
        if self._disconnect_failed:
            raise TransportError("TModbus previous link teardown was not confirmed")

    async def async_close(self):
        if self._close_task is None:
            self._closed = True
            self._close_task = asyncio.create_task(self._close())
        await asyncio.shield(self._close_task)
