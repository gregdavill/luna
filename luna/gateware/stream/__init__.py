#
# This file is part of LUNA.
#
# Copyright (c) 2020-2025 Great Scott Gadgets <info@greatscottgadgets.com>
# SPDX-License-Identifier: BSD-3-Clause

""" Core stream definitions.

LUNA's streams are Amaranth streams (``amaranth.lib.stream``). Packetized streams carry
:class:`Packet` payloads, which mark the first and last data of each packet beside the data.
"""

from amaranth            import *
from amaranth.hdl        import Const
from amaranth.lib        import data, stream, wiring
from amaranth.lib.wiring import In, Out


def stream_eq(sink, source, *, ready=True):
    """ Statements that drive the stream ``sink`` from the stream ``source``.

    ``valid`` and ``payload`` are driven forward, and, unless ``ready`` is false (a read-only tap of
    ``source``), ``ready`` back. A member that's a constant on the side it would be driven on (an
    always-ready stream's ``ready``, or an always-valid one's ``valid``) is skipped.

    For connections that are conditional (made in an ``m.If``, or an FSM state), which
    :func:`amaranth.lib.wiring.connect` can't make.
    """
    statements = []
    if not isinstance(sink.valid, Const):
        statements.append(sink.valid.eq(source.valid))
    statements.append(sink.payload.eq(source.payload))
    if ready and not isinstance(source.ready, Const):
        statements.append(source.ready.eq(sink.ready))
    return statements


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
