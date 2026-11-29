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
        The LUNA stream. With ``end``, it has an ``end`` field, and a beat with ``end`` set is a
        transfer even if none of its lanes is valid.
    source: amaranth.lib.stream.Interface, output stream
        The same stream, with ``first``, ``last`` and ``data`` in its payload (and ``end``, with
        ``end``). If ``valid_width`` is more than one, ``valid`` is asserted when any of the sink's
        lanes is valid, and the lanes that are valid are given by the payload's ``mask``.

    Parameters
    ----------
    payload_width: int
        The width of the LUNA stream's payload.
    valid_width: int
        The width of the LUNA stream's ``valid`` (its number of byte lanes).
    end: bool
        Whether the streams carry an ``end`` flag (see :class:`Packet`).
    """

    def __init__(self, *, payload_width=8, valid_width=1, end=False):
        from .        import StreamInterface
        self._lanes = valid_width
        self._end   = end
        super().__init__({
            "sink":   In(StreamInterface.Signature(payload_width=payload_width, valid_width=valid_width,
                                                   extra_fields=[("end", 1)] if end else ())),
            "source": Out(stream.Signature(Packet(unsigned(payload_width), end=end,
                                                  mask=valid_width if valid_width > 1 else None))),
        })

    def elaborate(self, platform):
        m = Module()
        valid = self.sink.valid.any()
        if self._end:
            valid = valid | self.sink.end
            m.d.comb += self.source.p.end.eq(self.sink.end)
        m.d.comb += [
            self.source.valid      .eq(valid),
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
        The Amaranth stream; its payload has ``first``, ``last`` and ``data``, a ``mask`` if
        ``valid_width`` is more than one, and ``end`` with ``end``.
    source: StreamInterface, output stream
        The same stream; if ``valid_width`` is more than one, its ``valid`` is the sink's ``mask``
        while the sink is valid. With ``end``, it has an ``end`` field, set on the sink's ``end``
        transfers; a beat with ``end`` set is a transfer even if none of its lanes is valid.

    Parameters
    ----------
    payload_width: int
        The width of the LUNA stream's payload.
    valid_width: int
        The width of the LUNA stream's ``valid`` (its number of byte lanes).
    end: bool
        Whether the streams carry an ``end`` flag (see :class:`Packet`).
    """

    def __init__(self, *, payload_width=8, valid_width=1, end=False):
        from .        import StreamInterface
        self._lanes = valid_width
        self._end   = end
        super().__init__({
            "sink":   In(stream.Signature(Packet(unsigned(payload_width), end=end,
                                                 mask=valid_width if valid_width > 1 else None))),
            "source": Out(StreamInterface.Signature(payload_width=payload_width, valid_width=valid_width,
                                                    extra_fields=[("end", 1)] if end else ())),
        })

    def elaborate(self, platform):
        m = Module()
        if self._end:
            m.d.comb += self.source.end.eq(self.sink.valid & self.sink.p.end)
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


#
# Endpoint stream ports, as LUNA streams or as Amaranth streams.
#

STREAM_APIS = ("luna", "amaranth")


def stream_port(flow, *, stream_api="luna", luna_signature=None, payload_width=8, valid_width=1, end=False):
    """ The signature member for a stream port that is a LUNA stream or an Amaranth stream.

    Parameters
    ----------
    flow: wiring.In or wiring.Out
        The port's flow: In for a stream into the component, Out for a stream out of it.
    stream_api: "luna" or "amaranth"
        "luna" for a LUNA stream (``luna_signature``, by default a :class:`StreamInterface` of
        ``payload_width`` and ``valid_width``); "amaranth" for an ``amaranth.lib.stream`` stream of
        :class:`Packet` payloads, with a lane mask if ``valid_width`` is more than one.
    end: bool
        Whether the payload has an ``end`` flag; only for Amaranth streams.
    """
    if stream_api == "luna":
        if end:
            raise ValueError("end needs stream_api=\"amaranth\"")
        if luna_signature is None:
            from . import StreamInterface
            luna_signature = StreamInterface.Signature(payload_width=payload_width, valid_width=valid_width)
        return flow(luna_signature)
    elif stream_api == "amaranth":
        return flow(stream.Signature(Packet(unsigned(payload_width), end=end,
                                            mask=valid_width if valid_width > 1 else None)))
    raise ValueError(f"stream_api must be one of {STREAM_APIS}, not {stream_api!r}")


