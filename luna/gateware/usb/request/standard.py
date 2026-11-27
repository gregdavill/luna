#
# This file is part of LUNA.
#
# Copyright (c) 2020 Great Scott Gadgets <info@greatscottgadgets.com>
# SPDX-License-Identifier: BSD-3-Clause
""" Standard, full-gateware control request handlers. """

import os
import operator
import functools
from typing import Iterable, Callable
from warnings import warn

from luna.gateware.test import utils

from amaranth               import *
from usb_protocol.types     import USBStandardFeatures, USBStandardRequests, USBRequestRecipient, USBRequestType
from usb_protocol.types.descriptors import StandardDescriptorNumbers
from usb_protocol.emitters  import DeviceDescriptorCollection

from ..usb2                 import USBSpeed
from ..usb2.request         import RequestHandlerInterface, USBRequestHandler
from ..usb2.descriptor      import GetDescriptorHandlerDistributed, GetDescriptorHandlerBlock, GetDescriptorHandlerMux
from ..stream               import USBInStreamInterface
from ...stream.generator    import StreamSerializer
from .                      import SetupPacket
from .control               import ControlRequestHandler


def endpoint_bit(address):
    """ Bit of an endpoint address in the per-endpoint state vectors: 2 x number + direction (IN: 1). """
    return (address & 0x0F) * 2 + (address >> 7)


class ConfigurationInfo:
    """ Interfaces, endpoints and configuration values from the configuration descriptors.

    Attributes
    ----------
    interfaces: dict, or None
        {interface number: {alternate setting: [endpoint addresses]}}, over all configurations;
        None if a configuration descriptor is only known at runtime.
    config_values: set, or None
        Each configuration's bConfigurationValue; None as above.
    self_powered: bool
        Whether any configuration is self-powered.
    """
    def __init__(self, interfaces=None, config_values=None, self_powered=False):
        self.interfaces    = interfaces
        self.config_values = config_values
        self.self_powered  = self_powered

    @property
    def endpoints(self):
        """ Every endpoint address in the configurations, sorted. """
        return sorted({address for settings in (self.interfaces or {}).values()
            for addresses in settings.values() for address in addresses})


def parse_configurations(descriptors):
    """ Reads a ConfigurationInfo from a DeviceDescriptorCollection. """
    interfaces, config_values, self_powered, found = {}, set(), False, False
    for type_number, _index, descriptor in descriptors:
        if type_number != StandardDescriptorNumbers.CONFIGURATION:
            continue
        if not isinstance(descriptor, (bytes, bytearray)):
            return ConfigurationInfo()
        config, found = bytes(descriptor), True
        if len(config) > 7:
            config_values.add(config[5])
            self_powered |= bool(config[7] & 0x40)
        current, position = None, 0
        while position + 2 <= len(config) and config[position] >= 2:
            length, descriptor_type = config[position], config[position + 1]
            if descriptor_type == StandardDescriptorNumbers.INTERFACE and length >= 4:
                current = (config[position + 2], config[position + 3])
                interfaces.setdefault(current[0], {}).setdefault(current[1], [])
            elif descriptor_type == StandardDescriptorNumbers.ENDPOINT and length >= 3 and current:
                interfaces[current[0]][current[1]].append(config[position + 2])
            position += length
    if not found:
        return ConfigurationInfo()
    return ConfigurationInfo(interfaces, config_values, self_powered)


