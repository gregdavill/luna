#
# This file is part of LUNA.
#
# SPDX-License-Identifier: BSD-3-Clause
""" SuperSpeedEndpointMultiplexer arbitration between endpoints, for the real TP generator and
data packet transmitter. """

import unittest

from amaranth import *
from amaranth.lib.wiring import connect, flipped
from amaranth.sim import Simulator
from usb_protocol.types import USBDirection

from luna.gateware.usb.usb3.protocol.endpoint     import SuperSpeedEndpointMultiplexer, SuperSpeedEndpointInterface
from luna.gateware.usb.usb3.protocol.transaction  import TransactionPacketGenerator, NRDYHeaderPacket
from luna.gateware.usb.usb3.link.data             import DataPacketTransmitter, DataHeaderPacket
from luna.gateware.usb.usb3.endpoints.stream      import SuperSpeedStreamInEndpoint
from luna.gateware.usb.usb3.endpoints.isochronous import SuperSpeedIsochronousStreamInEndpoint
from luna.gateware.stream import stream_eq

MPS = 64
CONTROL_EP, BULK_EP, ISO_EP = 0, 1, 3
# Each source's words carry its endpoint number in the top nibble.
BASE = {endpoint: endpoint << 28 for endpoint in (CONTROL_EP, BULK_EP, ISO_EP)}


class HandshakeTop(Elaboratable):
    """ Two endpoint interfaces sharing a TP generator. """
    def elaborate(self, platform):
        m = Module()
        m.submodules.mux = mux = SuperSpeedEndpointMultiplexer()
        self.endpoints = [SuperSpeedEndpointInterface() for _ in range(2)]
        for interface in self.endpoints:
            mux.add_interface(interface)
        m.submodules.generator = self.generator = generator = TransactionPacketGenerator()
        connect(m, generator.interface, mux.shared.handshakes_out)
        self.tp = NRDYHeaderPacket()
        m.d.comb += self.tp.eq(generator.header_source.payload.as_value())
        return m


class TransmitTop(Elaboratable):
    """ Isochronous and bulk IN endpoints, and an interface sending a packet as the control
    endpoint's data stage does (without `tx_request`), sharing the data packet transmitter. """
    def __init__(self, iso_first):
        self.iso_first = iso_first
        self.control   = SuperSpeedEndpointInterface()

    def elaborate(self, platform):
        m = Module()
        m.submodules.mux = self.mux = mux = SuperSpeedEndpointMultiplexer()
        m.submodules.iso = self.iso = iso = SuperSpeedIsochronousStreamInEndpoint(
            endpoint_number=ISO_EP, max_packet_size=MPS, packets_per_interval=2)
        m.submodules.bulk = self.bulk = bulk = SuperSpeedStreamInEndpoint(
            endpoint_number=BULK_EP, max_packet_size=MPS)
        mux.add_interface(self.control)
        for endpoint in ((iso, bulk) if self.iso_first else (bulk, iso)):
            mux.add_interface(endpoint.interface)

        m.submodules.transmitter = self.transmitter = transmitter = DataPacketTransmitter()
        shared = mux.shared
        m.d.comb += [
            *stream_eq(transmitter.data_sink, shared.tx),
            transmitter.send_zlp             .eq(shared.tx_zlp),
            transmitter.sequence_number      .eq(shared.tx_sequence_number),
            transmitter.endpoint_number      .eq(shared.tx_endpoint_number),
            transmitter.data_length          .eq(shared.tx_length),
            transmitter.direction            .eq(shared.tx_direction),
            transmitter.end_of_burst         .eq(shared.tx_end_of_burst),
            shared.tx_idle                   .eq(transmitter.idle),
            transmitter.header_source.ready  .eq(1),
            transmitter.data_source.ready    .eq(1),
        ]
        self.header = DataHeaderPacket()
        m.d.comb += self.header.eq(transmitter.header_source.payload.as_value())

        for endpoint, number in ((iso, ISO_EP), (bulk, BULK_EP)):
            counter = Signal(32, init=BASE[number])
            m.d.comb += [endpoint.stream.p.data.eq(counter), endpoint.stream.valid.eq(1),
                         endpoint.stream.p.mask.eq(0b1111)]
            with m.If(endpoint.stream.ready):
                m.d.ss += counter.eq(counter + 1)
        m.d.comb += [
            self.control.tx_endpoint_number  .eq(CONTROL_EP),
            self.control.tx_length           .eq(8),
        ]
        return m


