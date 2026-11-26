#
# This file is part of LUNA.
#
# Copyright (c) 2020 Great Scott Gadgets <info@greatscottgadgets.com>
# SPDX-License-Identifier: BSD-3-Clause

""" Endpoint interfaces for working with streams.

The endpoint interfaces in this module provide endpoint interfaces suitable for
connecting streams to USB endpoints.
"""

from amaranth import *
from amaranth.lib.memory import Memory
from usb_protocol.types import USBDirection

from ...stream                import SuperSpeedStreamInterface
from ..protocol.endpoint      import SuperSpeedEndpointInterface


class SuperSpeedStreamInEndpoint(Elaboratable):
    """ Endpoint interface that transmits a simple data stream to a host, with bursting.

    This interface is suitable for a single bulk or interrupt endpoint.

    This endpoint interface will automatically generate ZLPs when a stream packet would end without
    a short data packet. If the stream's ``last`` signal is tied to zero, then a continuous stream of
    maximum-length-packets will be sent with no inserted ZLPs; assert ``last`` when the data runs out
    (e.g. on idle) so that the host's transfer completes.

    Bursting [USB3.2r1: 8.10.2, 8.12.1.2]: the host's ACK TPs carry the sequence number it expects
    next (acknowledging every packet before it) and the number of packets it can accept from there
    (NumP). Up to NumP packets are sent back-to-back; unacknowledged packets stay buffered, and an
    ACK with Retry set re-sends from its sequence number. Packets live in a ring of slots indexed by
    sequence number: 2 x ``max_burst`` (at least 2, at most 16) packets of ``max_packet_size``.

    Flow control: an ACK requesting packets (NumP > 0) that arrives when nothing is left to send is
    answered with NRDY; an ERDY follows once a packet is ready [USB3.2r1: 8.10.1]. EOB is not used.

    Attributes
    ----------
    stream: SuperSpeedStreamInterface, input stream
        Full-featured stream interface that carries the data we'll transmit to the host.
    interface: SuperSpeedEndpointInterface
        Communications link to our USB device.


    Parameters
    ----------
    endpoint_number: int
        The endpoint number (not address) this endpoint should respond to.
    max_packet_size: int
        The maximum packet size for this endpoint. Should match the wMaxPacketSize provided in the
        USB endpoint descriptor.
    max_burst: int
        Maximum burst size (packets: 1, 2, 4, 8 or 16). Should match bMaxBurst + 1 of the endpoint's
        SuperSpeed companion descriptor.
    """

    SEQUENCE_NUMBER_BITS = 5

    def __init__(self, *, endpoint_number, max_packet_size=1024, max_burst=1):
        if max_burst not in (1, 2, 4, 8, 16):
            raise ValueError(f"max_burst must be 1, 2, 4, 8 or 16, not {max_burst}")
        if max_packet_size % 4:
            raise ValueError("max_packet_size must be a multiple of 4")
        self._endpoint_number = endpoint_number
        self._max_packet_size = max_packet_size
        self._max_burst       = max_burst
        self._slots           = min(16, max(2, 2 * max_burst))

        #
        # I/O port
        #
        self.stream    = SuperSpeedStreamInterface()
        self.interface = SuperSpeedEndpointInterface()


    def elaborate(self, platform):
        m = Module()

        interface      = self.interface
        handshakes_in  = interface.handshakes_in
        handshakes_out = interface.handshakes_out
        in_stream      = self.stream
        out_stream     = interface.tx

        MPS        = self._max_packet_size
        SLOTS      = self._slots
        SLOT_BITS  = (SLOTS - 1).bit_length()
        WORDS      = MPS // 4
        WORD_BITS  = (WORDS - 1).bit_length()
        SEQ_BITS   = self.SEQUENCE_NUMBER_BITS

        def dist(a, b):
            """ Sequence number distance a - b, modulo the sequence number space. """
            return (a - b)[:SEQ_BITS]

        def slot(seq):
            return seq[:SLOT_BITS]

        #
        # State.
        #
        ack_seq   = Signal(SEQ_BITS)   # Oldest packet not acknowledged (host's next expected).
        send_seq  = Signal(SEQ_BITS)   # Next packet to send.
        fill_seq  = Signal(SEQ_BITS)   # Packet being filled: [ack_seq, fill_seq) are complete.
        num_p     = Signal(5)          # Packets the host accepts from ack_seq (latest ACK).

        fill_bytes  = Signal(range(MPS + 1))
        zlp_pending = Signal()         # The stream ended on a full packet: a ZLP follows.
        lengths     = Array(Signal(range(MPS + 1), name=f"length{i}") for i in range(SLOTS))

        flow_controlled = Signal()     # NRDY sent: ERDY required before the host polls again.
        nrdy_pending    = Signal()

        outstanding = dist(fill_seq, ack_seq)    # complete packets not acknowledged
        available   = dist(fill_seq, send_seq)   # complete packets not (re)sent
        in_window   = dist(send_seq, ack_seq) < num_p
        can_fill    = (outstanding < SLOTS) & ~zlp_pending

        #
        # Packet memory: SLOTS packets of WORDS words.
        #
        m.submodules.buffer = buffer = Memory(shape=32, depth=SLOTS * WORDS, init=[])
        write_port = buffer.write_port(domain="ss")
        read_port  = buffer.read_port(domain="ss")

        #
        # Fill path.
        #
        in_bytes = Signal(3)
        with m.Switch(in_stream.valid):
            for pattern, count in ((0b0001, 1), (0b0011, 2), (0b0111, 3), (0b1111, 4)):
                with m.Case(pattern):
                    m.d.comb += in_bytes.eq(count)
        new_bytes = Signal(range(MPS + 4 + 1))
        m.d.comb += [
            in_stream.ready     .eq(can_fill & (fill_bytes + 4 <= MPS)),
            write_port.en       .eq(in_stream.valid.any() & in_stream.ready),
            write_port.addr     .eq(Cat(fill_bytes[2:2 + WORD_BITS], slot(fill_seq))),
            write_port.data     .eq(in_stream.payload),
            new_bytes           .eq(fill_bytes + in_bytes),
        ]

        with m.If(interface.ep_reset):
            m.d.ss += [fill_seq.eq(0), fill_bytes.eq(0), zlp_pending.eq(0)]
        with m.Elif(write_port.en):
            with m.If(in_stream.last | (new_bytes == MPS)):
                # Packet complete.
                m.d.ss += [
                    lengths[slot(fill_seq)]  .eq(new_bytes),
                    fill_seq                 .eq(fill_seq + 1),
                    fill_bytes               .eq(0),
                    zlp_pending              .eq(in_stream.last & (new_bytes == MPS)),
                ]
            with m.Else():
                m.d.ss += fill_bytes.eq(new_bytes)
        with m.Elif(zlp_pending & (outstanding < SLOTS)):
            # A zero-length packet, in its own slot (it takes a sequence number, and may be re-sent).
            m.d.ss += [
                lengths[slot(fill_seq)]  .eq(0),
                fill_seq                 .eq(fill_seq + 1),
                zlp_pending              .eq(0),
            ]

        #
        # Host acknowledgements / requests.
        #
        # ACK TPs, registered: they're decoded combinationally from the link layer's header queue.
        ack_received  = Signal()
        ack_seq_in    = Signal(SEQ_BITS)
        ack_nump      = Signal(5)
        ack_retry     = Signal()
        m.d.ss += [
            ack_received  .eq(handshakes_in.ack_received &
                              (handshakes_in.endpoint_number == self._endpoint_number)),
            ack_seq_in    .eq(handshakes_in.next_sequence),
            ack_nump      .eq(handshakes_in.number_of_packets),
            ack_retry     .eq(handshakes_in.retry_required),
        ]
        ack_in_range  = dist(ack_seq_in, ack_seq) <= dist(send_seq, ack_seq)

        start_packet  = Signal()       # From the transmit FSM: send_seq advances.
        nrdy_done     = Signal()
        erdy_done     = Signal()

        with m.If(interface.ep_reset):
            m.d.ss += [
                ack_seq.eq(0), send_seq.eq(0), num_p.eq(0),
                flow_controlled.eq(0), nrdy_pending.eq(0),
            ]
        with m.Else():
            # NRDY/ERDY completions first: an ACK in the same cycle is newer and takes precedence.
            with m.If(nrdy_done):
                # The request is answered: no window until the host asks again (after our ERDY).
                m.d.ss += [nrdy_pending.eq(0), flow_controlled.eq(1), num_p.eq(0)]
            with m.If(erdy_done):
                m.d.ss += flow_controlled.eq(0)

            with m.If(ack_received & ack_in_range):
                new_send_seq = Mux(ack_retry, ack_seq_in, send_seq)
                m.d.ss += [
                    ack_seq   .eq(ack_seq_in),
                    num_p     .eq(ack_nump),
                    send_seq  .eq(new_send_seq),
                ]
                # A request with nothing left to send: NRDY.
                requesting      = ack_nump != 0
                nothing_to_send = (dist(fill_seq, new_send_seq) == 0) & (ack_seq_in == new_send_seq)
                with m.If(requesting & nothing_to_send):
                    m.d.ss += nrdy_pending.eq(1)
                with m.Elif(requesting):
                    # The host polls us again: no ERDY needed.
                    m.d.ss += [flow_controlled.eq(0), nrdy_pending.eq(0)]
            with m.Elif(start_packet):
                m.d.ss += send_seq.eq(send_seq + 1)

        #
        # NRDY / ERDY.
        #
        erdy_packets = Signal(5)
        m.d.comb += [
            handshakes_out.endpoint_number    .eq(self._endpoint_number),
            handshakes_out.direction          .eq(USBDirection.IN),
            erdy_packets                      .eq(Mux(available > self._max_burst, self._max_burst, available)),
            handshakes_out.number_of_packets  .eq(erdy_packets),
        ]
        with m.If(nrdy_pending):
            m.d.comb += [
                handshakes_out.send_nrdy  .eq(1),
                nrdy_done                 .eq(handshakes_out.done),
            ]
        with m.Elif(flow_controlled & (available != 0)):
            m.d.comb += [
                handshakes_out.send_erdy  .eq(1),
                erdy_done                 .eq(handshakes_out.done),
            ]

        #
        # Transmit path.
        #
        cur_seq   = Signal(SEQ_BITS)
        cur_len   = Signal(range(MPS + 1))
        word_idx  = Signal(range(WORDS + 1))
        cur_words = Signal(range(WORDS + 1))
        m.d.comb += cur_words.eq((cur_len + 3) >> 2)

        m.d.comb += [
            interface.tx_direction        .eq(USBDirection.IN),
            interface.tx_sequence_number  .eq(cur_seq),
            interface.tx_length           .eq(cur_len),
            interface.tx_endpoint_number  .eq(self._endpoint_number),
            interface.tx_end_of_burst     .eq(0),
        ]

        can_start = (interface.tx_idle & (available != 0) & in_window & ~flow_controlled &
            ~nrdy_pending & ~(ack_received & ack_in_range) & ~interface.ep_reset)

        with m.FSM(domain="ss"):

            # IDLE -- waiting for a packet we're allowed to send. Keep the first word of the next
            # packet addressed, so it's available when we start.
            with m.State("IDLE"):
                m.d.comb += read_port.addr.eq(Cat(C(0, WORD_BITS), slot(send_seq)))
                with m.If(can_start):
                    m.d.comb += start_packet.eq(1)
                    m.d.ss += [
                        cur_seq   .eq(send_seq),
                        cur_len   .eq(lengths[slot(send_seq)]),
                        word_idx  .eq(0),
                    ]
                    with m.If(lengths[slot(send_seq)] == 0):
                        m.next = "SEND_ZLP"
                    with m.Else():
                        m.next = "SEND_PACKET"

            # SEND_ZLP -- request a zero-length data packet; the transmitter is idle.
            with m.State("SEND_ZLP"):
                m.d.comb += interface.tx_zlp.eq(1)
                m.next = "IDLE"

            # SEND_PACKET -- stream the packet's words; the memory read data is one cycle behind
            # its address.
            with m.State("SEND_PACKET"):
                advance = ~out_stream.valid.any() | out_stream.ready
                m.d.comb += read_port.addr.eq(Cat(word_idx[:WORD_BITS], slot(cur_seq)))
                with m.If(advance):
                    with m.If(word_idx != cur_words):
                        last_word = (word_idx + 1 == cur_words)
                        m.d.comb += read_port.addr.eq(Cat((word_idx + 1)[:WORD_BITS], slot(cur_seq)))
                        m.d.ss += [
                            word_idx            .eq(word_idx + 1),
                            out_stream.payload  .eq(read_port.data),
                            out_stream.first    .eq(word_idx == 0),
                            out_stream.last     .eq(last_word),
                            out_stream.valid    .eq(0b1111),
                        ]
                        with m.If(last_word):
                            with m.Switch(cur_len[0:2]):
                                with m.Case(1):
                                    m.d.ss += out_stream.valid.eq(0b0001)
                                with m.Case(2):
                                    m.d.ss += out_stream.valid.eq(0b0011)
                                with m.Case(3):
                                    m.d.ss += out_stream.valid.eq(0b0111)
                    with m.Else():
                        # The last word was taken: end the packet (valid low at least one cycle).
                        m.d.ss += out_stream.valid.eq(0)
                        m.next = "IDLE"

        return m
