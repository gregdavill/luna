#
# This file is part of LUNA.
#
# SPDX-License-Identifier: BSD-3-Clause
""" Loopback as a loopback slave [USB3.2r1: 7.5.11]: the LTSSM (Loopback.Active on a TS2 with the
Loopback bit; the exit handshake -- the master's LFPS, our >= 80us LFPS response -- then Rx.Detect;
Warm Reset), and the physical layer's loopback datapath (the received symbols retransmitted in
the 8b domain: as received, not scrambled; SKP ordered sets where there's no received word). """

import unittest

from amaranth import *
from amaranth.sim import Simulator

from luna.gateware.interface.pipe import PIPEInterface
from luna.gateware.usb.usb3.physical.layer import USB3PhysicalLayer

from .test_usb3_ltssm_u3 import Partner, simulate, CLOCK

SKP_WORD, SKP_CTRL = 0x3C3C3C3C, 0b1111


class LoopbackPartner(Partner):
    """ A link partner that requests Loopback (the TS2 Loopback bit) in Polling.Configuration. """
    async def step(self, cycles=1):
        for _ in range(cycles):
            self.ctx.set(self.dut.loopback_requested, int(self.state() == "Polling.Configuration"))
            await super().step()


class LTSSMLoopbackTest(unittest.TestCase):

    def run_loopback(self, test):
        async def wrapped(partner, ctx, dut):
            partner.__class__ = LoopbackPartner
            await partner.until("Loopback")
            await test(partner, ctx, dut)
        simulate(wrapped)

    def test_loopback_and_exit(self):
        async def test(partner, ctx, dut):
            for _ in range(2000):
                self.assertTrue(ctx.get(dut.act_as_loopback))
                self.assertFalse(ctx.get(dut.tx_electrical_idle))
                await partner.step()
            self.assertEqual(partner.state(), "Loopback")

            # A short LFPS glitch (200ns) doesn't end it.
            partner.lfps_present = True
            await partner.step(25)
            partner.lfps_present = False
            await partner.step(200)
            self.assertEqual(partner.state(), "Loopback")

            # The master's exit LFPS: our response, >= 80us of LFPS, then Rx.Detect [6.9.2].
            partner.lfps_present = True
            await partner.until("Loopback.Exit", limit=200)
            start = partner.cycle
            while partner.state() == "Loopback.Exit":
                self.assertTrue(ctx.get(dut.send_lfps_wake))
                self.assertFalse(ctx.get(dut.act_as_loopback))
                await partner.step()
            response = (partner.cycle - start) / CLOCK
            partner.lfps_present = False
            self.assertGreaterEqual(response, 80e-6)
            self.assertLessEqual(response, 110e-6)
            self.assertTrue(partner.state().startswith("Rx.Detect"), partner.state())

        self.run_loopback(test)

    def test_warm_reset_in_loopback(self):
        async def test(partner, ctx, dut):
            await partner.step(500)
            partner.warm_reset = True
            await partner.step(20)
            partner.warm_reset = False
            self.assertTrue(partner.state().startswith("Rx.Detect"), partner.state())
        self.run_loopback(test)


class SKPWholeWordsPHY(PIPEInterface):
    RX_SKP_WHOLE_WORDS = True


class PhysicalLoopbackTest(unittest.TestCase):

    def loop(self, phy, words):
        """ Feeds `words` ((data, ctrl)) to the PHY's RX in loopback; returns its TX words. """
        dut = USB3PhysicalLayer(phy=phy, sync_frequency=CLOCK)
        out = []

        async def tb(ctx):
            ctx.set(dut.loopback, 1)
            ctx.set(dut.enable_scrambling, 1)     # (ignored in loopback)
            ctx.set(dut.can_send_skp, 1)          # (ditto)
            ctx.set(dut.tx_electrical_idle, 0)
            for data, ctrl in words + [(0, 0)] * 12:
                ctx.set(phy.rx_data, data)
                ctx.set(phy.rx_datak, ctrl)
                await ctx.tick("ss")
                out.append((ctx.get(phy.tx_data), ctx.get(phy.tx_datak)))

        m = Module()
        m.domains.ss = ClockDomain()
        m.submodules.dut = dut
        sim = Simulator(m)
        sim.add_clock(1 / CLOCK, domain="ss")
        sim.add_testbench(tb)
        sim.run()
        return out

    def check(self, words, out):
        # The retransmitted words follow the received ones by a fixed latency.
        first = next(i for i, word in enumerate(out) if word == words[0])
        self.assertEqual(out[first:first + len(words)], words)

    def test_whole_word_skps(self):
        # Data (scrambled, from the master's view: any values), a K28.4 (a decode error), and the
        # PHY's whole-word SKP fills: retransmitted as they came, the fills as SKP ordered sets.
        words = [(0x11223344 + 0x01010101 * i, 0) for i in range(8)]
        words.insert(3, (SKP_WORD, SKP_CTRL))
        words.insert(6, (0x9C9C1234, 0b1100))
        words.insert(9, (SKP_WORD, SKP_CTRL))
        self.check(words, self.loop(SKPWholeWordsPHY(width=4), words))

    def test_general_skp_remover(self):
        # (A PHY without RX_SKP_WHOLE_WORDS: LUNA's SKP remover; data without SKPs passes as is.)
        words = [(0xA5A50000 + i, 0) for i in range(16)]
        self.check(words, self.loop(PIPEInterface(width=4), words))


if __name__ == "__main__":
    unittest.main()
