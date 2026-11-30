#
# This file is part of LUNA.
#
# Copyright (c) 2020 Great Scott Gadgets <info@greatscottgadgets.com>
# SPDX-License-Identifier: BSD-3-Clause

""" Gateware for working with abstract endpoints. """

import functools
import operator

from amaranth         import Signal, Elaboratable, Module, Cat, unsigned
from amaranth.lib        import stream, wiring
from amaranth.lib.wiring import In, Out, connect, flipped

from .packet          import DataCRCInterface, InterpacketTimerInterface, TokenDetectorInterface
from .packet          import HandshakeExchangeInterface
from .request         import ClearEndpointHaltInterface
from ...stream        import stream_eq
from ...stream.future import Packet
from ...utils.bus     import OneHotMultiplexer
from ...utils         import unflipped


class EndpointInterface(wiring.PureInterface):
    """ Interface that connects a USB endpoint module to a USB device.

    Many non-control endpoints won't need to use the latter half of this structure;
    it will be automatically removed by the relevant synthesis tool.

    Attributes
    ----------
    tokenizer: TokenDetectorInterface, to detector
        Interface to our TokenDetector; notifies us of USB tokens.

    rx: amaranth.lib.stream.Interface, input stream to endpoint
        The bytes received for this endpoint (always ready).
    rx_active: Signal(), input to endpoint
        Asserted while a packet is being received on :attr:`rx`.
    rx_complete: Signal(), input to endpoint
        Strobe that indicates that the concluding rx-stream was valid (CRC check passed).
    rx_ready_for_response: Signal(), input to endpoint
        Strobe that indicates that we're ready to respond to a complete transmission.
        Indicates that an interpacket delay has passed after an `rx_complete` strobe.
    rx_invalid: Signal(), input to endpoint
        Strobe that indicates that the concluding rx-stream was invalid (CRC check failed).
    rx_pid_toggle: Signal(), input to endpoint
        Value for the data PID toggle; 0 indicates we're receiving a DATA0; 1 indicates Data1.

    tx: amaranth.lib.stream.Interface, output stream from endpoint
        Transmit interface for this endpoint, of :class:`~luna.gateware.stream.future.Packet`
        payloads: each packet runs from a ``first`` byte to a ``last`` one, with ``valid`` held
        throughout (a USB transmitter can't pause); ``last`` with ``valid`` but without ``first`` is
        a zero-length packet.
    tx_pid_toggle: Signal(2), output from endpoint
        Value for the data PID toggle; 0 indicates we'll send DATA0; 1 indicates DATA1.
        2 indicates we'll send DATA2, while 3 indicates we'll send DATAM.

    handshakes_in: HandshakeExchangeInterface, input to endpoint
        Carries handshakes detected from the host.
    handshakes_out: HandshakeExchangeInterface, output from endpoint
        Carries handshakes generate by this endpoint.

    speed: Signal(2), input to endpoint
        The device's current operating speed. Should be a USBSpeed enumeration value --
        0 for high, 1 for full, 2 for low.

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

    endpoint_halted_out: Signal(32), output from (control) endpoint
        Set for each halted endpoint (bit 2 x number + direction, IN: 1), which responds with STALL
        [USB2.0: 9.4.5]. Every endpoint receives it as :attr:`endpoint_halted_in`.
    endpoint_toggle_reset_out: Signal(32), output from (control) endpoint
        Strobed to reset an endpoint's data toggle to DATA0 (bits as above). Every endpoint
        receives it as :attr:`endpoint_toggle_reset_in`.

    test_mode_changed: Signal(), output from (control) endpoint
        Strobed to enter test mode :attr:`new_test_mode` [USB2.0: 7.1.20].
    new_test_mode: Signal(3), output from (control) endpoint
        The test selector (1: Test_J, 2: Test_K, 3: Test_SE0_NAK, 4: Test_Packet).

    timer: InterpacketTimerInterface
        Interface to our interpacket timer.
    data_crc: DataCRCInterface
        Control connection for our data-CRC unit.

    Directions are given from the device's point of view.
    """

    class Signature(wiring.Signature):
        """ Signature of a :class:`EndpointInterface`, from the device's point of view. """

        def __init__(self):
            super().__init__({
                "data_crc":                  Out(DataCRCInterface.Signature()),
                "tokenizer":                 Out(TokenDetectorInterface.Signature()),
                "timer":                     Out(InterpacketTimerInterface.Signature()),

                "speed":                     Out(2),

                "active_address":            Out(7),
                "address_changed":           In(1),
                "new_address":               In(7),

                "active_config":             Out(8),
                "config_changed":            In(1),
                "new_config":                In(8),

                "clear_endpoint_halt_out":   In(ClearEndpointHaltInterface),
                "clear_endpoint_halt_in":    Out(ClearEndpointHaltInterface),

                "endpoint_halted_out":       In(32),
                "endpoint_halted_in":        Out(32),
                "endpoint_toggle_reset_out": In(32),
                "endpoint_toggle_reset_in":  Out(32),

                "test_mode_changed":         In(1),
                "new_test_mode":             In(3),

                "rx":                        Out(stream.Signature(8, always_ready=True)),
                "rx_active":                 Out(1),
                "rx_complete":               Out(1),
                "rx_ready_for_response":     Out(1),
                "rx_invalid":                Out(1),
                "rx_pid_toggle":             Out(2),

                "tx":                        In(stream.Signature(Packet(unsigned(8)))),
                "tx_pid_toggle":             In(2),

                "handshakes_in":             Out(HandshakeExchangeInterface.Signature()),
                "handshakes_out":            In(HandshakeExchangeInterface.Signature()),
                # (Unused.)
                "issue_stall":               In(1),
            })

        def __eq__(self, other):
            return type(other) is type(self)

        def create(self, *, path=None, src_loc_at=0):
            return EndpointInterface(signature=self, path=path, src_loc_at=1 + src_loc_at)


    def __init__(self, *, signature=None, path=None, src_loc_at=0):
        super().__init__(signature or self.Signature(), path=path, src_loc_at=1 + src_loc_at)


