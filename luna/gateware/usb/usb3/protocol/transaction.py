#
# This file is part of LUNA.
#
# Copyright (c) 2020 Great Scott Gadgets <info@greatscottgadgets.com>
# SPDX-License-Identifier: BSD-3-Clause
""" Protocol-level Transaction Packet (flow control header) generation. """

from amaranth import *
from amaranth.lib        import wiring
from amaranth.lib.wiring import In, Out

from usb_protocol.types import USBDirection
from usb_protocol.types.superspeed import HeaderPacketType, TransactionPacketSubtype

from ..link.header import HeaderQueue, HeaderPacket

#
# Interfaces.
#

class HandshakeGeneratorInterface(wiring.PureInterface):
    """ Interface used by an endpoint to generate transaction packets.

    Directions are given from the handshake generator's point of view.

    Attributes
    -----------
    endpoint_number: Signal(7), input to handshake generator
        The endpoint number associated with the transaction packet to be generated.
    retry_required: Signal(), input to handshake generator
        If set, an ACK will be interpreted as a request to re-send the relevant packet.
    next_sequence: Signal(5), input to handshake generator
        Reports the next expected data packet sequence number to the host.
    number_of_packets: Signal(5), input to handshake generator
        The NumP of an ACK (0: no more packets can be accepted) or ERDY (0 is sent as 1).
    direction: Signal(), input to handshake generator
        The endpoint direction of an NRDY or ERDY (USBDirection).

    send_ack: Signal(), input to handshake generator
        Strobe; requests generation of an ACK packet.
    send_stall: Signal(), input to handshake generator
        Strobe; requests generation of a STALL packet.
    send_nrdy: Signal(), input to handshake generator
        Strobe; requests generation of an NRDY packet.
    send_erdy: Signal(), input to handshake generator
        Strobe; requests generation of an ERDY packet.

    ready: Signal(), output from handshake generator
        Asserted when the handshake generator is ready to accept new signals.
    done: Signal(), output from handshake geneartor.
        Strobe; pulsed when a requested send is complete.
    """

    #: The members an endpoint drives: the parameters and commands of a request.
    REQUEST_FIELDS = ('endpoint_number', 'retry_required', 'next_sequence', 'number_of_packets',
        'direction', 'send_ack', 'send_stall', 'send_nrdy', 'send_erdy')

    class Signature(wiring.Signature):
        """ Signature of a :class:`HandshakeGeneratorInterface`, from the generator's point of view. """

        def __init__(self):
            super().__init__({

                # Parameters.
                "endpoint_number":   In(7),
                "retry_required":    In(1),
                "next_sequence":     In(5),
                "number_of_packets": In(5), # ACK NumP (0: can't accept more); ERDY NumP (0 sent as 1).
                "direction":         In(1), # NRDY/ERDY endpoint direction (USBDirection).

                # Commands.
                "send_ack":          In(1),
                "send_stall":        In(1),
                "send_nrdy":         In(1),
                "send_erdy":         In(1),

                # Status.
                "ready":             Out(1),
                "done":              Out(1),

            })

        def __eq__(self, other):
            return type(other) is type(self)

        def create(self, *, path=None, src_loc_at=0):
            return HandshakeGeneratorInterface(signature=self, path=path, src_loc_at=1 + src_loc_at)


    def __init__(self, *, signature=None, path=None, src_loc_at=0):
        super().__init__(signature or self.Signature(), path=path, src_loc_at=1 + src_loc_at)


