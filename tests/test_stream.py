#
# This file is part of LUNA.
#
# SPDX-License-Identifier: BSD-3-Clause

""" LUNA's stream definitions: Packet payloads, stream_eq, EndOnIdle; and the endpoints' stream ports. """

import random
import unittest

from amaranth              import *
from amaranth.lib          import stream, wiring
from amaranth.lib.wiring   import connect
from amaranth.sim          import Simulator

from luna.gateware.stream  import Packet, EndOnIdle, stream_eq


class PacketTest(unittest.TestCase):

    def test_layouts(self):
        # The existing layout is unchanged; new fields follow the data.
        self.assertEqual([name for name, _ in Packet(unsigned(8))], ["first", "last", "data"])
        layout = Packet(unsigned(32), end=True, mask=4)
        self.assertEqual([name for name, _ in layout], ["first", "last", "data", "end", "mask"])
        self.assertEqual(layout["mask"].offset, 1 + 1 + 32 + 1)


class StreamEqTest(unittest.TestCase):

    def test_statements(self):
        signature = stream.Signature(Packet(unsigned(8)))
        sink, source = signature.create(), signature.create()
        # valid and payload forward, ready back; a tap doesn't drive ready.
        self.assertEqual([repr(s.lhs) for s in stream_eq(sink, source)],
                         [repr(sink.valid), repr(sink.payload.as_value()), repr(source.ready)])
        self.assertEqual(len(stream_eq(sink, source, ready=False)), 2)
        # An always-ready stream's ready is a constant, and isn't driven.
        always_ready = stream.Signature(8, always_ready=True)
        self.assertEqual(len(stream_eq(always_ready.create(), always_ready.create())), 2)


class EndOnIdleTest(unittest.TestCase):

    def run_stream(self, schedule, *, ready=lambda cycle: 1, cycles=600):
        """ Feeds `schedule` ((data, last, end) beats, and ints: that many idle cycles) through an
        EndOnIdle; returns the transfers out, as (data, last, end), checking that each transfer
        offered is held, unchanged, until it's taken. """
        dut = EndOnIdle()
        out = []

        async def testbench(ctx):
            items, current, idle, held = list(schedule), None, 0, None
            for cycle in range(cycles):
                # Producer.
                if current is None and idle == 0:
                    while items and current is None:
                        item = items.pop(0)
                        if isinstance(item, int):
                            idle = item
                            break
                        current = item
                if current is None and idle:
                    idle -= 1
                data, last, end = current or (0, 0, 0)
                ctx.set(dut.sink.valid, current is not None)
                ctx.set(dut.sink.p.data, data)
                ctx.set(dut.sink.p.last, last)
                ctx.set(dut.sink.p.end, end)
                # Consumer.
                take = ready(cycle)
                ctx.set(dut.source.ready, take)
                offered = (ctx.get(dut.source.valid), ctx.get(Value.cast(dut.source.payload)))
                if held is not None:
                    self.assertEqual(offered, held, f"cycle {cycle}: transfer withdrawn or changed")
                held = offered if offered[0] and not take else None
                if offered[0] and take:
                    p = dut.source.p
                    out.append((ctx.get(p.data), ctx.get(p.last), ctx.get(p.end)))
                taken = ctx.get(dut.sink.ready)
                await ctx.tick()
                if current is not None and taken:
                    current = None
            self.assertEqual((items, current), ([], None), "the stream wasn't all taken")

        sim = Simulator(dut)
        sim.add_clock(1e-6)
        sim.add_testbench(testbench)
        sim.run()
        return out

    def check_ends_added(self, schedule, out):
        """ `out` is `schedule`'s beats with `end` transfers added only after unended data, and
        ends every burst. """
        beats = [item for item in schedule if not isinstance(item, int)]
        position, previous = 0, None
        for beat in out:
            if position < len(beats) and beat == beats[position]:
                position += 1
            else:
                self.assertEqual(beat, (0, 0, 1), "a transfer that isn't the stream's, or an added end")
                self.assertTrue(previous is not None and not previous[1] and not previous[2],
                                f"an end added after {previous}")
            previous = beat
        self.assertEqual(position, len(beats), "transfers lost")
        self.assertTrue(out[-1][1] or out[-1][2], "the last burst wasn't ended")

    def test_bursts(self):
        E = (0, 0, 1)
        schedule = [(1, 0, 0), (2, 0, 0), (3, 0, 0), 5, (4, 0, 0), (5, 1, 0), 5, (6, 0, 0), E, 5, E, 1,
                    (7, 0, 0), 1]
        self.assertEqual(self.run_stream(schedule), [
            (1, 0, 0), (2, 0, 0), (3, 0, 0), E,     # an end added after the burst
            (4, 0, 0), (5, 1, 0),                   # ended by `last`: none added
            (6, 0, 0), E,                           # ended by the stream's own end
            E,                                      # (an empty transfer of the stream's)
            (7, 0, 0), E,                           # a one-cycle pause is a pause
        ])

    def test_random(self):
        rng = random.Random(3)
        for trial in range(20):
            with self.subTest(trial=trial):
                schedule = []
                for _ in range(rng.randint(1, 8)):
                    for _ in range(rng.randint(1, 6)):
                        schedule.append((rng.randint(1, 255), int(rng.random() < 0.15), 0))
                    if rng.random() < 0.2:
                        schedule.append((0, 0, 1))
                    schedule.append(rng.randint(1, 4))
                ready = (lambda cycle: 1) if trial % 4 == 0 else (lambda cycle: rng.random() < 0.5)
                self.check_ends_added(schedule, self.run_stream(schedule, ready=ready))


