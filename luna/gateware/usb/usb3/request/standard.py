#
# This file is part of LUNA.
#
# Copyright (c) 2020 Great Scott Gadgets <info@greatscottgadgets.com>
# SPDX-License-Identifier: BSD-3-Clause
""" Standard, full-gateware control request handlers. """

from amaranth                 import *

from usb_protocol.types       import USBStandardRequests, USBRequestType, USBRequestRecipient
from usb_protocol.emitters    import DeviceDescriptorCollection

from ..application.request    import SuperSpeedRequestHandlerInterface
from ..application.descriptor import GetDescriptorHandler

from ...stream                import SuperSpeedStreamInterface
from ...request.standard      import endpoint_bit, parse_configurations
from ....utils                import falling_edge_detected


# Feature selectors [USB3.2r1: Table 9-7].
ENDPOINT_HALT    = 0
FUNCTION_SUSPEND = 0
U1_ENABLE        = 48
U2_ENABLE        = 49
LTM_ENABLE       = 50


class StandardRequestHandler(Elaboratable):
    """ Pure-gateware USB3 setup request handler. Implements the standard requests [USB3.2r1: 9.4].

    Handled: GET_STATUS (device: self powered, U1/U2/LTM enable; interface; endpoint: halt),
    CLEAR_FEATURE / SET_FEATURE (ENDPOINT_HALT, U1_ENABLE, U2_ENABLE, LTM_ENABLE, FUNCTION_SUSPEND),
    SET_ADDRESS, GET_DESCRIPTOR, GET_CONFIGURATION, SET_CONFIGURATION, GET_INTERFACE, SET_INTERFACE,
    SET_ISOCH_DELAY and SET_SEL (values kept on ``isochronous_delay`` and ``u1_sel`` ... ``u2_pel``).
    Others, or requests naming an interface or endpoint that isn't in the configuration, get a
    Request Error (STALL).

    Endpoint halt state is output on ``interface.endpoint_halted`` (a halted endpoint responds with
    STALL); ClearFeature(ENDPOINT_HALT) and SetInterface reset the endpoints' sequence numbers
    (``interface.endpoint_sequence_reset`` strobes) [9.4.5, 8.12.1]. SetConfiguration clears halts
    (and resets all endpoints, through ``config_changed``).

    Parameters
    ----------
    descriptors: DeviceDescriptorCollection
        The descriptors served by GET_DESCRIPTOR.
    skiplist: iterable of functions that accept a SetupPacket and return a condition
        Standard requests that this handler leaves to another one: a string descriptor generated
        at run time, for example.
    """

    def __init__(self, descriptors: DeviceDescriptorCollection, *, skiplist=()):
        self.descriptors = descriptors
        self._skiplist   = list(skiplist)
        configuration = parse_configurations(descriptors)
        self._interfaces   = configuration.interfaces or {}
        self._self_powered = configuration.self_powered

        #
        # I/O port
        #
        self.interface = SuperSpeedRequestHandlerInterface()

        # Device feature state (reported by GET_STATUS; for link power management).
        self.u1_enable  = Signal()
        self.u2_enable  = Signal()
        self.ltm_enable = Signal()

        # SET_ISOCH_DELAY [9.4.11]: the delay from the host to the device, in ns (wValue).
        self.isochronous_delay = Signal(16)
        # SET_SEL [9.4.12]: the system exit latencies U1SEL, U1PEL, U2SEL and U2PEL, in us.
        self.u1_sel = Signal(8)
        self.u1_pel = Signal(8)
        self.u2_sel = Signal(16)
        self.u2_pel = Signal(16)


    def handle_register_write_request(self, m, new_value_signal, write_strobe, stall_condition=0):
        """ Fills in the current state with a request handler meant to set a register.

        Parameters
        ----------
        new_value_signal: Signal of any size
            The signal to receive the new value to be applied to the relevant register.
        write_strobe: Signal()
            The signal which will be pulsed when new_value_signal contains a update.
        stall_condition:
            If provided, if this condition is true, the request will be STALL'd instead of acknowledged.
            """

        # Provide an response to the STATUS stage.
        with m.If(self.interface.status_requested):

            # If our stall condition is met, stall; otherwise, send an ACK.
            with m.If(stall_condition):
                m.d.comb += self.interface.handshakes_out.send_stall.eq(1)
            with m.Else():
                m.d.comb += self.interface.handshakes_out.send_ack.eq(1)

            m.d.comb += [
                write_strobe      .eq(1),
                new_value_signal  .eq(self.interface.setup.value[0:7])
            ]

            # ... and then return to idle.
            m.next = 'IDLE'


    def handle_simple_data_request(self, m, data, *, length=1):
        """ Fills in a given current state with a request that returns a given short piece of data.

        For e.g. GET_CONFIGURATION and GET_STATUS requests. The relevant data must fit within a word.

        Parameters
        ----------
        tx_stream: StreamInterface
            The transmit stream to drive.
        data: Amaranth value, or equivalent, up to 32b
            The data to be transmitted.
        valid_mask: Amaranth value, or equivalent, up to 4b
            The valid mask for the data to be transmitted. Should be 0b0001, 0b0011, 0b0111, or 0b1111.
        """

        # Create a simple mapping of our valid bits to lengths.
        # Slightly clearer than the arithmetic version. :)
        valid_bits_for_length = [0b0000, 0b0001, 0b0011, 0b0111, 0b1111]

        # Provide our output stream with our simple word, registered: it's only sent at the data
        # stage, and is otherwise on a path into the link layer (125MHz timing).
        tx_valid = Signal(4)
        tx_data  = Signal(32, name="simple_tx_data")
        m.d.ss   += tx_data.eq(data)
        m.d.comb += [
            self.interface.tx.valid   .eq(tx_valid),

            self.interface.tx.first   .eq(1),
            self.interface.tx.last    .eq(1),

            self.interface.tx.data    .eq(tx_data),
            self.interface.tx_length  .eq(length)
        ]

        # When data is requested, start sending.
        with m.If(self.interface.data_requested):
            m.d.ss += tx_valid.eq(valid_bits_for_length[length])

        # Once our transmitter has accepted data, stop sending.
        with m.If(self.interface.tx.ready):
            m.d.ss += tx_valid.eq(0)

        # ACK our status stage, when appropriate.
        with m.If(self.interface.status_requested):
            m.d.comb += self.interface.handshakes_out.send_ack.eq(1)
            m.next = 'IDLE'


    def handle_request_error(self, m):
        """ Fills in the current state with a Request Error: STALL the data or status stage. """
        data_received = falling_edge_detected(m, self.interface.rx.valid, domain="ss")
        with m.If(self.interface.data_requested | self.interface.status_requested | data_received):
            m.d.comb += self.interface.handshakes_out.send_stall.eq(1)
            m.next = 'IDLE'


    def elaborate(self, platform):
        m = Module()
        interface = self.interface

        # Create convenience aliases for our interface components.
        setup               = interface.setup
        handshake_generator = interface.handshakes_out

        # For all of our handshakes, set our next-sequence-number to one; as we never receive
        # packets, and ACKs should be seq=1.
        m.d.comb += handshake_generator.next_sequence.eq(1)


        #
        # Submodules
        #

        # Handler for Get Descriptor requests; responds with our various fixed descriptors.
        m.submodules.get_descriptor = get_descriptor_handler = GetDescriptorHandler(self.descriptors,
            usb_domain  = "ss",
            stream_type = SuperSpeedStreamInterface
        )
        m.d.comb += [
            get_descriptor_handler.value  .eq(setup.value),
            get_descriptor_handler.length .eq(setup.length),
        ]


        #
        # Device state: endpoint halts, alternate settings, device features.
        #
        configured = (interface.active_config != 0)

        halted = Signal(32)
        m.d.comb += interface.endpoint_halted.eq(halted)

        # Alternate settings, per interface with more than one.
        alternate = {number: Signal(8, name=f"alternate_setting_{number}")
            for number, settings in self._interfaces.items() if len(settings) > 1}

        # Endpoint addressed by wIndex (endpoint recipients).
        endpoint_address = setup.index[0:8]
        is_endpoint_zero = (endpoint_address & 0x7F) == 0
        endpoint_known   = Signal()
        all_endpoints = sorted({address for settings in self._interfaces.values()
            for endpoints in settings.values() for address in endpoints})
        if all_endpoints:
            with m.Switch(endpoint_address):
                for address in all_endpoints:
                    with m.Case(address):
                        m.d.comb += endpoint_known.eq(1)
        endpoint_index = Cat(endpoint_address[7], endpoint_address[0:4])

        # Interface addressed by wIndex (interface recipients).
        interface_number = setup.index[0:8]
        interface_known  = Signal()
        current_alternate = Signal(8)
        if self._interfaces:
            with m.Switch(interface_number):
                for number in self._interfaces:
                    with m.Case(number):
                        m.d.comb += interface_known.eq(1)
                        if number in alternate:
                            m.d.comb += current_alternate.eq(alternate[number])

        # SetConfiguration clears all endpoint halts (and alternate settings).
        with m.If(interface.config_changed):
            m.d.ss += halted.eq(0)
            m.d.ss += [signal.eq(0) for signal in alternate.values()]


        ##
        ## Handlers.
        ##

        # The requests handled here: Standard ones that aren't skiplisted. The decision gates every
        # output of the FSM, so it's registered as each SETUP arrives: a skiplist compares setup
        # packet fields, and in front of those outputs it doesn't meet 125MHz timing. IDLE uses
        # the combinational decision, to start on the SETUP itself.
        skipped = Const(0)
        for condition in self._skiplist:
            skipped = skipped | condition(setup)
        ours   = (setup.type == USBRequestType.STANDARD) & ~skipped
        ours_r = Signal()
        with m.If(setup.received):
            m.d.ss += ours_r.eq(ours)

        with m.If(ours_r | setup.received):
            with m.FSM(domain="ss"):

                # IDLE -- not handling any active request
                with m.State('IDLE'):

                    # If we've received a new setup packet, handle it.
                    with m.If(setup.received & ours):

                        # Select which standard packet we're going to handler.
                        with m.Switch(setup.request):

                            with m.Case(USBStandardRequests.GET_STATUS):
                                m.next = 'GET_STATUS'
                            with m.Case(USBStandardRequests.CLEAR_FEATURE):
                                m.next = 'CLEAR_FEATURE'
                            with m.Case(USBStandardRequests.SET_FEATURE):
                                m.next = 'SET_FEATURE'
                            with m.Case(USBStandardRequests.SET_ADDRESS):
                                m.next = 'SET_ADDRESS'
                            with m.Case(USBStandardRequests.SET_CONFIGURATION):
                                m.next = 'SET_CONFIGURATION'
                            with m.Case(USBStandardRequests.GET_DESCRIPTOR):
                                m.next = 'GET_DESCRIPTOR'
                            with m.Case(USBStandardRequests.GET_CONFIGURATION):
                                m.next = 'GET_CONFIGURATION'
                            with m.Case(USBStandardRequests.GET_INTERFACE):
                                m.next = 'GET_INTERFACE'
                            with m.Case(USBStandardRequests.SET_INTERFACE):
                                m.next = 'SET_INTERFACE'
                            with m.Case(USBStandardRequests.SET_ISOCH_DELAY):
                                m.next = 'SET_ISOCH_DELAY'
                            with m.Case(USBStandardRequests.SET_SEL):
                                m.next = 'SET_SEL'
                            with m.Default():
                                m.next = 'UNHANDLED'


                # GET_STATUS -- Fetch the status of the device, an interface or an endpoint [9.4.5].
                with m.State('GET_STATUS'):
                    status    = Signal(16)
                    status_ok = Signal()
                    with m.Switch(setup.recipient):
                        with m.Case(USBRequestRecipient.DEVICE):
                            m.d.comb += [
                                status_ok.eq(1),
                                status.eq(Cat(C(int(self._self_powered), 1), C(0, 1),
                                    self.u1_enable, self.u2_enable, self.ltm_enable)),
                            ]
                        with m.Case(USBRequestRecipient.INTERFACE):
                            # Function remote wake: not capable (zero).
                            m.d.comb += status_ok.eq(interface_known & configured)
                        with m.Case(USBRequestRecipient.ENDPOINT):
                            with m.If(is_endpoint_zero):
                                m.d.comb += status_ok.eq(1)
                            with m.Elif(endpoint_known & configured):
                                m.d.comb += [status_ok.eq(1), status.eq(halted.bit_select(endpoint_index, 1))]

                    # Only STANDARD_STATUS (PTM status isn't supported). Registered: it's decided
                    # long before the data stage (125MHz timing).
                    status_ok_r = Signal()
                    status_r    = Signal(16)
                    m.d.ss += [status_ok_r.eq(status_ok & (setup.value[0:8] == 0)), status_r.eq(status)]
                    with m.If(status_ok_r):
                        self.handle_simple_data_request(m, status_r, length=2)
                    with m.Else():
                        self.handle_request_error(m)


                # CLEAR_FEATURE / SET_FEATURE -- [9.4.1, 9.4.9].
                for state, setting in (('CLEAR_FEATURE', 0), ('SET_FEATURE', 1)):
                    with m.State(state):
                        feature_ok = Signal(name=f"{state.lower()}_ok")
                        with m.Switch(setup.recipient):
                            with m.Case(USBRequestRecipient.DEVICE):
                                with m.If(setup.value.matches(U1_ENABLE, U2_ENABLE, LTM_ENABLE)):
                                    m.d.comb += feature_ok.eq(configured & (setup.index == 0))
                            with m.Case(USBRequestRecipient.INTERFACE):
                                with m.If(setup.value == FUNCTION_SUSPEND):
                                    m.d.comb += feature_ok.eq(configured & interface_known)
                            with m.Case(USBRequestRecipient.ENDPOINT):
                                with m.If(setup.value == ENDPOINT_HALT):
                                    with m.If(is_endpoint_zero):
                                        # No functional stall on control endpoints: clearing is a
                                        # no-op; setting it is an error.
                                        m.d.comb += feature_ok.eq(setting == 0)
                                    with m.Else():
                                        m.d.comb += feature_ok.eq(configured & endpoint_known)

                        # (Registered, as GET_STATUS's.)
                        feature_ok_r = Signal(name=f"{state.lower()}_ok_r")
                        m.d.ss += feature_ok_r.eq(feature_ok)

                        with m.If(interface.status_requested):
                            with m.If(feature_ok_r):
                                m.d.comb += handshake_generator.send_ack.eq(1)
                                with m.Switch(setup.recipient):
                                    with m.Case(USBRequestRecipient.DEVICE):
                                        with m.Switch(setup.value):
                                            with m.Case(U1_ENABLE):
                                                m.d.ss += self.u1_enable.eq(setting)
                                            with m.Case(U2_ENABLE):
                                                m.d.ss += self.u2_enable.eq(setting)
                                            with m.Case(LTM_ENABLE):
                                                m.d.ss += self.ltm_enable.eq(setting)
                                    with m.Case(USBRequestRecipient.ENDPOINT):
                                        with m.If(~is_endpoint_zero):
                                            m.d.ss += halted.bit_select(endpoint_index, 1).eq(setting)
                                            # ClearFeature(ENDPOINT_HALT): the data sequence restarts
                                            # at zero, halted or not [9.4.5].
                                            if setting == 0:
                                                m.d.comb += interface.endpoint_sequence_reset.eq(
                                                    C(1, 32) << endpoint_index)
                            with m.Else():
                                m.d.comb += handshake_generator.send_stall.eq(1)
                            m.next = 'IDLE'

                        with m.If(interface.data_requested):
                            m.d.comb += handshake_generator.send_stall.eq(1)
                            m.next = 'IDLE'


                # SET_ADDRESS -- The host is trying to assign us an address.
                with m.State('SET_ADDRESS'):
                    self.handle_register_write_request(m, interface.new_address, interface.address_changed)


                # SET_CONFIGURATION -- The host is trying to select an active configuration.
                with m.State('SET_CONFIGURATION'):
                    # TODO: stall if we don't have a relevant configuration
                    self.handle_register_write_request(m, interface.new_config, interface.config_changed)


                # GET_DESCRIPTOR -- The host is asking for a USB descriptor -- for us to "self describe".
                with m.State('GET_DESCRIPTOR'):
                    m.d.comb += [
                        interface.tx                    .stream_eq(get_descriptor_handler.tx),
                        interface.tx_length             .eq(get_descriptor_handler.tx_length),

                        handshake_generator.send_stall  .eq(get_descriptor_handler.stall)
                    ]

                    # Respond to our data stage with a descriptor...
                    with m.If(interface.data_requested):
                        m.d.comb += get_descriptor_handler.start  .eq(1),

                    # ... and ACK our status stage.
                    with m.If(interface.status_requested):
                        m.d.comb += handshake_generator.send_ack.eq(1)
                        m.next = 'IDLE'


                # GET_CONFIGURATION -- The host is asking for the active configuration number.
                with m.State('GET_CONFIGURATION'):
                    self.handle_simple_data_request(m, interface.active_config)


                # GET_INTERFACE -- the alternate setting of an interface [9.4.4].
                with m.State('GET_INTERFACE'):
                    interface_ok_r = Signal()
                    alternate_r    = Signal(8)
                    m.d.ss += [interface_ok_r.eq(configured & interface_known), alternate_r.eq(current_alternate)]
                    with m.If(interface_ok_r):
                        self.handle_simple_data_request(m, alternate_r)
                    with m.Else():
                        self.handle_request_error(m)


                # SET_INTERFACE -- select an alternate setting [9.4.10]: the interface's endpoints
                # are reinitialized (halt cleared, sequence numbers zero).
                with m.State('SET_INTERFACE'):
                    setting_ok = Signal()
                    endpoints  = Signal(32)
                    with m.Switch(interface_number):
                        for number, settings in self._interfaces.items():
                            with m.Case(number):
                                mask = 0
                                for addresses in settings.values():
                                    for address in addresses:
                                        mask |= 1 << endpoint_bit(address)
                                m.d.comb += [
                                    setting_ok.eq(configured & setup.value.matches(*settings.keys())),
                                    endpoints.eq(mask),
                                ]

                    setting_ok_r = Signal()
                    endpoints_r  = Signal(32)
                    m.d.ss += [setting_ok_r.eq(setting_ok), endpoints_r.eq(endpoints)]

                    with m.If(interface.status_requested):
                        with m.If(setting_ok_r):
                            m.d.comb += [
                                handshake_generator.send_ack       .eq(1),
                                interface.endpoint_sequence_reset  .eq(endpoints_r),
                            ]
                            m.d.ss += halted.eq(halted & ~endpoints_r)
                            with m.Switch(interface_number):
                                for number, signal in alternate.items():
                                    with m.Case(number):
                                        m.d.ss += signal.eq(setup.value[0:8])
                        with m.Else():
                            m.d.comb += handshake_generator.send_stall.eq(1)
                        m.next = 'IDLE'

                    with m.If(interface.data_requested):
                        m.d.comb += handshake_generator.send_stall.eq(1)
                        m.next = 'IDLE'


                # SET_ISOCH_DELAY -- The host is trying to inform us of our isochronous delay.
                with m.State('SET_ISOCH_DELAY'):
                    # ACK our status stage, when appropriate, and keep the delay.
                    with m.If(self.interface.status_requested):
                        m.d.comb += self.interface.handshakes_out.send_ack.eq(1)
                        m.d.ss   += self.isochronous_delay.eq(setup.value)
                        m.next = 'IDLE'


                # SET_SEL -- set our System Exit Latencies
                with m.State('SET_SEL'):
                    # Keep the latencies (6 bytes: U1SEL, U1PEL, U2SEL, U2PEL, little-endian).
                    sel_word = Signal()
                    with m.If(interface.rx.valid.any()):
                        m.d.ss += sel_word.eq(1)
                        with m.If(interface.rx.first | ~sel_word):
                            m.d.ss += [
                                self.u1_sel  .eq(interface.rx.data[0:8]),
                                self.u1_pel  .eq(interface.rx.data[8:16]),
                                self.u2_sel  .eq(interface.rx.data[16:32]),
                            ]
                        with m.Else():
                            m.d.ss += self.u2_pel.eq(interface.rx.data[0:16])

                    # ACK the data that's coming in, once we get it.
                    data_received = falling_edge_detected(m, interface.rx.valid, domain="ss")
                    with m.If(data_received):
                        m.d.comb += self.interface.handshakes_out.send_ack.eq(1)


                    # ACK our status stage, when appropriate.
                    with m.If(self.interface.status_requested):
                        m.d.comb += self.interface.handshakes_out.send_ack.eq(1)
                        m.next = 'IDLE'


                # UNHANDLED -- we've received a request we're not prepared to handle
                with m.State('UNHANDLED'):
                    self.handle_request_error(m)

        return m
