#
# This file is part of LUNA.
#
# SPDX-License-Identifier: BSD-3-Clause

""" Adapters between LUNA streams and Amaranth (RFC 61) streams. """

import unittest

from amaranth              import *
from amaranth.lib          import stream, wiring
from amaranth.lib.wiring   import connect
from amaranth.sim          import Simulator

from luna.gateware.stream         import StreamInterface
from luna.gateware.stream.future  import Packet, StreamToRFC61, RFC61ToStream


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
