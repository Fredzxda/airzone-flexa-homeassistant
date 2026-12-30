"""Independent, loopback-only six-zone Modbus TCP model for system tests.

Implements MBAP and RTU framing and FC03/FC06, without pymodbus server internals.
This is a protocol test double, not a physical Flexa thermal model.
"""
import asyncio
import struct
from dataclasses import dataclass


@dataclass(frozen=True)
class Request:
    time: float
    unit: int
    function: int
    address: int
    argument: int


def rtu_crc(data):
    """Independent Modbus CRC16, low byte first on the wire."""
    crc = 0xffff
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ (0xa001 if crc & 1 else 0)
    return struct.pack("<H", crc)


class FlexaTCP:
    def __init__(self):
        self.rtu = False
        self.bad_crc = 0
        self.rtu_requests = []
        self.words = {address: 0 for address in range(25)}
        self.words.update({0: 0x8004, 9: 63})
        for zone in range(1, 7):
            base = 256 * zone
            self.words.update({base + i: 0 for i in range(11)})
            self.words.update({base: 0x806, base + 1: 180, base + 2: 300,
                               base + 3: 210 + zone * 5, base + 4: int(zone == 1),
                               base + 10: 200 + zone * 3})
        self.requests = []
        self.connections = set()
        self.tasks = set()
        self.server = None
        self.online = True
        self.powered = True
        self.power_events = []
        self.reject_bursts = set()
        self.drop_next = set()
        self.silent_next = set()
        self.ignore_writes = set()
        self.unit = 1

    async def start(self):
        self.server = await asyncio.start_server(self._client, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    def presence(self, zones):
        self.words[9] = sum(1 << (z - 1) for z in zones)

    def set_power(self, enabled):
        """A simulated cut makes the bus unreachable; boot resets zone settings."""
        self.power_events.append(enabled)
        previous = self.powered
        self.powered = enabled
        if not enabled:
            self.presence(())
            for writer in tuple(self.connections):
                writer.close()
        elif not previous:
            self.presence(range(1, 7))
            for zone in range(1, 7):
                base = 256 * zone
                self.words[base + 3] = 230
                self.words[base] &= ~5

    async def close(self):
        if self.server is not None:
            self.server.close()
            # Python 3.14 waits for active connections in wait_closed().
            # Close clients first, including connections not yet registered
            # by our coroutine; otherwise cleanup itself can hang.
            self.server.close_clients()
        for writer in tuple(self.connections):
            writer.close()
        tasks = tuple(self.tasks)
        for task in tasks:
            task.cancel()
        async with asyncio.timeout(5):
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            if self.server is not None:
                await self.server.wait_closed()

    async def _client(self, reader, writer):
        self.connections.add(writer)
        task = asyncio.current_task()
        self.tasks.add(task)
        try:
            while True:
                if self.rtu:
                    raw = await reader.readexactly(8)
                    if rtu_crc(raw[:-2]) != raw[-2:]:
                        self.bad_crc += 1
                        break
                    unit, pdu = raw[0], raw[1:-2]
                    self.rtu_requests.append(raw)
                else:
                    header = await reader.readexactly(7)
                    transaction, protocol, length, unit = struct.unpack(">HHHB", header)
                    if protocol != 0 or not 2 <= length <= 254:
                        break
                    pdu = await reader.readexactly(length - 1)
                if len(pdu) != 5:
                    break
                function, address, argument = struct.unpack(">BHH", pdu)
                self.requests.append(Request(asyncio.get_running_loop().time(),
                    unit, function, address, argument))
                key = (function, address)
                if not self.online or not self.powered or key in self.drop_next:
                    self.drop_next.discard(key)
                    break
                if key in self.silent_next:
                    self.silent_next.discard(key)
                    continue
                response = self._respond(unit, function, address, argument)
                if self.rtu:
                    raw = bytes((unit,)) + response
                    # Split an RTU reply across TCP writes. The framer must
                    # reassemble bytes, not assume a TCP packet is an RTU frame.
                    packet = raw + rtu_crc(raw)
                    writer.write(packet[:3])
                    await writer.drain()
                    await asyncio.sleep(.002)
                    writer.write(packet[3:])
                else:
                    writer.write(struct.pack(">HHHB", transaction, 0,
                                             len(response) + 1, unit) + response)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except ConnectionError:
                pass
            self.connections.discard(writer)
            self.tasks.discard(task)

    def _respond(self, unit, function, address, argument):
        def error(code):
            return bytes((function | 0x80, code))
        if unit != self.unit:
            return error(11)
        if function in (3, 4):
            if not 1 <= argument <= 125:
                return error(3)
            if argument > 1 and address in self.reject_bursts:
                return error(2)
            if any(a not in self.words for a in range(address, address + argument)):
                return error(2)
            return bytes((function, 2 * argument)) + struct.pack(
                ">" + "H" * argument, *(self.words[a] for a in range(address, address + argument)))
        if function == 6:
            # Only known writable registers are allowed. Acknowledging a
            # write without applying it models a failed hardware readback.
            if address not in (0, 4) and not (address // 256 in range(1, 7)
                                      and address % 256 in (0, 3)):
                return error(2)
            if address not in self.ignore_writes:
                self.words[address] = argument
            return struct.pack(">BHH", function, address, argument)
        return error(1)
