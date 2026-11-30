#
# This file is part of LUNA.
#
# SPDX-License-Identifier: BSD-3-Clause

from luna.gateware.test  import LunaUSBGatewareTestCase, usb_domain_test_case
from luna.usb2           import USBStreamOutEndpoint


class USBStreamOutEndpointFlowControlTest(LunaUSBGatewareTestCase):
    """ An OUT packet without room for it in the FIFO is NAK'd, not ACK'd and discarded. """
    FRAGMENT_UNDER_TEST = USBStreamOutEndpoint
    FRAGMENT_ARGUMENTS  = {'endpoint_number': 1, 'max_packet_size': 64}

    def initialize_signals(self):
        yield self.dut.interface.tokenizer.endpoint.eq(1)
        yield self.dut.interface.tokenizer.is_out.eq(1)

    def send_packet(self, data, toggle):
        """ OUT token, data packet, then the handshake slot; returns (ack, nak). """
        interface = self.dut.interface
        yield interface.tokenizer.new_token.eq(1)
        yield
        yield interface.tokenizer.new_token.eq(0)
        yield interface.rx_pid_toggle.eq(toggle)
        yield
        yield interface.rx_active.eq(1)
        for byte in data:
            yield interface.rx.valid.eq(1)
            yield interface.rx.payload.eq(byte)
            yield
        yield interface.rx.valid.eq(0)
        yield interface.rx_active.eq(0)
        yield interface.rx_complete.eq(1)
        yield
        yield interface.rx_complete.eq(0)
        yield from self.advance_cycles(4)
        yield interface.rx_ready_for_response.eq(1)
        yield
        ack, nak = (yield interface.handshakes_out.ack), (yield interface.handshakes_out.nak)
        yield interface.rx_ready_for_response.eq(0)
        yield
        return ack, nak

    def drain(self, cycles=80):
        received = []
        yield self.dut.stream.ready.eq(1)
        for _ in range(cycles):
            yield
            if (yield self.dut.stream.valid):
                received.append((yield self.dut.stream.payload))
        yield self.dut.stream.ready.eq(0)
        return received

    @usb_domain_test_case
    def test_nak_without_room(self):
        first, second = list(range(64)), list(range(100, 164))

        # The consumer isn't reading: the first packet fits (127-byte buffer), the second doesn't.
        self.assertEqual((yield from self.send_packet(first, 0)), (1, 0))
        self.assertEqual((yield from self.send_packet(second, 1)), (0, 1))
        self.assertEqual((yield from self.drain()), first)

        # The host retries the NAK'd packet with the same toggle: accepted now, nothing lost.
        self.assertEqual((yield from self.send_packet(second, 1)), (1, 0))
        self.assertEqual((yield from self.drain()), second)
