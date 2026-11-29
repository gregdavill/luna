#
# This file is part of LUNA.
#
# SPDX-License-Identifier: BSD-3-Clause
""" GetDescriptorHandler: each descriptor comes out whole and in order, however the endpoint
takes it. """

import random
import unittest

from amaranth.sim import Simulator

from luna.gateware.usb.usb3.application.descriptor import GetDescriptorHandler

from .test_usb3_standard_requests import descriptors


DEVICE        = 1 << 8
CONFIGURATION = 2 << 8


class GetDescriptorHandlerTest(unittest.TestCase):

    def fetch(self, requests, *, ready_rate):
        """ Runs each (value, length) request in turn, offering ``ready`` on a ``ready_rate`` share
        of cycles. Returns each response's bytes and ``tx_length``. """
        dut = GetDescriptorHandler(descriptors())
        rng = random.Random(0)
        responses = []

        async def testbench(ctx):
            for value, length in requests:
                # (`value` is the SETUP packet's, set well before the data stage's `start`.)
                ctx.set(dut.value, value)
                ctx.set(dut.length, length)
                await ctx.tick("ss")
                ctx.set(dut.start, 1)
                await ctx.tick("ss")
                ctx.set(dut.start, 0)

                data = []
                for _ in range(1000):
                    ready = rng.random() < ready_rate
                    ctx.set(dut.tx.ready, ready)
                    valid = ctx.get(dut.tx.valid)
                    taken = ready and valid
                    if taken:
                        word = ctx.get(dut.tx.data)
                        data.extend((word >> (8 * i)) & 0xff for i in range(4) if (valid >> i) & 1)
                        last = ctx.get(dut.tx.last)
                        tx_length = ctx.get(dut.tx_length)
                    await ctx.tick("ss")
                    if taken and last:
                        break
                else:
                    raise AssertionError(f"no complete response to {value:#06x}")

                responses.append((bytes(data), tx_length))
                ctx.set(dut.tx.ready, 0)
                await ctx.tick("ss").repeat(4)

        sim = Simulator(dut)
        sim.add_clock(8e-9, domain="ss")
        sim.add_testbench(testbench)
        sim.run()
        return responses


    def test_descriptors_under_backpressure(self):
        raw = {(type_number << 8) | index: bytes(data)
               for type_number, index, data in descriptors()}
        requests = [
            (DEVICE,        18),
            (CONFIGURATION, 9),
            (CONFIGURATION, 255),
            (DEVICE,        64),
        ]
        expected = [(raw[value][:length], len(raw[value][:length])) for value, length in requests]

        for ready_rate in (1.0, 0.5, 0.2):
            with self.subTest(ready_rate=ready_rate):
                self.assertEqual(self.fetch(requests, ready_rate=ready_rate), expected)


if __name__ == "__main__":
    unittest.main()
