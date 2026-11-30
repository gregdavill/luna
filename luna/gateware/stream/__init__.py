#
# This file is part of LUNA.
#
# Copyright (c) 2020 Great Scott Gadgets <info@greatscottgadgets.com>
# SPDX-License-Identifier: BSD-3-Clause

""" Core stream definitions. """

from amaranth          import Elaboratable, Signal, Module
from amaranth.hdl      import Const
from amaranth.lib      import wiring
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


class StreamInterface(wiring.PureInterface):
    """ Simple interface implementing a unidirectional data stream.

    This class is similar to LiteX's streams; but instances may be optimized for
    interaction with USB PHYs. Accordingly, some uses may add restrictions; this
    is typically indicated by subclassing this interface.

    Directions are given from the originator's point of view.

    Attributes
    -----------
    valid: Signal(), from originator
        Indicates that the current payload bytes are valid pieces of the current transaction.
    first: Signal(), from originator
        Indicates that the payload byte is the first byte of a new packet.
    last: Signal(), from originator
        Indicates that the payload byte is the last byte of the current packet.
    payload: Signal(payload_width), from originator
        The data payload to be transmitted.

    ready: Signal(), from receiver
        Indicates that the receiver will accept the payload byte at the next active
        clock edge. Can be de-asserted to put backpressure on the transmitter.

    Parameters
    ----------
    payload_width: int
        The width of the stream's payload, in bits.
    valid_width: int
        The width of the stream's ``valid`` signal.
    extra_fields: list of tuples, optional
        A flat (non-nested) list of (name, width) tuples indicating any extra fields present,
        all driven by the originator.
    signature: StreamInterface.Signature, optional
        The signature of the interface; replaces the parameters above.
    """

    class Signature(wiring.Signature):
        """ Signature of a :class:`StreamInterface`, from the originator's point of view. """

        def __init__(self, *, payload_width=8, valid_width=1, extra_fields=()):
            self._extra_fields = tuple((name, width) for name, width in extra_fields)
            super().__init__({
                "valid":    Out(valid_width),
                "ready":    In(1),

                "first":    Out(1),
                "last":     Out(1),

                "payload":  Out(payload_width),
                **{name: Out(width) for name, width in self._extra_fields},
            })

        @property
        def extra_fields(self):
            return self._extra_fields

        def __eq__(self, other):
            return type(other) is type(self) and other.members == self.members

        def create(self, *, path=None, src_loc_at=0):
            return StreamInterface(signature=self, path=path, src_loc_at=1 + src_loc_at)


    def __init__(self, payload_width=8, valid_width=1, extra_fields=None, *,
                 signature=None, path=None, src_loc_at=0):
        """
        Parameter:
            payload_width -- The width of the payload packets.
        """

        if signature is None:
            signature = StreamInterface.Signature(payload_width=payload_width, valid_width=valid_width,
                extra_fields=extra_fields or ())

        # ... store the names of our extra fields...
        self._extra_fields = [name for name, _ in signature.extra_fields]

        # ... and create our basic stream.
        super().__init__(signature, path=path, src_loc_at=1 + src_loc_at)


    @property
    def data(self):
        """ Semantic alias for :attr:``payload``.

        In some cases, this makes more sense to write; so we'll allow either.
        Individual sections of the code base should stick to one or the other (please).
        """
        return self.payload


    def attach(self, interface, omit=None):
        # Create lists of fields to be copied -to- the interface (RHS fields),
        # and lists of fields to be copied -from- the interface (LHS fields).
        rhs_fields = ['valid', 'first', 'last', 'payload', *self._extra_fields]
        lhs_fields = ['ready']
        assignments = []

        if omit:
            rhs_fields = [field for field in rhs_fields if field not in omit]
            lhs_fields = [field for field in lhs_fields if field not in omit]


        # Create each of our assignments.
        for field in rhs_fields:
            assignment = getattr(interface, field).eq(getattr(self, field))
            assignments.append(assignment)
        for field in lhs_fields:
            assignment = getattr(self, field).eq(getattr(interface, field))
            assignments.append(assignment)

        return assignments

    def connect(self, interface, omit=None):
        return self.attach(interface, omit=omit)


    def stream_eq(self, interface, *, omit=None):
        """ A hopefully more clear version of .connect() that more clearly indicates data_flow direction.

        This will either solve a common footgun or introduce a new one. We'll see and adapt accordingly.
        """
        return interface.attach(self, omit=omit)


    def tap(self, interface, *, tap_ready=False, **kwargs):
        """ Simple extension to stream_eq() that captures a read-only view of the stream.

        This connects all signals from ``interface`` to their equivalents in this stream.
        """
        core = self.stream_eq(interface, omit={"ready"}, **kwargs)

        if tap_ready:
            core.append(self.ready.eq(interface.ready))

        return core
