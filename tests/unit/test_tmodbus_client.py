"""TModbus adapter contract; mock only the upstream connection boundary."""
import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from modbus_connection import ModbusExceptionError, ModbusConnectionError
from custom_components.airzone_flexa.command_manager import TransportError
from custom_components.airzone_flexa.tmodbus_client import TModbusTransport


class TModbusContractTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        patcher = patch("custom_components.airzone_flexa.tmodbus_client.ModbusConnection")
        self.factory = patcher.start()
        self.addCleanup(patcher.stop)
        self.unit = SimpleNamespace(
            read_holding_registers=AsyncMock(return_value=[220]),
            write_register=AsyncMock())
        self.conn = SimpleNamespace(
            connected=True, for_unit=Mock(return_value=self.unit),
            connect=AsyncMock(), disconnect=AsyncMock(), close=AsyncMock())
        self.factory.return_value = self.conn

        async def disconnect():
            self.conn.connected = False

        self.conn.disconnect.side_effect = disconnect
        self.transport = TModbusTransport("127.0.0.1", gap=0)
        self.addAsyncCleanup(self.transport.async_close)

    async def test_unit_burst_and_single_write(self):
        self.conn.for_unit.assert_called_once_with(1)
        self.assertEqual(await self.transport.read(259), 220)
        self.unit.read_holding_registers.assert_awaited_once_with(259, 1)
        self.unit.read_holding_registers.reset_mock()
        self.unit.read_holding_registers.return_value = list(range(11))
        self.assertEqual(await self.transport.read_burst(256, 11), tuple(range(11)))
        self.unit.read_holding_registers.assert_awaited_once_with(256, 11)
        await self.transport.write(259, 215)
        self.unit.write_register.assert_awaited_once_with(259, 215)

    async def test_exception_no_internal_retry(self):
        self.unit.write_register.side_effect = ModbusExceptionError.from_code(3)
        with self.assertRaises(TransportError):
            await self.transport.write(259, 215)
        self.unit.write_register.assert_awaited_once_with(259, 215)
        self.conn.disconnect.assert_awaited_once()
        self.assertEqual(self.transport.events["exception_03"], 1)
        self.assertEqual(await self.transport.read(259), 220)
        self.conn.connect.assert_awaited_once()

    async def test_invalid_payload_and_range(self):
        for words in (None, [], [True], [-1], [65536]):
            with self.subTest(words=words):
                self.unit.read_holding_registers.return_value = words
                with self.assertRaises(TransportError):
                    await self.transport.read(259)
        self.assertEqual(self.transport.events["invalid_register_payload"], 5)
        before = self.unit.read_holding_registers.await_count
        with self.assertRaises(ValueError):
            await self.transport.read_burst(65530, 11)
        self.assertEqual(self.unit.read_holding_registers.await_count, before)

    async def test_timeout_and_cancellation_drain_before_next_request(self):
        async def stalled(*args):
            await asyncio.Event().wait()

        self.unit.read_holding_registers.side_effect = stalled
        self.transport.timeout = .01
        with self.assertRaises(TransportError):
            await self.transport.read(9)
        self.assertEqual(self.transport.events["request_timeout"], 1)
        self.transport.timeout = 3
        started = asyncio.Event()
        release = asyncio.Event()

        async def stalled_read(*args):
            started.set()
            await asyncio.Event().wait()

        async def delayed_disconnect():
            await release.wait()
            self.conn.connected = False

        self.conn.disconnect.side_effect = delayed_disconnect
        self.unit.read_holding_registers.side_effect = stalled_read
        request = asyncio.create_task(self.transport.read(9))
        await started.wait()
        request.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await request
        self.unit.read_holding_registers.side_effect = None
        before = self.unit.read_holding_registers.await_count
        next_request = asyncio.create_task(self.transport.read(9))
        try:
            await asyncio.sleep(.01)
            self.assertFalse(next_request.done())
            self.assertEqual(self.unit.read_holding_registers.await_count, before)
        finally:
            release.set()
        self.assertEqual(await next_request, 220)
        self.assertEqual(self.conn.disconnect.await_count, 2)

    async def test_close_is_idempotent_and_blocks_requests(self):
        await self.transport.async_close()
        await self.transport.async_close()
        self.conn.close.assert_awaited_once()
        with self.assertRaises(TransportError):
            await self.transport.read(9)
        self.unit.read_holding_registers.assert_not_awaited()

    async def test_failed_connection_never_sends_request(self):
        self.conn.connected = False
        self.conn.connect.side_effect = ModbusConnectionError("offline")
        with self.assertRaises(TransportError):
            await self.transport.read(9)
        self.unit.read_holding_registers.assert_not_awaited()
        self.assertEqual(self.transport.events["connect_failure"], 1)
