#
# This file is part of LUNA.
#
# Copyright (c) 2020 Great Scott Gadgets <info@greatscottgadgets.com>
# SPDX-License-Identifier: BSD-3-Clause
"""
Contains the organizing hardware used to add USB3 Device functionality
to your own designs; including the core :class:`USBSuperSpeedDevice` class.
"""

import logging

from amaranth import *
from amaranth.lib        import stream, wiring
from amaranth.lib.wiring import In, Out, connect, flipped

from usb_protocol.emitters import DeviceDescriptorCollection

# USB3 Protocol Stack
from .physical             import USB3PhysicalLayer
from .link                 import USB3LinkLayer
from .protocol             import USB3ProtocolLayer
from .endpoints            import USB3ControlEndpoint
from .protocol.endpoint    import SuperSpeedEndpointMultiplexer

# Temporary
from ..stream              import USBRawSuperSpeedPayload
from ...stream             import stream_eq
from ...stream.future      import Packet
from ...utils              import unflipped


class USBSuperSpeedDevice(wiring.Component):
    """ Core gateware common to all LUNA USB3 devices. """

    def __init__(self, *, phy, sync_frequency=None, ss_disabled_fallback=False, link_layer=None):
        """ `link_layer` (simulation): replaces the physical and link layers with an Elaboratable that
        has USB3LinkLayer's protocol-side interface, e.g. a host model for co-simulation. """
        self._phy = phy
        self._sync_frequency = sync_frequency
        self._ss_disabled_fallback = ss_disabled_fallback
        self._link_layer = link_layer

        # Create a collection of endpoints for this device.
        self._endpoints = []


        super().__init__({
            # General status signals.
            "link_trained":    Out(1),
            "link_in_reset":   Out(1),

            # SuperSpeed availability, for a USB 2.0 fallback (ss_disabled_fallback) [USB3.2r1: 10.18]:
            # connect USB 2.0 while `ss_disabled`. A USB 2.0 bus reset (`usb2_bus_reset`, "ss" domain)
            # retries SuperSpeed; disconnect USB 2.0 if `ss_training` follows.
            "usb2_bus_reset":  In(1),
            "ss_disabled":     Out(1),
            "ss_training":     Out(1),

            # Isochronous timing: the host's bus interval counter (125us intervals) from its ITPs, and a
            # strobe for each ITP [USB3.2r1: 8.7].
            "bus_interval":    Out(14),
            "itp_received":    Out(1),
        })

        # Temporary, debug signals: copies of internal streams (ready included), so not ports.
        self.rx_data_tap         = stream.Signature(USBRawSuperSpeedPayload()).create()
        self.tx_data_tap         = stream.Signature(USBRawSuperSpeedPayload()).create()

        self.ep_tx_stream        = stream.Signature(Packet(unsigned(32), mask=4)).create()
        self.ep_tx_length        = Signal(range(1024 + 1))


    def add_endpoint(self, endpoint):
        """ Adds an endpoint interface to the device.

        Parameters
        ----------
        endpoint: Elaborateable
            The endpoint interface to be added. Can be any piece of gateware with a
            :class:`EndpointInterface` attribute called ``interface``.
        """
        self._endpoints.append(endpoint)


    def add_standard_control_endpoint(self, descriptors: DeviceDescriptorCollection, **kwargs):
        """ Adds a control endpoint with standard request handlers to the device.

        Parameters
        ----------
        descriptors: DeviceDescriptorCollection
            The descriptors to use for this device.

        Other keyword arguments (``skiplist``) are passed on to ``StandardRequestHandler``.

        Return value
        ------------
        The endpoint object created.
        """

        # TODO: split out our standard request handlers

        control_endpoint = USB3ControlEndpoint()
        control_endpoint.add_standard_request_handlers(descriptors, **kwargs)
        self.add_endpoint(control_endpoint)

        return control_endpoint



    def elaborate(self, platform):
        m = Module()

        # Figure out the frequency of our ``sync`` domain, for e.g. PHY bringup timing.
        # We'll default to the platform's default frequency if none was provided.
        sync_frequency = self._sync_frequency
        if sync_frequency is None:
            sync_frequency = platform.default_clk_frequency

        #
        # Global device state.
        #

        # Stores the device's current address. Used to identify which packets are for us.
        address       = Signal(7, init=0)

        # Stores the device's current configuration. Defaults to unconfigured.
        configuration = Signal(8, init=0)


        if self._link_layer is not None:
            m.submodules.link = link = self._link_layer
        else:
            #
            # Physical layer.
            #
            m.submodules.physical = physical = USB3PhysicalLayer(
                phy            = self._phy,
                sync_frequency = sync_frequency
            )

            #
            # Link layer.
            #
            m.submodules.link = link = USB3LinkLayer(physical_layer=physical,
                ss_disabled_fallback=self._ss_disabled_fallback)
        m.d.comb += [
            self.link_trained     .eq(link.trained),
            self.link_in_reset    .eq(link.in_reset),
            link.usb2_bus_reset   .eq(self.usb2_bus_reset),
            self.ss_disabled      .eq(link.ss_disabled),
            self.ss_training      .eq(link.ss_training),

            link.current_address  .eq(address)
        ]

        #
        # Protocol layer.
        #
        m.submodules.protocol = protocol = USB3ProtocolLayer(link_layer=link)
        m.d.comb += [
            protocol.current_address        .eq(address),
            self.bus_interval               .eq(protocol.bus_interval),
            self.itp_received               .eq(protocol.itp_received),
            protocol.current_configuration  .eq(configuration)
        ]


        #
        # Application layer.
        #

        # Create our endpoint multiplexer...
        m.submodules.endpoint_mux = endpoint_mux = SuperSpeedEndpointMultiplexer()
        endpoint_collection = unflipped(endpoint_mux.shared)  # (From the protocol layer's point of view.)

        m.d.comb += [
            # Receive interface.
            *stream_eq(endpoint_collection.rx, protocol.endpoint_interface.rx, ready=False),
            endpoint_collection.rx_header                   .eq(protocol.endpoint_interface.rx_header),
            endpoint_collection.rx_complete                 .eq(protocol.endpoint_interface.rx_complete),
            endpoint_collection.rx_invalid                  .eq(protocol.endpoint_interface.rx_invalid),
            endpoint_collection.rx_new_header               .eq(protocol.endpoint_interface.rx_new_header),

            # Transmit interface.
            *stream_eq(protocol.endpoint_interface.tx, endpoint_collection.tx),
            protocol.endpoint_interface.tx_zlp              .eq(endpoint_collection.tx_zlp),
            protocol.endpoint_interface.tx_length           .eq(endpoint_collection.tx_length),
            protocol.endpoint_interface.tx_endpoint_number  .eq(endpoint_collection.tx_endpoint_number),
            protocol.endpoint_interface.tx_sequence_number  .eq(endpoint_collection.tx_sequence_number),
            protocol.endpoint_interface.tx_direction        .eq(endpoint_collection.tx_direction),
            protocol.endpoint_interface.tx_end_of_burst     .eq(endpoint_collection.tx_end_of_burst),
            endpoint_collection.tx_idle                     .eq(protocol.endpoint_interface.tx_idle),
        ]

        # Handshake interface.
        connect(m, protocol.endpoint_interface.handshakes_out, flipped(endpoint_collection.handshakes_out))
        connect(m, protocol.endpoint_interface.handshakes_in,  flipped(endpoint_collection.handshakes_in))


        # Pass our current address and configuration to our endpoints.
        m.d.comb += [
            endpoint_collection.active_config   .eq(configuration),
            endpoint_collection.active_address  .eq(address),
        ]

        # If an endpoint wants to update our address or configuration, accept the update.
        with m.If(endpoint_collection.address_changed):
            m.d.ss += address.eq(endpoint_collection.new_address)
        with m.If(endpoint_collection.config_changed):
            m.d.ss += configuration.eq(endpoint_collection.new_config)


        # Finally, add each of our endpoints to this module and our multiplexer.
        for endpoint in self._endpoints:

            # Create a display name for the endpoint...
            name = endpoint.__class__.__name__
            if hasattr(m.submodules, name):
                name = f"{name}_{id(endpoint)}"

            # ... and add it, both as a submodule and to our multiplexer.
            endpoint_mux.add_interface(endpoint.interface)
            m.submodules[name] = endpoint


        #
        # Reset handling.
        #

        # Restore ourselves to our unconfigured state when a reset occurs.
        with m.If(link.in_reset):
            m.d.ss += [
                address        .eq(0),
                configuration  .eq(0)
            ]


        #
        # Debug helpers.
        #

        # Tap our transmit and receive lines, so they can be externally analyzed.
        if self._link_layer is None:
            m.d.comb += [
                *stream_eq(self.rx_data_tap, physical.source, ready=False),
                *stream_eq(self.tx_data_tap, physical.sink, ready=False),
            ]
        m.d.comb += [
            *stream_eq(self.ep_tx_stream, protocol.endpoint_interface.tx, ready=False),
            self.ep_tx_stream.ready.eq(protocol.endpoint_interface.tx.ready),
            self.ep_tx_length  .eq(protocol.endpoint_interface.tx_length)
        ]


        return m
