#
# This file is part of LUNA.
#
# Copyright (c) 2020 Great Scott Gadgets <info@greatscottgadgets.com>
# SPDX-License-Identifier: BSD-3-Clause
""" Low-level USB3 transciever gateware -- control transfer components. """

from amaranth import *
from amaranth.lib        import stream, wiring
from amaranth.lib.wiring import In, Out, connect, flipped

from usb_protocol.emitters    import DeviceDescriptorCollection
from usb_protocol.types       import USBRequestType, USBDirection

from ....stream               import stream_eq
from ....stream.future        import Packet
from ..protocol.endpoint      import SuperSpeedEndpointInterface
from ..application.request    import SuperSpeedRequestHandlerInterface, SuperSpeedSetupDecoder
from ..application.request    import SuperSpeedRequestHandlerMultiplexer, StallOnlyRequestHandler
from ..request.standard       import StandardRequestHandler
from ....utils                import unflipped


class USB3ControlEndpoint(wiring.Component):
    """ Gateware that manages control request data progression.

    This class is used by creating one or more *request handler* modules; which define how requests
    are handled. These handlers can be bound using :attr:`add_request_handler`.

    For convenience, this module can also automatically be populated with a ``StandardRequestHandler``
    via the :attr:`add_standard_request_handlers`.

    Attributes
    ----------
    interface: SuperSpeedEndpointInterface
        The interface from this endpoint to the core device hardware.

    Parameters
    ----------
        endpoint_number: int, optional
            The endpoint number for this control interface; defaults to (and almost always should
            be) zero.
    """

    def __init__(self, *, endpoint_number=0):
        self._endpoint_number = endpoint_number

        # List of the modules that will handle control requests.
        self._request_handlers = []

        super().__init__({
            "interface":             In(SuperSpeedEndpointInterface.Signature()),
        })



    def add_request_handler(self, request_handler):
        """ Adds a ControlRequestHandler module to this control endpoint.

        No arbitration is performed between request handlers; so it's important
        that request handlers not overlap in the requests they handle.
        """
        self._request_handlers.append(request_handler)


    def add_standard_request_handlers(self, descriptors: DeviceDescriptorCollection, **kwargs):
        """ Adds a handlers for the standard USB requests.

        This will handle all Standard-type requests, except those matched by a ``skiplist``; so any
        additional request handlers must not handle other Standard requests.

        Keyword arguments (``skiplist``) are passed on to ``StandardRequestHandler``. A skiplisted
        request needs another handler. Once that handler is added, requests that aren't Standard
        are no longer stalled automatically: add a ``StallOnlyRequestHandler`` for them.
        """
        handler = StandardRequestHandler(descriptors, **kwargs)
        self._request_handlers.append(handler)
        # Exposed so the design can read its state: U1/U2 enables, SET_SEL latencies, isochronous delay.
        self.standard_request_handler = handler


    def elaborate(self, platform):
        m = Module()

        # Shortcuts.
        interface      = unflipped(self.interface)  # (From the protocol layer's point of view.)
        handshakes_out = self.interface.handshakes_out
        handshakes_in  = self.interface.handshakes_in


        #
        # Convenience feature:
        #
        # If we have -only- a standard request handler, automatically add a handler that will
        # stall all other requests.
        #
        single_handler = (len(self._request_handlers) == 1)
        if (single_handler and isinstance(self._request_handlers[0], StandardRequestHandler)):

            # Add a handler that will stall any non-standard request.
            stall_condition = lambda setup : setup.type != USBRequestType.STANDARD
            self.add_request_handler(StallOnlyRequestHandler(stall_condition))




        #
        # Setup packet decoder.
        #
        m.submodules.setup_decoder = setup_decoder = SuperSpeedSetupDecoder()
        m.d.comb += [
            *stream_eq(setup_decoder.sink, interface.rx, ready=False),
            setup_decoder.header_in  .eq(interface.rx_header),

        ]

        # Register the packet's verdict, the data receiver's combinational CRC check, before it
        # enables the setup packet's registers (125MHz timing). The decoder waits for it.
        m.d.ss += [
            setup_decoder.rx_good    .eq(interface.rx_complete),
            setup_decoder.rx_bad     .eq(interface.rx_invalid),
        ]


        #
        # Request handler interfacing.
        #

        # Multiplex the output of each of our request handlers.
        m.submodules.request_mux = request_mux = SuperSpeedRequestHandlerMultiplexer()
        request_interface = unflipped(request_mux.shared)

        # Add each of our handlers to the endpoint; and add it to our mux.
        for handler in self._request_handlers:

            # Create a display name for the handler...
            name = handler.__class__.__name__
            if hasattr(m.submodules, name):
                name = f"{name}_{id(handler)}"

            # ... and add it.
            m.submodules[name] = handler
            request_mux.add_interface(handler.interface)


        # To simplify the request-handler interface, we'll only pass through our Rx stream
        # when the most recently header packet targets our endpoint number. Registered, the stream
        # with its verdict and header (a cycle late, together): the receive path in front of us is
        # deep, and the handlers answer the end of the data (`rx.valid` falling) combinationally,
        # with handshakes that go on through both multiplexers (125MHz timing).
        m.d.ss += [
            request_interface.rx.valid     .eq(0),
            request_interface.rx.p.mask    .eq(0),
            request_interface.rx_complete  .eq(0),
            request_interface.rx_invalid   .eq(0),
            request_interface.rx_header    .eq(interface.rx_header),
        ]
        with m.If(interface.rx_header.endpoint_number == self._endpoint_number):
            m.d.ss += [
                *stream_eq(request_interface.rx, interface.rx, ready=False),
                request_interface.rx_complete  .eq(interface.rx_complete),
                request_interface.rx_invalid   .eq(interface.rx_invalid),
            ]

        # The remainder of our signals are always hooked up.
        connect(m, interface.handshakes_in,  flipped(request_interface.handshakes_in))
        connect(m, interface.handshakes_out, flipped(request_interface.handshakes_out))
        m.d.comb += [
            # Transmit (the stream and its length: below). Note that our transmit direction is always
            # set to OUT; even though we're sending data to the host, per [USB3.2r1: 8.12.2].
            interface.tx_sequence_number   .eq(0),
            interface.tx_endpoint_number   .eq(self._endpoint_number),
            interface.tx_direction         .eq(USBDirection.OUT),

            # Address / config management.
            request_interface.active_config.eq(interface.active_config),
            interface.address_changed      .eq(request_interface.address_changed),
            interface.new_address          .eq(request_interface.new_address),

            interface.config_changed       .eq(request_interface.config_changed),
            interface.new_config           .eq(request_interface.new_config),

            # Endpoint halt / sequence state, for the other endpoints.
            interface.endpoint_halted          .eq(request_interface.endpoint_halted),
            interface.endpoint_sequence_reset  .eq(request_interface.endpoint_sequence_reset),

        ]

        #
        # Transmit: through a two-entry (skid) buffer, with the packet length alongside each word. A
        # handler's `valid` then ends in a register, and its `ready` is one: otherwise the endpoint
        # multiplexer, which picks the control endpoint by its `valid`, and our request multiplexer,
        # which routes `ready` by the handlers' `valid`, form one path from a handler's state back
        # into it (125MHz timing).
        #
        tx_in       = request_interface.tx
        tx_out      = interface.tx
        skid        = stream.Signature(Packet(unsigned(32), mask=4)).create()
        skid_length = Signal.like(interface.tx_length)
        skid_full   = Signal()
        m.d.comb += tx_in.ready.eq(~skid_full)

        with m.If(~tx_out.valid | tx_out.ready):
            with m.If(skid_full):
                m.d.ss += [
                    *stream_eq(tx_out, skid, ready=False),
                    interface.tx_length  .eq(skid_length),
                    skid_full            .eq(0),
                ]
            with m.Else():
                m.d.ss += [
                    *stream_eq(tx_out, tx_in, ready=False),
                    interface.tx_length  .eq(request_interface.tx_length),
                ]
        with m.Elif(tx_in.valid & ~skid_full):
            m.d.ss += [
                *stream_eq(skid, tx_in, ready=False),
                skid_length              .eq(request_interface.tx_length),
                skid_full                .eq(1),
            ]

        # A SETUP abandons the request in progress: drop any of its words still buffered here, as
        # the standard request handler drops its own.
        with m.If(setup_decoder.packet.received):
            m.d.ss += [tx_out.valid.eq(0), tx_out.p.mask.eq(0), skid_full.eq(0)]


        #
        # Data sequence handling.
        #

        #
        # SETUP stage handling.
        #

        # Our setup stage is easy: we just pass through our setup packet through to the request handlers...
        m.d.comb += request_interface.setup.eq(setup_decoder.packet)

        # ... and then ACK any SETUP packet that comes through, as we're required to [USB3.2r1: 8.12.2].
        # Note that our SETUP sequence number needs to be `1`.
        with m.If(setup_decoder.packet.received):
            m.d.comb += [
                handshakes_out.retry_required   .eq(0),
                handshakes_out.next_sequence    .eq(1),
                handshakes_out.send_ack         .eq(1),
            ]


        # Always set the endpoint number in our handshakes.
        m.d.comb += handshakes_out.endpoint_number  .eq(self._endpoint_number),

        # ... and NumP 1: an ACK with NumP 0 to a SETUP would flow-control the transfer until an
        # ERDY [USB3.2r1: 8.12.2], which we never send.
        m.d.comb += handshakes_out.number_of_packets.eq(1)

        #
        # DATA stage handling.
        #
        is_to_us    = (handshakes_in.endpoint_number == self._endpoint_number)
        is_in_token = (handshakes_in.number_of_packets != 0)

        # Pass through any IN tokens as data requests to our request handlers. Registered, as the
        # status requests below: they're decoded combinationally from the link layer's header queue,
        # and the handlers answer them combinationally (125MHz timing).
        m.d.ss += request_interface.data_requested.eq(handshakes_in.ack_received & is_to_us & is_in_token)


        #
        # STATUS stage handling.
        #
        m.d.ss += request_interface.status_requested.eq(handshakes_in.status_received)

        return m
