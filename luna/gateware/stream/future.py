#
# This file is part of LUNA.
#
# Copyright (c) 2025 Great Scott Gadgets <info@greatscottgadgets.com>
# SPDX-License-Identifier: BSD-3-Clause

""" Core stream definitions for supporting native Amaranth streams (``amaranth.lib.stream``).

LUNA's own streams (:class:`luna.gateware.stream.StreamInterface` and its variants) carry ``first``
and ``last`` beside their payload, and a multi-bit ``valid`` for streams with several byte lanes.
Amaranth's streams carry only a payload; packetization is part of the payload's shape. :class:`Packet`
is that shape, and :class:`StreamToRFC61` and :class:`RFC61ToStream` adapt between the two kinds of
stream.

The adapters connect signals through; they don't add RFC 61's transfer rules to a LUNA stream that
doesn't follow them (a LUNA producer may deassert ``valid`` before a transfer, e.g. to end a USB 2.0
packet, where an RFC 61 producer must hold it).
"""

from amaranth          import *
from amaranth.lib      import data, stream, wiring
from amaranth.lib.wiring import In, Out


class Packet(data.StructLayout):
    """ Payload shape for a packetized stream.

    Parameters
    ----------
    data_layout: shape-like
        The shape of the data carried by each transfer.
    first: bool
        Whether the payload has a ``first`` flag, asserted with the first data of a packet.
    last: bool
        Whether the payload has a ``last`` flag, asserted with the last data of a packet.
    end: bool
        Whether the payload has an ``end`` flag, asserted on a transfer of its own (whose data isn't
        valid) that ends a packet whose last data couldn't be flagged as it was sent; e.g. a USB
        transfer that ends with a zero-length packet.
    mask: int, optional
        If given, the payload has a ``mask`` with that many bits, each set when the corresponding lane
        (an equal share of ``data``, least significant first) carries valid data.

    The fields are ``first``, ``last``, ``data``, ``end`` and ``mask``, in that order, least significant
    first; those not requested are omitted.
    """

    def __init__(self, data_layout, first=True, last=True, *, end=False, mask=None):
        layout = (first and { "first": unsigned(1) } or {}) \
               | (last  and { "last":  unsigned(1) } or {})
        layout = layout | { "data": data_layout }
        if end:
            layout["end"] = unsigned(1)
        if mask is not None:
            layout["mask"] = unsigned(mask)
        super().__init__(layout)


class StreamToRFC61(wiring.Component):
    """ Adapts a LUNA stream to an Amaranth (RFC 61) stream of :class:`Packet` payloads.

    Attributes
    ----------
    sink: StreamInterface, input stream
        The LUNA stream.
    source: amaranth.lib.stream.Interface, output stream
        The same stream, with ``first``, ``last`` and ``data`` in its payload. If ``valid_width`` is
        more than one, ``valid`` is asserted when any of the sink's lanes is valid, and the lanes that
        are valid are given by the payload's ``mask``.

    Parameters
    ----------
    payload_width: int
        The width of the LUNA stream's payload.
    valid_width: int
        The width of the LUNA stream's ``valid`` (its number of byte lanes).
    """

    def __init__(self, *, payload_width=8, valid_width=1):
        from .        import StreamInterface
        self._lanes = valid_width
        super().__init__({
            "sink":   In(StreamInterface.Signature(payload_width=payload_width, valid_width=valid_width)),
            "source": Out(stream.Signature(Packet(unsigned(payload_width),
                                                  mask=valid_width if valid_width > 1 else None))),
        })

    def elaborate(self, platform):
        m = Module()
        m.d.comb += [
            self.source.valid      .eq(self.sink.valid.any()),
            self.source.p.first    .eq(self.sink.first),
            self.source.p.last     .eq(self.sink.last),
            self.source.p.data     .eq(self.sink.payload),
            self.sink.ready        .eq(self.source.ready),
        ]
        if self._lanes > 1:
            m.d.comb += self.source.p.mask.eq(self.sink.valid)
        return m


class RFC61ToStream(wiring.Component):
    """ Adapts an Amaranth (RFC 61) stream of :class:`Packet` payloads to a LUNA stream.

    Attributes
    ----------
    sink: amaranth.lib.stream.Interface, input stream
        The Amaranth stream; its payload has ``first``, ``last`` and ``data``, and a ``mask`` if
        ``valid_width`` is more than one.
    source: StreamInterface, output stream
        The same stream; if ``valid_width`` is more than one, its ``valid`` is the sink's ``mask``
        while the sink is valid.

    Parameters
    ----------
    payload_width: int
        The width of the LUNA stream's payload.
    valid_width: int
        The width of the LUNA stream's ``valid`` (its number of byte lanes).
    """

    def __init__(self, *, payload_width=8, valid_width=1):
        from .        import StreamInterface
        self._lanes = valid_width
        super().__init__({
            "sink":   In(stream.Signature(Packet(unsigned(payload_width),
                                                 mask=valid_width if valid_width > 1 else None))),
            "source": Out(StreamInterface.Signature(payload_width=payload_width, valid_width=valid_width)),
        })

    def elaborate(self, platform):
        m = Module()
        if self._lanes > 1:
            m.d.comb += self.source.valid.eq(Mux(self.sink.valid, self.sink.p.mask, 0))
        else:
            m.d.comb += self.source.valid.eq(self.sink.valid)
        m.d.comb += [
            self.source.first      .eq(self.sink.p.first),
            self.source.last       .eq(self.sink.p.last),
            self.source.payload    .eq(self.sink.p.data),
            self.sink.ready        .eq(self.source.ready),
        ]
        return m
