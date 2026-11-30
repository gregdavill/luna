#
# This file is part of LUNA.
#
# Copyright (c) 2020 Great Scott Gadgets <info@greatscottgadgets.com>
# SPDX-License-Identifier: BSD-3-Clause

""" Endpoint interfaces for working with streams.

The endpoint interfaces in this module provide endpoint interfaces suitable for
connecting streams to USB endpoints.
"""

from amaranth       import Elaboratable, Module, Signal
from amaranth.lib        import wiring
from amaranth.lib.wiring import In, Out, connect, flipped

from ..endpoint     import EndpointInterface
from ...stream      import StreamInterface, USBOutStreamBoundaryDetector
from ....stream.future import stream_port, luna_stream, StreamToRFC61
from ..transfer     import USBInTransferManager
from ....memory     import TransactionalizedFIFO
from ....utils          import unflipped


class USBStreamInEndpoint(wiring.Component):
    """ Endpoint interface that transmits a simple data stream to a host.

    This interface is suitable for a single bulk or interrupt endpoint.

    This endpoint interface will automatically generate ZLPs when a stream packet would end without
    a short data packet. If the stream's ``last`` signal is tied to zero, then a continuous stream of
    maximum-length-packets will be sent with no inserted ZLPs.

    The ``flush`` input may be asserted to to cause all pending data to be transmitted as soon as
    possible. When ``flush`` is asserted, packets of varying length will be sent as needed, according
    to the data available.

    With ``end``, a transfer can also be ended after its data has been sent into the stream: an
    ``end`` beat, which carries no data, sends the packet being filled as a short packet, or a ZLP
    if it's empty (after a full packet, or for a transfer with no data).

    This implementation is double buffered; and can store a single packets worth of data while transmitting
    a second packet.


    Attributes
    ----------
    stream: StreamInterface, input stream
        Full-featured stream interface that carries the data we'll transmit to the host.

    flush: Signal(), input
        Assert to cause all pending data to be transmitted as soon as possible.

    discard: Signal(), input
        Assert to cause all pending data to be discarded.

    interface: EndpointInterface
        Communications link to our USB device.


    Parameters
    ----------
    endpoint_number: int
        The endpoint number (not address) this endpoint should respond to.
    max_packet_size: int
        The maximum packet size for this endpoint. Should match the wMaxPacketSize provided in the
        USB endpoint descriptor.
    stream_api: "luna" or "amaranth"
        Whether :attr:``stream`` is a LUNA stream (the default) or an ``amaranth.lib.stream`` stream of
        :class:`~luna.gateware.stream.future.Packet` payloads (``first``, ``last`` and ``data``).
    end: bool
        With ``stream_api="amaranth"``: whether the payload has an ``end`` flag, for ``end`` beats.
    """


    def __init__(self, *, endpoint_number, max_packet_size, stream_api="luna", end=False):

        self._endpoint_number = endpoint_number
        self._max_packet_size = max_packet_size
        self._stream_api      = stream_api
        self._end             = end

        super().__init__({
            "stream":    stream_port(In, stream_api=stream_api, end=end),
            "interface": In(EndpointInterface.Signature()),
            "flush":     In(1),
            "discard":   In(1),
        })


    def elaborate(self, platform):
        m = Module()
        interface = unflipped(self.interface)  # (From the device's point of view.)
        stream    = luna_stream(m, self.stream, stream_api=self._stream_api, end=self._end)

        # Create our transfer manager, which will be used to sequence packet transfers for our stream.
        m.submodules.tx_manager = tx_manager = USBInTransferManager(self._max_packet_size, end=self._end)

        # Check there has been a ClearFeature(ENDPOINT_HALT) request address to this endpoint.
        clear_endpoint_halt = \
            interface.clear_endpoint_halt_in.enable & \
            interface.clear_endpoint_halt_in.direction & \
            (interface.clear_endpoint_halt_in.number == self._endpoint_number)

        # Our halt and data toggle reset state, from the control endpoint.
        state_bit    = self._endpoint_number * 2 + 1
        halted       = interface.endpoint_halted_in[state_bit]
        toggle_reset = clear_endpoint_halt | interface.endpoint_toggle_reset_in[state_bit]

        # While halted, we STALL IN tokens [USB2.0: 9.4.5]; the transfer manager ignores them, and
        # keeps its data.
        endpoint_targeted = (interface.tokenizer.endpoint == self._endpoint_number)
        stall_requested   = halted & endpoint_targeted & interface.tokenizer.is_in & \
            interface.tokenizer.ready_for_response

        m.d.comb += [

            # Always generate ZLPs; in order to pass along when stream packets terminate.
            tx_manager.generate_zlps    .eq(1),

            # We want to handle packets only that target our endpoint number (and while not halted).
            tx_manager.active           .eq(endpoint_targeted & ~halted),

            # Connect up our transfer manager to our input stream, flush and discard control...
            tx_manager.transfer_stream  .stream_eq(stream),
            tx_manager.flush            .eq(self.flush),
            tx_manager.discard          .eq(self.discard),

            # ... and data-toggle reset (clear endpoint halt, configuration / interface changes)...
            tx_manager.reset_sequence   .eq(toggle_reset),

            # ... and our output stream...
            interface.tx                .stream_eq(tx_manager.packet_stream),
            interface.tx_pid_toggle     .eq(tx_manager.data_pid),

            # ... and connect through our handshake requests.
            interface.handshakes_out.ack   .eq(tx_manager.handshakes_out.ack),
            interface.handshakes_out.nak   .eq(tx_manager.handshakes_out.nak),
            interface.handshakes_out.stall .eq(tx_manager.handshakes_out.stall | stall_requested),
            interface.handshakes_out.nyet  .eq(tx_manager.handshakes_out.nyet),
        ]

        # ... and our token/handshake signals.
        connect(m, interface.tokenizer,     tx_manager.tokenizer)
        connect(m, interface.handshakes_in, tx_manager.handshakes_in)

        return m



