#
# This file is part of LUNA.
#
# Copyright (c) 2020 Great Scott Gadgets <info@greatscottgadgets.com>
# SPDX-License-Identifier: BSD-3-Clause
""" Endpoint abstractions for USB3. """

import operator
import functools

from amaranth import *
from amaranth.lib        import stream, wiring
from amaranth.lib.wiring import In, Out, connect, flipped

from .transaction import HandshakeGeneratorInterface, HandshakeReceiverInterface

from ..link.data   import DataHeaderPacket
from ....utils.bus import OneHotMultiplexer
from ....stream    import stream_eq
from ....stream.future import Packet
from ....utils     import unflipped

class SuperSpeedEndpointInterface(wiring.PureInterface):
    """ Interface that connects a USB3 endpoint module to a USB device.

    Many non-control endpoints won't need to use the latter half of this structure;
    it will be automatically removed by the relevant synthesis tool.

    Attributes
    ----------
    rx: amaranth.lib.stream.Interface, input stream to endpoint
        Receive interface for this endpoint, of :class:`~luna.gateware.stream.future.Packet` payloads
        with a 4-bit ``mask`` of the valid bytes of each word. This stream's ``ready`` signal is ignored.
    rx_header: DataHeaderPacket(), input to endpoint
        The header associated with the packet currently being received.
    rx_complete: Signal(), input to endpoint
        Strobe that indicates that the concluding rx-stream was valid (CRC check passed).
    rx_invalid: Signal(), input to endpoint
        Strobe that indicates that the concluding rx-stream was invalid (CRC check failed).
    rx_new_header: Signal(), input to endpoint
        Strobe; indicates that a new header is available on rx_header.

    tx: amaranth.lib.stream.Interface, output stream from endpoint
        Transmit interface for this endpoint, of Packet payloads with a 4-bit ``mask`` of the valid
        bytes of each word. This stream's ``valid`` must remain high for
        an entire packet; and it must respect the transmitter's ``ready`` signal.
    tx_zlp: Signal(), output from endpoint
        Strobe; when pulsed, triggers sending of a zero-length packet.
    tx_length: Signal(range(1024 + 1)), output from endpoint
        The length of the packet to be transmitted; required for generating its header.
    tx_endpoint_number: Signal(4), output from endpoint
        The endpoint number associated with the active transmission.
    tx_sequence_number: Signal(4), output from endpoint
        The sequence number associated with the active transmission.
    tx_direction: Signal(), output from endpoint
        The direction associated with the active transmission; used for control endpoints.

    active_address: Signal(7), input to endpoint
        Contains the device's current address.
    address_changed: Signal(), output from endpoint.
        Strobe; pulses high when the device's address should be changed.
    new_address: Signal(7), output from endpoint
        When :attr:`address_changed` is high, this field contains the address that should be adopted.

    active_config: Signal(8), input to endpoint
        The configuration number of the active configuration.
    config_changed: Signal(), output from endpoint
        Strobe; pulses high when the device's configuration should be changed.
    new_config: Signal(8)
        When `config_changed` is high, this field contains the configuration that should be applied.

    Directions are given from the protocol layer's point of view.
    """

    class Signature(wiring.Signature):
        """ Signature of a :class:`SuperSpeedEndpointInterface`, from the protocol layer's point of view. """

        def __init__(self):
            super().__init__({
                # Data packet reception.
                "rx":                        Out(stream.Signature(Packet(unsigned(32), mask=4))),
                "rx_header":                 Out(DataHeaderPacket.get_layout()),
                "rx_complete":               Out(1),
                "rx_invalid":                Out(1),
                "rx_new_header":             Out(1),

                # Data packet transmission.
                "tx":                        In(stream.Signature(Packet(unsigned(32), mask=4))),
                "tx_zlp":                    In(1),
                "tx_length":                 In(range(1024 + 1)),
                "tx_endpoint_number":        In(4),
                "tx_sequence_number":        In(5),
                "tx_direction":              In(1, init=1),
                "tx_end_of_burst":           In(1),

                # Transmitter arbitration: an endpoint that drives `tx_request` (it would start a packet or
                # ZLP now) starts one exactly when `tx_idle` is high too.
                "tx_request":                In(1),
                "tx_idle":                   Out(1),

                # Handshaking / transaction packet exchange.
                "handshakes_out":            Out(HandshakeGeneratorInterface.Signature()),
                "handshakes_in":             Out(HandshakeReceiverInterface.Signature()),

                # Endpoint state.
                "ep_reset":                  Out(1),

                # Halted endpoints, and sequence number reset strobes; one bit per endpoint, 2 x number +
                # direction (IN: 1).
                "ep_halted":                 Out(32),
                "ep_sequence_reset":         Out(32),

                # Typically only used for control endpoints.
                # Halt and sequence reset state for every endpoint, as above.
                "endpoint_halted":           In(32),
                "endpoint_sequence_reset":   In(32),

                "active_address":            Out(7),
                "address_changed":           In(1),
                "new_address":               In(7),

                "active_config":             Out(8),
                "config_changed":            In(1),
                "new_config":                In(8),
            })

        def __eq__(self, other):
            return type(other) is type(self)

        def create(self, *, path=None, src_loc_at=0):
            return SuperSpeedEndpointInterface(signature=self, path=path, src_loc_at=1 + src_loc_at)


    def __init__(self, *, signature=None, path=None, src_loc_at=0):
        super().__init__(signature or self.Signature(), path=path, src_loc_at=1 + src_loc_at)


