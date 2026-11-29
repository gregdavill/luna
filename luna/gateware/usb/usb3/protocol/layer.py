#
# This file is part of LUNA.
#
# Copyright (c) 2020 Great Scott Gadgets <info@greatscottgadgets.com>
# SPDX-License-Identifier: BSD-3-Clause
""" USB3 link-layer abstraction."""

from amaranth import *
from amaranth.lib.wiring import connect, flipped

from ..link.header    import HeaderQueueArbiter, HeaderQueueDemultiplexer
from ...stream        import USBRawSuperSpeedStream

from .link_management import LinkManagementPacketHandler
from .timestamp       import TimestampPacketReceiver
from .transaction     import PingResponder
from .endpoint        import SuperSpeedEndpointInterface
from .transaction     import TransactionPacketGenerator, TransactionPacketReceiver
from .data            import DataHeaderReceiver

class USB3ProtocolLayer(Elaboratable):
    """ Abstraction encapsulating the USB3 protocol layer hardware. """

    def __init__(self, *, link_layer):
        self._link = link_layer

        #
        # I/O port
        #

        # Interface to our various endpoints.
        self.endpoint_interface    = SuperSpeedEndpointInterface()

        # Device state inputs.
        self.current_address       = Signal(7)
        self.current_configuration = Signal(7)

        # Current timestamp (from ITPs [USB3.2r1: 8.7]): the bus interval counter, and a strobe
        # for each ITP.
        self.bus_interval          = Signal(14)
        self.itp_received          = Signal()


    def elaborate(self, platform):
        m = Module()
        link = self._link

        #
        # Header Packet Multiplexers
        #

        # One-to-many Header demultiplexer.
        m.submodules.hp_demux = hp_demux = HeaderQueueDemultiplexer()
        m.d.comb += hp_demux.sink.header_eq(link.header_source)

        # Many-to-one Header multiplexer.
        m.submodules.hp_mux = hp_mux = HeaderQueueArbiter()
        m.d.comb += link.header_sink.header_eq(hp_mux.source)


        #
        # Link Management Packet Handler
        #
        m.submodules.lmp_handler = lmp_handler = LinkManagementPacketHandler()

        hp_demux.add_consumer(lmp_handler.header_sink)
        hp_mux.add_producer(lmp_handler.header_source)

        m.d.comb += [
            lmp_handler.usb_reset     .eq(link.in_reset),
            lmp_handler.link_ready    .eq(link.ready),
        ]

        #
        # Isochronous Timestamp Packet Handler
        #
        m.submodules.itp_handler = itp_handler = TimestampPacketReceiver()
        hp_demux.add_consumer(itp_handler.header_sink)

        m.d.comb += [
            self.bus_interval.eq(itp_handler.bus_interval_counter),
            self.itp_received.eq(itp_handler.update_received),
        ]

        #
        # PING -> PING_RESPONSE [8.5.7].
        #
        m.submodules.ping_responder = ping_responder = PingResponder()
        hp_demux.add_consumer(ping_responder.header_sink)
        hp_mux.add_producer(ping_responder.header_source)
        m.d.comb += ping_responder.address.eq(self.current_address)


        #
        # Data Packet Handlers
        #
        m.submodules.data_header_receiver = data_header_receiver = DataHeaderReceiver()
        hp_demux.add_consumer(data_header_receiver.header_sink)


        #
        # Transaction Packet handlers.
        #

        # Generator
        m.submodules.tp_generator = tp_generator = TransactionPacketGenerator()
        hp_mux.add_producer(tp_generator.header_source)
        m.d.comb += [
            tp_generator.address.eq(self.current_address)
        ]

        # Receiver
        m.submodules.tp_receiver = tp_receiver = TransactionPacketReceiver()
        hp_demux.add_consumer(tp_receiver.header_sink)



        #
        # Endpoint Interfacing
        #
        endpoint_interface = self.endpoint_interface
        m.d.comb += [
            # Rx interface.
            endpoint_interface.rx           .tap(link.data_source),
            endpoint_interface.rx_header    .eq(link.data_header_from_host),
            endpoint_interface.rx_complete  .eq(link.data_source_complete),
            endpoint_interface.rx_invalid   .eq(link.data_source_invalid),
            endpoint_interface.rx_new_header.eq(link.data_source_new_header),

            # Tx interface.
            link.data_sink                  .stream_eq(endpoint_interface.tx),
            link.data_sink_send_zlp         .eq(endpoint_interface.tx_zlp),
            link.data_sink_length           .eq(endpoint_interface.tx_length),
            link.data_sink_endpoint_number  .eq(endpoint_interface.tx_endpoint_number),
            link.data_sink_sequence_number  .eq(endpoint_interface.tx_sequence_number),
            link.data_sink_direction        .eq(endpoint_interface.tx_direction),
            link.data_sink_end_of_burst     .eq(endpoint_interface.tx_end_of_burst),
            endpoint_interface.tx_idle      .eq(link.data_sink_idle),
        ]

        # Handshake exchange interface.
        connect(m, tp_generator.interface, flipped(endpoint_interface.handshakes_out))
        connect(m, tp_receiver.interface,  flipped(endpoint_interface.handshakes_in))


        return m