class HandshakeReceiverInterface(wiring.PureInterface):
    """ Interface used by a transaction packet receiver to report handshakes to endpoints.

    All of its signals are driven by the receiver.

    Attributes
    -----------
    endpoint_number: Signal(7), output from handshake receiver
        The endpoint number of the most recent transaction packet.
    retry_required: Signal(), output from handshake receiver
        The Retry flag of the most recent ACK.
    next_sequence: Signal(5), output from handshake receiver
        The sequence number of the next data packet the host expects.
    direction: Signal(), output from handshake receiver
        The direction of the most recent ACK.
    host_error: Signal(), output from handshake receiver
        The Host Error flag of the most recent ACK.
    packets_pending: Signal(), output from handshake receiver
        The Packets Pending flag of the most recent ACK.
    number_of_packets: Signal(5), output from handshake receiver
        The NumP field of the most recent ACK.

    status_received: Signal(), output from handshake receiver
        Strobe; pulsed when a STATUS transaction packet is received.
    ack_received: Signal(), output from handshake receiver
        Strobe; pulsed when an ACK transaction packet is received.
    """

    class Signature(wiring.Signature):
        """ Signature of a :class:`HandshakeReceiverInterface`, from the receiver's point of view. """

        def __init__(self):
            super().__init__({

                # Parameters.
                "endpoint_number":   Out(7),
                "retry_required":    Out(1),
                "next_sequence":     Out(5),
                "direction":         Out(1),
                "host_error":        Out(1),
                "packets_pending":   Out(1),
                "number_of_packets": Out(5),

                # Commands.
                "status_received":   Out(1),
                "ack_received":      Out(1),
            })

        def __eq__(self, other):
            return type(other) is type(self)

        def create(self, *, path=None, src_loc_at=0):
            return HandshakeReceiverInterface(signature=self, path=path, src_loc_at=1 + src_loc_at)


    def __init__(self, *, signature=None, path=None, src_loc_at=0):
        super().__init__(signature or self.Signature(), path=path, src_loc_at=1 + src_loc_at)


#
# Transaction header packets.
#

class TransactionHeaderPacket(HeaderPacket):
    DW0_LAYOUT = [
        ('type',                5),
        ('route_string',       20),
        ('device_address',      7),
    ]


class ACKHeaderPacket(TransactionHeaderPacket):
    DW1_LAYOUT = [
        ('subtype',             4),
        ('reserved_0',          2),
        ('retry',               1),
        ('direction',           1),
        ('endpoint_number',     4),
        ('transfer_type',       3),  # Not used in Gen1.
        ('host_error',          1),
        ('number_of_packets',   5),
        ('data_sequence',       5),
        ('reserved_1',          5),
        ('tp_follows',          1),  # Not used in Gen1.
    ]
    DW2_LAYOUT = [
        ('stream_id',          16),
        ('reserved_2',         11),
        ('packets_pending',     1), # Host only.
        ('reserved_3',          4),
    ]


class NRDYHeaderPacket(TransactionHeaderPacket):
    DW1_LAYOUT = [
        ('subtype',             4),
        ('reserved_0',          3),
        ('direction',           1),
        ('endpoint_number',     4),
        ('reserved_1',         20),
    ]


class ERDYHeaderPacket(TransactionHeaderPacket):
    DW1_LAYOUT = [
        ('subtype',             4),
        ('reserved_0',          3),
        ('direction',           1),
        ('endpoint_number',     4),
        ('reserved_1',          4),
        ('number_of_packets',   5),
        ('reserved_2',         11),
    ]


class STALLHeaderPacket(TransactionHeaderPacket):
    DW1_LAYOUT = [
        ('subtype',             4),
        ('reserved_0',          3),
        ('direction',           1),
        ('endpoint_number',     4),
        ('reserved_1',         20),
    ]
    DW2_LAYOUT = [
        ('reserved_2',         27),
        ('packets_pending',     1), # Host only.
        ('reserved_3',          4),
    ]




class StatusHeaderPacket(TransactionHeaderPacket):
    DW1_LAYOUT = [
        ('subtype',             4),
        ('reserved_0',          3),
        ('direction',           1),
        ('endpoint_number',     4),
        ('reserved_1',         20),
    ]



