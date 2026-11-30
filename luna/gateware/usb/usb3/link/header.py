#
# This file is part of LUNA.
#
# Copyright (c) 2020 Great Scott Gadgets <info@greatscottgadgets.com>
# SPDX-License-Identifier: BSD-3-Clause
""" Header Packet data interfacing definitions."""

import operator
import functools

from enum import IntEnum

from amaranth           import *
from amaranth.lib       import data, stream, wiring
from amaranth.lib.wiring import In, Out

from ....stream.arbiter import StreamArbiter


class HeaderPacketLayout(data.StructLayout):
    """ Layout of a header packet type: its DW0-DW2 fields, followed by the link-layer fields of DW3.

    Views of this layout are instances of the header packet class that defined it.
    """

    def __init__(self, header_type):
        self._header_type = header_type
        super().__init__({
            name: width for name, width in [
                *header_type.DW0_LAYOUT,
                *header_type.DW1_LAYOUT,
                *header_type.DW2_LAYOUT,
                *header_type.LINK_LAYER_FIELDS,
            ]
        })


    @property
    def header_type(self):
        return self._header_type


    def __call__(self, target):
        return self._header_type(target)


    def __repr__(self):
        return f"HeaderPacketLayout({self._header_type.__qualname__})"



class HeaderPacket(data.View):
    """ View of a Header Packet; subclasses describe each type of header packet.

    Each subclass describes the fields of its data words (DW0-DW2) as lists of (name, width),
    least significant bit first; the link-layer fields of DW3 are shared by every header packet.

    Parameters
    ----------
    target: value-like, optional
        The 128 bits viewed as a header packet. If omitted, a new signal is created.
    name: str, optional
        The name of the new signal, if one is created.
    """

    # Create overrideable constants that allow us to specialize
    # the data words of our headers in subclasses.
    DW0_LAYOUT = [('dw0', 32)]
    DW1_LAYOUT = [('dw1', 32)]
    DW2_LAYOUT = [('dw2', 32)]

    LINK_LAYER_FIELDS = [
        ('crc16',           16),
        ('sequence_number',  3),
        ('dw3_reserved',     3),
        ('hub_depth',        3),
        ('delayed',          1),
        ('deferred',         1),
        ('crc5',             5),
    ]

    @classmethod
    def get_layout(cls):
        """ Returns the layout of the HeaderPacket (sub)class. """
        if "_layout" not in cls.__dict__:
            cls._layout = HeaderPacketLayout(cls)
        return cls._layout


    def __init__(self, target=None, *, name=None, src_loc_at=0):
        layout = self.get_layout()
        if target is None:
            target = Signal(layout, name=name, src_loc_at=1 + src_loc_at).as_value()
        super().__init__(layout, target)


    def get_type(self):
        """ Returns the selection of bits in DW0 that encode the packet type. """
        return self.as_value()[0:5]



def HeaderQueue(header_type=HeaderPacket):
    """ Returns the signature of a header queue: a stream of header packets, of the given type.

    Directions are given from the producer's point of view. The payload is a view of the header
    packet type (so, e.g., ``queue.payload.get_type()`` gives the type of the packet offered).
    """
    return stream.Signature(header_type.get_layout())



class HeaderQueueArbiter(StreamArbiter):
    """ Gateware that accepts a collection of header queues, and merges them into a single queue.

    Add produces using ``add_producer``.

    Attributes
    ----------
    source: amaranth.lib.stream.Interface, output queue
        A single header queue that carries data from all producer queues.
    """

    def __init__(self):
        super().__init__(HeaderQueue(), domain="ss")


    def add_producer(self, interface):
        """ Adds a header queue that will add packets into this mux. """
        self.add_stream(interface)



class HeaderQueueDemultiplexer(wiring.Component):
    """ Gateware that accepts a single Header Queue, and routes it to multiple modules.

    Assumes that each type of header is handled by a separate module, and thus no two inputs
    will assert :attr:``ready`` at the same time.

    Add consumers using ``add_consumer``.

    Attributes
    ----------
    sink: amaranth.lib.stream.Interface, input queue
        The single header queue to be distributed to all of our consumers.
    """

    def __init__(self):
        self._consumers = []

        super().__init__({
            "sink":  In(HeaderQueue()),
        })


    def add_consumer(self, interface):
        """ Adds a header queue that will consume packets from this mux. """
        self._consumers.append(interface)


    def elaborate(self, platform):
        m = Module()

        # Share the ``valid`` signal and header itself with every consumer.
        for consumer in self._consumers:
            m.d.comb += [
                consumer.valid   .eq(self.sink.valid),
                consumer.payload .eq(self.sink.payload),
            ]

        # OR together all of the ``ready`` signals to produce our multiplex'd ready.
        sink_ready = functools.reduce(operator.__or__, (c.ready for c in self._consumers))
        m.d.comb += self.sink.ready.eq(sink_ready)


        return m
