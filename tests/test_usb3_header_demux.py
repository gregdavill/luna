#
# This file is part of LUNA.
#
# SPDX-License-Identifier: BSD-3-Clause

""" HeaderQueueDemultiplexer: one header queue, shared with each of its consumers. """

import unittest

from amaranth           import *
from amaranth.back      import rtlil
from amaranth.sim       import Simulator

from luna.gateware.usb.usb3.link.header import HeaderQueue, HeaderQueueDemultiplexer


class HeaderQueueDemultiplexerTest(unittest.TestCase):

    def test_no_consumers(self):
        # Nothing takes a header.
        dut = HeaderQueueDemultiplexer()
        rtlil.convert(dut)

        dut = HeaderQueueDemultiplexer()

        async def testbench(ctx):
            ctx.set(dut.sink.valid, 1)
            self.assertEqual(ctx.get(dut.sink.ready), 0)

        sim = Simulator(dut)
        sim.add_testbench(testbench)
        sim.run()

    def test_consumers(self):
        dut = HeaderQueueDemultiplexer()
        consumers = [HeaderQueue().create(path=(f"consumer{i}",)) for i in range(3)]
        for consumer in consumers:
            dut.add_consumer(consumer)

        async def testbench(ctx):
            ctx.set(dut.sink.valid, 1)
            ctx.set(dut.sink.payload.dw0, 0x12345678)
            ctx.set(dut.sink.payload.crc5, 0b10101)
            for consumer in consumers:
                self.assertEqual(ctx.get(consumer.valid), 1)
                self.assertEqual(ctx.get(consumer.payload.dw0), 0x12345678)
                self.assertEqual(ctx.get(consumer.payload.crc5), 0b10101)

            # The sink is ready when any consumer is.
            self.assertEqual(ctx.get(dut.sink.ready), 0)
            for i, consumer in enumerate(consumers):
                ctx.set(consumer.ready, 1)
                self.assertEqual(ctx.get(dut.sink.ready), 1, f"consumer {i}")
                ctx.set(consumer.ready, 0)
                self.assertEqual(ctx.get(dut.sink.ready), 0)

        sim = Simulator(dut)
        sim.add_testbench(testbench)
        sim.run()


if __name__ == "__main__":
    unittest.main()
