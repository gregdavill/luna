#
# This file is part of LUNA.
#
# SPDX-License-Identifier: BSD-3-Clause
""" Data packet transmit path: DataPacketTransmitter -> RawPacketTransmitter -> DataPacketReceiver.

A source like the stream endpoints (a packet starts when the transmitter is idle, sometimes later;
its words follow back to back) sends packets of mixed lengths, including ZLPs and short packets;
each must come out of the receiver with a good CRC, its header fields, and its data.
"""

import random
import unittest

from amaranth import *
from amaranth.sim import Simulator

from usb_protocol.types import USBDirection

from luna.gateware.usb.usb3.link.data        import DataPacketTransmitter, DataPacketReceiver
from luna.gateware.stream                     import stream_eq
from luna.gateware.usb.usb3.link.transmitter import RawPacketTransmitter


class _Bench(Elaboratable):
    def __init__(self):
        self.dtx = DataPacketTransmitter()
        self.ptx = RawPacketTransmitter()
        self.rx  = DataPacketReceiver()

    def elaborate(self, platform):
        m = Module()
        m.submodules.dtx, m.submodules.ptx, m.submodules.rx = self.dtx, self.ptx, self.rx
        dtx, ptx, rx = self.dtx, self.ptx, self.rx

        # A one-entry header queue between the data transmitter and the raw packet transmitter
        # (the link layer's PacketTransmitter, reduced): accept a header, send it, repeat.
        pending = Signal()
        header  = Signal.like(ptx.header)
        m.d.comb += [
            dtx.header_source.ready  .eq(~pending),
            ptx.header               .eq(header),
            ptx.generate             .eq(pending),
            *stream_eq(ptx.data_sink, dtx.data_source),
            rx.sink                  .stream_eq(ptx.source, omit={'ready'}),
            ptx.source.ready         .eq(1),           # (the physical layer always takes words)
        ]
        with m.If(dtx.header_source.valid & ~pending):
            m.d.ss += [header.eq(dtx.header_source.header), pending.eq(1)]
        with m.If(ptx.done):
            m.d.ss += pending.eq(0)
        return m


def run(lengths, *, stall=0.0, seed=1, cycles=30000):
    bench = _Bench()
    rng = random.Random(seed)
    received = []

    async def tb(ctx):
        dtx, rx = bench.dtx, bench.rx
        packet, word, current, rx_words = 0, 0, None, []
        for cycle in range(cycles):
            # Source.
            if current is None and packet < len(lengths) and ctx.get(dtx.idle) and rng.random() >= stall:
                current, word = lengths[packet], 0
                ctx.set(dtx.sequence_number, packet % 32)
                ctx.set(dtx.endpoint_number, 1)
                ctx.set(dtx.data_length, current)
                ctx.set(dtx.direction, USBDirection.IN)
            words = (current + 3) // 4 if current is not None else 0
            sending = current is not None and word < words
            zlp = current == 0
            ctx.set(dtx.send_zlp, int(zlp))
            ctx.set(dtx.data_sink.valid, 0); ctx.set(dtx.data_sink.p.mask, 0)
            if sending:
                remaining = current - 4 * word
                ctx.set(dtx.data_sink.valid, 1)
                ctx.set(dtx.data_sink.p.mask, 0b1111 if remaining >= 4 else (1 << remaining) - 1)
                ctx.set(dtx.data_sink.p.data, (packet << 16) | word)
                ctx.set(dtx.data_sink.p.first, word == 0)
                ctx.set(dtx.data_sink.p.last, word == words - 1)
            accepted = sending and ctx.get(dtx.data_sink.ready)
            zlp_taken = zlp and ctx.get(dtx.idle) == 0

            # Receiver.
            valid = ctx.get(rx.source.p.mask)
            if valid:
                rx_words.append((ctx.get(rx.source.p.data), valid))
            if ctx.get(rx.packet_good) or ctx.get(rx.packet_bad):
                received.append((ctx.get(rx.packet_good), ctx.get(rx.header.data_sequence),
                                 ctx.get(rx.header.data_length), rx_words))
                rx_words = []

            await ctx.tick("ss")
            if accepted:
                word += 1
                if word == words:
                    current, packet = None, packet + 1
            elif zlp and zlp_taken:
                current, packet = None, packet + 1

    m = Module()
    m.domains.ss = ClockDomain()
    m.submodules.bench = bench
    sim = Simulator(m)
    sim.add_clock(8e-9, domain="ss")
    sim.add_testbench(tb)
    sim.run()
    return received


def expected(packet, length):
    words = []
    for word in range((length + 3) // 4):
        remaining = length - 4 * word
        valid = 0b1111 if remaining >= 4 else (1 << remaining) - 1
        mask = sum(0xFF << (8 * i) for i in range(4) if (valid >> i) & 1)
        words.append((((packet << 16) | word) & mask, valid))
    return words


class DataTransmitChainTest(unittest.TestCase):

    def check(self, lengths, **kwargs):
        received = run(lengths, **kwargs)
        self.assertEqual(len(received), len(lengths), received[:3])
        for packet, (good, seq, length, words) in enumerate(received):
            self.assertTrue(good, f"packet {packet}: bad CRC")
            self.assertEqual((seq, length), (packet % 32, lengths[packet]))
            masked = [(w & sum(0xFF << (8 * i) for i in range(4) if (v >> i) & 1), v) for w, v in words]
            self.assertEqual(masked, expected(packet, lengths[packet]), f"packet {packet}: data")

    def test_back_to_back(self):
        self.check([1024] * 6 + [100, 1024, 4, 1, 2, 3, 1024])

    def test_source_delays_between_packets(self):
        # (A source must not stall within a packet: a DPP can't be paused on the link.)
        self.check([1024, 37, 1024, 512, 8, 1024], stall=0.3)

    def test_zlp_between_packets(self):
        self.check([1024, 0, 1024, 0, 0, 16])


if __name__ == "__main__":
    unittest.main()