class TransactionPacketGenerator(Elaboratable):
    """ Module responsible for generating Token Packets, for flow control.

    Attributes
    ----------
    header_source: HeaderQueue(), output stream
        The stream that carries any generated header packet requests.
    interface: HandshakeGeneratorInterface(), to/from endpoint
        The control interface for our packet; meant to be carried to various endpoints.

    address: Signal(7), input
        The address associated with the device; used to fill in header packet fields.
    """

    def __init__(self):

        #
        # I/O port
        #
        self.header_source   = HeaderQueue()
        self.interface       = HandshakeGeneratorInterface()

        self.address         = Signal(7)



    def elaborate(self, platform):
        m = Module()

        header_source = self.header_source
        endpoint_side = self.interface

        # Register the endpoints' requests, which come through the endpoint mux (125MHz timing). A
        # request held until `done` is masked in the cycle after it, so it isn't sent twice.
        interface = HandshakeGeneratorInterface()
        request_fields = ('endpoint_number', 'retry_required', 'next_sequence',
            'number_of_packets', 'direction')
        request_sends  = ('send_ack', 'send_stall', 'send_nrdy', 'send_erdy')
        m.d.ss += [getattr(interface, f).eq(getattr(endpoint_side, f)) for f in request_fields]
        m.d.ss += [getattr(interface, f).eq(getattr(endpoint_side, f) & ~endpoint_side.done)
            for f in request_sends]
        m.d.comb += [
            endpoint_side.ready  .eq(interface.ready),
            endpoint_side.done   .eq(interface.done),
        ]
        # Delay the device address with the requests, so SET_ADDRESS's status stage ACK still comes
        # from the old address.
        request_address = Signal.like(self.address)
        m.d.ss += request_address.eq(self.address)

        # Latched versions of each of our arguments.
        endpoint_number = Signal.like(interface.endpoint_number)
        erdy_packets    = Signal.like(interface.number_of_packets)
        tp_direction    = Signal()
        data_error      = Signal.like(interface.retry_required)
        next_sequence   = Signal.like(interface.next_sequence)
        device_address  = Signal.like(self.address)


        def send_packet(response_type, **fields):
            """ Helper that allows us to easily define a packet-send state."""

            # Create a response packet, and mark ourselves as sending it.
            response = response_type()
            m.d.comb += [
                header_source.valid       .eq(1),
                header_source.header      .eq(response.as_value()),

                response.type             .eq(HeaderPacketType.TRANSACTION),
                response.device_address   .eq(device_address),
                response.endpoint_number  .eq(endpoint_number)
            ]

            # Next, fill in each of the fields:
            for field, value in fields.items():
                m.d.comb += response[field].eq(value)

            with m.If(header_source.ready):
                m.d.comb += interface.done.eq(1)
                m.next = "DISPATCH_REQUESTS"



        with m.FSM(domain="ss"):

            # DISPATCH_REQUESTS -- we're actively waiting for any generation requests that come in;
            # and preparing to handle them.
            with m.State("DISPATCH_REQUESTS"):
                m.d.comb += interface.ready.eq(1)

                # In this state, we'll constantly latch in our parameters.
                m.d.ss += [
                    endpoint_number  .eq(interface.endpoint_number),
                    data_error       .eq(interface.retry_required),
                    next_sequence    .eq(interface.next_sequence),
                    erdy_packets     .eq(interface.number_of_packets),
                    tp_direction     .eq(interface.direction),
                    device_address   .eq(request_address)
                ]

                with m.If(interface.send_ack):
                    m.next = "SEND_ACK"
                with m.If(interface.send_stall):
                    m.next = "SEND_STALL"
                with m.If(interface.send_nrdy):
                    m.next = "SEND_NRDY"
                with m.If(interface.send_erdy):
                    m.next = "SEND_ERDY"


            # SEND_ACK -- actively send an ACK packet to our link partner; and wait for that to complete.
            with m.State("SEND_ACK"):
                send_packet(ACKHeaderPacket,
                    subtype           = TransactionPacketSubtype.ACK,
                    direction         = USBDirection.OUT,
                    retry             = data_error,
                    data_sequence     = next_sequence,
                    # As requested: zero when the endpoint can't accept more (flow control) [8.10.2].
                    number_of_packets = erdy_packets,
                )


            # SEND_NRDY -- actively send an NRDY packet to our link partner; and wait for that to complete.
            with m.State("SEND_NRDY"):
                send_packet(NRDYHeaderPacket,
                    subtype           = TransactionPacketSubtype.NRDY,
                    direction         = tp_direction,
                )


            # SEND_ERDY -- actively send an ERDY packet to our link partner; and wait for that to complete.
            with m.State("SEND_ERDY"):
                send_packet(ERDYHeaderPacket,
                    subtype           = TransactionPacketSubtype.ERDY,
                    direction         = tp_direction,
                    number_of_packets = Mux(erdy_packets == 0, 1, erdy_packets),
                )


            # SEND_STALL -- actively send a STALL packet to our link partner; and wait for that to complete.
            with m.State("SEND_STALL"):
                send_packet(ACKHeaderPacket,
                    subtype           = TransactionPacketSubtype.STALL,
                    direction         = tp_direction,   # The endpoint's (control endpoints: OUT).
                    number_of_packets = 1,
                )


        return m