def luna_stream(m, port, *, stream_api="luna", payload_width=8, valid_width=1, name="stream", end=False):
    """ The LUNA stream that a component's logic uses for its stream port ``port``.

    For a LUNA stream port, that's the port. For an Amaranth stream port, it's a LUNA stream adapted to
    the port (with :class:`RFC61ToStream` for a port into the component, which is a flipped interface,
    or :class:`StreamToRFC61` for one out of it), added to ``m`` as a submodule named after ``name``.
    With ``end``, the LUNA stream has an ``end`` field for the port's payload's ``end``.
    """
    if stream_api == "luna":
        return port
    elif stream_api != "amaranth":
        raise ValueError(f"stream_api must be one of {STREAM_APIS}, not {stream_api!r}")

    if isinstance(port, wiring.FlippedInterface):
        adapter = RFC61ToStream(payload_width=payload_width, valid_width=valid_width, end=end)
        m.submodules[f"{name}_adapter"] = adapter
        wiring.connect(m, wiring.flipped(port), adapter.sink)
        return adapter.source
    else:
        adapter = StreamToRFC61(payload_width=payload_width, valid_width=valid_width, end=end)
        m.submodules[f"{name}_adapter"] = adapter
        wiring.connect(m, adapter.source, wiring.flipped(port))
        return adapter.sink


class EndOnIdle(wiring.Component):
    """ Ends each burst of a packetized stream: adds an ``end`` transfer when the stream pauses after
    data that no ``last`` or ``end`` has ended.

    For a stream into an IN endpoint built with ``end=True``, whose data shouldn't wait for more: a
    serial port's, for instance, which the host reads with transfers longer than the data. On the
    ``end``, the endpoint ends its transfer, with a short packet or a ZLP after a full one; so each
    burst reaches the host when it pauses, without the producer knowing which of its data is last.

    Transfers pass through unchanged, without delay. The added ``end`` transfer (``first``,
    ``last``, ``data`` and ``mask`` clear) is held until it's taken, and the sink waits meanwhile.

    Attributes
    ----------
    sink: amaranth.lib.stream.Interface, input stream
        The stream, of :class:`Packet` payloads with ``end``.
    source: amaranth.lib.stream.Interface, output stream
        The same stream, with the ``end`` transfers added.

    Parameters
    ----------
    data_layout: shape-like
        The shape of the data carried by each transfer.
    mask: int, optional
        The width of the payloads' lane ``mask``, if they have one.
    domain: str
        The clock domain of the streams.
    """

    def __init__(self, data_layout=unsigned(8), *, mask=None, domain="sync"):
        self._domain = domain
        layout = Packet(data_layout, end=True, mask=mask)
        super().__init__({
            "sink":   In(stream.Signature(layout)),
            "source": Out(stream.Signature(layout)),
        })

    def elaborate(self, platform):
        m = Module()
        sync = m.d[self._domain]

        unended = Signal()   # Data has passed that no `last` or `end` has ended yet.
        ending  = Signal()   # An `end` transfer is being offered.

        with m.If(ending):
            m.d.comb += [
                self.source.valid  .eq(1),
                self.source.p.end  .eq(1),
            ]
            with m.If(self.source.ready):
                sync += [ending.eq(0), unended.eq(0)]
        with m.Else():
            m.d.comb += [
                self.source.valid  .eq(self.sink.valid),
                self.source.payload.eq(self.sink.payload),
                self.sink.ready    .eq(self.source.ready),
            ]
            with m.If(self.sink.valid & self.source.ready):
                sync += unended.eq(~(self.sink.p.last | self.sink.p.end))
            # Nothing offered: the stream has paused. (We only start offering on a cycle where we
            # offer nothing, so nothing offered is withdrawn.)
            with m.Elif(~self.sink.valid & unended):
                sync += ending.eq(1)

        return m
