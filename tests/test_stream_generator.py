#
# This file is part of LUNA.
#
# Copyright (c) 2024 Great Scott Gadgets <info@greatscottgadgets.com>
# SPDX-License-Identifier: BSD-3-Clause
import unittest

from amaranth.sim              import Simulator

from luna.gateware.test       import LunaUSBGatewareTestCase, LunaSSGatewareTestCase, ss_domain_test_case, usb_domain_test_case

from luna.gateware.stream.generator import ConstantStreamGenerator

class ConstantStreamGeneratorTest(LunaUSBGatewareTestCase):
    FRAGMENT_UNDER_TEST = ConstantStreamGenerator
    FRAGMENT_ARGUMENTS  = {'constant_data': b"HELLO, WORLD", 'domain': "usb", 'max_length_width': 16}

    @usb_domain_test_case
    def test_basic_transmission(self):
        dut = self.dut

        # Establish a very high max length; so it doesn't apply.
        yield dut.max_length.eq(1000)

        # We shouldn't see a transmission before we request a start.
        yield from self.advance_cycles(10)
        self.assertEqual((yield dut.stream.valid), 0)
        self.assertEqual((yield dut.stream.p.first), 0)
        self.assertEqual((yield dut.stream.p.last),  0)

        # Once we pulse start, we should see the transmission start,
        # and we should see our first byte of data.
        yield from self.pulse(dut.start)
        self.assertEqual((yield dut.stream.valid),   1)
        self.assertEqual((yield dut.stream.p.data), ord('H'))
        self.assertEqual((yield dut.stream.p.first),   1)

        # That data should remain there until we accept it.
        yield from self.advance_cycles(10)
        self.assertEqual((yield dut.stream.valid),   1)
        self.assertEqual((yield dut.stream.p.data), ord('H'))

        # Once we indicate that we're accepting data...
        yield dut.stream.ready.eq(1)
        yield

        # ... we should start seeing the remainder of our transmission.
        for i in 'ELLO':
            yield
            self.assertEqual((yield dut.stream.p.data), ord(i))
            self.assertEqual((yield dut.stream.p.first),   0)


        # If we drop the 'accepted', we should still see the next byte...
        yield dut.stream.ready.eq(0)
        yield
        self.assertEqual((yield dut.stream.p.data), ord(','))

        # ... but that byte shouldn't be accepted, so we should remain there.
        yield
        self.assertEqual((yield dut.stream.p.data), ord(','))

        # If we start accepting data again...
        yield dut.stream.ready.eq(1)
        yield

        # ... we should see the remainder of the stream.
        for i in ' WORLD':
            yield
            self.assertEqual((yield dut.stream.p.data), ord(i))


        # On the last byte of data, we should see last = 1.
        self.assertEqual((yield dut.stream.p.last),   1)

        # After the last datum, we should see valid drop to '0'.
        yield
        self.assertEqual((yield dut.stream.valid), 0)

    @usb_domain_test_case
    def test_basic_start_position(self):
        dut = self.dut

        # Start at position 2
        yield dut.start_position.eq(2)

        # Establish a very high max length; so it doesn't apply.
        yield dut.max_length.eq(1000)

        # We shouldn't see a transmission before we request a start.
        yield from self.advance_cycles(10)
        self.assertEqual((yield dut.stream.valid), 0)
        self.assertEqual((yield dut.stream.p.first), 0)
        self.assertEqual((yield dut.stream.p.last),  0)

        # Once we pulse start, we should see the transmission start,
        # and we should see our first byte of data.
        yield from self.pulse(dut.start)
        self.assertEqual((yield dut.stream.valid),   1)
        self.assertEqual((yield dut.stream.p.data), ord('L'))
        self.assertEqual((yield dut.stream.p.first),   1)

        # That data should remain there until we accept it.
        yield from self.advance_cycles(10)
        self.assertEqual((yield dut.stream.valid),   1)
        self.assertEqual((yield dut.stream.p.data), ord('L'))

        # Once we indicate that we're accepting data...
        yield dut.stream.ready.eq(1)
        yield

        # ... we should start seeing the remainder of our transmission.
        for i in 'LO':
            yield
            self.assertEqual((yield dut.stream.p.data), ord(i))
            self.assertEqual((yield dut.stream.p.first),   0)


        # If we drop the 'accepted', we should still see the next byte...
        yield dut.stream.ready.eq(0)
        yield
        self.assertEqual((yield dut.stream.p.data), ord(','))

        # ... but that byte shouldn't be accepted, so we should remain there.
        yield
        self.assertEqual((yield dut.stream.p.data), ord(','))

        # If we start accepting data again...
        yield dut.stream.ready.eq(1)
        yield

        # ... we should see the remainder of the stream.
        for i in ' WORLD':
            yield
            self.assertEqual((yield dut.stream.p.data), ord(i))


        # On the last byte of data, we should see last = 1.
        self.assertEqual((yield dut.stream.p.last),   1)

        # After the last datum, we should see valid drop to '0'.
        yield
        self.assertEqual((yield dut.stream.valid), 0)

    @usb_domain_test_case
    def test_max_length(self):
        dut = self.dut

        yield dut.stream.ready.eq(1)
        yield dut.max_length.eq(6)

        # Once we pulse start, we should see the transmission start,
        yield from self.pulse(dut.start)

        # ... we should start seeing the remainder of our transmission.
        for i in 'HELLO':
            self.assertEqual((yield dut.stream.p.data), ord(i))
            yield


        # On the last byte of data, we should see last = 1.
        self.assertEqual((yield dut.stream.p.last),   1)

        # After the last datum, we should see valid drop to '0'.
        yield
        self.assertEqual((yield dut.stream.valid), 0)



