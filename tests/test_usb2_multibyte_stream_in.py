#
# This file is part of LUNA.
#
# SPDX-License-Identifier: BSD-3-Clause

from random                                import Random

from luna.gateware.test                    import LunaUSBGatewareTestCase, usb_domain_test_case
from luna.gateware.usb.usb2.endpoints.stream import USBMultibyteStreamInEndpoint


class USBMultibyteStreamInEndpointTest(LunaUSBGatewareTestCase):
    FRAGMENT_UNDER_TEST = USBMultibyteStreamInEndpoint
    FRAGMENT_ARGUMENTS  = {
        'byte_width':      3,
        'endpoint_number': 1,
        'max_packet_size': 64,
    }


    @usb_domain_test_case
    def test_short_packet(self):
        dut        = self.dut
        in_stream  = dut.stream
        ep         = dut.interface.tokenizer
        out_stream = dut.interface.tx

        self.assertEqual((yield in_stream.ready), 1)
        yield

        # Queue our first word of data to the endpoint...
        yield in_stream.p.data.eq(0xf00f55)
        yield in_stream.p.first.eq(1)
        yield in_stream.valid.eq(1)
        yield
        self.assertEqual((yield in_stream.ready), 1)
        self.assertEqual((yield out_stream.valid), 0)

        # ... and make sure it tells us it can't take more while it shifts that word out.
        yield in_stream.p.first.eq(0)
        yield in_stream.valid.eq(0)
        yield
        self.assertEqual((yield in_stream.ready), 0)
        self.assertEqual((yield out_stream.valid), 0)

        # Wait for the stream to become ready again, then queue our second (final) word.
        yield from self.wait_until(in_stream.ready)
        yield in_stream.p.data.eq(0x0ff0aa)
        yield in_stream.p.last.eq(1)
        yield in_stream.valid.eq(1)
        yield
        yield in_stream.p.last.eq(0)
        yield in_stream.valid.eq(0)
        yield
        self.assertEqual((yield in_stream.ready), 0)
        self.assertEqual((yield out_stream.valid), 0)
        yield from self.wait_until(in_stream.ready)
        yield

        # Nothing should be transmitted until the host asks for it.
        self.assertEqual((yield out_stream.valid), 0)

        # Have the host issue an IN token to our endpoint.
        yield ep.endpoint.eq(1)
        yield ep.is_in.eq(1)
        yield ep.ready_for_response.eq(1)
        yield
        yield ep.ready_for_response.eq(0)
        yield out_stream.ready.eq(1)
        self.assertEqual((yield out_stream.valid), 0)
        yield

        # We should now see our two words, byte by byte, in little-endian order, as one short packet.
        expected = [0x55, 0x0f, 0xf0, 0xaa, 0xf0, 0x0f]
        for idx, byte in enumerate(expected):
            self.assertEqual((yield out_stream.p.data), byte)
            self.assertEqual((yield out_stream.valid),   1)
            self.assertEqual((yield out_stream.p.first),   idx == 0)
            self.assertEqual((yield out_stream.p.last),    idx == len(expected) - 1)
            yield

        yield out_stream.ready.eq(0)
        yield
        self.assertEqual((yield out_stream.valid), 0)

        # Finally, ACK the packet.
        yield from self.pulse(dut.interface.handshakes_in.ack)


    def test_long_packet(self):
        self.domain = 'usb'
        self._ensure_clocks_present()

        dut        = self.dut
        in_stream  = dut.stream
        ep         = dut.interface.tokenizer
        out_stream = dut.interface.tx

        # Construct three-and-a-bit USB packets worth of (deterministic) data to send.
        rng    = Random(0x10ad)
        packet = [rng.randint(0, 2**24 - 1) for _ in range(66)]

        def queue_data():
            yield from self.initialize_signals()
            self.assertEqual((yield in_stream.ready), 1)
            yield

            # Queue each word of data to the endpoint.
            for idx, data in enumerate(packet):
                yield in_stream.p.data.eq(data)
                yield in_stream.p.first.eq(idx == 0)
                yield in_stream.p.last.eq(idx == len(packet) - 1)
                yield in_stream.valid.eq(1)
                yield
                yield in_stream.p.first.eq(0)
                yield in_stream.p.last.eq(0)
                yield in_stream.valid.eq(0)
                yield
                yield from self.wait_until(in_stream.ready)
            yield

        def consume_packet(packet_bytes):
            last = len(packet_bytes) - 1

            # Dequeue a single packet...
            yield out_stream.ready.eq(1)
            for idx, byte in enumerate(packet_bytes):
                yield
                self.assertEqual((yield out_stream.p.data), byte)
                self.assertEqual((yield out_stream.valid),   1)
                self.assertEqual((yield out_stream.p.first),   idx == 0)
                self.assertEqual((yield out_stream.p.last),    idx == last)
            yield out_stream.ready.eq(0)
            yield
            self.assertEqual((yield out_stream.valid), 0)
            yield ep.ready_for_response.eq(0)

            # ... and ACK it.
            yield from self.pulse(dut.interface.handshakes_in.ack)

        def consume_data():
            packet_bytes = [byte for data in packet for byte in data.to_bytes(3, byteorder='little')]

            # Wait a bit to see what the streaming interface does on its own.
            yield from self.advance_cycles(200)

            # Have the host start reading from our endpoint.
            yield ep.endpoint.eq(1)
            yield ep.is_in.eq(1)
            for block in range(0, len(packet_bytes), 64):
                yield ep.ready_for_response.eq(1)
                yield

                # Wait until we stop NAK'ing, indicating that a packet is ready.
                while (yield dut.interface.handshakes_out.nak):
                    yield
                yield
                yield ep.ready_for_response.eq(0)

                yield from consume_packet(packet_bytes[block:block + 64])
            yield

        self.sim.add_sync_process(queue_data,   domain='usb')
        self.sim.add_sync_process(consume_data, domain='usb')
        self.simulate(vcd_suffix=self.test_long_packet.__name__)
