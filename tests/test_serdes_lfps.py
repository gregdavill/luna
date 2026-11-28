# amaranth: UnusedElaboratable=no
#
# This file is part of LUNA.
#
# SPDX-License-Identifier: BSD-3-Clause

""" LFPSSquareWaveDetector: LFPS on a SerDes' low-speed input, told apart from data. """

import random
import unittest

from amaranth                                import ClockDomain, Module
from amaranth.sim                            import Simulator

from luna.gateware.interface.serdes_phy.lfps import LFPSSquareWaveDetector


def square_wave(cycles):
    """ 25MHz LFPS, sampled at 250MHz: five cycles high, five low. """
    return [(i // 5) % 2 for i in range(cycles)]


def data(cycles, seed=0):
    """ SuperSpeed data seen through the low-speed input: levels lasting one to three cycles. """
    rng    = random.Random(seed)
    levels = []
    level  = 0
    while len(levels) < cycles:
        level ^= 1
        levels += [level] * rng.randint(1, 3)
    return levels[:cycles]


class LFPSSquareWaveDetectorTest(unittest.TestCase):

    def detect(self, levels, rx_valid):
        """ Feeds one input level and one ``rx_valid`` value per 250MHz cycle; returns ``present``
        for each cycle. """
        dut = LFPSSquareWaveDetector(250e6)
        m = Module()
        m.domains.pipe = ClockDomain()
        m.submodules.dut = dut
        present = []

        async def testbench(ctx):
            for level, valid in zip(levels, rx_valid):
                ctx.set(dut.rx_gpio, level)
                ctx.set(dut.rx_valid, valid)
                await ctx.tick("pipe")
                present.append(ctx.get(dut.present))

        sim = Simulator(m)
        sim.add_clock(4e-9, domain="pipe")
        sim.add_testbench(testbench)
        sim.run()
        return present


    def test_lfps(self):
        present = self.detect(square_wave(400), [0] * 400)
        self.assertTrue(all(present[30:]))


    def test_electrical_idle(self):
        self.assertFalse(any(self.detect([0] * 400, [0] * 400)))


    def test_data(self):
        # Data passes for LFPS on its own; with the receiver decoding it, it isn't reported.
        self.assertTrue(any(self.detect(data(400), [0] * 400)[30:]))
        self.assertFalse(any(self.detect(data(400), [1] * 400)))


    def test_lfps_after_data(self):
        # A Warm Reset sent in U0: data, then LFPS, which the receiver can't decode. The LFPS is
        # reported from the time the receiver stops decoding symbols.
        levels   = data(200) + square_wave(400)
        rx_valid = [1] * 200 + [0] * 400
        present  = self.detect(levels, rx_valid)
        self.assertFalse(any(present[:200]))
        self.assertTrue(all(present[200 + 30:]))


if __name__ == "__main__":
    unittest.main()
