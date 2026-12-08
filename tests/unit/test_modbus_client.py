"""Transport contract tests using the real PyModbus API and mocked I/O."""
import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, patch
from types import SimpleNamespace

from pymodbus.client import AsyncModbusTcpClient
from pymodbus.exceptions import ModbusIOException
from custom_components.airzone_flexa.modbus_client import ModbusTransport
from custom_components.airzone_flexa.command_manager import TransportError


def response(words):
    return SimpleNamespace(registers=words, isError=lambda: False)


class TransportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.patcher = patch(
            "custom_components.airzone_flexa.modbus_client.AsyncModbusTcpClient",
            autospec=True)
        self.factory = self.patcher.start()
        self.addCleanup(self.patcher.stop)
        self.client = self.factory.return_value
        self.client.connected = True
        self.client.connect = AsyncMock(return_value=True)
        self.client.read_holding_registers = AsyncMock(return_value=response([220]))
        self.client.write_register = AsyncMock(return_value=response([]))
        self.transport = ModbusTransport("127.0.0.1", gap=0)

    async def test_unit_and_burst_arguments(self):
        self.factory.assert_called_once_with("127.0.0.1", port=502, timeout=3.0,
                                             retries=0, reconnect_delay=0)
        self.assertEqual(await self.transport.read(259), 220)
        self.client.read_holding_registers.assert_awaited_once_with(259, device_id=1, count=1)
        self.client.read_holding_registers.reset_mock()
        self.client.read_holding_registers.return_value = response(list(range(11)))
        self.assertEqual(await self.transport.read_burst(256, 11), tuple(range(11)))
        self.client.read_holding_registers.assert_awaited_once_with(256, device_id=1, count=11)

    async def test_write_stays_single(self):
        await self.transport.write(259, 215)
        self.client.write_register.assert_awaited_once_with(259, device_id=1, value=215)
        self.client.read_holding_registers.assert_not_awaited()

    async def test_bad_payload_closes_connection(self):
        for words in (None, [], [0]*10, [0]*12, [0]*10+[-1], [0]*10+[True]):
            with self.subTest(words=words):
                self.client.read_holding_registers.return_value = response(words)
                with self.assertRaises(TransportError):
                    await self.transport.read_burst(256, 11)
        self.assertEqual(self.client.close.call_count, 6)

    async def test_bad_single_word(self):
        self.client.read_holding_registers.return_value = response([65536])
        with self.assertRaises(TransportError):
            await self.transport.read(259)
        self.client.close.assert_called_once()

    async def test_failure_no_retry_and_reconnect(self):
        self.client.read_holding_registers.side_effect = ModbusIOException("bad frame")
        with self.assertRaises(TransportError):
            await self.transport.read_burst(256, 11)
        self.client.read_holding_registers.assert_awaited_once()
        self.client.close.assert_called_once()
        self.client.connected = False
        self.client.read_holding_registers.side_effect = None
        self.assertEqual(await self.transport.read(259), 220)
        self.client.connect.assert_awaited_once()

    async def test_failed_connection_no_request(self):
        self.client.connected = False
        self.client.connect.return_value = False
        with self.assertRaises(TransportError):
            await self.transport.read(259)
        self.client.read_holding_registers.assert_not_awaited()
        self.client.close.assert_called_once()

    async def test_timeout_and_cancellation(self):
        async def stalled(*args, **kwargs):
            await asyncio.Event().wait()
        self.client.read_holding_registers.side_effect = stalled
        self.transport.timeout = 0.01
        with self.assertRaises(TransportError):
            await self.transport.read(259)
        self.client.close.assert_called_once()
        self.transport.timeout = 3
        task = asyncio.create_task(self.transport.read(259))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(self.client.close.call_count, 2)

    async def test_gap_between_requests(self):
        self.transport.gap = 0.2
        await self.transport.read(259)
        deadline = self.transport.next_request
        starts = []
        async def read(*args, **kwargs):
            starts.append(asyncio.get_running_loop().time())
            return response([220])
        self.client.read_holding_registers.side_effect = read
        await self.transport.read(266)
        self.assertGreaterEqual(starts[0], deadline)

    async def test_invalid_range_no_io(self):
        for address, count in ((256, 1), (256, 126), (-1, 11), (65530, 11), (256, 2.5)):
            with self.assertRaises(ValueError):
                await self.transport.read_burst(address, count)
        self.client.read_holding_registers.assert_not_awaited()

    async def test_rtu_transport_and_opt_in_trace(self):
        from pymodbus import FramerType
        transport = ModbusTransport("127.0.0.1", gap=0,
                                    transport_mode="rtu_over_tcp", detailed_diagnostics=True)
        kwargs = self.factory.call_args.kwargs
        self.assertEqual(kwargs["framer"], FramerType.RTU)
        raw = bytes.fromhex("0103000900015408")
        self.assertIs(kwargs["trace_packet"](True, raw), raw)
        self.assertEqual(await transport.read(259), 220)
        self.client.read_holding_registers.return_value = SimpleNamespace(
            isError=lambda: True, exception_code=11)
        with self.assertRaises(TransportError):
            await transport.read(9)
        self.assertEqual(transport.events["exception_0b"], 1)
        self.assertEqual(transport.events["close_after_error"], 1)