class ConstantStreamGeneratorWideTest(LunaSSGatewareTestCase):
    FRAGMENT_UNDER_TEST = ConstantStreamGenerator
    FRAGMENT_ARGUMENTS  = dict(
        domain           = "ss",
        constant_data    = b"HELLO WORLD",
        data_width       = 32,
        mask             = 4,
        max_length_width = 16
    )


    @ss_domain_test_case
    def test_basic_transmission(self):
        dut = self.dut

        # Establish a very high max length; so it doesn't apply.
        yield dut.max_length.eq(1000)

        # We shouldn't see a transmission before we request a start.
        yield from self.advance_cycles(10)
        self.assertEqual((yield dut.stream.p.mask), 0)
        self.assertEqual((yield dut.stream.p.first), 0)
        self.assertEqual((yield dut.stream.p.last),  0)

        # Once we pulse start, we should see the transmission start,
        # and we should see our first byte of data.
        yield from self.pulse(dut.start)
        self.assertEqual((yield dut.stream.p.mask),   0b1111)
        self.assertEqual((yield dut.stream.p.data), int.from_bytes(b"HELL", byteorder="little"))
        self.assertEqual((yield dut.stream.p.first),   1)

        # That data should remain there until we accept it.
        yield from self.advance_cycles(10)
        self.assertEqual((yield dut.stream.p.mask),   0b1111)
        self.assertEqual((yield dut.stream.p.data), int.from_bytes(b"HELL", byteorder="little"))

        # Once we indicate that we're accepting data...
        yield dut.stream.ready.eq(1)
        yield

        # ... we should start seeing the remainder of our transmission.
        yield
        self.assertEqual((yield dut.stream.p.mask),   0b1111)
        self.assertEqual((yield dut.stream.p.data), int.from_bytes(b"O WO", byteorder="little"))
        self.assertEqual((yield dut.stream.p.first),   0)


        yield
        self.assertEqual((yield dut.stream.p.mask),   0b111)
        self.assertEqual((yield dut.stream.p.data), int.from_bytes(b"RLD", byteorder="little"))
        self.assertEqual((yield dut.stream.p.first),   0)


        # On the last byte of data, we should see last = 1.
        self.assertEqual((yield dut.stream.p.last),   1)

        # After the last datum, we should see valid drop to '0'.
        yield
        self.assertEqual((yield dut.stream.p.mask), 0)


    @ss_domain_test_case
    def test_max_length_transmission(self):
        dut = self.dut

        # Apply a maximum length of six bytes.
        yield dut.max_length.eq(6)
        yield dut.stream.ready.eq(1)

        # Once we pulse start, we should see the transmission start,
        # and we should see our first byte of data.
        yield from self.pulse(dut.start)
        self.assertEqual((yield dut.stream.p.mask),   0b1111)
        self.assertEqual((yield dut.stream.p.data), int.from_bytes(b"HELL", byteorder="little"))
        self.assertEqual((yield dut.stream.p.first),   1)

        # We should then see only two bytes of our remainder.
        yield
        self.assertEqual((yield dut.stream.p.mask),   0b0011)
        self.assertEqual((yield dut.stream.p.data), int.from_bytes(b"O WO", byteorder="little"))
        self.assertEqual((yield dut.stream.p.first),   0)
        self.assertEqual((yield dut.stream.p.last),    1)


    @ss_domain_test_case
    def test_very_short_max_length(self):
        dut = self.dut

        # Apply a maximum length of six bytes.
        yield dut.max_length.eq(2)

        # Once we pulse start, we should see the transmission start,
        # and we should see our first word of data.
        yield from self.pulse(dut.start)
        self.assertEqual((yield dut.stream.p.mask),   0b0011)
        self.assertEqual((yield dut.stream.p.data), int.from_bytes(b"HELL", byteorder="little"))
        self.assertEqual((yield dut.stream.p.first),   1)
        self.assertEqual((yield dut.stream.p.last),    1)

        # Our data should remain there until it's accepted.
        yield dut.stream.ready.eq(1)
        yield
        self.assertEqual((yield dut.stream.p.mask),   0b0011)
        self.assertEqual((yield dut.stream.p.data), int.from_bytes(b"HELL", byteorder="little"))
        self.assertEqual((yield dut.stream.p.first),   1)
        self.assertEqual((yield dut.stream.p.last),    1)

        # After acceptance, valid should drop back to false.
        yield
        self.assertEqual((yield dut.stream.p.mask),   0b0000)



