#
# This file is part of LUNA.
#
# SPDX-License-Identifier: BSD-3-Clause

""" GetMicrosoftDescriptorHandlerBlock: Microsoft OS 1.0 descriptors read out of ROM, a packet at a time. """

import unittest

from amaranth     import *
from amaranth.sim import Simulator

from usb_protocol.emitters.descriptors.microsoft10 import MicrosoftOS10DescriptorCollection

from luna.gateware.usb.request.windows.ms_descriptor import GetMicrosoftDescriptorHandlerBlock


def compat_id_descriptors(functions):
    """ An extended compat ID descriptor (index 4) with `functions` functions: 16 + 24 * functions bytes. """
    descriptors = MicrosoftOS10DescriptorCollection()
    with descriptors.ExtendedCompatIDDescriptor() as c:
        for i in range(functions):
            with c.Function() as f:
                f.bFirstInterfaceNumber = i
                f.compatibleID          = "WINUSB"
    return descriptors, dict(descriptors)[4]


class GetMicrosoftDescriptorHandlerBlockTest(unittest.TestCase):

    def request(self, descriptors, *, index, length, start_positions=(0,), max_packet_length=64):
        """ Runs a request for each start position in turn; returns, for each, the packet sent, as
        (bytes, firsts, lasts), or "stall". """
        dut = GetMicrosoftDescriptorHandlerBlock(descriptors, max_packet_length=max_packet_length,
                                                 domain="sync")
        results = []

        async def testbench(ctx):
            ctx.set(dut.index, index)
            ctx.set(dut.length, length)
            ctx.set(dut.tx.ready, 1)
            for start_position in start_positions:
                ctx.set(dut.start_position, start_position)
                await ctx.tick().repeat(2)
                ctx.set(dut.start, 1)
                await ctx.tick()
                ctx.set(dut.start, 0)
                data, firsts, lasts = bytearray(), [], []
                for _ in range(200):
                    if ctx.get(dut.stall):
                        results.append("stall")
                        break
                    if ctx.get(dut.tx.valid):
                        p = dut.tx.p
                        lasts.append(ctx.get(p.last))
                        if ctx.get(p.first) or len(data) or not ctx.get(p.last):
                            data.append(ctx.get(p.data))
                            firsts.append(ctx.get(p.first))
                        if ctx.get(p.last):
                            results.append((bytes(data), firsts, lasts))
                            break
                    await ctx.tick()
                else:
                    raise AssertionError("the packet never ended")
                await ctx.tick().repeat(2)

        sim = Simulator(dut)
        sim.add_clock(1e-6)
        sim.add_testbench(testbench)
        sim.run()
        return results

    def check_packets(self, results, expected_packets):
        self.assertEqual([r if r == "stall" else r[0] for r in results], expected_packets)
        for result, expected in zip(results, expected_packets):
            if result == "stall" or not expected:
                continue
            data, firsts, lasts = result
            self.assertEqual(lasts, [0] * (len(data) - 1) + [1])

    def test_whole_descriptor(self):
        descriptors, raw = compat_id_descriptors(1)
        results = self.request(descriptors, index=4, length=len(raw))
        self.check_packets(results, [raw])
        self.assertEqual(results[0][1], [1] + [0] * (len(raw) - 1))

    def test_shorter_request(self):
        descriptors, raw = compat_id_descriptors(1)
        self.check_packets(self.request(descriptors, index=4, length=16), [raw[:16]])

    def test_longer_than_a_packet(self):
        descriptors, raw = compat_id_descriptors(3)
        self.assertEqual(len(raw), 88)
        results = self.request(descriptors, index=4, length=255, start_positions=(0, 64))
        self.check_packets(results, [raw[:64], raw[64:]])

    def test_ends_on_a_packet_boundary(self):
        # A 64-byte descriptor fills the first packet; the next is a ZLP.
        descriptors, raw = compat_id_descriptors(2)
        self.assertEqual(len(raw), 64)
        results = self.request(descriptors, index=4, length=255, start_positions=(0, 64))
        self.check_packets(results, [raw, b""])

    def test_unknown_index_stalls(self):
        descriptors, _ = compat_id_descriptors(1)
        self.assertEqual(self.request(descriptors, index=5, length=255), ["stall"])


if __name__ == "__main__":
    unittest.main()
