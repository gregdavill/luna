#
# This file is part of LUNA.
#
# SPDX-License-Identifier: BSD-3-Clause
""" SKP scheduling under back-to-back traffic: the link layer's transmit arbiter feeding the CTC
SKP inserter, as wired in USB3LinkLayer / USB3PhysicalLayer (pause on skip_pending).

[USB3.2r1: 6.4.3.1]: SKP ordered sets are due after each packet (at most four buffered), and never
inside a packet.
"""

import unittest

from amaranth import *
from amaranth.lib import stream
from amaranth.sim import Simulator

from luna.gateware.usb.stream                import SuperSpeedStreamArbiter, USBRawSuperSpeedPayload
from luna.gateware.stream                    import stream_eq
from luna.gateware.usb.usb3.physical.ctc     import CTCSkipInserter
from luna.gateware.usb.usb3.physical.coding  import SKP, IDL

SKP_WORD = SKP.value * 0x01010101
IDL_WORD = IDL.value


class _Bench(Elaboratable):
    def __init__(self, pause):
        self.pause    = pause
        raw = stream.Signature(USBRawSuperSpeedPayload())
        self.packets  = raw.create()  # data packets (DPH + DPP)
        self.commands = raw.create()  # link commands (higher priority)
        self.output   = raw.create()
        self.pending  = Signal(range(16))

    def elaborate(self, platform):
        m = Module()
        m.submodules.arbiter = arbiter = SuperSpeedStreamArbiter()
        m.submodules.ctc     = ctc     = CTCSkipInserter()
        arbiter.add_stream(self.commands)
        arbiter.add_stream(self.packets)
        with m.If(arbiter.idle):
            m.d.comb += [
                ctc.sink.valid.eq(1), ctc.sink.p.data.eq(IDL_WORD), ctc.sink.p.ctrl.eq(IDL.ctrl),
                ctc.can_send_skip.eq(1),
            ]
        with m.Else():
            # As USB3PhysicalLayer: every word is sent (a stream-switch cycle sends the sources'
            # idle-default data: logical idle).
            m.d.comb += [ctc.sink.payload.eq(arbiter.source.payload), arbiter.source.ready.eq(ctc.sink.ready), ctc.sink.valid.eq(1)]
        m.d.comb += [
            ctc.sink.ready      .eq(1),
            arbiter.source.ready.eq(1),
            *stream_eq(self.output, ctc.source),
            ctc.source.ready    .eq(1),
        ]
        if self.pause:
            m.d.comb += arbiter.pause.eq(ctc.skip_pending)
        return m


def simulate(pause, cycles=40000, packet_words=266, command_every=97):
    """ Packets of `packet_words` words (1-cycle gap between them), link commands (2 words) every
    `command_every` cycles. Returns the output words. """
    dut = _Bench(pause)
    out = []

    async def tb(ctx):
        packet_pos, command_pos, gap = 0, None, 0
        for cycle in range(cycles):
            # Packet source: words tagged 0x1_pppp_www (packet index, word index); valid held until
            # accepted, no gap inside a packet.
            # (Sources drive zero, i.e. logical idle, when not valid: as LUNA's do.)
            ctx.set(dut.packets.valid, gap == 0)
            ctx.set(dut.packets.p.data, (0x10000000 | packet_pos) if gap == 0 else 0)
            ctx.set(dut.packets.p.ctrl, 0)
            # Link command source: 2 words, 0x2_xxx.
            if command_pos is None and cycle % command_every == 0:
                command_pos = 0
            ctx.set(dut.commands.valid, command_pos is not None)
            ctx.set(dut.commands.p.data, (0x20000000 | command_pos) if command_pos is not None else 0)
            ctx.set(dut.commands.p.ctrl, 0)
            packets_ready  = ctx.get(dut.packets.ready)
            commands_ready = ctx.get(dut.commands.ready)
            out.append(ctx.get(dut.output.p.data))
            await ctx.tick("ss")
            if gap:
                gap -= 1
            elif packets_ready:
                packet_pos += 1
                if packet_pos % packet_words == 0:
                    gap = 1
            if command_pos is not None and commands_ready:
                command_pos = None if command_pos == 1 else command_pos + 1

    m = Module()
    m.domains.ss = ClockDomain()
    m.submodules.dut = dut
    sim = Simulator(m)
    sim.add_clock(8e-9, domain="ss")
    sim.add_testbench(tb)
    sim.run()
    return out


def check(out, packet_words):
    """ Returns (SKP words, words owed by the 354-byte rule at the worst point, SKP inside a packet). """
    skp_words, sent_bytes, worst_owed, inside = 0, 0, 0, False
    previous_packet_word = None
    for word in out:
        if word == SKP_WORD:
            skp_words += 1
            # Inside a packet: between two consecutive words of the same packet.
            if previous_packet_word is not None and (previous_packet_word + 1) % packet_words != 0:
                inside = True
            continue
        sent_bytes += 4
        if word >> 28 == 1:
            previous_packet_word = word & 0xFFFFFFF
        owed = sent_bytes // 354 - 2 * skp_words       # SKP ordered sets owed (2 per SKP word)
        worst_owed = max(worst_owed, owed)
    return skp_words, sent_bytes, worst_owed, inside


class SKPSchedulingTest(unittest.TestCase):

    def test_back_to_back_packets_get_their_skps(self):
        out = simulate(pause=True)
        skp_words, sent, worst_owed, inside = check(out, 266)
        self.assertFalse(inside, "SKP inserted inside a packet")
        # Average rate kept: within the 4 ordered sets a transmitter may buffer (+1 in flight).
        self.assertLessEqual(worst_owed, 5)
        self.assertGreaterEqual(2 * skp_words, sent // 354 - 5)

    def test_without_pause_skps_are_starved(self):
        # Negative control: without the pause, SKPs fall behind without bound.
        out = simulate(pause=False)
        skp_words, sent, worst_owed, inside = check(out, 266)
        self.assertFalse(inside)
        self.assertGreater(worst_owed, 8)


if __name__ == "__main__":
    unittest.main()
