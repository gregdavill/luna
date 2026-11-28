#
# This file is part of LUNA.
#
# SPDX-License-Identifier: BSD-3-Clause
""" SuperSpeedEndpointMultiplexer arbitration between endpoints, with the real TP generator. """

import unittest

from amaranth import *
from amaranth.sim import Simulator

from luna.gateware.usb.usb3.protocol.endpoint    import SuperSpeedEndpointMultiplexer, SuperSpeedEndpointInterface
from luna.gateware.usb.usb3.protocol.transaction import TransactionPacketGenerator, NRDYHeaderPacket


class HandshakeTop(Elaboratable):
    """ Two endpoint interfaces sharing a TP generator. """
    def elaborate(self, platform):
        m = Module()
        m.submodules.mux = mux = SuperSpeedEndpointMultiplexer()
        self.endpoints = [SuperSpeedEndpointInterface() for _ in range(2)]
        for interface in self.endpoints:
            mux.add_interface(interface)
        m.submodules.generator = self.generator = generator = TransactionPacketGenerator()
        m.d.comb += generator.interface.connect(mux.shared.handshakes_out)
        self.tp = NRDYHeaderPacket()
        m.d.comb += self.tp.eq(generator.header_source.header)
        return m


class EndpointMultiplexerTest(unittest.TestCase):

    def test_held_handshake_requests(self):
        """ Endpoints hold NRDY requests until `done`, as the bulk endpoints do. The second asks
        while the first's TP waits for the link layer: each must see `done` once, for its own TP. """
        top = HandshakeTop()
        sent, done_seen = [], [0, 0]

        async def testbench(ctx):
            header_source = top.generator.header_source
            holding = [False, False]
            for index, interface in enumerate(top.endpoints):
                ctx.set(interface.handshakes_out.endpoint_number, index + 1)
            for cycle in range(100):
                for index, start in enumerate((10, 14)):
                    if cycle == start:
                        ctx.set(top.endpoints[index].handshakes_out.send_nrdy, 1)
                        holding[index] = True
                # The link layer takes headers from cycle 20 on.
                ctx.set(header_source.ready, int(cycle >= 20))
                await ctx.delay(1e-9)
                if ctx.get(header_source.valid) and ctx.get(header_source.ready):
                    sent.append(ctx.get(top.tp.endpoint_number))
                for index, interface in enumerate(top.endpoints):
                    if holding[index] and ctx.get(interface.handshakes_out.done):
                        done_seen[index] += 1
                        holding[index] = False
                        ctx.set(interface.handshakes_out.send_nrdy, 0)
                await ctx.tick("ss")

        sim = Simulator(top)
        sim.add_clock(8e-9, domain="ss")
        sim.add_testbench(testbench)
        sim.run()
        self.assertEqual(sent, [1, 2])
        self.assertEqual(done_seen, [1, 1])


if __name__ == "__main__":
    unittest.main()