class EndpointStreamAPITest(unittest.TestCase):
    """ Endpoints' stream ports are Amaranth streams, which connect to Amaranth streams. """

    def connect_to(self, endpoint, name, *, lanes=1, width=8, end=False):
        port   = getattr(endpoint, name)
        shape  = Packet(unsigned(width), mask=lanes if lanes > 1 else None, end=end)
        into   = isinstance(port, wiring.FlippedInterface)

        class Peer(wiring.Component):
            def __init__(self):
                super().__init__({"s": (wiring.Out if into else wiring.In)(stream.Signature(shape))})
            def elaborate(self, platform):
                return Module()

        m = Module()
        m.submodules.endpoint = endpoint
        m.submodules.peer = peer = Peer()
        connect(m, peer.s, port)

    def test_usb2_endpoints(self):
        from luna.gateware.usb.usb2.endpoints.stream import (USBStreamInEndpoint, USBStreamOutEndpoint,
            USBMultibyteStreamInEndpoint)
        for end in (False, True):
            with self.subTest(end=end):
                self.connect_to(USBStreamInEndpoint(endpoint_number=1, max_packet_size=64, end=end), "stream",
                    end=end)
                self.connect_to(USBStreamOutEndpoint(endpoint_number=1, max_packet_size=64, end=end), "stream",
                    end=end)
                self.connect_to(USBMultibyteStreamInEndpoint(byte_width=2, endpoint_number=1, max_packet_size=64,
                    end=end), "stream", width=16, end=end)

    def test_superspeed_endpoints(self):
        from luna.gateware.usb.usb3.endpoints.stream import SuperSpeedStreamInEndpoint, SuperSpeedStreamOutEndpoint
        from luna.gateware.usb.usb3.endpoints.isochronous import (SuperSpeedIsochronousStreamInEndpoint,
            SuperSpeedIsochronousStreamOutEndpoint)
        for cls in (SuperSpeedStreamInEndpoint, SuperSpeedStreamOutEndpoint,
                    SuperSpeedIsochronousStreamInEndpoint, SuperSpeedIsochronousStreamOutEndpoint):
            with self.subTest(cls=cls.__name__):
                self.connect_to(cls(endpoint_number=1), "stream", lanes=4, width=32)
        for cls in (SuperSpeedStreamInEndpoint, SuperSpeedStreamOutEndpoint):
            with self.subTest(cls=cls.__name__, end=True):
                self.connect_to(cls(endpoint_number=1, end=True), "stream", lanes=4, width=32, end=True)

    def test_serial_device(self):
        from luna.gateware.interface.utmi import UTMIInterface
        from luna.gateware.usb.devices.acm import USBSerialDevice
        for end in (False, True):
            for name in ("rx", "tx"):
                with self.subTest(end=end, stream=name):
                    device = USBSerialDevice(bus=UTMIInterface(), idVendor=0x1209, idProduct=1, end=end)
                    self.connect_to(device, name, end=end)


if __name__ == "__main__":
    unittest.main()