class ConstantStreamGeneratorUnlimitedTest(unittest.TestCase):
    """ Without ``max_length_width``, each transfer sends all of the data (from ``start_position``). """

    def transfers(self, dut, *, start_positions):
        """ Runs a transfer from each start position, taking every other beat; returns, for each,
        the beats as (data, first, last, mask) (mask None if the stream has none). """
        results = []

        async def testbench(ctx):
            for start_position in start_positions:
                ctx.set(dut.start_position, start_position)
                ctx.set(dut.start, 1)
                await ctx.tick()
                ctx.set(dut.start, 0)
                beats = []
                for cycle in range(100):
                    ready = cycle % 2
                    ctx.set(dut.stream.ready, ready)
                    taken_last = False
                    if ctx.get(dut.stream.valid) and ready:
                        p = dut.stream.p
                        mask = ctx.get(p.mask) if hasattr(p, "mask") else None
                        beats.append((ctx.get(p.data), ctx.get(p.first), ctx.get(p.last), mask))
                        taken_last = ctx.get(p.last)
                    await ctx.tick()
                    if taken_last:
                        break
                else:
                    raise AssertionError("the transfer never ended")
                ctx.set(dut.stream.ready, 0)
                await ctx.tick().repeat(3)
                self.assertEqual(ctx.get(dut.stream.valid), 0)
                results.append(beats)

        sim = Simulator(dut)
        sim.add_clock(1e-6)
        sim.add_testbench(testbench)
        sim.run()
        return results

    def test_bytes(self):
        data = b"HELLO, WORLD"
        dut  = ConstantStreamGenerator(data)
        for beats, start in zip(self.transfers(dut, start_positions=(0, 0, 7)), (0, 0, 7)):
            sent = data[start:]
            self.assertEqual(beats, [(byte, int(i == 0), int(i == len(sent) - 1), None)
                                     for i, byte in enumerate(sent)])

    def test_words(self):
        dut = ConstantStreamGenerator(b"HELLO WORLD", data_width=32, mask=4)
        expected = [
            (int.from_bytes(b"HELL", "little"), 1, 0, 0b1111),
            (int.from_bytes(b"O WO", "little"), 0, 0, 0b1111),
            (int.from_bytes(b"RLD",  "little"), 0, 1, 0b0111),
        ]
        self.assertEqual(self.transfers(dut, start_positions=(0, 0)), [expected, expected])
