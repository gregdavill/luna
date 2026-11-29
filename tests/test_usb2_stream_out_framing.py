#
# This file is part of LUNA.
#
# SPDX-License-Identifier: BSD-3-Clause

""" How USBStreamOutEndpoint marks transfer boundaries on its stream. """

from luna.gateware.test  import LunaUSBGatewareTestCase, usb_domain_test_case
from luna.usb2           import USBStreamOutEndpoint


class OutPacketsMixin:
    """ Sends OUT data packets to the endpoint under test, and collects its stream. """

    def initialize_signals(self):
        yield self.dut.interface.tokenizer.endpoint.eq(1)
        yield self.dut.interface.tokenizer.is_out.eq(1)

    def send_packet(self, data, toggle, *, crc_ok=True):
        """ OUT token, data packet, then the handshake slot; returns (ack, nak). """
        interface = self.dut.interface
        yield interface.tokenizer.new_token.eq(1)
        yield
        yield interface.tokenizer.new_token.eq(0)
        yield interface.rx_pid_toggle.eq(toggle)
        yield
        # A zero-length packet has no data bytes: the receiver's stream stays invalid.
        yield interface.rx.valid.eq(len(data) > 0)
        for byte in data:
            yield interface.rx.next.eq(1)
            yield interface.rx.payload.eq(byte)
            yield
        yield interface.rx.next.eq(0)
        yield interface.rx.valid.eq(0)
        yield (interface.rx_complete if crc_ok else interface.rx_invalid).eq(1)
        yield
        yield interface.rx_complete.eq(0)
        yield interface.rx_invalid.eq(0)
        yield from self.advance_cycles(4)
        yield interface.rx_ready_for_response.eq(1)
        yield
        ack, nak = (yield interface.handshakes_out.ack), (yield interface.handshakes_out.nak)
        yield interface.rx_ready_for_response.eq(0)
        yield
        return ack, nak

    def send_transfer(self, data, toggle, *, max_packet_size=64, zlp=False):
        """ Sends `data` in packets of up to `max_packet_size` bytes; returns the next toggle. """
        packets = [data[i:i + max_packet_size] for i in range(0, len(data), max_packet_size)]
        if zlp or not packets:
            packets.append([])
        for packet in packets:
            self.assertEqual((yield from self.send_packet(packet, toggle)), (1, 0))
            toggle ^= 1
        return toggle

    def drain(self, cycles=200):
        """ The stream's beats over `cycles` cycles, as (data, first, last). """
        received = []
        stream = self.dut.stream
        yield stream.ready.eq(1)
        for _ in range(cycles):
            yield
            if (yield stream.valid):
                received.append((yield from self.beat()))
        yield stream.ready.eq(0)
        return received

    def beat(self):
        stream = self.dut.stream
        return ((yield stream.payload), (yield stream.first), (yield stream.last))


def flags(beats):
    """ (index, first, last) of the beats that carry a flag. """
    return [(i, first, last) for i, (_, first, last, *_) in enumerate(beats) if first or last]


class USBStreamOutEndpointFramingTest(OutPacketsMixin, LunaUSBGatewareTestCase):
    FRAGMENT_UNDER_TEST = USBStreamOutEndpoint
    FRAGMENT_ARGUMENTS  = {'endpoint_number': 1, 'max_packet_size': 64, 'buffer_size': 512}

    @usb_domain_test_case
    def test_short_transfers(self):
        toggle = yield from self.send_transfer(list(range(10)), 0)
        toggle = yield from self.send_transfer(list(range(100)), toggle)
        beats = yield from self.drain()
        self.assertEqual([data for data, *_ in beats], list(range(10)) + list(range(100)))
        self.assertEqual(flags(beats), [(0, 1, 0), (9, 0, 1), (10, 1, 0), (109, 0, 1)])

    @usb_domain_test_case
    def test_first_after_zlp(self):
        # A transfer of one full packet, ended by a ZLP, then a short one: the ZLP leaves the first
        # transfer without a `last` (its last byte was delivered before the ZLP arrived), but the
        # second transfer's first byte is marked `first`.
        toggle = yield from self.send_transfer(list(range(64)), 0, zlp=True)
        toggle = yield from self.send_transfer(list(range(10)), toggle)
        beats = yield from self.drain()
        self.assertEqual(len(beats), 74)
        self.assertEqual(flags(beats), [(0, 1, 0), (64, 1, 0), (73, 0, 1)])

    @usb_domain_test_case
    def test_empty_transfer(self):
        # A zero-length transfer between two short ones changes nothing on the stream.
        toggle = yield from self.send_transfer(list(range(5)), 0)
        toggle = yield from self.send_transfer([], toggle)
        toggle = yield from self.send_transfer(list(range(5)), toggle)
        beats = yield from self.drain()
        self.assertEqual(flags(beats), [(0, 1, 0), (4, 0, 1), (5, 1, 0), (9, 0, 1)])

    @usb_domain_test_case
    def test_full_packet_without_zlp(self):
        # Without a ZLP, a transfer that ends on a packet boundary can't be told from one that goes
        # on: the next transfer continues it on the stream.
        toggle = yield from self.send_transfer(list(range(64)), 0)
        toggle = yield from self.send_transfer(list(range(10)), toggle)
        beats = yield from self.drain()
        self.assertEqual(flags(beats), [(0, 1, 0), (73, 0, 1)])
