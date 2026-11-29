#
# This file is part of LUNA.
#
# SPDX-License-Identifier: BSD-3-Clause

""" USB 2.0 IN stream endpoints with `end` beats: the packets each transfer is sent in. """

import random
import unittest
from collections import namedtuple

from amaranth     import *
from amaranth.sim import Simulator

from amaranth.lib.wiring import connect

from luna.gateware.stream.future             import EndOnIdle
from luna.gateware.usb.usb2.endpoints.stream import USBStreamInEndpoint, USBMultibyteStreamInEndpoint

EP  = 1
MPS = 8

Beat = namedtuple("Beat", "data last end", defaults=(0, 0, 0))


def data(*values, last=False):
    """ Data beats; `last` on the final one. """
    return [Beat(v, int(last and i == len(values) - 1)) for i, v in enumerate(values)]

END = [Beat(end=1)]


def expected_packets(beats, mps=MPS, byte_width=1):
    """ The packets (lists of bytes; [] is a ZLP) a transfer stream of `beats` is sent in. """
    packets, current = [], []
    for beat in beats:
        if beat.end:
            packets.append(current)
            current = []
            continue
        for i in range(byte_width):
            current.append((beat.data >> (8 * i)) & 0xFF)
            last = beat.last and i == byte_width - 1
            if len(current) == mps:
                packets.append(current)
                current = []
                if last:
                    packets.append([])
            elif last:
                packets.append(current)
                current = []
    assert not current, "test stream leaves a partial packet unsent"
    return packets


def run(endpoint, beats, *, poll_every=20, gaps=0, seed=1, cycles=3000):
    """ Feeds `beats` into the endpoint's (Amaranth) stream, `gaps` idle cycles at most between them
    (and an int in `beats` is that many idle cycles); a host polls with an IN token every
    `poll_every` cycles, and ACKs each packet. Returns the packets sent; fails if the endpoint
    doesn't take every beat within `cycles`. """
    iface  = endpoint.interface
    sink   = endpoint.stream
    rng    = random.Random(seed)
    result = []
    taken  = []

    async def producer(ctx):
        budget = cycles
        for beat in beats:
            if isinstance(beat, int):
                for _ in range(beat):
                    await ctx.tick("usb")
                budget -= beat
                continue
            for _ in range(rng.randint(0, gaps)):
                await ctx.tick("usb")
                budget -= 1
            ctx.set(sink.valid, 1)
            ctx.set(sink.p.data, beat.data)
            ctx.set(sink.p.last, beat.last)
            ctx.set(sink.p.end, beat.end)
            while budget > 0:
                ready = ctx.get(sink.ready)
                await ctx.tick("usb")
                budget -= 1
                if ready:
                    taken.append(beat)
                    break
            ctx.set(sink.valid, 0)
            if budget <= 0:
                return

    async def host(ctx):
        ctx.set(iface.tokenizer.endpoint, EP)
        ctx.set(iface.tokenizer.is_in, 1)
        ctx.set(iface.tx.ready, 1)
        packet, ack_in = None, 0
        for cycle in range(cycles):
            poll = (cycle % poll_every == 0) and packet is None and not ack_in
            ctx.set(iface.tokenizer.ready_for_response, poll)
            ctx.set(iface.handshakes_in.ack, ack_in == 1)
            ack_in = max(0, ack_in - 1)
            if ctx.get(iface.tx.valid):
                if packet is None and ctx.get(iface.tx.first):
                    packet = []
                if packet is None:                      # a ZLP: valid and last, no data
                    assert ctx.get(iface.tx.last)
                    result.append([])
                    ack_in = 3
                else:
                    packet.append(ctx.get(iface.tx.payload))
                    if ctx.get(iface.tx.last):
                        result.append(packet)
                        packet, ack_in = None, 3
            await ctx.tick("usb")

    m = Module()
    m.domains.usb = ClockDomain()
    m.submodules.endpoint = endpoint
    sim = Simulator(m)
    sim.add_clock(1 / 60e6, domain="usb")
    sim.add_testbench(producer)
    sim.add_testbench(host)
    sim.run()
    count = sum(1 for beat in beats if not isinstance(beat, int))
    assert len(taken) == count, f"the endpoint took {len(taken)} of {count} beats"
    return result


STREAMS = {
    "short":             data(1, 2, 3) + END,
    "full":              data(*range(8)) + END,
    "alone":             END,
    "two full":          data(*range(16)) + END,
    "last then end":     data(*range(8), last=True) + END,       # a ZLP, then an empty transfer
    "mixed":             data(1, 2, 3) + END + data(*range(10)) + END + END + data(7, last=True),
}


class _EndOnIdleEndpoint(Elaboratable):
    """ An EndOnIdle in front of a USBStreamInEndpoint with `end`: its `stream` is the EndOnIdle's. """
    def __init__(self):
        self.end_on_idle = EndOnIdle(domain="usb")
        self.endpoint    = USBStreamInEndpoint(endpoint_number=EP, max_packet_size=MPS, stream_api="amaranth",
                                               end=True)
        self.stream, self.interface = self.end_on_idle.sink, self.endpoint.interface

    def elaborate(self, platform):
        m = Module()
        m.submodules.end_on_idle, m.submodules.endpoint = self.end_on_idle, self.endpoint
        connect(m, self.end_on_idle.source, self.endpoint.stream)
        return m


class USBStreamInEndpointEndTest(unittest.TestCase):

    def check(self, make_endpoint, byte_width=1):
        for name, beats in STREAMS.items():
            if byte_width > 1:     # words of distinct bytes
                beats = [b._replace(data=b.data | ((b.data + 0x80) << 8)) for b in beats]
            for poll_every, gaps in ((5, 0), (40, 0), (25, 7), (200, 3)):
                with self.subTest(stream=name, poll_every=poll_every, gaps=gaps):
                    packets = run(make_endpoint(), beats, poll_every=poll_every, gaps=gaps,
                                  cycles=6000 if poll_every == 200 else 3000)
                    self.assertEqual(packets, expected_packets(beats, byte_width=byte_width))

    def test_stream_in_endpoint(self):
        self.check(lambda: USBStreamInEndpoint(endpoint_number=EP, max_packet_size=MPS,
                                               stream_api="amaranth", end=True))

    def test_multibyte_stream_in_endpoint(self):
        self.check(lambda: USBMultibyteStreamInEndpoint(byte_width=2, endpoint_number=EP, max_packet_size=MPS,
                                                        stream_api="amaranth", end=True), byte_width=2)

    def test_end_on_idle(self):
        # Bursts without `last`, as from a serial port: each reaches the host when it pauses, in
        # a short packet, or in full packets and a ZLP.
        bursts = [3, MPS, 10, 2 * MPS, 1]
        beats, packets, value = [], [], 0
        for length in bursts:
            beats += data(*range(value, value + length)) + [60]
            burst = list(range(value, value + length))
            packets += [burst[i:i + MPS] for i in range(0, length, MPS)]
            if length % MPS == 0:
                packets.append([])
            value += length
        for poll_every in (5, 40):
            with self.subTest(poll_every=poll_every):
                self.assertEqual(run(_EndOnIdleEndpoint(), beats, poll_every=poll_every), packets)

    def test_end_needs_amaranth_streams(self):
        with self.assertRaises(ValueError):
            USBStreamInEndpoint(endpoint_number=EP, max_packet_size=MPS, end=True)
        with self.assertRaises(ValueError):
            USBMultibyteStreamInEndpoint(byte_width=2, endpoint_number=EP, max_packet_size=MPS, end=True)


if __name__ == "__main__":
    unittest.main()
