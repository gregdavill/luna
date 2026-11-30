#
# This file is part of LUNA.
#
# SPDX-License-Identifier: BSD-3-Clause
""" StreamArbiter `hold`: as USB3LinkLayer uses it. Link commands (2 words each, `valid` dropping
between commands, as LinkCommandGenerator does) must all go out before the next packet starts,
even though the packet stream is valid in the gaps between commands. Bursts are never split. """

import unittest

from amaranth import *
from amaranth.lib import stream
from amaranth.sim import Simulator

from luna.gateware.usb.stream import SuperSpeedStreamArbiter, USBRawSuperSpeedPayload


class _Bench(Elaboratable):
    def __init__(self, use_hold):
        self.use_hold = use_hold
        self.commands = stream.Signature(USBRawSuperSpeedPayload()).create()
        self.packets  = stream.Signature(USBRawSuperSpeedPayload()).create()
        self.pending  = Signal()
        self.arbiter  = SuperSpeedStreamArbiter()

    def elaborate(self, platform):
        m = Module()
        m.submodules.arbiter = self.arbiter
        self.arbiter.add_stream(self.commands)
        self.arbiter.add_stream(self.packets, hold=self.pending if self.use_hold else None)
        m.d.comb += self.arbiter.source.ready.eq(1)
        return m


def simulate(use_hold, packets=12, packet_words=266, commands_per_packet=2):
    """ The packet source is always ready with another packet; each packet that starts triggers
    `commands_per_packet` link commands (like a host ACK TP needing LGOOD + LCRD). Returns the
    output trace (kind, index) of accepted words. """
    dut = _Bench(use_hold)
    trace = []

    async def tb(ctx):
        packet, word = 0, 0
        commands_owed, command_word, command_gap = 0, 0, 0
        for cycle in range(packets * (packet_words + 20)):
            # Command source: 2 words per command, then 1 idle cycle (as LinkCommandGenerator).
            command_valid = commands_owed > 0 and command_gap == 0
            ctx.set(dut.commands.valid, command_valid)
            ctx.set(dut.commands.p.data, (0x20000000 | command_word) if command_valid else 0)
            ctx.set(dut.pending, commands_owed > 0)
            # Packet source: always valid; no gap inside a packet, 1-cycle gap between packets.
            packet_valid = packet < packets and word >= 0
            ctx.set(dut.packets.valid, packet_valid)
            ctx.set(dut.packets.p.data, (0x10000000 | word) if packet_valid else 0)
            commands_ready = ctx.get(dut.commands.ready)
            packets_ready  = ctx.get(dut.packets.ready)
            # The output is transmitted even when not valid (USB3 link layer): it must then be idle
            # (all-zero), never a held stream's word.
            if not ctx.get(dut.arbiter.source.valid) and ctx.get(dut.arbiter.source.p.data):
                trace.append(("leak", ctx.get(dut.arbiter.source.p.data)))
            await ctx.tick("ss")
            if command_gap:
                command_gap -= 1
            elif command_valid and commands_ready:
                trace.append(("cmd", commands_owed))
                command_word += 1
                if command_word == 2:
                    command_word, command_gap = 0, 1
                    commands_owed -= 1
            if packet_valid and packets_ready:
                if word == 0:
                    commands_owed += commands_per_packet   # e.g. the host ACKs the previous packet
                trace.append(("pkt", packet))
                word += 1
                if word == packet_words:
                    packet, word = packet + 1, -1           # 1-cycle gap
            elif word < 0:
                word = 0

    m = Module()
    m.domains.ss = ClockDomain()
    m.submodules.dut = dut
    sim = Simulator(m)
    sim.add_clock(8e-9, domain="ss")
    sim.add_testbench(tb)
    sim.run()
    return trace


def commands_between_packets(trace):
    """ Number of command words sent in each gap between consecutive packets; and whether any
    packet was split. """
    gaps, current, last_packet, split = [], 0, None, False
    for kind, index in trace:
        if kind == "leak":
            continue
        if kind == "cmd":
            current += 1
        else:
            if last_packet is not None and index == last_packet and current:
                split = True
            if last_packet is not None and index != last_packet:
                gaps.append(current)
                current = 0
            last_packet = index
    return gaps, split


class StreamArbiterHoldTest(unittest.TestCase):

    def test_hold_sends_all_pending_commands_first(self):
        trace = simulate(use_hold=True)
        leaks = [data for kind, data in trace if kind == "leak"]
        self.assertEqual(leaks, [], "a held stream's data was output while not valid")
        gaps, split = commands_between_packets(trace)
        self.assertFalse(split, "a packet was interrupted")
        # Each packet triggered 2 commands (4 words); all of them go out in the next gap.
        self.assertTrue(all(g == 4 for g in gaps[1:]), gaps)

    def test_without_hold_commands_fall_behind(self):
        # Negative control: one command per gap; the backlog grows.
        gaps, split = commands_between_packets(simulate(use_hold=False))
        self.assertFalse(split)
        self.assertTrue(all(g <= 2 for g in gaps[1:]), gaps)


if __name__ == "__main__":
    unittest.main()
