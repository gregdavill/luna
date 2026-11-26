#
# This file is part of LUNA.
#
# SPDX-License-Identifier: BSD-3-Clause
""" LTSSM: training to U0 with a scripted link partner, then U3 [USB3.2r1: 7.5.9, 6.9.2]: entry
(from the link layer), electrical idle, the LFPS wakeup handshake (an LFPS response of at least
80us, then Recovery -> U0), glitch rejection, and Warm Reset while in U3. """

import unittest

from amaranth import *
from amaranth.sim import Simulator

from luna.gateware.usb.usb3.link.ltssm import LTSSMController

CLOCK = 125e6
STATES = LTSSMController.STATES


class Partner:
    """ Drives the LTSSM's inputs from its state, like a well-behaved link partner. """
    def __init__(self, ctx, dut):
        self.ctx, self.dut = ctx, dut
        self.cycle, self.lfps_cycles = 0, 0
        self.lfps_present = False
        self.warm_reset = False
        self.trace = []                    # (cycle, state name), on changes

    def state(self):
        return STATES[self.ctx.get(self.dut.state)]

    async def step(self, cycles=1):
        ctx, dut = self.ctx, self.dut
        for _ in range(cycles):
            state = self.state()
            if not self.trace or self.trace[-1][1] != state:
                self.trace.append((self.cycle, state))
            tick = self.cycle % 20 == 0
            ctx.set(dut.phy_ready, 1)
            ctx.set(dut.in_usb_reset, int(self.warm_reset))
            ctx.set(dut.link_partner_detected, int(state == "Rx.Detect.Active"))
            polling = state == "Polling.LFPS" and ctx.get(dut.send_lfps_polling)
            if polling and self.cycle % 10 == 0:
                self.lfps_cycles += 1
            elif not polling:
                self.lfps_cycles = 0
            ctx.set(dut.lfps_cycles_sent, self.lfps_cycles)
            ctx.set(dut.lfps_polling_detected, int(polling and self.cycle % 10 == 5))
            ctx.set(dut.ts1_detected, int(state in ("Polling.Active", "Recovery.Active")))
            ctx.set(dut.ts2_detected, int(state in ("Polling.Configuration", "Recovery.Configuration")))
            bursting = ctx.get(dut.send_tseq_burst) or ctx.get(dut.send_ts1_burst) or ctx.get(dut.send_ts2_burst)
            ctx.set(dut.ts_burst_complete, int(bool(bursting) and tick))
            ctx.set(dut.idle_handshake_complete, int(bool(ctx.get(dut.perform_idle_handshake)) and tick))
            ctx.set(dut.lfps_signaling_present, int(self.lfps_present))
            await ctx.tick("ss")
            self.cycle += 1

    async def until(self, name, limit=200000):
        for _ in range(limit):
            if self.state() == name:
                return
            await self.step()
        raise AssertionError(f"never reached {name}: {self.trace[-6:]}")


def simulate(test):
    dut = LTSSMController(ss_clock_frequency=CLOCK)

    async def tb(ctx):
        await test(Partner(ctx, dut), ctx, dut)

    m = Module()
    m.domains.ss = ClockDomain()
    m.submodules.dut = dut
    sim = Simulator(m)
    sim.add_clock(1 / CLOCK, domain="ss")
    sim.add_testbench(tb)
    sim.run()


class LTSSMU3Test(unittest.TestCase):

    def test_u3_entry_and_wakeup(self):
        async def test(partner, ctx, dut):
            await partner.until("U0")
            await partner.step(100)
            self.assertEqual(partner.state(), "U0")
            self.assertTrue(ctx.get(dut.link_ready))

            # Entry: the link layer accepted LGO_U3.
            ctx.set(dut.enter_u3, 1)
            await partner.step()
            ctx.set(dut.enter_u3, 0)
            await partner.step(2)
            self.assertEqual(partner.state(), "U3")
            for _ in range(2000):
                self.assertTrue(ctx.get(dut.tx_electrical_idle))
                self.assertFalse(ctx.get(dut.send_lfps_wake))
                self.assertFalse(ctx.get(dut.link_ready))
                await partner.step()

            # A short LFPS glitch (200ns) doesn't wake us.
            partner.lfps_present = True
            await partner.step(25)
            partner.lfps_present = False
            await partner.step(200)
            self.assertEqual(partner.state(), "U3")

            # The host's U3 wakeup LFPS: we respond with LFPS, for at least 80us, then Recovery.
            partner.lfps_present = True
            await partner.until("U3.Wakeup", limit=200)
            start = partner.cycle
            while partner.state() == "U3.Wakeup":
                self.assertTrue(ctx.get(dut.send_lfps_wake))
                await partner.step()
            response = (partner.cycle - start) / CLOCK
            partner.lfps_present = False
            self.assertGreaterEqual(response, 80e-6)
            self.assertLessEqual(response, 110e-6)
            self.assertEqual(partner.state(), "Recovery.Active")
            self.assertFalse(ctx.get(dut.send_lfps_wake))

            # ... and back to U0.
            await partner.until("U0")
        simulate(test)

    def test_warm_reset_in_u3(self):
        async def test(partner, ctx, dut):
            await partner.until("U0")
            ctx.set(dut.enter_u3, 1)
            await partner.step()
            ctx.set(dut.enter_u3, 0)
            await partner.until("U3", limit=10)
            partner.warm_reset = True
            await partner.until("Rx.Detect.Reset", limit=10)
        simulate(test)


if __name__ == "__main__":
    unittest.main()