class USBEndpointMultiplexer(wiring.Component):
    """ Multiplexes access to the resources shared between multiple endpoint interfaces.

    Interfaces are added using :attr:`add_interface`.

    Attributes
    ----------

    shared: EndpointInterface
        The post-multiplexer endpoint interface.
    """

    def __init__(self):

        super().__init__({
            "shared": In(EndpointInterface.Signature()),
        })

        #
        # Internals
        #
        self._interfaces = []


    def add_interface(self, interface: EndpointInterface):
        """ Adds a EndpointInterface to the multiplexer.

        Arbitration is not performed; it's expected only one endpoint will be
        driving the transmit lines at a time.
        """
        self._interfaces.append(unflipped(interface))


    def _multiplex_signals(self, m, *, when, multiplex, sub_bus=None):
        """ Helper that creates a simple priority-encoder multiplexer.

        Parmeters
        ---------
        when: str
            The name of the interface signal that indicates that the `multiplex` signals should be
            selected for output. If this signals should be multiplexed, it should be included in `multiplex`.
        multiplex: iterable(str)
            The names of the interface signals to be multiplexed.
        """

        def get_signal(interface, name):
            """ Fetches an interface signal by name / sub_bus. """

            if sub_bus:
                bus = getattr(interface, sub_bus)
                return getattr(bus, name)
            else:
                return  getattr(interface, name)


        # We're building an if-elif tree; so we should start with an If entry.
        conditional = m.If

        for interface in self._interfaces:
            condition = get_signal(interface, when)

            with conditional(condition):

                # Connect up each of our signals.
                for signal_name in multiplex:

                    # Get the actual signals for our input and output...
                    driving_signal = get_signal(interface,   signal_name)
                    target_signal  = get_signal(self.shared, signal_name)

                    # ... and connect them.
                    m.d.comb += target_signal   .eq(driving_signal)

            # After the first element, all other entries should be created with Elif.
            conditional = m.Elif


    def or_join_interface_signals(self, m, signal_for_interface):
        """ Joins together a set of signals on each interface by OR'ing the signals together. """

        # Find the value of all of our pre-mux signals OR'd together...
        all_signals = (signal_for_interface(i) for i in self._interfaces)
        or_value = functools.reduce(operator.__or__, all_signals, 0)

        # ... and tie it to our post-mux signal.
        m.d.comb += signal_for_interface(self.shared).eq(or_value)


    def elaborate(self, platform):
        m = Module()
        shared = unflipped(self.shared)  # (From the device's point of view.)

        #
        # Pass through signals being routed -to- our pre-mux interfaces.
        #
        for interface in self._interfaces:
            # Detectors.
            connect(m, shared.handshakes_in, flipped(interface.handshakes_in))
            connect(m, shared.tokenizer,     flipped(interface.tokenizer))

            m.d.comb += [

                # CRC and timer shared signals interface.
                interface.data_crc.crc           .eq(shared.data_crc.crc),
                interface.timer.tx_allowed       .eq(shared.timer.tx_allowed),
                interface.timer.tx_timeout       .eq(shared.timer.tx_timeout),
                interface.timer.rx_timeout       .eq(shared.timer.rx_timeout),

                interface.clear_endpoint_halt_in .eq(shared.clear_endpoint_halt_out),
                interface.endpoint_halted_in        .eq(shared.endpoint_halted_out),
                interface.endpoint_toggle_reset_in  .eq(shared.endpoint_toggle_reset_out),

                # Rx interface.
                interface.rx.valid               .eq(shared.rx.valid),
                interface.rx.payload             .eq(shared.rx.payload),
                interface.rx_active              .eq(shared.rx_active),
                interface.rx_complete            .eq(shared.rx_complete),
                interface.rx_ready_for_response  .eq(shared.rx_ready_for_response),
                interface.rx_invalid             .eq(shared.rx_invalid),
                interface.rx_pid_toggle          .eq(shared.rx_pid_toggle),

                # State signals.
                interface.speed                  .eq(shared.speed),
                interface.active_config          .eq(shared.active_config),
                interface.active_address         .eq(shared.active_address)
            ]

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
        self._multiplex_signals(m,
            when='test_mode_changed',
            multiplex=['test_mode_changed', 'new_test_mode']
        )

        # Connect up our transmit interface.
        m.submodules.tx_mux = tx_mux = OneHotMultiplexer(
            interface_type=stream.Signature(Packet(unsigned(8))).create,
            mux_signals=(lambda tx: tx.p.data,),
            or_signals=('valid', lambda tx: tx.p.first, lambda tx: tx.p.last),
            pass_signals=('ready',)
        )
        tx_mux.add_interfaces(i.tx for i in self._interfaces)
        m.d.comb += stream_eq(self.shared.tx, tx_mux.output)

        # OR together all of our handshake-generation requests...
        self.or_join_interface_signals(m, lambda interface : interface.handshakes_out.ack)
        self.or_join_interface_signals(m, lambda interface : interface.handshakes_out.nak)
        self.or_join_interface_signals(m, lambda interface : interface.handshakes_out.stall)

        # ... our CRC start signals...
        self.or_join_interface_signals(m, lambda interface : interface.data_crc.start)

        # ... and our timer start signals.
        self.or_join_interface_signals(m, lambda interface : interface.timer.start)

        self.or_join_interface_signals(m, lambda interface : interface.clear_endpoint_halt_out.enable)
        self.or_join_interface_signals(m, lambda interface : interface.clear_endpoint_halt_out.direction)
        self.or_join_interface_signals(m, lambda interface : interface.clear_endpoint_halt_out.number)
        self.or_join_interface_signals(m, lambda interface : interface.endpoint_halted_out)
        self.or_join_interface_signals(m, lambda interface : interface.endpoint_toggle_reset_out)

        # Finally, connect up our transmit PID select.
        conditional = m.If

        # We'll connect our PID toggle to whichever interface has a valid transmission going.
        past_valid  = Signal(len(self._interfaces))
        m.d.usb    += past_valid.eq(Cat(interface.tx.valid for interface in self._interfaces))
        for i, interface in enumerate(self._interfaces):
            with conditional(interface.tx.valid | past_valid[i]):
                m.d.comb += shared.tx_pid_toggle.eq(interface.tx_pid_toggle)

            conditional = m.Elif

        return m
