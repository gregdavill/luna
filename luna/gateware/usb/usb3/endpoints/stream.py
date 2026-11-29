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
from amaranth.lib        import wiring
from amaranth.lib.wiring import In, Out
from usb_protocol.types import USBDirection

from ...stream                import SuperSpeedStreamInterface
from ....stream.future        import stream_port, luna_stream
from ..protocol.endpoint      import SuperSpeedEndpointInterface
from ....utils                import unflipped


class SuperSpeedStreamInEndpoint(wiring.Component):
    """ Endpoint interface that transmits a simple data stream to a host, with bursting.

    This interface is suitable for a single bulk or interrupt endpoint.

    This endpoint interface will automatically generate ZLPs when a stream packet would end without
    a short data packet. If the stream's ``last`` signal is tied to zero, then a continuous stream of
    maximum-length-packets will be sent with no inserted ZLPs; assert ``last`` when the data runs out
    (e.g. on idle) so that the host's transfer completes. With ``end``, a transfer can also be ended
    after its data: an ``end`` beat, which carries no data, sends the packet being filled as a short
    packet, or a ZLP if it's empty (after a full packet, or for a transfer with no data).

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
    stream_api: "luna" or "amaranth"
        Whether :attr:``stream`` is a LUNA stream (the default) or an ``amaranth.lib.stream`` stream of
        :class:`~luna.gateware.stream.future.Packet` payloads, with a 4-bit ``mask`` of the valid bytes
        in place of the LUNA stream's 4-bit ``valid``.
    end: bool
        With ``stream_api="amaranth"``: whether the payload has an ``end`` flag, for ``end`` beats
        (``mask`` clear).
    """

    SEQUENCE_NUMBER_BITS = 5

    # Debug event strobes (`debug_events`, this order).
    DEBUG_EVENTS = [
        "ack",          # ACK TP for this endpoint (in range).
        "ack_retry",    # ... with Retry.
        "ack_stale",    # ACK TP for this endpoint, sequence number out of range (ignored).
        "nrdy",         # NRDY sent.
        "erdy",         # ERDY sent.
        "packet",       # Data packet (or ZLP) started.
        "ep_reset",     # Endpoint reset (configuration change, or sequence reset).
        "stall",        # STALL sent (halted).
    ]
    # Debug state (`debug_state`, LSB first): (name, width).
    DEBUG_STATE = [
        ("ack_seq", 5), ("send_seq", 5), ("fill_seq", 5), ("num_p", 5),
        ("flow_controlled", 1), ("nrdy_pending", 1),
        ("last_ack_seq", 5), ("last_ack_nump", 5), ("last_ack_retry", 1),
        ("halted", 1),
    ]

    def __init__(self, *, endpoint_number, max_packet_size=1024, max_burst=1, stream_api="luna", end=False):
        self._stream_api      = stream_api
        self._end             = end
        if max_burst not in (1, 2, 4, 8, 16):
            raise ValueError(f"max_burst must be 1, 2, 4, 8 or 16, not {max_burst}")
        if max_packet_size % 4:
            raise ValueError("max_packet_size must be a multiple of 4")
        self._endpoint_number = endpoint_number
        self._max_packet_size = max_packet_size
        self._max_burst       = max_burst
        self._slots           = min(16, max(2, 2 * max_burst))

        super().__init__({
            "stream":                stream_port(In, stream_api=stream_api, luna_signature=SuperSpeedStreamInterface.Signature(),
                                                 payload_width=32, valid_width=4, end=end),
            "interface":             In(SuperSpeedEndpointInterface.Signature()),

            "debug_events":          Out(len(self.DEBUG_EVENTS)),
            "debug_state":           Out(sum(width for _, width in self.DEBUG_STATE)),
        })

        # Debug (bring-up): event strobes and state.


    def elaborate(self, platform):
        m = Module()

        interface      = unflipped(self.interface)  # (From the protocol layer's point of view.)
        handshakes_in  = interface.handshakes_in
        handshakes_out = interface.handshakes_out
        in_stream      = luna_stream(m, self.stream, stream_api=self._stream_api, payload_width=32, valid_width=4,
                                     end=self._end)
        out_stream     = interface.tx

        # Our halt and sequence reset state [USB3.2r1: 9.4.5]. A sequence reset restarts at zero, as
        # a configuration change does, and drops unacknowledged packets.
        state_bit = 2 * self._endpoint_number + 1
        halted    = interface.ep_halted[state_bit]
        reset     = interface.ep_reset | interface.ep_sequence_reset[state_bit]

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

        # A word we take is written to the packet being filled; the packet completes when it's
        # full, or the transfer ends: with `last`, or, with `end`, an `end` beat, which carries no
        # data (and completes the packet as it is: a ZLP if it's empty).
        write_en  = in_stream.valid.any() & in_stream.ready
        taken     = write_port.en
        completes = in_stream.last | (new_bytes == MPS)
        length    = new_bytes
        if self._end:
            write_en  = write_en & ~in_stream.end
            taken     = taken | (in_stream.end & in_stream.ready)
            completes = completes | in_stream.end
            length    = Mux(in_stream.end, fill_bytes, new_bytes)

        m.d.comb += [
            in_stream.ready     .eq(can_fill & (fill_bytes + 4 <= MPS)),
            write_port.en       .eq(write_en),
            write_port.addr     .eq(Cat(fill_bytes[2:2 + WORD_BITS], slot(fill_seq))),
            write_port.data     .eq(in_stream.payload),
            new_bytes           .eq(fill_bytes + in_bytes),
        ]

        with m.If(reset):
            m.d.ss += [fill_seq.eq(0), fill_bytes.eq(0), zlp_pending.eq(0)]
        with m.Elif(taken):
            with m.If(completes):
                # Packet complete.
                m.d.ss += [
                    lengths[slot(fill_seq)]  .eq(length),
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
        stall_done    = Signal()
        stall_pending = Signal()

        with m.If(reset):
            m.d.ss += [
                ack_seq.eq(0), send_seq.eq(0), num_p.eq(0),
                flow_controlled.eq(0), nrdy_pending.eq(0), stall_pending.eq(0),
            ]
        with m.Else():
            # NRDY/ERDY completions first: an ACK in the same cycle is newer and takes precedence.
            with m.If(nrdy_done):
                # The request is answered: no window until the host asks again (after our ERDY).
                m.d.ss += [nrdy_pending.eq(0), flow_controlled.eq(1), num_p.eq(0)]
            with m.If(erdy_done):
                m.d.ss += flow_controlled.eq(0)
            with m.If(stall_done):
                m.d.ss += [stall_pending.eq(0), num_p.eq(0)]

            with m.If(ack_received & ack_in_range):
                new_send_seq = Mux(ack_retry, ack_seq_in, send_seq)
                m.d.ss += [
                    ack_seq   .eq(ack_seq_in),
                    num_p     .eq(ack_nump),
                    send_seq  .eq(new_send_seq),
                ]
                requesting      = ack_nump != 0
                all_acked       = (ack_seq_in == new_send_seq)
                nothing_to_send = (dist(fill_seq, new_send_seq) == 0) & all_acked
                with m.If(requesting & halted):
                    # Halted: STALL, once the last DP sent is acknowledged [Table 8-27].
                    with m.If(all_acked):
                        m.d.ss += stall_pending.eq(1)
                # A request with nothing left to send: NRDY.
                with m.Elif(requesting & nothing_to_send):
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
        with m.If(stall_pending):
            m.d.comb += [
                handshakes_out.send_stall .eq(1),
                stall_done                .eq(handshakes_out.done),
            ]
        with m.Elif(nrdy_pending):
            m.d.comb += [
                handshakes_out.send_nrdy  .eq(1),
                nrdy_done                 .eq(handshakes_out.done),
            ]
        with m.Elif(flow_controlled & (available != 0) & ~halted):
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
        # The packet's words still to send (word_idx's on), and whether that's none or one: kept in
        # registers, so the end-of-packet compares aren't between `ready` and the memory's read
        # address (125MHz timing).
        words_left = Signal(range(WORDS + 1))
        no_words   = Signal()
        one_word   = Signal()

        m.d.comb += [
            interface.tx_direction        .eq(USBDirection.IN),
            interface.tx_sequence_number  .eq(cur_seq),
            interface.tx_length           .eq(cur_len),
            interface.tx_endpoint_number  .eq(self._endpoint_number),
            interface.tx_end_of_burst     .eq(0),
        ]

        # Kept short, for the transmitter arbitration (125MHz timing): a packet available, and no ACK
        # for us this cycle (it may move send_seq).
        can_start = ((fill_seq != send_seq) & in_window & ~flow_controlled &
            ~nrdy_pending & ~stall_pending & ~halted & ~ack_received & ~reset)

        #
        # Debug.
        #
        last_ack_seq   = Signal(SEQ_BITS)
        last_ack_nump  = Signal(5)
        last_ack_retry = Signal()
        with m.If(ack_received):
            m.d.ss += [last_ack_seq.eq(ack_seq_in), last_ack_nump.eq(ack_nump), last_ack_retry.eq(ack_retry)]
        events = {
            "ack":       ack_received & ack_in_range,
            "ack_retry": ack_received & ack_in_range & ack_retry,
            "ack_stale": ack_received & ~ack_in_range,
            "nrdy":      nrdy_done,
            "erdy":      erdy_done,
            "packet":    start_packet,
            "ep_reset":  reset,
            "stall":     stall_done,
        }
        state = {
            "ack_seq": ack_seq, "send_seq": send_seq, "fill_seq": fill_seq, "num_p": num_p,
            "flow_controlled": flow_controlled, "nrdy_pending": nrdy_pending,
            "last_ack_seq": last_ack_seq, "last_ack_nump": last_ack_nump, "last_ack_retry": last_ack_retry,
            "halted": halted,
        }
        m.d.comb += [
            self.debug_events.eq(Cat(events[name] for name in self.DEBUG_EVENTS)),
            self.debug_state.eq(Cat(state[name] for name, _ in self.DEBUG_STATE)),
        ]

        with m.FSM(domain="ss"):

            # IDLE -- waiting for a packet we're allowed to send, and for the transmitter. Keep the
            # first word of the next packet addressed, so it's available when we start.
            with m.State("IDLE"):
                m.d.comb += [
                    read_port.addr        .eq(Cat(C(0, WORD_BITS), slot(send_seq))),
                    interface.tx_request  .eq(can_start),
                ]
                with m.If(can_start & interface.tx_idle):
                    m.d.comb += start_packet.eq(1)
                    length = lengths[slot(send_seq)]
                    m.d.ss += [
                        cur_seq     .eq(send_seq),
                        cur_len     .eq(length),
                        word_idx    .eq(0),
                        words_left  .eq((length + 3) >> 2),
                        no_words    .eq(length == 0),
                        one_word    .eq((length != 0) & (length <= 4)),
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
                    with m.If(~no_words):
                        last_word = one_word
                        m.d.comb += read_port.addr.eq(Cat((word_idx + 1)[:WORD_BITS], slot(cur_seq)))
                        m.d.ss += [
                            word_idx            .eq(word_idx + 1),
                            words_left          .eq(words_left - 1),
                            no_words            .eq(one_word),
                            one_word            .eq(words_left == 2),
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


class SuperSpeedStreamOutEndpoint(wiring.Component):
    """ Endpoint interface that receives a data stream from a host (bulk OUT), with bursting.

    Received packets are buffered in a ring of 2 x ``max_burst`` (at least 2, at most 16) slots
    indexed by sequence number, and delivered on ``stream``; the last word of a short packet (the end
    of a USB transfer) carries ``last``; zero-length packets pulse ``zlp_received``.

    Data packets are answered per [USB3.2r1: 8.11.3, Table 8-29]:

    - invalid DPH (not the expected sequence number, or longer than ``max_packet_size``): discarded,
      no response (this covers DPs the host had in flight after a Retry or an NRDY);
    - no buffer: discarded, NRDY; then ERDY once the consumer has freed a slot [8.10.1];
    - DPP error (CRC, ...): discarded, ACK with Retry and the expected sequence number;
    - otherwise: accepted, ACK with the next sequence number. One ACK per DP, in order.

    NumP [8.10.2.1] is what can be received from that ACK's sequence number on: free slots plus the
    packets already received beyond it (at most ``max_burst``); it decreases by one per ACK (unless
    slots are freed), as required. NumP = 0 puts the endpoint in flow control (ERDY follows).

    Halted (``interface.ep_halted``, SetFeature(ENDPOINT_HALT)): DPs are discarded, STALL. A
    sequence reset (ClearFeature(ENDPOINT_HALT), SetInterface) restarts the sequence numbers at 0;
    packets already received (ACK'd) are still delivered. Not supported: deferred DPHs (hubs).

    Attributes
    ----------
    stream: SuperSpeedStreamInterface, output stream
        The data received from the host. ``first`` is asserted with the first word of each packet,
        and ``last`` with the last word of a short packet, which ends a transfer. With ``end``, a
        zero-length packet (which ends a transfer that ends on a packet boundary, or is a transfer
        with no data) is also delivered on the stream, in order, as an ``end`` beat.
    zlp_received: Signal(), output
        Strobe: a zero-length packet was received (end of a transfer with no data).
    interface: SuperSpeedEndpointInterface
        Communications link to our USB device.

    Parameters
    ----------
    endpoint_number: int
        The endpoint number (not address) this endpoint should respond to.
    max_packet_size: int
        The maximum packet size for this endpoint (wMaxPacketSize).
    max_burst: int
        Maximum burst size (packets: 1, 2, 4, 8 or 16): bMaxBurst + 1.
    stream_api: "luna" or "amaranth"
        Whether :attr:``stream`` is a LUNA stream (the default) or an ``amaranth.lib.stream`` stream of
        :class:`~luna.gateware.stream.future.Packet` payloads, with a 4-bit ``mask`` of the valid bytes
        in place of the LUNA stream's 4-bit ``valid``.
    end: bool
        With ``stream_api="amaranth"``: whether the payload has an ``end`` flag. Each zero-length
        packet is then delivered as a transfer with ``end`` set and no data (``mask``, ``first``
        and ``last`` are clear), as well as pulsing :attr:`zlp_received`.
    """

    SEQUENCE_NUMBER_BITS = 5

    def __init__(self, *, endpoint_number, max_packet_size=1024, max_burst=1, stream_api="luna", end=False):
        self._stream_api      = stream_api
        self._end             = end
        if max_burst not in (1, 2, 4, 8, 16):
            raise ValueError(f"max_burst must be 1, 2, 4, 8 or 16, not {max_burst}")
        if max_packet_size % 4:
            raise ValueError("max_packet_size must be a multiple of 4")
        self._endpoint_number = endpoint_number
        self._max_packet_size = max_packet_size
        self._max_burst       = max_burst
        self._slots           = min(16, max(2, 2 * max_burst))

        super().__init__({
            "stream":                stream_port(Out, stream_api=stream_api, luna_signature=SuperSpeedStreamInterface.Signature(),
                                                 payload_width=32, valid_width=4, end=end),
            "zlp_received":          Out(1),
            "interface":             In(SuperSpeedEndpointInterface.Signature()),
        })


    def elaborate(self, platform):
        m = Module()

        interface      = unflipped(self.interface)  # (From the protocol layer's point of view.)
        handshakes_out = interface.handshakes_out
        rx             = interface.rx
        header         = interface.rx_header
        out_stream     = luna_stream(m, self.stream, stream_api=self._stream_api, payload_width=32, valid_width=4,
                                     end=self._end)

        MPS        = self._max_packet_size
        SLOTS      = self._slots
        SLOT_BITS  = (SLOTS - 1).bit_length()
        WORDS      = MPS // 4
        WORD_BITS  = (WORDS - 1).bit_length()
        SEQ_BITS   = self.SEQUENCE_NUMBER_BITS

        def dist(a, b):
            return (a - b)[:SEQ_BITS]

        def slot(seq):
            return seq[:SLOT_BITS]

        #
        # State.
        #
        # Our halt and sequence reset state [USB3.2r1: 9.4.5]. A sequence reset restarts at zero;
        # packets already ACK'd are still delivered.
        state_bit      = 2 * self._endpoint_number
        halted         = interface.ep_halted[state_bit]
        sequence_reset = interface.ep_reset | interface.ep_sequence_reset[state_bit]

        expected_seq = Signal(SEQ_BITS)       # Next packet expected from the host.
        # Ring positions, separate from sequence numbers (which restart on a sequence reset).
        write_pos    = Signal(SLOT_BITS + 1)  # Next slot to fill.
        read_pos     = Signal(SLOT_BITS + 1)  # Oldest packet not delivered: [read_pos, write_pos).
        lengths      = Array(Signal(range(MPS + 1), name=f"length{i}") for i in range(SLOTS))

        occupied     = Signal(range(SLOTS + 1))
        free         = Signal(range(SLOTS + 1))
        m.d.comb += [occupied.eq((write_pos - read_pos)[:SLOT_BITS + 1]), free.eq(SLOTS - occupied)]

        def nump(count):
            """ NumP for `count` receivable packets: at most max_burst. """
            return Mux(count > self._max_burst, self._max_burst, count)

        m.submodules.buffer = buffer = Memory(shape=32, depth=SLOTS * WORDS, init=[])
        write_port = buffer.write_port(domain="ss")
        read_port  = buffer.read_port(domain="ss")

        #
        # Receive path. The data packet receiver strobes `rx_new_header` with the first payload word
        # (or, for a zero-length packet, with its completion): the packet is classified then, from
        # the header, and the decision kept for the rest of the packet.
        #
        DISCARD, ACCEPT, REFUSE, HALT = range(4)
        header_for_us = ((header.endpoint_number == self._endpoint_number) &
                         (header.direction == USBDirection.OUT) & ~header.setup)
        header_kind   = Signal(2)
        with m.If((header.data_sequence != expected_seq) | (header.data_length > MPS)):
            m.d.comb += header_kind.eq(DISCARD)   # Invalid DPH: discard, no response.
        with m.Elif(halted):
            m.d.comb += header_kind.eq(HALT)      # Halted: discard, STALL.
        with m.Elif(occupied < SLOTS):
            m.d.comb += header_kind.eq(ACCEPT)
        with m.Else():
            m.d.comb += header_kind.eq(REFUSE)    # No buffer: discard, NRDY.

        # Register the receive stream and its classification, taking the classification off the
        # write and byte count paths (125MHz timing). Its inputs are still sampled at the first word.
        new_packet    = Signal()
        rx_complete   = Signal()
        rx_invalid    = Signal()
        rx_data       = Signal(32)
        rx_valid      = Signal(4)
        packet_for_us = Signal()
        packet_kind   = Signal(2)
        m.d.ss += [
            new_packet     .eq(interface.rx_new_header),
            rx_complete    .eq(interface.rx_complete),
            rx_invalid     .eq(interface.rx_invalid),
            rx_data        .eq(rx.data),
            rx_valid       .eq(rx.valid),
            packet_for_us  .eq(header_for_us),
            packet_kind    .eq(header_kind),
        ]
        for_us_held = Signal()
        kind_held   = Signal(2)
        bytes_held  = Signal(range(MPS + 1))
        words_held  = Signal(range(WORDS + 1))
        rx_for_us   = Mux(new_packet, packet_for_us, for_us_held)
        rx_kind     = Mux(new_packet, packet_kind,   kind_held)
        rx_bytes    = Mux(new_packet, 0,             bytes_held)
        rx_words    = Mux(new_packet, 0,             words_held)

        in_bytes = Signal(3)
        with m.Switch(rx_valid):
            for pattern, count in ((0b0001, 1), (0b0011, 2), (0b0111, 3), (0b1111, 4)):
                with m.Case(pattern):
                    m.d.comb += in_bytes.eq(count)
        writing = rx_for_us & (rx_kind == ACCEPT) & rx_valid.any() & (rx_words < WORDS)
        m.d.comb += [
            write_port.en    .eq(writing),
            write_port.addr  .eq(Cat(rx_words[:WORD_BITS], slot(write_pos))),
            write_port.data  .eq(rx_data),
        ]

        packet_done = rx_complete & rx_for_us
        packet_bad  = rx_invalid  & rx_for_us

        # Register the packet outcomes, cutting the receiver's combinational CRC check from our slot
        # state (125MHz timing). The next header comes 6+ cycles later; these are two cycles after
        # the packet, with the receive stream's register above.
        accepted       = Signal()
        errored        = Signal()
        refused        = Signal()
        stalled        = Signal()
        accepted_bytes = Signal(range(MPS + 1))
        m.d.ss += [
            accepted       .eq(packet_done & (rx_kind == ACCEPT) & ~sequence_reset),
            errored        .eq(packet_bad  & (rx_kind == ACCEPT) & ~sequence_reset),
            refused        .eq((packet_done | packet_bad) & (rx_kind == REFUSE) & ~sequence_reset),
            stalled        .eq((packet_done | packet_bad) & (rx_kind == HALT) & ~sequence_reset),
            accepted_bytes .eq(rx_bytes),
        ]

        m.d.ss += [
            for_us_held  .eq(rx_for_us & ~packet_done & ~packet_bad & ~sequence_reset),
            kind_held    .eq(rx_kind),
            bytes_held   .eq(rx_bytes + Mux(writing, in_bytes, 0)),
            words_held   .eq(rx_words + writing),
        ]

        #
        # Responses: one handshake at a time, its parameters fixed for the whole request (so the
        # NumP sent is the NumP acted on).
        #
        ack_seq         = Signal(SEQ_BITS)  # Next sequence number of the last ACK sent: ACKs are
                                            # due for [ack_seq, expected_seq).
        retry_pending   = Signal()
        nrdy_pending    = Signal()
        stall_pending   = Signal()
        flow_controlled = Signal()          # NRDY or NumP = 0 sent: ERDY due once there's room.
        consumed        = Signal()          # From the delivery path: read_pos advances.
        delivering      = Signal()          # From the delivery path: a packet is being delivered.

        REQ_ACK, REQ_NRDY, REQ_ERDY, REQ_STALL = range(4)
        request_kind  = Signal(2)
        request_next  = Signal(SEQ_BITS)
        request_retry = Signal()
        request_nump  = Signal(5)

        # Receivable from the next ACK's sequence number on: free slots + packets already received.
        receivable = Signal(range(SLOTS + 33))
        m.d.comb += receivable.eq(free + dist(expected_seq, ack_seq + 1))

        m.d.comb += [
            handshakes_out.endpoint_number    .eq(self._endpoint_number),
            handshakes_out.direction          .eq(USBDirection.OUT),
            handshakes_out.next_sequence      .eq(request_next),
            handshakes_out.retry_required     .eq(request_retry),
            handshakes_out.number_of_packets  .eq(request_nump),
        ]

        with m.FSM(domain="ss", name="handshake"):
            with m.State("IDLE"):
                with m.If(sequence_reset):
                    pass
                with m.Elif(ack_seq != expected_seq):
                    m.d.ss += [
                        request_kind.eq(REQ_ACK), request_next.eq(ack_seq + 1),
                        request_retry.eq(0), request_nump.eq(nump(receivable)),
                    ]
                    m.next = "REQUEST"
                with m.Elif(stall_pending):
                    m.d.ss += [request_kind.eq(REQ_STALL), stall_pending.eq(0)]
                    m.next = "REQUEST"
                with m.Elif(retry_pending):
                    m.d.ss += [
                        request_kind.eq(REQ_ACK), request_next.eq(expected_seq),
                        request_retry.eq(1), request_nump.eq(nump(free)),
                        retry_pending.eq(0),
                    ]
                    m.next = "REQUEST"
                with m.Elif(nrdy_pending):
                    m.d.ss += [request_kind.eq(REQ_NRDY), nrdy_pending.eq(0)]
                    m.next = "REQUEST"
                with m.Elif(flow_controlled & (free != 0) & ~halted):
                    m.d.ss += [request_kind.eq(REQ_ERDY), request_nump.eq(nump(free))]
                    m.next = "REQUEST"

            with m.State("REQUEST"):
                m.d.comb += [
                    handshakes_out.send_ack   .eq(request_kind == REQ_ACK),
                    handshakes_out.send_nrdy  .eq(request_kind == REQ_NRDY),
                    handshakes_out.send_erdy  .eq(request_kind == REQ_ERDY),
                    handshakes_out.send_stall .eq(request_kind == REQ_STALL),
                ]
                with m.If(handshakes_out.done):
                    with m.If(request_kind == REQ_ACK):
                        with m.If(~request_retry):
                            m.d.ss += ack_seq.eq(ack_seq + 1)
                        with m.If(request_nump == 0):
                            m.d.ss += flow_controlled.eq(1)
                    with m.If(request_kind == REQ_NRDY):
                        m.d.ss += flow_controlled.eq(1)
                    with m.If(request_kind == REQ_ERDY):
                        m.d.ss += flow_controlled.eq(0)
                    m.next = "IDLE"
                with m.If(sequence_reset):
                    m.next = "IDLE"

        # Packet outcomes (after the handshake FSM: these win over its updates in the same cycle).
        with m.If(sequence_reset):
            m.d.ss += [
                expected_seq.eq(0), ack_seq.eq(0),
                retry_pending.eq(0), nrdy_pending.eq(0), stall_pending.eq(0), flow_controlled.eq(0),
            ]
            # A configuration change also empties the buffer, but for a packet being delivered:
            # that one can't be cut short, and its slot stays in use until it ends.
            with m.If(interface.ep_reset):
                m.d.ss += write_pos.eq(read_pos + delivering)
        with m.Else():
            with m.If(accepted):
                m.d.ss += [
                    lengths[slot(write_pos)]  .eq(accepted_bytes),
                    write_pos                 .eq(write_pos + 1),
                    expected_seq              .eq(expected_seq + 1),
                    # The host is sending again, and we took it: re-evaluated, not flow controlled.
                    flow_controlled           .eq(0),
                ]
            with m.If(errored):
                m.d.ss += retry_pending.eq(1)
            with m.If(refused):
                m.d.ss += nrdy_pending.eq(1)
            with m.If(stalled):
                m.d.ss += stall_pending.eq(1)

        #
        # Delivery path.
        #
        cur_len   = Signal(range(MPS + 1))
        word_idx  = Signal(range(WORDS + 1))
        # As the IN endpoint's: the packet's words still to deliver, kept with flags for none and
        # one left, and whether it's short (ends the transfer), so that `ready` meets no compares.
        words_left = Signal(range(WORDS + 1))
        no_words   = Signal()
        one_word   = Signal()
        short      = Signal()

        with m.If(consumed):
            m.d.ss += read_pos.eq(read_pos + 1)

        with m.FSM(domain="ss"):
            with m.State("IDLE"):
                m.d.comb += read_port.addr.eq(Cat(C(0, WORD_BITS), slot(read_pos)))
                with m.If((occupied != 0) & ~interface.ep_reset):
                    length = lengths[slot(read_pos)]
                    m.d.ss += [
                        cur_len     .eq(length),
                        word_idx    .eq(0),
                        words_left  .eq((length + 3) >> 2),
                        no_words    .eq(length == 0),
                        one_word    .eq((length != 0) & (length <= 4)),
                        short       .eq(length != MPS),
                    ]
                    with m.If(lengths[slot(read_pos)] == 0):
                        m.d.comb += [self.zlp_received.eq(1), consumed.eq(1)]
                        if self._end:
                            # With `end`, the ZLP is also an `end` beat, which carries no data (the
                            # output register is empty here: the last packet's words were taken).
                            m.d.ss += [out_stream.end.eq(1), out_stream.first.eq(0), out_stream.last.eq(0)]
                            m.next = "END"
                    with m.Else():
                        m.next = "DELIVER"

            with m.State("DELIVER"):
                m.d.comb += delivering.eq(1)
                advance = ~out_stream.valid.any() | out_stream.ready
                m.d.comb += read_port.addr.eq(Cat(word_idx[:WORD_BITS], slot(read_pos)))
                with m.If(advance):
                    with m.If(~no_words):
                        last_word = one_word
                        m.d.comb += read_port.addr.eq(Cat((word_idx + 1)[:WORD_BITS], slot(read_pos)))
                        m.d.ss += [
                            word_idx            .eq(word_idx + 1),
                            words_left          .eq(words_left - 1),
                            no_words            .eq(one_word),
                            one_word            .eq(words_left == 2),
                            out_stream.payload  .eq(read_port.data),
                            out_stream.first    .eq(word_idx == 0),
                            # A short packet ends the transfer.
                            out_stream.last     .eq(last_word & short),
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
                        m.d.ss += out_stream.valid.eq(0)
                        m.d.comb += consumed.eq(1)
                        m.next = "IDLE"

            if self._end:
                # END -- an `end` beat is held until it's taken.
                with m.State("END"):
                    with m.If(out_stream.ready):
                        m.d.ss += out_stream.end.eq(0)
                        m.next = "IDLE"

        return m
