# amaranth: UnusedElaboratable=no
#
# This file is part of LUNA.
#
# SPDX-License-Identifier: BSD-3-Clause

""" AsyncPIPEInterface, against a PHY that loops its transmitter back to its receiver. """

import random
import unittest

from amaranth                     import ClockDomain, ClockSignal, Elaboratable, Module
from amaranth.lib.fifo            import AsyncFIFOBuffered
from amaranth.sim                 import Simulator

from luna.gateware.interface.pipe import AsyncPIPEInterface, PIPEInterface
from luna.gateware.memory         import FastAsyncFIFO


def _datak(symbol):
    """ The K flag sent with each symbol: a function of its value, so it can be checked. """
    return (symbol ^ (symbol >> 3)) & 1


class LoopbackPHY(PIPEInterface, Elaboratable):
    """ A two-symbol PIPE PHY whose receiver returns what it transmits. """

    def __init__(self):
        super().__init__(width=2)

    def elaborate(self, platform):
        m = Module()
        m.domains.loopback = ClockDomain(local=True)
        m.d.comb += ClockSignal("loopback").eq(self.pclk)
        m.d.loopback += [
            self.rx_data   .eq(self.tx_data),
            self.rx_datak  .eq(self.tx_datak),
            self.rx_valid  .eq(1),
        ]
        return m


class AsyncPIPEInterfaceTest(unittest.TestCase):
    """ Symbols from a 125MHz MAC domain go out over a 250MHz PHY clock, and come back.

    The PHY clock is frequency-locked to the MAC's, at some phase. Every symbol has to come back
    once, in order, with its K flag. Word alignment isn't checked: a two-symbol PHY has no
    four-symbol word boundary, and the physical layer realigns on commas.
    """

    # The MAC clock rises at 0, 8, 16... ns; the PHY clock rises at these phases, then every 4ns.
    PHASES = [0.1e-9, 1.3e-9, 2.5e-9, 3.7e-9, 5.9e-9, 7.1e-9]

    def slips(self, *, phase, jitter=0, words=400, **kwargs):
        """ Returns the number of received symbols that don't follow the one before them. """
        phy  = LoopbackPHY()
        pipe = AsyncPIPEInterface(phy, width=4, domain="ss", **kwargs)

        m = Module()
        m.domains.ss = ClockDomain()
        m.submodules.phy  = phy
        m.submodules.pipe = pipe

        sim = Simulator(m)
        sim.add_clock(8e-9, phase=0, domain="ss")

        async def phy_clock(ctx):
            # An edge every 2ns from ``phase``, each moved by up to ``jitter`` either way.
            rng  = random.Random(0)
            now  = 0
            edge = 0
            while True:
                at = phase + 2e-9 * edge + rng.uniform(-jitter, jitter)
                await ctx.delay(max(at - now, 1e-12))
                now = max(at, now + 1e-12)
                ctx.set(phy.pclk, edge % 2 == 0)
                edge += 1

        received = []

        async def mac(ctx):
            for word in range(words):
                symbols = [(4 * word + i) & 0xff for i in range(4)]
                ctx.set(pipe.tx_data,  sum(symbol << (8 * i) for i, symbol in enumerate(symbols)))
                ctx.set(pipe.tx_datak, sum(_datak(symbol) << i for i, symbol in enumerate(symbols)))
                data, datak = ctx.get(pipe.rx_data), ctx.get(pipe.rx_datak)
                received.extend(((data >> (8 * i)) & 0xff, (datak >> i) & 1) for i in range(4))
                await ctx.tick("ss")

        sim.add_process(phy_clock)
        sim.add_testbench(mac)
        sim.run()

        # Skip the start-up latency, and the reads of the FIFOs before their first words arrive.
        stream = received[4 * 40:]
        return sum(
            (symbol != (previous + 1) & 0xff) or (datak != _datak(symbol))
            for (previous, _), (symbol, datak) in zip(stream, stream[1:])
        )


    def test_default_fifos(self):
        for phase in self.PHASES:
            with self.subTest(phase=phase):
                self.assertEqual(self.slips(phase=phase), 0)


    def test_coincident_clock_edges(self):
        """ PHY clock edges on the MAC clock's: with a little jitter, each synchronizer's latency
        then varies by a cycle from word to word. 8 deep, either FIFO covers that; a 4-deep
        AsyncFIFOBuffered doesn't. """
        coincident = 8e-9
        for fifo, depth in [(FastAsyncFIFO, 8), (AsyncFIFOBuffered, 8)]:
            with self.subTest(fifo=fifo.__name__, depth=depth):
                slips = self.slips(phase=coincident, jitter=0.1e-9, fifo=fifo, fifo_depth=depth)
                self.assertEqual(slips, 0)

        slips = self.slips(phase=coincident, jitter=0.1e-9, fifo=AsyncFIFOBuffered, fifo_depth=4)
        self.assertGreater(slips, 0)


    def test_fifo_choice(self):
        for fifo, depth in [(AsyncFIFOBuffered, 4), (FastAsyncFIFO, 8)]:
            for phase in self.PHASES:
                with self.subTest(fifo=fifo.__name__, depth=depth, phase=phase):
                    self.assertEqual(self.slips(phase=phase, fifo=fifo, fifo_depth=depth), 0)


if __name__ == "__main__":
    unittest.main()
