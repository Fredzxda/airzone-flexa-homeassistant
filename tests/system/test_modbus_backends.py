"""Compare both engines against the same independent wire-level simulator."""
import asyncio
import unittest
from unittest.mock import patch

from custom_components.airzone_flexa.command_manager import TransportError
from custom_components.airzone_flexa.modbus_client import create_transport, async_close_transport
from tests.fixtures.flexa_tcp import FlexaTCP


class BackendWireTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.server = await FlexaTCP().start()
        self.addAsyncCleanup(self.server.close)

    async def wait_disconnected(self):
        async with asyncio.timeout(3):
            while self.server.connections:
                await asyncio.sleep(.01)

    async def exercise(self, backend, mode):
        self.server.rtu = mode == "rtu_over_tcp"
        self.server.words[259] = 220
        transport = create_transport("127.0.0.1", port=self.server.port,
            modbus_backend=backend, transport_mode=mode, gap=.02, timeout=.4)
        start = len(self.server.requests)
        try:
            self.assertEqual(await transport.read(9), 63)
            words = await transport.read_burst(256, 11)
            self.assertEqual(words[3], 220)
            await transport.write(259, 245)
            self.assertEqual(await transport.read(259), 245)
            requests = self.server.requests[start:]
            self.assertEqual([(r.function, r.address, r.argument) for r in requests],
                             [(3, 9, 1), (3, 256, 11), (6, 259, 245), (3, 259, 1)])
            self.assertTrue(all(b.time-a.time >= .018 for a,b in zip(requests, requests[1:])))
            # The server refuses an unmapped address. Never repeat the request.
            before = len(self.server.requests)
            with self.assertRaises(TransportError):
                await transport.read(60000)
            self.assertEqual(len(self.server.requests), before+1)
            self.assertEqual(await transport.read(9), 63)
            # Link stays open, but one request goes unanswered.
            before = len(self.server.requests)
            self.server.silent_next.add((3, 9))
            with self.assertRaises(TransportError):
                await transport.read(9)
            self.assertEqual(len(self.server.requests), before+1)
            self.assertEqual(await transport.read(9), 63)
        finally:
            await async_close_transport(transport)
            await self.wait_disconnected()

    async def test_tcp_both_engines(self):
        for backend in ("pymodbus", "tmodbus"):
            with self.subTest(backend=backend):
                await self.exercise(backend, "tcp")

    async def test_rtu_over_tcp_both_engines(self):
        for backend in ("pymodbus", "tmodbus"):
            with self.subTest(backend=backend):
                await self.exercise(backend, "rtu_over_tcp")
        self.assertEqual(self.server.bad_crc, 0)
        self.assertTrue(self.server.rtu_requests)

    async def test_tmodbus_rejects_unexpected_function_code(self):
        transport = create_transport("127.0.0.1", port=self.server.port,
            modbus_backend="tmodbus", gap=0, timeout=.4)
        self.addAsyncCleanup(async_close_transport, transport)
        with patch.object(self.server, "_respond", return_value=bytes((0xc9, 1))):
            with self.assertRaises(TransportError):
                await transport.read(9)
        self.assertEqual(len(self.server.requests), 1)
        self.assertEqual(await transport.read(9), 63)

    async def test_fc04_wire_both_backends_and_framings(self):
        for mode in ("tcp", "rtu_over_tcp"):
            self.server.rtu = mode == "rtu_over_tcp"
            for backend in ("pymodbus", "tmodbus"):
                with self.subTest(mode=mode, backend=backend):
                    transport = create_transport("127.0.0.1", port=self.server.port,
                        modbus_backend=backend, transport_mode=mode, gap=.02, timeout=.4)
                    before = len(self.server.requests)
                    try:
                        self.assertEqual(await transport.read_input(9), 63)
                        with self.assertRaises(ValueError):
                            await transport.read_input(259)
                        self.assertEqual(await transport.read(9), 63)
                        self.server.silent_next.add((4, 9))
                        with self.assertRaises(TransportError):
                            await transport.read_input(9)
                        self.assertEqual(await transport.read_input(9), 63)
                        self.assertEqual([(r.function, r.address, r.argument)
                            for r in self.server.requests[before:]],
                            [(4, 9, 1), (3, 9, 1), (4, 9, 1), (4, 9, 1)])
                    finally:
                        await async_close_transport(transport)
                        await self.wait_disconnected()
        self.assertEqual(self.server.bad_crc, 0)
