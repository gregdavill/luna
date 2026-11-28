#
# This file is part of LUNA.
#
# Copyright (c) 2024 Great Scott Gadgets <info@greatscottgadgets.com>
# SPDX-License-Identifier: BSD-3-Clause
import random
import unittest

from amaranth           import ClockDomain, Module
from amaranth.sim       import Simulator

from luna.gateware.test import LunaGatewareTestCase, sync_test_case

from luna.gateware.memory import FastAsyncFIFO, TransactionalizedFIFO

class TransactionalizedFIFOTest(LunaGatewareTestCase):
    FRAGMENT_UNDER_TEST = TransactionalizedFIFO
    FRAGMENT_ARGUMENTS = {'width': 8, 'depth': 16}

    def initialize_signals(self):
        yield self.dut.write_en.eq(0)

    @sync_test_case
    def test_simple_fill(self):
        dut = self.dut

        # Our FIFO should start off empty; and with a full depth of free space.
        self.assertEqual((yield dut.empty),           1)
        self.assertEqual((yield dut.full),            0)
        self.assertEqual((yield dut.space_available), 16)

        # If we add a byte to the queue...
        yield dut.write_data.eq(0xAA)
        yield from self.pulse(dut.write_en)

        # ... we should have less space available ...
        self.assertEqual((yield dut.space_available), 15)

        # ... but we still should be "empty", as we won't have data to read until we commit.
        self.assertEqual((yield dut.empty), 1)

        # Once we _commit_ our write, we should suddenly have data to read.
        yield from self.pulse(dut.write_commit)
        self.assertEqual((yield dut.empty), 0)

        # If we read a byte, we should see the FIFO become empty...
        yield from self.pulse(dut.read_en)
        self.assertEqual((yield dut.empty), 1)

        # ... but we shouldn't see more space become available until we commit the read.
        self.assertEqual((yield dut.space_available), 15)
        yield from self.pulse(dut.read_commit)
        self.assertEqual((yield dut.space_available), 16)

        # If we write 16 more bytes of data...
        yield dut.write_en.eq(1)
        for i in range(16):
            yield dut.write_data.eq(i)
            yield
        yield dut.write_en.eq(0)

        # ... our buffer should be full, but also empty.
        # This paradox exists as we've filled our buffer with uncomitted data.
        yield
        self.assertEqual((yield dut.full),  1)
        self.assertEqual((yield dut.empty), 1)

        # Once we _commit_ our data, it should suddenly stop being empty.
        yield from self.pulse(dut.write_commit)
        self.assertEqual((yield dut.empty), 0)

        # Reading a byte _without committing_ shouldn't change anything about empty/full/space-available...
        yield from self.pulse(dut.read_en)
        self.assertEqual((yield dut.empty), 0)
        self.assertEqual((yield dut.full),  1)
        self.assertEqual((yield dut.space_available),  0)

        # ... but committing should increase our space available by one, and make our buffer no longer full.
        yield from self.pulse(dut.read_commit)
        self.assertEqual((yield dut.empty), 0)
        self.assertEqual((yield dut.full),  0)
        self.assertEqual((yield dut.space_available),  1)

        # Reading/committing another byte should increment our space available.
        yield from self.pulse(dut.read_en)
        yield from self.pulse(dut.read_commit)
        self.assertEqual((yield dut.space_available),  2)

        # Writing data into the buffer should then fill it back up again...
        yield dut.write_en.eq(1)
        for i in range(2):
            yield dut.write_data.eq(i)
            yield
        yield dut.write_en.eq(0)

        # ... meaning it will again be full, and have no space remaining.
        yield
        self.assertEqual((yield dut.full),             1)
        self.assertEqual((yield dut.space_available),  0)

        # If we _discard_ this data, we should go back to having two bytes available.
        yield from self.pulse(dut.write_discard)
        self.assertEqual((yield dut.full),             0)
        self.assertEqual((yield dut.space_available),  2)

        # If we read the data that's remaining in the fifo...
        yield dut.read_en.eq(1)
        for i in range(2, 16):
            yield
            self.assertEqual((yield dut.read_data), i)
        yield dut.read_en.eq(0)

        # ... our buffer should again be empty.
        yield
        self.assertEqual((yield dut.empty),            1)
        self.assertEqual((yield dut.space_available),  2)

        # If we _discard_ our current read, we should then see our buffer no longer empty...
        yield from self.pulse(dut.read_discard)
        self.assertEqual((yield dut.empty),            0)

        # and we should be able to read the same data again.
        yield dut.read_en.eq(1)
        for i in range(2, 16):
            yield
            self.assertEqual((yield dut.read_data), i)
        yield dut.read_en.eq(0)

        # On committing this, we should see a buffer that is no longer full, and is really empty.
        yield from self.pulse(dut.read_commit)
        self.assertEqual((yield dut.empty),            1)
        self.assertEqual((yield dut.full),             0)
        self.assertEqual((yield dut.space_available),  16)


