#
# This file is part of LUNA.
#
# SPDX-License-Identifier: BSD-3-Clause
""" SuperSpeed isochronous stream endpoints [USB3.2r1: 8.12.6]. """

from amaranth import *
from amaranth.lib.fifo import SyncFIFOBuffered
from amaranth.lib        import wiring
from amaranth.lib.wiring import In, Out
from usb_protocol.types import USBDirection

from ...stream           import SuperSpeedStreamInterface
from ....stream.future   import stream_port, luna_stream
from ..protocol.endpoint import SuperSpeedEndpointInterface
from ....memory          import TransactionalizedFIFO
from ....utils           import unflipped


class SuperSpeedIsochronousStreamInEndpoint(wiring.Component):
    """ Isochronous IN endpoint: a stream of words, sent in MaxPacketSize data packets.

    The host requests packets with ACK TPs [USB3.2r1: 8.12.6.1]; we send NumP data packets from its
    sequence number on, with no handshakes or retries: full packets while one is buffered, else a
    zero-length packet. The last packet of the service interval (sequence number
    ``packets_per_interval`` - 1, or a zero-length packet) has LPF set.

    Attributes
    ----------
    stream: SuperSpeedStreamInterface(), input stream
        The data to send, a word (``valid`` 0b1111) at a time; ``first`` / ``last`` are ignored.
    interface: SuperSpeedEndpointInterface
        To the device's endpoint multiplexer.

    Parameters
    ----------
    endpoint_number: int
    max_packet_size: int
        wMaxPacketSize (a multiple of 4; 1024 for more than one packet per service interval).
    packets_per_interval: int
        Packets per service interval: (bMaxBurst + 1) x (Mult + 1) of the endpoint companion
        descriptor; at most 32, as LPF is found by sequence number.
    buffer_packets: int
        Packets buffered (at least 1).
    stream_api: "luna" or "amaranth"
        Whether :attr:``stream`` is a LUNA stream (the default) or an ``amaranth.lib.stream`` stream of
        :class:`~luna.gateware.stream.future.Packet` payloads, with a 4-bit ``mask`` of the valid bytes
        in place of the LUNA stream's 4-bit ``valid``.
    """

    def __init__(self, *, endpoint_number, max_packet_size=1024, packets_per_interval=1, buffer_packets=2,
                 stream_api="luna"):
        self._stream_api           = stream_api
        assert max_packet_size % 4 == 0 and 0 < max_packet_size <= 1024
        if not 1 <= packets_per_interval <= 32:
            raise ValueError(f"packets_per_interval must be 1 to 32, not {packets_per_interval}")
        self._endpoint_number      = endpoint_number
        self._max_packet_size      = max_packet_size
        self._packets_per_interval = packets_per_interval
        self._buffer_packets       = buffer_packets

        super().__init__({
            "stream":                stream_port(In, stream_api=stream_api, luna_signature=SuperSpeedStreamInterface.Signature(),
                                                 payload_width=32, valid_width=4),
            "interface":             In(SuperSpeedEndpointInterface.Signature()),
            "packets_sent":          Out(32),
            "zlps_sent":             Out(32),
        })

        # Statistics: packets sent, and zero-length packets sent for want of data.

    def elaborate(self, platform):
        m = Module()
        interface    = unflipped(self.interface)  # (From the protocol layer's point of view.)
        handshakes   = interface.handshakes_in
        out_stream   = interface.tx
        stream       = luna_stream(m, self.stream, stream_api=self._stream_api, payload_width=32, valid_width=4)
        WORDS        = self._max_packet_size // 4

        # The packet buffer: words, read out a packet at a time.
        fifo = SyncFIFOBuffered(width=32, depth=WORDS * self._buffer_packets)
        m.submodules.fifo = DomainRenamer("ss")(fifo)
        m.d.comb += [
            fifo.w_data      .eq(stream.data),
            fifo.w_en        .eq(stream.valid.all()),
            stream.ready     .eq(fifo.w_rdy),
        ]
        packet_ready = fifo.r_level >= WORDS

        # Requests: an ACK TP for us (IN) asks for NumP packets from Seq Num. Latched; applied when
        # we're between packets (the latest one, if several).
        request = handshakes.ack_received & (handshakes.endpoint_number == self._endpoint_number) & \
            (handshakes.direction == USBDirection.IN)
        request_pending = Signal()
        request_nump    = Signal(5)
        request_seq     = Signal(5)
        pending  = Signal(range(32))
        sequence = Signal(5)
        reset    = interface.ep_reset

        m.d.comb += [
            interface.tx_direction        .eq(USBDirection.IN),
            interface.tx_endpoint_number  .eq(self._endpoint_number),
            interface.tx_sequence_number  .eq(sequence),
            interface.tx_length           .eq(self._max_packet_size),
        ]
        # LPF: the service interval's last packet.
        last_of_interval = (sequence == self._packets_per_interval - 1)

        word = Signal(range(WORDS + 1))
        with m.FSM(domain="ss"):

            # IDLE -- between packets: take a new request, or send the next packet once we're
            # granted the data transmitter.
            with m.State("IDLE"):
                with m.If(request_pending):
                    m.d.ss += [pending.eq(request_nump), sequence.eq(request_seq), request_pending.eq(0)]
                with m.Elif(pending != 0):
                    m.d.comb += interface.tx_request.eq(1)
                    with m.If(interface.tx_idle & packet_ready):
                        m.d.ss += word.eq(0)
                        m.next = "SEND_PACKET"
                    with m.Elif(interface.tx_idle):
                        m.next = "SEND_ZLP"

            # SEND_ZLP -- nothing to send: a zero-length packet, the interval's last.
            with m.State("SEND_ZLP"):
                m.d.comb += [
                    interface.tx_zlp           .eq(1),
                    interface.tx_length        .eq(0),
                    interface.tx_end_of_burst  .eq(1),
                ]
                m.d.ss   += [pending.eq(0), self.zlps_sent.eq(self.zlps_sent + 1)]
                m.next = "IDLE"

            # SEND_PACKET -- a full packet, straight from the buffer (all of it is there).
            with m.State("SEND_PACKET"):
                m.d.comb += interface.tx_end_of_burst.eq(last_of_interval)
                advance = ~out_stream.valid.any() | out_stream.ready
                with m.If(advance):
                    with m.If(word != WORDS):
                        m.d.comb += fifo.r_en.eq(1)
                        m.d.ss += [
                            word                .eq(word + 1),
                            out_stream.payload  .eq(fifo.r_data),
                            out_stream.first    .eq(word == 0),
                            out_stream.last     .eq(word == WORDS - 1),
                            out_stream.valid    .eq(0b1111),
                        ]
                    with m.Else():
                        # (`pending` is 0 if an endpoint reset came during the packet.)
                        m.d.ss += [
                            out_stream.valid   .eq(0),
                            pending            .eq(Mux(last_of_interval | (pending == 0), 0, pending - 1)),
                            sequence           .eq(sequence + 1),
                            self.packets_sent  .eq(self.packets_sent + 1),
                        ]
                        m.next = "IDLE"

        # (After the FSM: a request in the cycle one is applied isn't lost.)
        with m.If(request):
            m.d.ss += [request_pending.eq(1), request_nump.eq(handshakes.number_of_packets),
                request_seq.eq(handshakes.next_sequence)]
        with m.If(reset):
            m.d.ss += [request_pending.eq(0), pending.eq(0)]

        return m