class USBMultibyteStreamInEndpoint(wiring.Component):
    """ Endpoint interface that transmits a simple data stream to a host.

    This interface is suitable for a single bulk or interrupt endpoint.

    This variant accepts streams with payload sizes that are a multiple of one byte; data is always
    transmitted to the host in little-endian byte order.

    This endpoint interface will automatically generate ZLPs when a stream packet would end without
    a short data packet. If the stream's ``last`` signal is tied to zero, then a continuous stream of
    maximum-length-packets will be sent with no inserted ZLPs.

    This implementation is double buffered; and can store a single packets worth of data while transmitting
    a second packet.


    Attributes
    ----------
    stream: StreamInterface, input stream
        Full-featured stream interface that carries the data we'll transmit to the host.
    interface: EndpointInterface
        Communications link to our USB device.


    Parameters
    ----------
    byte_width: int
        The number of bytes to be accepted at once.
    endpoint_number: int
        The endpoint number (not address) this endpoint should respond to.
    max_packet_size: int
        The maximum packet size for this endpoint. Should match the wMaxPacketSize provided in the
        USB endpoint descriptor.
    stream_api: "luna" or "amaranth"
        Whether :attr:``stream`` is a LUNA stream (the default) or an ``amaranth.lib.stream`` stream of
        :class:`~luna.gateware.stream.future.Packet` payloads (``first``, ``last`` and ``data``).
    end: bool
        With ``stream_api="amaranth"``: whether the payload has an ``end`` flag, for ``end`` beats
        (see :class:`USBStreamInEndpoint`).
    """
    def __init__(self, *, byte_width, endpoint_number, max_packet_size, stream_api="luna", end=False):
        self._byte_width      = byte_width
        self._endpoint_number = endpoint_number
        self._max_packet_size = max_packet_size
        self._stream_api      = stream_api
        self._end             = end

        super().__init__({
            "stream":    stream_port(In, stream_api=stream_api, payload_width=byte_width * 8, end=end),
            "interface": In(EndpointInterface.Signature()),
        })


    def elaborate(self, platform):
        m = Module()

        # Create our core, single-byte-wide endpoint, and attach it directly to our interface. With
        # `end`, it takes `end` beats too, on an Amaranth stream, which we drive as a LUNA one.
        if self._end:
            m.submodules.stream_ep = stream_ep = USBStreamInEndpoint(
                endpoint_number=self._endpoint_number,
                max_packet_size=self._max_packet_size,
                stream_api="amaranth", end=True
            )
            m.submodules.byte_adapter = byte_adapter = StreamToRFC61(end=True)
            connect(m, byte_adapter.source, stream_ep.stream)
        else:
            m.submodules.stream_ep = stream_ep = USBStreamInEndpoint(
                endpoint_number=self._endpoint_number,
                max_packet_size=self._max_packet_size
            )
        stream_ep.interface = self.interface

        # Create semantic aliases for byte-wise and word-wise streams;
        # so the code below reads more clearly.
        byte_stream = byte_adapter.sink if self._end else stream_ep.stream
        word_stream = luna_stream(m, self.stream, stream_api=self._stream_api, payload_width=self._byte_width * 8,
                                  end=self._end)

        # We'll put each word to be sent through an shift register
        # that shifts out words a byte at a time.
        data_shift = Signal.like(word_stream.payload)

        # Latched versions of our first and last signals.
        first_latched = Signal()
        last_latched  = Signal()

        # Count how many bytes we have left to send.
        bytes_to_send = Signal(range(0, self._byte_width + 1))

        # Always provide our inner transmitter with the least byte of our shift register.
        m.d.comb += byte_stream.payload.eq(data_shift[0:8])

        def take_word(next_state=None):
            """ Takes the word on our word stream: one to shift out, or, with `end`, an `end` beat. """
            def load():
                m.d.usb += [
                    data_shift         .eq(word_stream.payload),
                    first_latched      .eq(word_stream.first),
                    last_latched       .eq(word_stream.last),

                    bytes_to_send      .eq(self._byte_width - 1),
                ]
                if next_state is not None:
                    m.next = next_state

            if self._end:
                with m.If(word_stream.end):
                    m.next = "END"
                with m.Else():
                    load()
            else:
                load()


        with m.FSM(domain="usb"):

            # IDLE: transmitter is waiting for input
            with m.State("IDLE"):
                m.d.comb += word_stream.ready.eq(1)

                # Once we get a send request, fill in our shift register, and start shifting.
                with m.If(word_stream.valid):
                    take_word("TRANSMIT")


            # TRANSMIT: actively send each of the bytes of our word
            with m.State("TRANSMIT"):
                m.d.comb += byte_stream.valid.eq(1)

                # Once the byte-stream is accepting our input...
                with m.If(byte_stream.ready):
                    is_first_byte = (bytes_to_send == self._byte_width - 1)
                    is_last_byte  = (bytes_to_send == 0)

                    # Pass through our First and Last signals, but only on the first and
                    # last bytes of our word, respectively.
                    m.d.comb += [
                        byte_stream.first  .eq(first_latched & is_first_byte),
                        byte_stream.last   .eq(last_latched  & is_last_byte)
                    ]

                    # ... if we have bytes left to send, move to the next one.
                    with m.If(bytes_to_send > 0):
                        m.d.usb += [
                            bytes_to_send .eq(bytes_to_send - 1),
                            data_shift    .eq(data_shift[8:]),
                        ]

                    # Otherwise, complete the frame.
                    with m.Else():
                        m.d.comb += word_stream.ready.eq(1)

                        # If we still have data to send, move to the next byte...
                        with m.If(word_stream.valid):
                            take_word()

                        # ... otherwise, move to our idle state.
                        with m.Else():
                            m.next = "IDLE"

            if self._end:
                # END: pass an `end` beat on to our byte-wide endpoint.
                with m.State("END"):
                    m.d.comb += [
                        byte_stream.valid  .eq(1),
                        byte_stream.end    .eq(1),
                    ]
                    with m.If(byte_stream.ready):
                        m.next = "IDLE"


        return m