def transmit(iso_first):
    """ The host asks iso IN for 2 packets, then bulk IN for 1 while iso's first is going out, so
    both wait for the transmitter; the control interface has 2 words to send meanwhile. Returns the
    data packets sent: (endpoint number, sequence number, length, payload words). """
    top = TransmitTop(iso_first)
    headers, payloads, current = [], [], []

    async def testbench(ctx):
        handshakes = top.mux.shared.handshakes_in
        control    = top.control.tx
        control_words = []

        async def step():
            if control_words:
                ctx.set(control.valid, 1); ctx.set(control.p.mask, 0b1111)
                ctx.set(control.p.data, control_words[0])
                ctx.set(control.p.first, len(control_words) == 2)
                ctx.set(control.p.last, len(control_words) == 1)
            else:
                ctx.set(control.valid, 0); ctx.set(control.p.mask, 0)
            taken = ctx.get(control.valid) and ctx.get(control.ready)
            await ctx.tick("ss")
            if taken:
                control_words.pop(0)
            if ctx.get(top.transmitter.header_source.valid):
                header = top.header
                headers.append((ctx.get(header.endpoint_number), ctx.get(header.data_sequence),
                    ctx.get(header.data_length)))
            if ctx.get(top.transmitter.data_source.valid):
                current.append(ctx.get(top.transmitter.data_source.p.data))
                if ctx.get(top.transmitter.data_source.p.last):
                    payloads.append(list(current))
                    current.clear()

        async def ack(endpoint, nump):
            ctx.set(handshakes.ack_received, 1)
            ctx.set(handshakes.endpoint_number, endpoint)
            ctx.set(handshakes.direction, USBDirection.IN)
            ctx.set(handshakes.number_of_packets, nump)
            await step()
            ctx.set(handshakes.ack_received, 0)

        for _ in range(100):                        # (the buffers fill)
            await step()
        await ack(ISO_EP, 2)
        for _ in range(4):
            await step()
        control_words.extend([BASE[CONTROL_EP], BASE[CONTROL_EP] + 1])
        await ack(BULK_EP, 1)
        for _ in range(1000):
            await step()

    sim = Simulator(top)
    sim.add_clock(8e-9, domain="ss")
    sim.add_testbench(testbench)
    sim.run()
    return [header + (payload,) for header, payload in zip(headers, payloads)], len(headers), len(payloads)


class EndpointMultiplexerTest(unittest.TestCase):

    def test_held_handshake_requests(self):
        """ Endpoints hold NRDY requests until `done`, as the bulk endpoints do. The second asks
        while the first's TP waits for the link layer: each must see `done` once, for its own TP. """
        top = HandshakeTop()
        sent, done_seen = [], [0, 0]

        async def testbench(ctx):
            header_source = top.generator.header_source
            holding = [False, False]
            for index, interface in enumerate(top.endpoints):
                ctx.set(interface.handshakes_out.endpoint_number, index + 1)
            for cycle in range(100):
                for index, start in enumerate((10, 14)):
                    if cycle == start:
                        ctx.set(top.endpoints[index].handshakes_out.send_nrdy, 1)
                        holding[index] = True
                # The link layer takes headers from cycle 20 on.
                ctx.set(header_source.ready, int(cycle >= 20))
                await ctx.delay(1e-9)
                if ctx.get(header_source.valid) and ctx.get(header_source.ready):
                    sent.append(ctx.get(top.tp.endpoint_number))
                for index, interface in enumerate(top.endpoints):
                    if holding[index] and ctx.get(interface.handshakes_out.done):
                        done_seen[index] += 1
                        holding[index] = False
                        ctx.set(interface.handshakes_out.send_nrdy, 0)
                await ctx.tick("ss")

        sim = Simulator(top)
        sim.add_clock(8e-9, domain="ss")
        sim.add_testbench(testbench)
        sim.run()
        self.assertEqual(sent, [1, 2])
        self.assertEqual(done_seen, [1, 1])

    def test_transmitter_arbitration(self):
        """ Each data packet must go out whole, with its own endpoint's words only. """
        for iso_first in (True, False):
            with self.subTest(iso_first=iso_first):
                packets, header_count, payload_count = transmit(iso_first)
                self.assertEqual(header_count, payload_count)
                self.assertEqual(sorted((endpoint, sequence) for endpoint, sequence, *_ in packets),
                    [(CONTROL_EP, 0), (BULK_EP, 0), (ISO_EP, 0), (ISO_EP, 1)])
                for endpoint, _, length, payload in packets:
                    self.assertEqual(4 * len(payload), length)
                    self.assertEqual({word >> 28 for word in payload}, {endpoint})


if __name__ == "__main__":
    unittest.main()