class SuperSpeedIsochronousStreamOutEndpoint(wiring.Component):
    """ Isochronous OUT endpoint: data packets for us delivered to a stream.

    The host just sends data packets [8.12.6.1]: no handshakes, no retries. A packet is delivered
    once received intact (its CRC); a corrupted one is dropped, and so is one that doesn't fit the
    buffer (`dropped`).

    Attributes
    ----------
    stream: SuperSpeedStreamInterface(), output stream
        The received data: words, ``valid`` the bytes in each; ``first`` / ``last`` mark packets.
    interface: SuperSpeedEndpointInterface
    packets: Signal(32), output
        Packets delivered.
    dropped: Signal(32), output
        Packets dropped (corrupted, or no room).

    Parameters
    ----------
    stream_api: "luna" or "amaranth"
        Whether :attr:``stream`` is a LUNA stream (the default) or an ``amaranth.lib.stream`` stream of
        :class:`~luna.gateware.stream.future.Packet` payloads, with a 4-bit ``mask`` of the valid bytes
        in place of the LUNA stream's 4-bit ``valid``.
    """

    def __init__(self, *, endpoint_number, max_packet_size=1024, buffer_packets=2, stream_api="luna"):
        self._stream_api      = stream_api
        self._endpoint_number = endpoint_number
        self._max_packet_size = max_packet_size
        self._buffer_packets  = buffer_packets

        super().__init__({
            "stream":                stream_port(Out, stream_api=stream_api, luna_signature=SuperSpeedStreamInterface.Signature(),
                                                 payload_width=32, valid_width=4),
            "interface":             In(SuperSpeedEndpointInterface.Signature()),
            "packets":               Out(32),
            "dropped":               Out(32),
        })

    def elaborate(self, platform):
        m = Module()
        interface = unflipped(self.interface)  # (From the protocol layer's point of view.)
        header    = interface.rx_header
        rx        = interface.rx
        stream    = luna_stream(m, self.stream, stream_api=self._stream_api, payload_width=32, valid_width=4)
        WORDS     = self._max_packet_size // 4

        # Words, with their valid bytes and packet boundaries: data(32) valid(4) first last.
        m.submodules.fifo = fifo = TransactionalizedFIFO(width=38, depth=WORDS * self._buffer_packets,
            domain="ss")

        # A packet is ours from its header (with its first word) to its verdict.
        for_us = Signal()
        room   = Signal()
        header_for_us = ((header.endpoint_number == self._endpoint_number) &
                         (header.direction == USBDirection.OUT) & ~header.setup)
        with m.If(interface.rx_new_header):
            m.d.ss += [for_us.eq(header_for_us), room.eq(fifo.space_available >= WORDS)]
        receiving = Mux(interface.rx_new_header, header_for_us, for_us)
        accepting = Mux(interface.rx_new_header, fifo.space_available >= WORDS, room)

        m.d.comb += [
            fifo.write_data  .eq(Cat(rx.data, rx.valid, rx.first, rx.last)),
            fifo.write_en    .eq(receiving & accepting & rx.valid.any() & ~fifo.full),
            fifo.write_commit.eq(for_us & room & interface.rx_complete),
            fifo.write_discard.eq(for_us & room & interface.rx_invalid),
        ]
        with m.If(for_us & (interface.rx_complete | interface.rx_invalid)):
            m.d.ss += for_us.eq(0)
            with m.If(room & interface.rx_complete):
                m.d.ss += self.packets.eq(self.packets + 1)
            with m.Else():
                m.d.ss += self.dropped.eq(self.dropped + 1)

        # Out to the stream.
        m.d.comb += [
            stream.data        .eq(fifo.read_data[0:32]),
            stream.valid       .eq(Mux(fifo.empty, 0, fifo.read_data[32:36])),
            stream.first       .eq(fifo.read_data[36]),
            stream.last        .eq(fifo.read_data[37]),
            fifo.read_en       .eq(stream.ready & ~fifo.empty),
            fifo.read_commit   .eq(1),
        ]
        return m