class StandardRequestHandler(ControlRequestHandler):
    """ Pure-gateware USB setup request handler. Implements the standard requests [USB2.0: 9.4].

    Endpoint halts are output on ``interface.endpoint_halted``. ClearFeature(ENDPOINT_HALT),
    SetConfiguration and SetInterface reset the data toggles of the endpoints they affect, on
    ``interface.endpoint_toggle_reset``; the latter two also clear their halts [9.1.1.5, 9.4.5].

    SetFeature(TEST_MODE) is accepted at high speed only, and strobes ``interface.test_mode_changed``
    once its status stage is complete [9.4.9].

    DEVICE_REMOTE_WAKEUP and SYNCH_FRAME aren't supported, and get a Request Error (STALL), as do
    requests for an interface, endpoint or configuration that isn't in the configuration
    descriptors [9.2.7]. With runtime configuration descriptors, these aren't checked, and
    GET_INTERFACE / SET_INTERFACE aren't supported.

    Parameters
    ----------
    descriptors: DeviceDescriptorCollection
        The DeviceDescriptorCollection that contains our descriptors.
    max_packet_size: int, optional
        The maximum packet size for the endpoint associated with this handler.
    blacklist: deprecated, use skiplist instead
    skiplist:  iterable of functions that accept a SetupPacket and return a boolean
        Collection of functions that determine if a given packet will be handled by this request handler.
    avoid_blockram: int, optional
        If True, placing data into block RAM will be avoided.

     """

    def __init__(self, descriptors: DeviceDescriptorCollection, max_packet_size=64, avoid_blockram=None, blacklist: Iterable[Callable[[SetupPacket], Value]] = (), skiplist: Iterable[Callable[[SetupPacket], Value]] = ()):
        self.descriptors      = descriptors
        self._configuration   = parse_configurations(descriptors)
        self._max_packet_size = max_packet_size
        self._avoid_blockram  = avoid_blockram
        if len(blacklist) > 0:
            warn("Argument 'blacklist' is deprecated; prefer 'skiplist'.", DeprecationWarning)
            if len(skiplist) > 0:
                warn("Only one of 'blacklist' or 'skiplist' should be specified.")
            self._skiplist = blacklist
        else:
            self._skiplist = skiplist

        # If we don't have a value for avoiding blockrams; defer to the environment.
        if self._avoid_blockram is None:
            self._avoid_blockram = os.getenv("LUNA_AVOID_BLOCKRAM", False)

        super().__init__()


    def get_descriptor_handler_submodule(self):

        # The distributed handler supports a combination of fixed and runtime descriptors directly...
        if self._avoid_blockram:
            return GetDescriptorHandlerDistributed(self.descriptors, max_packet_length=self._max_packet_size)

        # ...but the block handler does not. In this case, first we split the descriptors into two
        # collections: fixed descriptors (for the ROM) and runtime descriptors.
        fixed_descriptors       = DeviceDescriptorCollection()
        runtime_descriptors     = DeviceDescriptorCollection()
        has_runtime_descriptors = False
        for type_number, index, descriptor in self.descriptors:
            if isinstance(descriptor, bytes):
                fixed_descriptors.add_descriptor(descriptor, index=index, descriptor_type=type_number)
            else:
                runtime_descriptors.add_descriptor(descriptor, index=index, descriptor_type=type_number)
                has_runtime_descriptors = True

        # If there are runtime descriptors, we add a get descriptor multiplexer and a distributed handler.
        if has_runtime_descriptors:
            handler_mux = GetDescriptorHandlerMux()
            handler_mux.add_descriptor_handler(GetDescriptorHandlerBlock(fixed_descriptors, max_packet_length=self._max_packet_size))
            handler_mux.add_descriptor_handler(GetDescriptorHandlerDistributed(runtime_descriptors, max_packet_length=self._max_packet_size))
            return handler_mux
        else:
            return GetDescriptorHandlerBlock(self.descriptors, max_packet_length=self._max_packet_size)


    def elaborate(self, platform):
        m = Module()
        interface = self.interface

        # Create convenience aliases for our interface components.
        setup               = interface.setup
        handshake_generator = interface.handshakes_out
        tx                  = interface.tx
        info                = self._configuration


        #
        # Submodules
        #
        # Handler for Get Descriptor requests; responds with our various fixed descriptors.
        m.submodules.get_descriptor = get_descriptor_handler = self.get_descriptor_handler_submodule()
        m.d.comb += [
            get_descriptor_handler.value  .eq(setup.value),
            get_descriptor_handler.length .eq(setup.length),
        ]

        # Handler for various small-constant-response requests (GET_CONFIGURATION, GET_STATUS).
        m.submodules.transmitter = transmitter = \
            StreamSerializer(data_length=2, domain="usb", stream_type=USBInStreamInterface, max_length_width=2)


        #
        # Device state: endpoint halts, alternate settings.
        #
        configured = (interface.active_config != 0)

        halted = Signal(32)
        m.d.comb += interface.endpoint_halted.eq(halted)

        # Alternate settings, per interface with more than one.
        alternate = {number: Signal(8, name=f"alternate_setting_{number}")
            for number, settings in (info.interfaces or {}).items() if len(settings) > 1}

        # Halts and alternate settings are only kept while configured [9.1.1.5, 9.4.5]; a bus
        # reset clears the configuration.
        with m.If(~configured):
            m.d.usb += halted.eq(0)
            m.d.usb += [signal.eq(0) for signal in alternate.values()]

        # Endpoint addressed by wIndex (endpoint recipients).
        endpoint_address = setup.index[0:8]
        is_endpoint_zero = (endpoint_address & 0x7F) == 0
        endpoint_index   = Cat(endpoint_address[7], endpoint_address[0:4])
        endpoint_known   = Signal()
        if info.interfaces is None:
            m.d.comb += endpoint_known.eq(1)
        elif info.endpoints:
            m.d.comb += endpoint_known.eq(endpoint_address.matches(*info.endpoints))

        # Interface addressed by wIndex (interface recipients).
        interface_number  = setup.index[0:8]
        interface_known   = Signal()
        current_alternate = Signal(8)
        if info.interfaces is None:
            m.d.comb += interface_known.eq(1)
        elif info.interfaces:
            with m.Switch(interface_number):
                for number in info.interfaces:
                    with m.Case(number):
                        m.d.comb += interface_known.eq(1)
                        if number in alternate:
                            m.d.comb += current_alternate.eq(alternate[number])

        # Configuration value of a SET_CONFIGURATION (zero: back to the Address state) [9.4.7].
        config_known = Signal()
        if info.config_values is None:
            m.d.comb += config_known.eq(1)
        else:
            m.d.comb += config_known.eq(setup.value[0:8].matches(0, *sorted(info.config_values)))


        #
        # Request stage helpers.
        #
        skiplisted = functools.reduce(operator.__or__, (f(setup) for f in self._skiplist), Const(0))

        def start_request():
            """ Starts handling a new SETUP packet. Called in every state: the host can abandon a
            request at any stage. """
            with m.If(setup.received):
                m.d.usb += [
                    # Start at the beginning of our next / fresh GET_DESCRIPTOR request.
                    get_descriptor_handler.start_position  .eq(0),
                    # Always start our responses with DATA1 pids, per [USB 2.0: 8.5.3].
                    interface.tx_data_pid                  .eq(1),
                ]
                with m.If(skiplisted):
                    m.next = 'IDLE'
                with m.Else():
                    with m.Switch(setup.request):
                        for request in ('GET_STATUS', 'CLEAR_FEATURE', 'SET_FEATURE', 'SET_ADDRESS',
                                'SET_CONFIGURATION', 'GET_DESCRIPTOR', 'GET_CONFIGURATION',
                                'GET_INTERFACE', 'SET_INTERFACE'):
                            with m.Case(getattr(USBStandardRequests, request)):
                                m.next = request
                        with m.Default():
                            m.next = 'UNHANDLED'

        def request_error():
            """ A Request Error: STALL the data or status stage, whichever comes first [9.2.7]. """
            with m.If(interface.data_requested | interface.status_requested):
                m.d.comb += handshake_generator.stall.eq(1)
                m.next = 'IDLE'

        def handle_no_data_request(request_ok, on_complete):
            """ A request without a data stage: if `request_ok`, ACK the status stage (a ZLP), and
            call `on_complete` once the host has ACK'd it (when the request takes effect);
            otherwise, a Request Error. """
            with m.If(interface.status_requested):
                with m.If(request_ok):
                    m.d.comb += self.send_zlp()
                with m.Else():
                    m.d.comb += handshake_generator.stall.eq(1)
                    m.next = 'IDLE'

            with m.If(interface.handshakes_in.ack):
                on_complete()
                m.next = 'IDLE'

            # These requests have no data stage; STALL one if the host attempts it.
            with m.If(interface.data_requested):
                m.d.comb += handshake_generator.stall.eq(1)
                m.next = 'IDLE'


        #
        # Handlers.
        #
        with m.If(setup.type == USBRequestType.STANDARD):

            # Only handle setup packet if not skiplisted
            m.d.comb += interface.claim.eq(~skiplisted)

            with m.FSM(domain="usb"):

                # IDLE -- not handling any active request
                with m.State('IDLE'):

                    m.d.usb += [
                        # Start at the beginning of our next / fresh GET_DESCRIPTOR request.
                        get_descriptor_handler.start_position  .eq(0),

                        # Always start our responses with DATA1 pids, per [USB 2.0: 8.5.3].
                        self.interface.tx_data_pid             .eq(1)
                    ]

                    # If we've received a new setup packet, handle it.
                    start_request()


                # GET_STATUS -- the status of the device, an interface or an endpoint [9.4.5].
                with m.State('GET_STATUS'):
                    status    = Signal(16)
                    status_ok = Signal()
                    with m.Switch(setup.recipient):
                        with m.Case(USBRequestRecipient.DEVICE):
                            # Self powered (D0); remote wakeup (D1) isn't supported.
                            m.d.comb += [status_ok.eq(1), status.eq(int(info.self_powered))]
                        with m.Case(USBRequestRecipient.INTERFACE):
                            m.d.comb += status_ok.eq(configured & interface_known)
                        with m.Case(USBRequestRecipient.ENDPOINT):
                            with m.If(is_endpoint_zero):
                                m.d.comb += status_ok.eq(1)
                            with m.Elif(configured & endpoint_known):
                                m.d.comb += [status_ok.eq(1), status.eq(halted.bit_select(endpoint_index, 1))]

                    with m.If(status_ok):
                        self.handle_simple_data_request(m, transmitter, status, length=2)
                    with m.Else():
                        request_error()
                    start_request()


                # CLEAR_FEATURE / SET_FEATURE -- ENDPOINT_HALT, and SetFeature(TEST_MODE) [9.4.1, 9.4.9].
                for state, setting in (('CLEAR_FEATURE', 0), ('SET_FEATURE', 1)):
                    with m.State(state):
                        feature_ok = Signal(name=f"{state.lower()}_ok")
                        is_endpoint_halt = (setup.recipient == USBRequestRecipient.ENDPOINT) & \
                            (setup.value == USBStandardFeatures.ENDPOINT_HALT)
                        is_test_mode = (setup.recipient == USBRequestRecipient.DEVICE) & \
                            (setup.value == USBStandardFeatures.TEST_MODE)
                        test_selector = setup.index[8:16]

                        with m.If(is_test_mode):
                            # Test modes can only be set, at high speed, with a device selector:
                            # Test_J, Test_K, Test_SE0_NAK or Test_Packet [7.1.20, Table 9-7].
                            m.d.comb += feature_ok.eq((setting == 1) & (setup.index[0:8] == 0) &
                                test_selector.matches(1, 2, 3, 4) & (interface.speed == USBSpeed.HIGH))
                        with m.Elif(is_endpoint_halt):
                            with m.If(is_endpoint_zero):
                                # No halt on the default control pipe [9.4.5]: clearing it is a
                                # no-op; setting it is a Request Error.
                                m.d.comb += feature_ok.eq(setting == 0)
                            with m.Else():
                                m.d.comb += feature_ok.eq(configured & endpoint_known)

                        def update_feature(setting=setting):
                            # Test mode is entered once the status stage is complete [9.4.9].
                            with m.If(is_test_mode):
                                m.d.comb += [
                                    interface.test_mode_changed .eq(1),
                                    interface.new_test_mode     .eq(test_selector),
                                ]
                            with m.Elif(~is_endpoint_zero):
                                m.d.usb += halted.bit_select(endpoint_index, 1).eq(setting)
                                # ClearFeature(ENDPOINT_HALT): the data toggle is reset to DATA0,
                                # halted or not [9.4.5].
                                if setting == 0:
                                    m.d.comb += [
                                        interface.endpoint_toggle_reset         .eq(C(1, 32) << endpoint_index),
                                        interface.clear_endpoint_halt.enable    .eq(1),
                                        interface.clear_endpoint_halt.direction .eq(endpoint_address[7]),
                                        interface.clear_endpoint_halt.number    .eq(endpoint_address[0:4]),
                                    ]

                        handle_no_data_request(feature_ok, update_feature)
                        start_request()


                # SET_ADDRESS -- The host is trying to assign us an address.
                with m.State('SET_ADDRESS'):
                    self.handle_register_write_request(m, interface.new_address, interface.address_changed)
                    start_request()


                # SET_CONFIGURATION -- select a configuration [9.4.7]: every endpoint's halt is
                # cleared, and data toggle reset [9.1.1.5].
                with m.State('SET_CONFIGURATION'):
                    def set_configuration():
                        m.d.comb += [
                            interface.config_changed         .eq(1),
                            interface.new_config             .eq(setup.value[0:8]),
                            interface.endpoint_toggle_reset  .eq(C(0xFFFF_FFFF, 32)),
                        ]
                        m.d.usb += halted.eq(0)
                        m.d.usb += [signal.eq(0) for signal in alternate.values()]

                    handle_no_data_request(config_known, set_configuration)
                    start_request()


                # GET_DESCRIPTOR -- The host is asking for a USB descriptor -- for us to "self describe".
                with m.State('GET_DESCRIPTOR'):
                    # Keep track of whether we've sent a packet we're expecting an ACK to.
                    expecting_ack = Signal()

                    m.d.comb += [
                        get_descriptor_handler.tx  .attach(tx),
                        handshake_generator.stall  .eq(get_descriptor_handler.stall)
                    ]

                    # Respond to our data stage with a descriptor...
                    with m.If(interface.data_requested):
                        m.d.comb += get_descriptor_handler.start.eq(1)
                        m.d.usb += expecting_ack.eq(1)

                    # Each time we receive an ACK, advance in our descriptor.
                    # This allows us to send descriptors with >64B of content.
                    with m.If(interface.handshakes_in.ack & expecting_ack):

                        # NOTE: this logic might need to be scaled by bytes-per-word for USB3, if it's ever used.
                        # For now, we're not using it on USB3 at all, since we assume descriptors always fit in a
                        # USB3 packet.
                        next_start_position = get_descriptor_handler.start_position + self._max_packet_size
                        m.d.usb += [

                            # We've received an ACK; so mark the section we've sent of the descriptor as
                            # received, and move forward...
                            get_descriptor_handler.start_position  .eq(next_start_position),

                            # ... and toggle our data PID.
                            self.interface.tx_data_pid             .eq(~self.interface.tx_data_pid),

                            # We've got the ACK we expected.
                            expecting_ack                          .eq(0),
                        ]

                    # ... and ACK our status stage.
                    with m.If(interface.status_requested):
                        m.d.comb += handshake_generator.ack.eq(1)
                        m.next = 'IDLE'

                    # If the requested descriptor doesn't exist, the request is terminated by STALLing the data stage.
                    with m.If(get_descriptor_handler.stall):
                        m.d.usb += expecting_ack.eq(0)
                        m.next = 'IDLE'

                    start_request()


                # GET_CONFIGURATION -- The host is asking for the active configuration number.
                with m.State('GET_CONFIGURATION'):
                    self.handle_simple_data_request(m, transmitter, interface.active_config)
                    start_request()


                # GET_INTERFACE -- the alternate setting of an interface [9.4.4].
                with m.State('GET_INTERFACE'):
                    with m.If(configured & interface_known & C(info.interfaces is not None, 1)):
                        self.handle_simple_data_request(m, transmitter, current_alternate)
                    with m.Else():
                        request_error()
                    start_request()


                # SET_INTERFACE -- select an alternate setting [9.4.10]: the interface's endpoints'
                # halts are cleared, and data toggles reset [9.1.1.5, 9.4.5].
                with m.State('SET_INTERFACE'):
                    setting_ok = Signal()
                    endpoints  = Signal(32)
                    with m.Switch(interface_number):
                        for number, settings in (info.interfaces or {}).items():
                            with m.Case(number):
                                mask = 0
                                for addresses in settings.values():
                                    for address in addresses:
                                        mask |= 1 << endpoint_bit(address)
                                m.d.comb += [
                                    setting_ok.eq(configured & setup.value.matches(*settings.keys())),
                                    endpoints.eq(mask),
                                ]

                    def set_interface():
                        m.d.comb += interface.endpoint_toggle_reset.eq(endpoints)
                        m.d.usb  += halted.eq(halted & ~endpoints)
                        with m.Switch(interface_number):
                            for number, signal in alternate.items():
                                with m.Case(number):
                                    m.d.usb += signal.eq(setup.value[0:8])

                    handle_no_data_request(setting_ok, set_interface)
                    start_request()


                # UNHANDLED -- we've received a request we're not prepared to handle
                with m.State('UNHANDLED'):
                    request_error()
                    start_request()

        return m