class SuperSpeedEndpointMultiplexer(wiring.Component):
    """ Multiplexes access to the resources shared between multiple endpoint interfaces.

    Interfaces are added using :attr:`add_interface`.

    Attributes
    ----------

    shared: SuperSpeedEndpointInterface
        The post-multiplexer endpoint interface.
    """

    def __init__(self):

        super().__init__({
            "shared":                In(SuperSpeedEndpointInterface.Signature()),
        })

        #
        # Internals
        #
        self._interfaces = []


    def add_interface(self, interface: SuperSpeedEndpointInterface):
        """ Adds a EndpointInterface to the multiplexer.

        Later interfaces take priority. The transmitter is arbitrated between endpoints that drive
        ``tx_request``; others are expected to transmit only when no other endpoint is.
        """
        self._interfaces.append(unflipped(interface))


    def _multiplex_signals(self, m, *, when, multiplex):
        """ Helper that creates a simple priority-encoder multiplexer.

        Parmeters
        ---------
        when: str
            The name of the interface signal that indicates that the `multiplex` signals should be
            selected for output. If this signals should be multiplexed, it should be included in `multiplex`.
        multiplex: iterable(str)
            The names of the interface signals to be multiplexed.
        """

        # We're building an if-elif tree; so we should start with an If entry.
        conditional = m.If

        for interface in self._interfaces:
            condition = getattr(interface, when)

            with conditional(condition):

                # Connect up each of our signals.
                for signal_name in multiplex:

                    # Get the actual signals for our input and output...
                    driving_signal = getattr(interface,   signal_name)
                    target_signal  = getattr(self.shared, signal_name)

                    # ... and connect them.
                    m.d.comb += target_signal   .eq(driving_signal)

            # After the first element, all other entries should be created with Elif.
            conditional = m.Elif



    def elaborate(self, platform):
        m = Module()
        shared = unflipped(self.shared)  # (From the protocol layer's point of view.)

        #
        # Pass through signals being routed -to- our pre-mux interfaces.
        #
        # Register the endpoint reset: `config_changed` is decoded combinationally from a received
        # TP, and fans out to every endpoint's state (125MHz timing).
        ep_reset = Signal()
        m.d.ss += ep_reset.eq(shared.config_changed)

        # Endpoint halt / sequence resets, from the control endpoint(s); registered (likewise).
        halted, sequence_reset = C(0, 32), C(0, 32)
        for interface in self._interfaces:
            halted         = halted | interface.endpoint_halted
            sequence_reset = sequence_reset | interface.endpoint_sequence_reset
        ep_halted         = Signal(32)
        ep_sequence_reset = Signal(32)
        m.d.ss += [ep_halted.eq(halted), ep_sequence_reset.eq(sequence_reset)]

        for interface in self._interfaces:
            # Handshake exchange.
            connect(m, shared.handshakes_in, flipped(interface.handshakes_in))

            m.d.comb += [

                # Rx interface.
                *stream_eq(interface.rx, shared.rx, ready=False),
                interface.rx_header              .eq(shared.rx_header),
                interface.rx_complete            .eq(shared.rx_complete),
                interface.rx_invalid             .eq(shared.rx_invalid),
                interface.rx_new_header          .eq(shared.rx_new_header),

                # State signals.
                interface.ep_reset               .eq(ep_reset),
                interface.ep_halted              .eq(ep_halted),
                interface.ep_sequence_reset      .eq(ep_sequence_reset),
                interface.active_config          .eq(shared.active_config),
                interface.active_address         .eq(shared.active_address)
            ]

        #
        # Multiplex each of our transmit interfaces.
        #
        # An endpoint owns the transmitter for a whole packet, as the transmitter ends one when its
        # stream's `valid` drops. The highest-priority requester is granted it (`tx_idle`), and owns
        # it until the transmitter has left idle and returned. Requests and starts are registered,
        # keeping the endpoints off each other's paths and off ours (125MHz timing). Endpoints that
        # don't request it (the control endpoint's data stage) take it while it has no owner, and
        # hold off grants.
        tx_requests = Signal(len(self._interfaces))
        tx_started  = Signal(len(self._interfaces))  # One-hot: the endpoint that started last cycle.
        tx_owner    = Signal(len(self._interfaces))  # One-hot, while `tx_busy`.
        tx_busy     = Signal()
        tx_left     = Signal()                       # The transmitter has left idle since the start.
        m.d.ss += tx_requests.eq(Cat(interface.tx_request for interface in self._interfaces))

        tx_released = tx_busy & tx_left & shared.tx_idle
        tx_free     = shared.tx_idle & (~tx_busy | tx_released) & ~tx_started.any() & \
            ~Cat(interface.tx.valid for interface in self._interfaces).any()
        for index, interface in enumerate(self._interfaces):
            m.d.comb += interface.tx_idle.eq(tx_free & tx_requests[index] & ~tx_requests[index + 1:].any())
            m.d.ss   += tx_started[index].eq(interface.tx_idle & interface.tx_request)
        with m.If(tx_started.any()):
            m.d.ss += [tx_busy.eq(1), tx_left.eq(0), tx_owner.eq(tx_started)]
        with m.Elif(tx_released):
            m.d.ss += tx_busy.eq(0)
        with m.Elif(~shared.tx_idle):
            m.d.ss += tx_left.eq(1)

        def connect_tx(interface):
            m.d.comb += [
                *stream_eq(shared.tx, interface.tx),
                shared.tx_zlp              .eq(interface.tx_zlp),
                shared.tx_direction        .eq(interface.tx_direction),
                shared.tx_endpoint_number  .eq(interface.tx_endpoint_number),
                shared.tx_sequence_number  .eq(interface.tx_sequence_number),
                shared.tx_length           .eq(interface.tx_length),
                shared.tx_end_of_burst     .eq(interface.tx_end_of_burst),
            ]

        # Only the selected interface sees `ready`.
        tx_selected = Mux(tx_busy, tx_owner, tx_started)
        with m.If(tx_busy | tx_started.any()):
            for index, interface in enumerate(self._interfaces):
                with m.If(tx_selected[index]):
                    connect_tx(interface)
        with m.Else():
            conditional = m.If
            for interface in reversed(self._interfaces):
                with conditional(interface.tx.valid | interface.tx_zlp):
                    connect_tx(interface)
                conditional = m.Elif


        #
        # Multiplex each of our handshake-out interfaces.
        #
        # Endpoints can hold a request until its `done`, which comes once the link layer takes the
        # TP. The interface whose request is forwarded (the latest added wins) keeps the generator
        # until then, and only it sees `done`. (That can't come in the cycle a request is first
        # forwarded, so it isn't routed then: 125MHz timing.)
        handshake_owner = Signal(len(self._interfaces))  # One-hot; zero when none.
        with m.If(handshake_owner == 0):
            conditional = m.If
            for index, interface in reversed(list(enumerate(self._interfaces))):
                handshakes_out = interface.handshakes_out
                with conditional(handshakes_out.send_ack | handshakes_out.send_stall |
                                 handshakes_out.send_nrdy | handshakes_out.send_erdy):
                    m.d.comb += [getattr(shared.handshakes_out, name).eq(getattr(handshakes_out, name))
                        for name in HandshakeGeneratorInterface.REQUEST_FIELDS]
                    m.d.ss   += handshake_owner.eq(1 << index)
                conditional = m.Elif
        with m.Else():
            for index, interface in enumerate(self._interfaces):
                with m.If(handshake_owner[index]):
                    connect(m, shared.handshakes_out, flipped(interface.handshakes_out))
            with m.If(shared.handshakes_out.done):
                m.d.ss += handshake_owner.eq(0)


        #
        # Multiplex the signals being routed -from- our pre-mux interface.
        #
        self._multiplex_signals(m,
            when='address_changed',
            multiplex=['address_changed', 'new_address']
        )
        self._multiplex_signals(m,
            when='config_changed',
            multiplex=['config_changed', 'new_config']
        )


        return m