class FastAsyncFIFOTest(unittest.TestCase):
    """ FastAsyncFIFO, with unrelated write and read clocks. """

    def simulate(self, *testbenches, depth=8, write_period=10e-9, read_period=7e-9):
        self.fifo = fifo = FastAsyncFIFO(width=16, depth=depth, w_domain="write", r_domain="read")

        m = Module()
        m.domains.write = self.write_domain = ClockDomain("write")
        m.domains.read  = self.read_domain  = ClockDomain("read")
        m.submodules.fifo = fifo

        sim = Simulator(m)
        sim.add_clock(write_period, domain="write")
        sim.add_clock(read_period,  domain="read")
        for testbench in testbenches:
            sim.add_testbench(testbench)
        sim.run()


    async def write(self, ctx, values, *, rate=1.0, rng=None, timeout=1000):
        """ Writes each of ``values``, offering a write on a ``rate`` share of cycles. """
        fifo = self.fifo
        for value in values:
            ctx.set(fifo.w_data, value)
            for _ in range(timeout):
                offered = rng is None or rng.random() < rate
                ctx.set(fifo.w_en, offered)
                accepted = offered and ctx.get(fifo.w_rdy)
                await ctx.tick("write")
                if accepted:
                    break
            else:
                raise AssertionError(f"the FIFO didn't take {value} in {timeout} cycles")
        ctx.set(fifo.w_en, 0)


    async def read(self, ctx, count, *, rate=1.0, rng=None, timeout=1000):
        """ Reads ``count`` values, offering a read on a ``rate`` share of cycles. """
        fifo = self.fifo
        values = []
        for _ in range(timeout):
            if len(values) == count:
                break
            offered = rng is None or rng.random() < rate
            ctx.set(fifo.r_en, offered)
            if offered and ctx.get(fifo.r_rdy):
                values.append(ctx.get(fifo.r_data))
            await ctx.tick("read")
        ctx.set(fifo.r_en, 0)
        return values


    def test_transfer(self):
        clocks = {
            "fast read":  (10e-9, 7e-9),
            "fast write": (7e-9, 10e-9),
            "same clock": (8e-9, 8e-9),
        }
        for name, (write_period, read_period) in clocks.items():
            with self.subTest(name):
                sent     = list(range(500))
                received = []

                async def writer(ctx):
                    await self.write(ctx, sent, rate=0.7, rng=random.Random(1))

                async def reader(ctx):
                    received.extend(await self.read(ctx, len(sent), rate=0.7, rng=random.Random(2),
                                                    timeout=10 * len(sent)))

                self.simulate(writer, reader, write_period=write_period, read_period=read_period)
                self.assertEqual(received, sent)


    def test_fill(self):
        """ The FIFO takes exactly ``depth`` entries before it's full. """
        for depth in (2, 8):
            with self.subTest(depth=depth):
                accepted = []
                received = []

                async def writer(ctx):
                    fifo = self.fifo
                    ctx.set(fifo.w_en, 1)
                    for value in range(4 * depth):
                        ctx.set(fifo.w_data, value)
                        if ctx.get(fifo.w_rdy):
                            accepted.append(value)
                        await ctx.tick("write")
                    ctx.set(fifo.w_en, 0)

                async def reader(ctx):
                    await ctx.tick("read").repeat(8 * depth)
                    received.extend(await self.read(ctx, 2 * depth, timeout=4 * depth))

                self.simulate(writer, reader, depth=depth)
                self.assertEqual(accepted, list(range(depth)))
                self.assertEqual(received, list(range(depth)))


    def test_write_domain_reset_empties(self):
        reset_seen = []
        received   = []

        async def writer(ctx):
            await self.write(ctx, [1, 2, 3, 4])
            # (A testbench can't wait on the ticks of a domain in reset.)
            ctx.set(self.write_domain.rst, 1)
            await ctx.delay(20e-9)
            ctx.set(self.write_domain.rst, 0)
            await ctx.tick("write").repeat(10)
            await self.write(ctx, [5, 6])

        async def reader(ctx):
            # Don't read until the reset; then watch it reach the read domain.
            for _ in range(40):
                reset_seen.append(ctx.get(self.fifo.r_rst))
                await ctx.tick("read")
            received.extend(await self.read(ctx, 6, timeout=100))

        self.simulate(writer, reader)
        self.assertIn(1, reset_seen)
        self.assertEqual(received, [5, 6])


    def test_read_domain_reset_keeps_contents(self):
        received = []

        async def writer(ctx):
            await self.write(ctx, [1, 2, 3, 4])

        async def reader(ctx):
            self.assertEqual(await self.read(ctx, 1, timeout=20), [1])
            ctx.set(self.read_domain.rst, 1)
            await ctx.delay(14e-9)
            ctx.set(self.read_domain.rst, 0)
            received.extend(await self.read(ctx, 4, timeout=100))

        self.simulate(writer, reader)
        self.assertEqual(received, [2, 3, 4])


    def test_depth_must_be_a_power_of_two(self):
        for depth in (0, 1, 3, 12):
            with self.subTest(depth=depth), self.assertRaises(ValueError):
                FastAsyncFIFO(width=8, depth=depth)
