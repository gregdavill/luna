#
# This file is part of LUNA.
#
# Copyright (c) 2020 Great Scott Gadgets <info@greatscottgadgets.com>
# SPDX-License-Identifier: BSD-3-Clause

""" Stream multiplexers/arbiters. """

from amaranth       import *
from amaranth.lib        import wiring
from amaranth.lib.wiring import In, Out
from .              import StreamInterface


class StreamMultiplexer(wiring.Component):
    """ Gateware that merges a collection of StreamInterfaces into a single interface.

    This variant performs no scheduling. Assumes that only one stream will be communicating at once.

    Attributes
    ----------
    output: StreamInterface(), output stream
        Our output interface; has all of the active busses merged together.
    """

    def __init__(self, stream_type=StreamInterface):
        """
        Parameters:
            stream_type   -- The type of stream we'll be multiplexing. Must be a subclass of StreamInterface.
        """

        # Collection that stores each of the interfaces added to this bus.
        self._inputs = []

        super().__init__({
            "output":  Out((stream_type()).signature),
        })


    def add_input(self, input_interface):

        """ Adds a transmit interface to the multiplexer. """
        self._inputs.append(input_interface)


    def elaborate(self, platform):
        m = Module()

        #
        # Our basic functionality is simple: we'll build a priority encoder that
        # connects whichever interface has its .valid signal high.
        #

        conditional = m.If

        for interface in self._inputs:

            # If the given interface is asserted, drive our output with its signals.
            with conditional(interface.valid):
                m.d.comb += interface.attach(self.output)

            # After our first iteration, use Elif instead of If.
            conditional = m.Elif


        return m



class StreamArbiter(wiring.Component):
    """ Gateware that merges a collection of StreamInterfaces into a single interface.

    This variant uses a simple priority scheduler; and will use a standard valid/ready handshake
    to schedule a single stream to communicate at a time. Bursts of ``valid`` will never be interrupted,
    so streams will only be switched once the current transmitter drops ``valid`` low.


    Attributes
    ----------
    source: StreamInterface(), output stream
        Our output interface; has all of the active busses merged together.

    idle: Signal(), output
        Asserted when none of our streams is currently active.
    pause: Signal(), input
        While asserted, no new burst is started; a burst in progress completes.

    Parameters
    ----------
    stream_type: subclass of StreamInterface
        If provided, sets the type of stream we'll be multiplexing (and thus our output type).
    domain: str
        The name of the domain in which this arbiter should operate. Defaults to "sync".
    """

    def __init__(self, *, stream_type=StreamInterface, domain="sync"):
        self._domain = domain

        # Collection that stores each of the interfaces added to this bus (and their holds).
        self._sinks     = []
        self._holds     = []
        self._pausables = []

        super().__init__({
            "source":  Out((stream_type()).signature),
            "idle":    Out(1),
            "pause":   In(1),
        })


    def add_stream(self, stream, *, hold=None, pausable=True):
        """ Adds a stream to our arbiter.

        Parameters
        ----------
        stream: StreamInterface subclass
            The stream to be added. Streams added first will have higher priority.
        hold: Value, optional
            While asserted, this stream doesn't start a new burst, as ``pause`` but for this stream
            only; e.g. to let another stream that's between bursts go first.
        pausable: bool
            Whether ``pause`` applies to this stream. A stream that's never valid while paused can
            opt out, keeping its ready independent of ``pause``.
        """
        self._sinks.append(stream)
        self._holds.append(hold)
        self._pausables.append(pausable)


    def elaborate(self, platform):
        m = Module()
        active_stream = self.source

        # Keep track of which stream is currently active.
        stream_count        = len(self._sinks)
        active_stream_index = Signal(range(stream_count))

        # A burst continues while `valid` stays high; a new burst waits while paused, or while its
        # stream is held.
        in_burst = Signal()
        m.d.sync += in_burst.eq(active_stream.valid.any())
        blocked = []
        for index, (hold, pausable) in enumerate(zip(self._holds, self._pausables)):
            stream_blocked = Signal(name=f"blocked_{index}")
            m.d.comb += stream_blocked.eq(((self.pause if pausable else 0) |
                (hold if hold is not None else 0)) & ~in_burst)
            blocked.append(stream_blocked)

        #
        # Stream output multiplexer.
        #
        with m.Switch(active_stream_index):

            # Generate a switch case for each of our possible stream indexes..
            for index, stream in enumerate(self._sinks):
                with m.Case(index):

                    # ... and connect up the stream while in that case, unless its new burst is
                    # blocked. A blocked stream is disconnected rather than masked: the USB3 link layer
                    # transmits the output's data even when it isn't valid.
                    with m.If(blocked[index]):
                        m.d.comb += stream.ready.eq(0)
                    with m.Else():
                        m.d.comb += active_stream.stream_eq(stream)


        #
        # Active stream selection.
        #

        # Only change which stream we're working with when the active stream stops transmitting.
        with m.If(~active_stream.valid):

            # Assume we're idle until proven otherwise.
            m.d.comb += self.idle.eq(1)

            # Check other streams to see if any are valid. We'll use a reversed list in order to maintain
            # our priority order; as the last assignment here "wins".
            for stream_index in reversed(range(stream_count)):

                # If another stream -is- valid, set it to be the active stream.
                with m.If(self._sinks[stream_index].valid & ~blocked[stream_index]):
                    m.d.comb += self.idle.eq(0)
                    m.d.sync += active_stream_index.eq(stream_index)


        # If we're operating in a domain other than sync, replace 'sync' with it.
        if self._domain != "sync":
            m =  DomainRenamer(self._domain)(m)

        return m
