#
# This file is part of LUNA.
#
# SPDX-License-Identifier: BSD-3-Clause
""" LTSSM with a USB 2.0 fallback (ss_disabled_fallback) [USB3.2r1: 7.5.1.2, 7.5.4, 10.18]: no
SuperSpeed link partner (no LFPS: a USB 2.0-only cable or port) -> eSS.Disabled.Default
(`ss_disabled`); a USB 2.0 bus reset retries SuperSpeed while tDisabledCount < 3, then
eSS.Disabled.Error; a retry that trains reaches U0 (`ss_training` during Polling). The timers run
at a low clock rate here to keep the 360ms Polling.LFPS timeout short to simulate. """

import unittest

from amaranth import *
from amaranth.sim import Simulator

from luna.gateware.usb.usb3.link.ltssm import LTSSMController

CLOCK  = 200e3          # (timers: 360ms = 72k cycles)
STATES = LTSSMController.STATES


class Partner:
    """ A link partner that's either a SuperSpeed port (`present`) or absent (USB 2.0-only). """
    def __init__(self, ctx, dut):
        self.ctx, self.dut = ctx, dut
        self.present = False
        self.cycle, self.lfps_cycles = 0, 0
        self.trace = []
        self.training_seen = False

    def state(self):
        return STATES[self.ctx.get(self.dut.state)]

    async def step(self, cycles=1):
        ctx, dut = self.ctx, self.dut
        for _ in range(cycles):
            state = self.state()
            if not self.trace or self.trace[-1][1] != state:
                self.trace.append((self.cycle, state))
            self.training_seen |= bool(ctx.get(dut.ss_training))
            present = self.present
            tick = self.cycle % 4 == 0
            ctx.set(dut.phy_ready, 1)
            # (No far-end receiver detection: a link partner is always "detected".)
            ctx.set(dut.link_partner_detected, int(state == "Rx.Detect.Active"))
            polling = state == "Polling.LFPS" and ctx.get(dut.send_lfps_polling)
            self.lfps_cycles = self.lfps_cycles + 1 if polling else 0
            ctx.set(dut.lfps_cycles_sent, self.lfps_cycles)
            ctx.set(dut.lfps_polling_detected, int(present and polling and self.cycle % 2 == 0))
            ctx.set(dut.ts1_detected, int(present and state in ("Polling.Active", "Recovery.Active")))
            ctx.set(dut.ts2_detected, int(present and state in ("Polling.Configuration", "Recovery.Configuration")))
            bursting = ctx.get(dut.send_tseq_burst) or ctx.get(dut.send_ts1_burst) or ctx.get(dut.send_ts2_burst)
            ctx.set(dut.ts_burst_complete, int(bool(bursting) and tick))
            ctx.set(dut.idle_handshake_complete, int(present and bool(ctx.get(dut.perform_idle_handshake)) and tick))
            await ctx.tick("ss")
            self.cycle += 1

    async def until(self, name, limit=400000):
        for _ in range(limit):
            if self.state() == name:
                return
            await self.step()
        raise AssertionError(f"never reached {name}: {self.trace[-6:]}")

    async def usb2_bus_reset(self):
        self.ctx.set(self.dut.usb2_bus_reset, 1)
        await self.step()
        self.ctx.set(self.dut.usb2_bus_reset, 0)
        await self.step()


def simulate(test, fallback=True):
    dut = LTSSMController(ss_clock_frequency=CLOCK, ss_disabled_fallback=fallback)

    async def tb(ctx):
        await test(Partner(ctx, dut), ctx, dut)

    m = Module()
    m.domains.ss = ClockDomain()
    m.submodules.dut = dut
    sim = Simulator(m)
    sim.add_clock(1 / CLOCK, domain="ss")
    sim.add_testbench(tb)
    sim.run()


class LTSSMSSDisabledTest(unittest.TestCase):

    def test_no_superspeed_partner(self):
        async def test(partner, ctx, dut):
            await partner.until("SS.Disabled.Default")
            self.assertTrue(ctx.get(dut.ss_disabled))
            self.assertTrue(ctx.get(dut.tx_electrical_idle))
            self.assertFalse(ctx.get(dut.engage_terminations))
            # Via Polling.LFPS only (no Compliance, no retry loop).
            states = [name for _, name in partner.trace]
            self.assertIn("Polling.LFPS", states)
            self.assertNotIn("Compliance", states)
            # Polling.LFPS without a handshake isn't "training" (USB 2.0 stays connected).
            self.assertFalse(partner.training_seen)
            # Without a USB 2.0 bus reset, it stays there.
            await partner.step(200000)
            self.assertEqual(partner.state(), "SS.Disabled.Default")
        simulate(test)

    def test_three_failures_then_error(self):
        async def test(partner, ctx, dut):
            await partner.until("SS.Disabled.Default")           # tDisabledCount 1
            for attempt in (2, 3):
                await partner.usb2_bus_reset()
                await partner.until("Polling.LFPS", limit=10000)
                await partner.until("SS.Disabled.Default")       # tDisabledCount 2, 3
            await partner.until("SS.Disabled.Error", limit=10)
            self.assertTrue(ctx.get(dut.ss_disabled))
            # A further USB 2.0 bus reset doesn't retry.
            await partner.usb2_bus_reset()
            await partner.step(1000)
            self.assertEqual(partner.state(), "SS.Disabled.Error")
        simulate(test)

    def test_retry_trains(self):
        async def test(partner, ctx, dut):
            await partner.until("SS.Disabled.Default")
            partner.training_seen = False
            partner.present = True                                # e.g. replugged on a USB3 port
            await partner.usb2_bus_reset()
            await partner.until("U0", limit=100000)
            self.assertTrue(partner.training_seen, "ss_training not asserted during Polling")
            self.assertFalse(ctx.get(dut.ss_disabled))
        simulate(test)

    def test_without_fallback_retries(self):
        # LUNA's default (no USB 2.0 side): no SS.Disabled, training is retried.
        async def test(partner, ctx, dut):
            await partner.step(160000)                            # > 2 x 360ms
            states = [name for _, name in partner.trace]
            self.assertNotIn("SS.Disabled.Default", states)
            self.assertGreaterEqual(states.count("Polling.LFPS"), 2)
        simulate(test, fallback=False)


if __name__ == "__main__":
    unittest.main()