class TransactionPacketReceiver(Elaboratable):
    """ Module responsible for receiving Transaction Packets from the host.

    Attributes
    ----------
    header_sink: HeaderQueue(), input stream
        The stream that carries received header packets up from the host.
    interface: HandshakeReceiverInterface(), output to endpoint
        Interface that detects transaction packets and reports them to the endpoint.
    """

    def __init__(self):

        #
        # I/O port
        #
        self.header_sink     = HeaderQueue()
        self.interface       = HandshakeReceiverInterface()

        self.address         = Signal(7)


    def elaborate(self, platform):
        m = Module()

        header_sink = self.header_sink

        # Decode from the header queue combinationally, then register our outputs: the queue's
        # output mux otherwise feeds every consumer's state in one cycle (125MHz timing).
        interface   = HandshakeReceiverInterface()
        m.d.ss += [getattr(self.interface, name).eq(getattr(interface, name))
            for name in interface.signature.members]

        # Figure out the vitals for the relevant packet.
        new_packet = header_sink.valid
        is_for_us  = header_sink.get_type() == HeaderPacketType.TRANSACTION

        # Handle any transaction packets.
        with m.If(new_packet & is_for_us):

            # We'll handle the relevant header this cycle; so we can take them off
            # the link layer's hands.
            m.d.comb += header_sink.ready.eq(1)

            # Handle the packet according to its subtype.
            with m.Switch(header_sink.header.dw1[0:4]):

                #
                # STATUS packets -- packets requesting a status stage handshake.
                #
                with m.Case(TransactionPacketSubtype.STATUS):

                    # Handle our packet as a status packet...
                    status_packet = StatusHeaderPacket(header_sink.header.as_value())

                    m.d.comb += [
                        # ... fill the fields out in our interface...
                        interface.endpoint_number  .eq(status_packet.endpoint_number),

                        # ... and report the event.
                        interface.status_received  .eq(1)
                    ]


                #
                # ACK packets -- packets that convey transaction status; they both serve as IN
                # tokens and carry any (negative or positive) acknowledgements.
                #
                with m.Case(TransactionPacketSubtype.ACK):

                    # Handle our packet as a status packet...
                    ack_packet = ACKHeaderPacket(header_sink.header.as_value())

                    m.d.comb += [
                        # ... fill the fields out in our interface...
                        interface.endpoint_number    .eq(ack_packet.endpoint_number),
                        interface.retry_required     .eq(ack_packet.retry),
                        interface.next_sequence      .eq(ack_packet.data_sequence),
                        interface.packets_pending    .eq(ack_packet.packets_pending),
                        interface.direction          .eq(ack_packet.direction),
                        interface.host_error         .eq(ack_packet.host_error),
                        interface.number_of_packets  .eq(ack_packet.number_of_packets),

                        # ... and report the event.
                        interface.ack_received       .eq(1)
                    ]

        return m


class PingResponder(Elaboratable):
    """ Answers PING TPs with PING_RESPONSE TPs [USB3.2r1: 8.5.7, 8.5.8]: one for each PING, its
    endpoint number and direction copied from the PING (not validated).

    Attributes
    ----------
    header_sink: HeaderQueue(), input stream
        Header packets from the link layer (the PINGs are taken; TPs are also the TP receiver's).
    header_source: HeaderQueue(), output stream
        PING_RESPONSE TPs to the link layer.
    address: Signal(7), input
        The device's address.
    """

    def __init__(self):
        self.header_sink   = HeaderQueue()
        self.header_source = HeaderQueue()
        self.address       = Signal(7)

    def elaborate(self, platform):
        m = Module()
        sink, source = self.header_sink, self.header_source

        pending   = Signal()
        endpoint  = Signal(4)
        direction = Signal()

        response = NRDYHeaderPacket()     # (PING_RESPONSE: NRDY's fields [Table 8-24])
        m.d.comb += [
            source.valid               .eq(pending),
            source.header              .eq(response.as_value()),
            response.type              .eq(HeaderPacketType.TRANSACTION),
            response.device_address    .eq(self.address),
            response.subtype           .eq(TransactionPacketSubtype.PING_RESPONSE),
            response.direction         .eq(direction),
            response.endpoint_number   .eq(endpoint),
        ]
        with m.If(source.valid & source.ready):
            m.d.ss += pending.eq(0)

        is_ping = (sink.get_type() == HeaderPacketType.TRANSACTION) & \
            (sink.header.dw1[0:4] == TransactionPacketSubtype.PING)
        with m.If(sink.valid & is_ping):
            m.d.comb += sink.ready.eq(1)
            m.d.ss += [
                pending    .eq(1),
                direction  .eq(sink.header.dw1[7]),
                endpoint   .eq(sink.header.dw1[8:12]),
            ]
        return m
