"""Paced register transport using pymodbus 3.10+ API."""
import asyncio

from pymodbus.client import AsyncModbusTcpClient
from pymodbus.exceptions import ModbusException

from .command_manager import TransportError


class ModbusTransport:
    """Owned exclusively by the command manager."""

    def __init__(self, host: str, *, port=502, device_id=1,
                 timeout=3.0, gap=0.2):
        # The command manager is the only reconnect/retry owner. An
        # autonomous pymodbus reconnect can race the next paced request
        # after a physical power cut and leave an unowned TCP connection.
        self.client = AsyncModbusTcpClient(host, port=port, timeout=timeout,
                                           retries=0, reconnect_delay=0)
        self.device_id = device_id
        self.timeout = timeout
        self.gap = gap
        self.next_request = 0.0

    async def _request(self, method, address, **kwargs):
        loop = asyncio.get_running_loop()
        await asyncio.sleep(max(0, self.next_request - loop.time()))
        try:
            async with asyncio.timeout(self.timeout):
                if not self.client.connected and not await self.client.connect():
                    raise TransportError("Connection failed")
                response = await method(address, device_id=self.device_id, **kwargs)
                if response is None or response.isError():
                    raise TransportError("Modbus error response")
                return response
        except asyncio.CancelledError:
            self.client.close()
            raise
        except (ModbusException, OSError, TimeoutError, TransportError) as exc:
            self.client.close()
            raise TransportError(str(exc)) from exc
        finally:
            self.next_request = loop.time() + self.gap

    async def read(self, address: int) -> int:
        response = await self._request(self.client.read_holding_registers,
                                       address, count=1)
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
            self.client.close()
            raise TransportError("Invalid register response")
        return tuple(registers)

    async def write(self, address: int, value: int) -> None:
        await self._request(self.client.write_register, address, value=value)

    def close(self):
        self.client.close()