class USBStreamOutEndpoint(wiring.Component):
    """ Endpoint interface that receives data from the host, and produces a simple data stream.

    This interface is suitable for a single bulk or interrupt endpoint.


    Attributes
    ----------
    stream: StreamInterface, output stream
        Full-featured stream interface that carries the data we've received from the host. ``first``
        is asserted with the first byte of each transfer, and ``last`` with the last byte of a short
        packet, which ends a transfer. A transfer that ends on a packet boundary ends with a
        zero-length packet, which carries no byte to mark; with ``end``, it puts an ``end`` beat on
        the stream. (One that ends on a packet boundary without a ZLP can't be seen.)
    interface: EndpointInterface
        Communications link to our USB device.

    Parameters
    ----------
    endpoint_number: int
        The endpoint number (not address) this endpoint should respond to.
    max_packet_size: int
        The maximum packet size for this endpoint. If this there isn't `max_packet_size` space in
        the endpoint buffer, this endpoint will NAK (or participate in the PING protocol.)
    buffer_size: int, optional
        The total amount of data we'll keep in the buffer; typically two max-packet-sizes or more.
        Defaults to twice the maximum packet size.
    stream_api: "luna" or "amaranth"
        Whether :attr:``stream`` is a LUNA stream (the default) or an ``amaranth.lib.stream`` stream of
        :class:`~luna.gateware.stream.future.Packet` payloads (``first``, ``last`` and ``data``).
    end: bool
        With ``stream_api="amaranth"``: whether the payload has an ``end`` flag. Each zero-length
        packet received is then delivered, in order with the data, as a transfer with ``end`` set
        and no data (``first`` and ``last`` are clear), which ends the host's transfer.
    """


    def __init__(self, *, endpoint_number, max_packet_size, buffer_size=None, stream_api="luna", end=False):
        self._endpoint_number = endpoint_number
        self._max_packet_size = max_packet_size
        self._stream_api      = stream_api
        self._end             = end
        self._buffer_size = buffer_size if (buffer_size is not None) else (self._max_packet_size * 2 - 1)

        super().__init__({
            "stream":    stream_port(Out, stream_api=stream_api, end=end),
            "interface": In(EndpointInterface.Signature()),
        })


    def elaborate(self, platform):
        m = Module()

        stream    = luna_stream(m, self.stream, stream_api=self._stream_api, end=self._end)
        interface = unflipped(self.interface)  # (From the device's point of view.)
        tokenizer = interface.tokenizer

        #
        # Internal state.
        #

        # Stores the data toggle value we expect.
        expected_data_toggle = Signal()

        # Stores whether we've had a receive overflow; held until the next token, so we NAK.
        overflow = Signal()

        # Stores whether we had room for a max-size packet at the OUT token; if not, we NAK.
        # This is our only flow control at full speed, which has no PING.
        space_at_token = Signal()

        # Stores a count of received bytes in the current packet.
        rx_cnt = Signal(range(self._max_packet_size))

        # Stores whether we're in the middle of a transfer.
        transfer_active = Signal()

        # Stores whether the current packet has carried data; a zero-length packet carries none.
        packet_has_data = Signal()

        #
        # Receiver logic.
        #

        # Create a version of our receive stream that has added `first` and `last` signals, which we'll use
        # internally as our main stream.
        m.submodules.boundary_detector = boundary_detector = USBOutStreamBoundaryDetector()
        connect(m, interface.rx, boundary_detector.unprocessed_stream)
        m.d.comb += [
            boundary_detector.unprocessed_stream_active  .eq(interface.rx_active),
            boundary_detector.complete_in                .eq(interface.rx_complete),
            boundary_detector.invalid_in                 .eq(interface.rx_invalid),
        ]

        rx       = boundary_detector.processed_stream
        rx_first = rx.p.first
        rx_last  = rx.p.last

        # Create a Rx FIFO.
        # Each entry is a byte and its `last` and `first` flags; with `end`, also an `end` flag.
        m.submodules.fifo = fifo = TransactionalizedFIFO(width=11 if self._end else 10, depth=self._buffer_size,
            name="rx_fifo", domain="usb")


        #
        # Create some basic conditionals that will help us make decisions.
        #

        endpoint_number_matches  = (tokenizer.endpoint == self._endpoint_number)
        targeting_endpoint       = endpoint_number_matches & tokenizer.is_out

        expected_pid_match       = (interface.rx_pid_toggle == expected_data_toggle)
        sufficient_space         = (fifo.space_available >= self._max_packet_size)

        ping_response_requested  = endpoint_number_matches & tokenizer.is_ping & tokenizer.ready_for_response
        data_response_requested  = targeting_endpoint & tokenizer.is_out & interface.rx_ready_for_response

        # While halted, we STALL OUT and PING tokens, and accept no data [USB2.0: 9.4.5].
        halted                   = interface.endpoint_halted_in[self._endpoint_number * 2]
        stall_requested          = halted & (ping_response_requested | data_response_requested)
        ping_response_requested  = ping_response_requested & ~halted
        data_response_requested  = data_response_requested & ~halted

        okay_to_receive          = targeting_endpoint & expected_pid_match & space_at_token & ~halted
        data_is_lost             = okay_to_receive & rx.valid & fifo.full
        data_accepted            = okay_to_receive & ~data_is_lost & ~overflow
        should_skip              = targeting_endpoint & ~expected_pid_match

        full_packet              = rx_cnt == self._max_packet_size - 1

        # A zero-length packet we accept ends the transfer [USB2.0: 5.8.3].
        zlp_accepted             = targeting_endpoint & interface.rx_complete & ~packet_has_data & \
                                   okay_to_receive & ~overflow

        # We write each byte of an accepted packet to our FIFO, and keep the packet if it finishes
        # with a valid CRC and no overflow.
        data_write               = okay_to_receive & rx.valid & ~fifo.full
        write_en                 = data_write
        write_commit             = targeting_endpoint & boundary_detector.complete_out & ~overflow
        last_flag                = rx_last & ~full_packet
        first_flag               = rx_first & ~transfer_active

        if self._end:
            # A zero-length packet we accept writes an `end` entry, committed on the next cycle (a
            # commit takes the writes made before its cycle).
            end_written = Signal()
            m.d.usb += end_written.eq(zlp_accepted)
            m.d.comb += fifo.write_data[10].eq(zlp_accepted)
            write_en     = write_en | zlp_accepted
            write_commit = write_commit | end_written
            last_flag    = last_flag & ~zlp_accepted
            first_flag   = first_flag & ~zlp_accepted

            # The entry's `end` flag goes out with it. (Only from an entry: what the FIFO's memory
            # holds where it's empty is a stale entry, or one not yet committed.)
            m.d.comb += stream.end.eq(fifo.read_data[10] & ~fifo.empty)

        m.d.comb += [

            # We'll always populate our FIFO directly from the receive stream; but we'll also include our
            # "short packet detected" signal, as this indicates that we're detecting the last byte of a transfer.
            fifo.write_data[0:8] .eq(rx.p.data),
            fifo.write_data[8]   .eq(last_flag),
            fifo.write_data[9]   .eq(first_flag),
            fifo.write_en        .eq(write_en),

            # We'll keep data if our packet finishes with a valid CRC and no overflow; and discard it otherwise.
            fifo.write_commit    .eq(write_commit),
            fifo.write_discard   .eq(targeting_endpoint & (boundary_detector.invalid_out | (boundary_detector.complete_out & overflow))),

            # We'll ACK each packet if it's received correctly; _or_ if we skipped the packet
            # due to a PID sequence mismatch. If we get a PID sequence mismatch, we assume that
            # we missed a previous ACK from the host; and ACK without accepting data [USB 2.0: 8.6.3].
            interface.handshakes_out.ack  .eq(
                (data_response_requested & data_accepted) |
                (ping_response_requested & sufficient_space) |
                (data_response_requested & should_skip)
            ),

            # We'll NAK any time we want to accept a packet, but we don't have enough room.
            interface.handshakes_out.nak  .eq(
                (data_response_requested & ~data_accepted & ~should_skip) |
                (ping_response_requested & ~sufficient_space)
            ),

            # ... and STALL while halted.
            interface.handshakes_out.stall .eq(stall_requested),

            # Our stream data always comes directly out of the FIFO; and is valid
            # whenever our FIFO actually has data for us to read.
            stream.valid      .eq(~fifo.empty),
            stream.payload    .eq(fifo.read_data[0:8]),

            # Our `last` bit comes directly from the FIFO; and we know a `first` bit immediately
            # follows a `last` one.
            stream.last       .eq(fifo.read_data[8]),
            stream.first      .eq(fifo.read_data[9]),

            # Move to the next byte in the FIFO whenever our stream is advaced.
            fifo.read_en      .eq(stream.ready),
            fifo.read_commit  .eq(1)
        ]

        # Count bytes in packet.
        with m.If(data_write):
            m.d.usb += rx_cnt.eq(rx_cnt + 1)

            # Set the transfer active flag depending on whether this is a full packet.
            with m.If(rx_last):
                m.d.usb += transfer_active.eq(full_packet)

        # A zero-length packet carries no last byte, but it ends the transfer all the same.
        with m.If(zlp_accepted):
            m.d.usb += transfer_active.eq(0)

        # Note whether the current packet carries data, from its first byte to the next token.
        with m.If(interface.rx.valid):
            m.d.usb += packet_has_data.eq(1)
        with m.Elif(tokenizer.new_token):
            m.d.usb += packet_has_data.eq(0)

        # Sample our FIFO space at each OUT token for us.
        with m.If(tokenizer.new_token & endpoint_number_matches & tokenizer.is_out):
            m.d.usb += space_at_token.eq(sufficient_space)

        # We'll set the overflow flag if we're receiving data we don't have room for.
        with m.If(data_is_lost):
            m.d.usb += overflow.eq(1)

        # We'll clear the overflow flag on the next token, once the handshake has NAK'd the packet.
        with m.Elif(tokenizer.new_token):
            m.d.usb += overflow.eq(0)

        # We'll clear the byte counter when the packet is done.
        with m.If(fifo.write_commit | fifo.write_discard):
            m.d.usb += rx_cnt.eq(0)

        # We'll toggle our DATA PID each time we issue an ACK to the host [USB 2.0: 8.6.2].
        with m.If(data_response_requested & data_accepted):
            m.d.usb += expected_data_toggle.eq(~expected_data_toggle)

        # If there has been a ClearFeature(ENDPOINT_HALT) request address to this endpoint...
        clear_endpoint_halt = \
            self.interface.clear_endpoint_halt_in.enable & \
            ~self.interface.clear_endpoint_halt_in.direction & \
            (self.interface.clear_endpoint_halt_in.number == self._endpoint_number)

        # ... or the data toggle is reset (configuration / interface changes) ...
        toggle_reset = clear_endpoint_halt | \
            self.interface.endpoint_toggle_reset_in[self._endpoint_number * 2]

        with m.If(toggle_reset):
            # ... reset the expected data toggle.
            m.d.usb += expected_data_toggle.eq(0)


        return m
