# amaranth: UnusedElaboratable=no
#
# This file is part of LUNA.
#
# SPDX-License-Identifier: BSD-3-Clause

""" The ECP5 SerDes' reset sequencer. (The DCU itself can't be simulated.) """

import unittest

from amaranth                                import ClockDomain, Module
from amaranth.sim                            import Simulator

from luna.gateware.interface.serdes_phy.ecp5 import ECP5SerDesResetSequencer


class ShortSequencer(ECP5SerDesResetSequencer):
    """ The sequencer, with its waits cut down to simulate quickly. """
    RX_LOS_CYCLES = 20
    RX_LOL_CYCLES = 30
    RX_ERR_CYCLES = 20


class ECP5SerDesResetSequencerTest(unittest.TestCase):

    def simulate(self, testbench):
        self.sequencer = sequencer = ShortSequencer()

        m = Module()
        m.domains.ss = ClockDomain()
        m.submodules.sequencer = sequencer

        sim = Simulator(m)
        sim.add_clock(8e-9, domain="ss")
        sim.add_testbench(testbench)
        sim.run()


    async def wait_until_ready(self, ctx, timeout=500):
        sequencer = self.sequencer
        for _ in range(timeout):
            if ctx.get(sequencer.tx_pcs_ready) and ctx.get(sequencer.rx_pcs_ready):
                return
            await ctx.tick("ss")
        raise AssertionError("the sequencer didn't bring the SerDes up")


    async def link_up(self, ctx):
        """ Reports a locked TX PLL, a present RX signal and a locked CDR, then waits for ready. """
        sequencer = self.sequencer
        ctx.set(sequencer.tx_pll_locked, 1)
        ctx.set(sequencer.rx_has_signal, 1)
        ctx.set(sequencer.rx_cdr_locked, 1)
        await self.wait_until_ready(ctx)


    def resets(self, ctx):
        sequencer = self.sequencer
        return {
            "tx_pll": ctx.get(sequencer.tx_pll_reset),
            "tx_pcs": ctx.get(sequencer.tx_pcs_reset),
            "rx_cdr": ctx.get(sequencer.rx_cdr_reset),
            "rx_pcs": ctx.get(sequencer.rx_pcs_reset),
        }


    def test_bring_up(self):
        async def testbench(ctx):
            self.assertEqual(self.resets(ctx), {"tx_pll": 1, "tx_pcs": 1, "rx_cdr": 1, "rx_pcs": 1})
            await self.link_up(ctx)
            self.assertEqual(self.resets(ctx), {"tx_pll": 0, "tx_pcs": 0, "rx_cdr": 0, "rx_pcs": 0})

        self.simulate(testbench)


    def test_rx_restart_leaves_the_transmitter_up(self):
        async def testbench(ctx):
            sequencer = self.sequencer
            await self.link_up(ctx)

            ctx.set(sequencer.rx_restart, 1)
            seen = []
            for _ in range(20):
                await ctx.tick("ss")
                seen.append((self.resets(ctx), ctx.get(sequencer.tx_pcs_ready),
                             ctx.get(sequencer.rx_pcs_ready)))
            ctx.set(sequencer.rx_restart, 0)

            # The receiver goes back into reset; the transmitter stays up throughout.
            self.assertTrue(any(resets["rx_pcs"] for resets, _, _ in seen))
            self.assertFalse(any(rx_ready for _, _, rx_ready in seen[-10:]))
            for resets, tx_ready, _ in seen:
                self.assertEqual((resets["tx_pll"], resets["tx_pcs"], tx_ready), (0, 0, 1))

            # Once the restart ends, the receiver comes back up.
            await self.wait_until_ready(ctx)

        self.simulate(testbench)


    def test_reset_restarts_everything(self):
        async def testbench(ctx):
            sequencer = self.sequencer
            await self.link_up(ctx)

            ctx.set(sequencer.reset, 1)
            await ctx.tick("ss").repeat(2)
            self.assertEqual(self.resets(ctx), {"tx_pll": 1, "tx_pcs": 1, "rx_cdr": 1, "rx_pcs": 1})
            ctx.set(sequencer.reset, 0)

            await self.wait_until_ready(ctx)

        self.simulate(testbench)


if __name__ == "__main__":
    unittest.main()
