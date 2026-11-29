#
# This file is part of LUNA.
#
# SPDX-License-Identifier: BSD-3-Clause

""" Adapters between LUNA streams and Amaranth (RFC 61) streams. """

import random
import unittest

from amaranth              import *
from amaranth.lib          import stream, wiring
from amaranth.lib.wiring   import connect
from amaranth.sim          import Simulator

from luna.gateware.stream         import StreamInterface
from luna.gateware.stream.future  import Packet, StreamToRFC61, RFC61ToStream, EndOnIdle


class PacketTest(unittest.TestCase):

    def test_layouts(self):
        # The existing layout is unchanged; new fields follow the data.
        self.assertEqual([name for name, _ in Packet(unsigned(8))], ["first", "last", "data"])
        layout = Packet(unsigned(32), end=True, mask=4)
        self.assertEqual([name for name, _ in layout], ["first", "last", "data", "end", "mask"])
        self.assertEqual(layout["mask"].offset, 1 + 1 + 32 + 1)


class AdapterTest(unittest.TestCase):

    def run_both_ways(self, *, payload_width, valid_width):
        """ LUNA stream -> RFC 61 stream -> LUNA stream; checks both sides each cycle. """
        to_rfc61   = StreamToRFC61(payload_width=payload_width, valid_width=valid_width)
        from_rfc61 = RFC61ToStream(payload_width=payload_width, valid_width=valid_width)
        m = Module()
        m.submodules.to_rfc61, m.submodules.from_rfc61 = to_rfc61, from_rfc61
        # The adapters' Amaranth streams connect to each other with wiring.connect.
        connect(m, to_rfc61.source, from_rfc61.sink)
        sink, middle, source = to_rfc61.sink, to_rfc61.source, from_rfc61.source

        lanes = (1 << valid_width) - 1
        steps = [
            # (sink valid, first, last, payload, source ready)
            (0,     0, 0, 0x00,              1),
            (lanes, 1, 0, 0x12,              1),
            (lanes, 0, 0, 0x34,              0),
            (1,     0, 1, 0x56,              1),
        ]
        seen = []

        async def testbench(ctx):
            for valid, first, last, payload, ready in steps:
                ctx.set(sink.valid, valid)
                ctx.set(sink.first, first)
                ctx.set(sink.last, last)
                ctx.set(sink.payload, payload)
                ctx.set(source.ready, ready)
                await ctx.delay(1e-9)
                seen.append((ctx.get(source.valid), ctx.get(source.first), ctx.get(source.last),
                             ctx.get(source.payload), ctx.get(sink.ready), ctx.get(middle.valid),
                             ctx.get(middle.p.data)))
                await ctx.delay(1e-9)

        sim = Simulator(m)
        sim.add_testbench(testbench)
        sim.run()

        for (valid, first, last, payload, ready), got in zip(steps, seen):
            out_valid, out_first, out_last, out_payload, in_ready, mid_valid, mid_data = got
            self.assertEqual(out_valid, valid)
            self.assertEqual(mid_valid, int(valid != 0))
            self.assertEqual(in_ready, ready)
            if valid:
                self.assertEqual((out_first, out_last, out_payload, mid_data), (first, last, payload, payload))

    def test_single_lane(self):
        self.run_both_ways(payload_width=8, valid_width=1)

    def test_superspeed_lanes(self):
        self.run_both_ways(payload_width=32, valid_width=4)

    def run_end(self, *, payload_width, valid_width):
        """ An `end` transfer, which carries no data, through both adapters. """
        to_rfc61   = StreamToRFC61(payload_width=payload_width, valid_width=valid_width, end=True)
        from_rfc61 = RFC61ToStream(payload_width=payload_width, valid_width=valid_width, end=True)
        m = Module()
        m.submodules.to_rfc61, m.submodules.from_rfc61 = to_rfc61, from_rfc61
        connect(m, to_rfc61.source, from_rfc61.sink)
        sink, middle, source = to_rfc61.sink, to_rfc61.source, from_rfc61.source

        lanes = (1 << valid_width) - 1
        # On a one-lane LUNA stream an `end` beat is valid; on a multi-lane one, it has no valid lanes.
        end_valid = 1 if valid_width == 1 else 0
        steps = [
            # (sink valid, last, end, source ready)
            (lanes,     1, 0, 1),
            (end_valid, 0, 1, 0),
            (end_valid, 0, 1, 1),
            (0,         0, 0, 1),
        ]
        seen = []

        async def testbench(ctx):
            for valid, last, end, ready in steps:
                ctx.set(sink.valid, valid)
                ctx.set(sink.last, last)
                ctx.set(sink.end, end)
                ctx.set(source.ready, ready)
                await ctx.delay(1e-9)
                seen.append((ctx.get(middle.valid), ctx.get(middle.p.end), ctx.get(source.valid),
                             ctx.get(source.end), ctx.get(sink.ready)))
                await ctx.delay(1e-9)

        sim = Simulator(m)
        sim.add_testbench(testbench)
        sim.run()

        for (valid, last, end, ready), (mid_valid, mid_end, out_valid, out_end, in_ready) in zip(steps, seen):
            self.assertEqual(mid_valid, int(valid != 0 or end))
            self.assertEqual(out_valid, valid)
            self.assertEqual(out_end, end)
            self.assertEqual(in_ready, ready)
            if mid_valid:
                self.assertEqual(mid_end, end)

    def test_end_single_lane(self):
        self.run_end(payload_width=8, valid_width=1)

    def test_end_superspeed_lanes(self):
        self.run_end(payload_width=32, valid_width=4)

    def test_end_needs_amaranth_streams(self):
        from luna.gateware.stream.future import stream_port
        self.assertEqual(stream_port(wiring.Out, stream_api="amaranth", end=True).signature.members["payload"].shape,
                         Packet(unsigned(8), end=True))
        with self.assertRaises(ValueError):
            stream_port(wiring.Out, stream_api="luna", end=True)

    def test_connects_to_amaranth_streams(self):
        # An Amaranth component with a plain stream of the same payload shape connects to the adapter.
        class Consumer(wiring.Component):
            sink: wiring.In(stream.Signature(Packet(unsigned(8))))
            def elaborate(self, platform):
                m = Module()
                m.d.comb += self.sink.ready.eq(1)
                return m

        m = Module()
        m.submodules.adapter = adapter = StreamToRFC61()
        m.submodules.consumer = consumer = Consumer()
        connect(m, adapter.source, consumer.sink)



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
    """ Endpoints with stream_api="amaranth" have Amaranth stream ports that connect to Amaranth streams. """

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
        self.connect_to(USBStreamInEndpoint(endpoint_number=1, max_packet_size=64, stream_api="amaranth"), "stream")
        self.connect_to(USBStreamOutEndpoint(endpoint_number=1, max_packet_size=64, stream_api="amaranth"), "stream")
        self.connect_to(USBMultibyteStreamInEndpoint(byte_width=2, endpoint_number=1, max_packet_size=64,
            stream_api="amaranth"), "stream", width=16)

    def test_superspeed_endpoints(self):
        from luna.gateware.usb.usb3.endpoints.stream import SuperSpeedStreamInEndpoint, SuperSpeedStreamOutEndpoint
        from luna.gateware.usb.usb3.endpoints.isochronous import (SuperSpeedIsochronousStreamInEndpoint,
            SuperSpeedIsochronousStreamOutEndpoint)
        for cls in (SuperSpeedStreamInEndpoint, SuperSpeedStreamOutEndpoint,
                    SuperSpeedIsochronousStreamInEndpoint, SuperSpeedIsochronousStreamOutEndpoint):
            with self.subTest(cls=cls.__name__):
                self.connect_to(cls(endpoint_number=1, stream_api="amaranth"), "stream", lanes=4, width=32)

    def test_serial_device(self):
        from luna.gateware.interface.utmi import UTMIInterface
        from luna.gateware.usb.devices.acm import USBSerialDevice
        device = USBSerialDevice(bus=UTMIInterface(), idVendor=0x1209, idProduct=1, stream_api="amaranth")
        self.connect_to(device, "rx")
        device = USBSerialDevice(bus=UTMIInterface(), idVendor=0x1209, idProduct=1, stream_api="amaranth")
        self.connect_to(device, "tx")

    def test_out_endpoints_with_end(self):
        from luna.gateware.usb.usb2.endpoints.stream import USBStreamOutEndpoint
        self.connect_to(USBStreamOutEndpoint(endpoint_number=1, max_packet_size=64, stream_api="amaranth",
            end=True), "stream", end=True)
        with self.assertRaises(ValueError):
            USBStreamOutEndpoint(endpoint_number=1, max_packet_size=64, end=True)
        from luna.gateware.usb.usb3.endpoints.stream import SuperSpeedStreamOutEndpoint
        self.connect_to(SuperSpeedStreamOutEndpoint(endpoint_number=1, stream_api="amaranth", end=True),
            "stream", lanes=4, width=32, end=True)
        with self.assertRaises(ValueError):
            SuperSpeedStreamOutEndpoint(endpoint_number=1, end=True)

    def test_in_endpoints_with_end(self):
        from luna.gateware.usb.usb2.endpoints.stream import USBStreamInEndpoint, USBMultibyteStreamInEndpoint
        from luna.gateware.usb.usb3.endpoints.stream import SuperSpeedStreamInEndpoint
        self.connect_to(USBStreamInEndpoint(endpoint_number=1, max_packet_size=64, stream_api="amaranth",
            end=True), "stream", end=True)
        self.connect_to(USBMultibyteStreamInEndpoint(byte_width=2, endpoint_number=1, max_packet_size=64,
            stream_api="amaranth", end=True), "stream", width=16, end=True)
        self.connect_to(SuperSpeedStreamInEndpoint(endpoint_number=1, stream_api="amaranth", end=True),
            "stream", lanes=4, width=32, end=True)
        with self.assertRaises(ValueError):
            SuperSpeedStreamInEndpoint(endpoint_number=1, end=True)

    def test_serial_device_with_end(self):
        from luna.gateware.interface.utmi import UTMIInterface
        from luna.gateware.usb.devices.acm import USBSerialDevice
        for name in ("rx", "tx"):
            device = USBSerialDevice(bus=UTMIInterface(), idVendor=0x1209, idProduct=1, stream_api="amaranth",
                end=True)
            self.connect_to(device, name, end=True)
        with self.assertRaises(ValueError):
            USBSerialDevice(bus=UTMIInterface(), idVendor=0x1209, idProduct=1, end=True)

    def test_luna_is_the_default(self):
        from luna.gateware.usb.usb2.endpoints.stream import USBStreamInEndpoint
        self.assertIsInstance(wiring.flipped(USBStreamInEndpoint(endpoint_number=1, max_packet_size=64).stream),
            StreamInterface)
        with self.assertRaises(ValueError):
            USBStreamInEndpoint(endpoint_number=1, max_packet_size=64, stream_api="other")


if __name__ == "__main__":
    unittest.main()
