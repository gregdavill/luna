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


if __name__ == "__main__":
    unittest.main()
