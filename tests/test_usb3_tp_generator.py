#
# This file is part of LUNA.
#
# SPDX-License-Identifier: BSD-3-Clause
""" TransactionPacketGenerator: the NumP field of the TPs it sends [USB3.2r1: 8.10.2, 8.5]. """

import unittest

from amaranth.sim import Simulator

from luna.gateware.usb.usb3.protocol.transaction import TransactionPacketGenerator


def numP(dw1):
    """ NumP of an ACK / ERDY TP: DW1 bits 16-20. """
    return (dw1 >> 16) & 0x1F


def subtype(dw1):
    return dw1 & 0xF


class TransactionPacketGeneratorNumPTest(unittest.TestCase):

    def send(self, request, nump, *, address=0, new_address=None, header=False):
        """ Requests one TP (`request`: 'send_ack' / 'send_erdy') with NumP `nump`; returns its DW1
        (or (DW0, DW1)). `new_address`: the device address changes in the request's cycle. """
        dut = TransactionPacketGenerator()
        result = {}

        async def testbench(ctx):
            interface = dut.interface
            ctx.set(dut.address, address)
            await ctx.tick("ss")
            ctx.set(interface.endpoint_number, 2)
            ctx.set(interface.number_of_packets, nump)
            ctx.set(getattr(interface, request), 1)
            await ctx.tick("ss")
            ctx.set(getattr(interface, request), 0)
            if new_address is not None:
                ctx.set(dut.address, new_address)
            for _ in range(10):
                if ctx.get(dut.header_source.valid):
                    break
                await ctx.tick("ss")
            result["dw0"] = ctx.get(dut.header_source.payload.dw0)
            result["dw1"] = ctx.get(dut.header_source.payload.dw1)
            ctx.set(dut.header_source.ready, 1)
            await ctx.tick("ss")

        sim = Simulator(dut)
        sim.add_clock(8e-9, domain="ss")
        sim.add_testbench(testbench)
        sim.run()
        return (result["dw0"], result["dw1"]) if header else result["dw1"]

    def test_ack_nump_zero_is_sent(self):
        # "If the device can receive the data but cannot accept any more data, then it shall send
        # an ACK TP with the NumP field set to zero" [8.10.2].
        dw1 = self.send("send_ack", 0)
        self.assertEqual(subtype(dw1), 1)       # ACK
        self.assertEqual(numP(dw1), 0)

    def test_ack_nump(self):
        self.assertEqual(numP(self.send("send_ack", 4)), 4)

    def test_erdy_nump_at_least_one(self):
        dw1 = self.send("send_erdy", 0)
        self.assertEqual(subtype(dw1), 3)       # ERDY
        self.assertEqual(numP(dw1), 1)
        self.assertEqual(numP(self.send("send_erdy", 8)), 8)


    def test_address_at_request(self):
        # SET_ADDRESS: the status stage's ACK is requested in the cycle the new address is applied;
        # it's sent from the old address (else the host ignores it).
        dw0, dw1 = self.send("send_ack", 1, address=0, new_address=0x23, header=True)
        self.assertEqual(dw0 >> 25, 0)
        dw0, dw1 = self.send("send_ack", 1, address=0x23, header=True)
        self.assertEqual(dw0 >> 25, 0x23)


if __name__ == "__main__":
    unittest.main()
