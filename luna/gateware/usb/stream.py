#
# This file is part of LUNA.
#
# Copyright (c) 2020 Great Scott Gadgets <info@greatscottgadgets.com>
# SPDX-License-Identifier: BSD-3-Clause

""" Core stream definitions. """

from amaranth          import Elaboratable, Signal, Module, DomainRenamer, unsigned
from amaranth.lib        import data, stream, wiring
from amaranth.lib.wiring import In, Out

from ..stream.arbiter  import StreamArbiter
from ..stream.future   import Packet


class USBOutStreamBoundaryDetector(wiring.Component):
    """ Gateware that detects the packet boundaries of a received USB data stream, and marks them.

    As UTMI/ULPI do not denote the last byte of a packet; this module delays the stream by a byte, in
    order to correctly identify the last bytes.

    Attributes
    ----------
    unprocessed_stream: amaranth.lib.stream.Interface, input stream
        The bytes received (an always-ready stream, as a data packet receiver's); will be processed
        and then output on :attr:``processed_stream``.
    unprocessed_stream_active: Signal(), input
        Asserted while a packet is being received on :attr:``unprocessed_stream``.
    processed_stream: amaranth.lib.stream.Interface, output stream
        The stream produced by this module: the same bytes, a byte behind, as always-ready
        :class:`~luna.gateware.stream.future.Packet` payloads whose ``first`` and ``last`` mark the
        first and last bytes of each packet.

    complete_in: Signal(), input, optional
        Input that accepts an RxComplete signal. If provided; a delayed version will be produced on
        :attr:``complete_out`` after a :attr:``processed_stream`` packet terminates.
    invalid_in: Signal(), input, optional
        Input that accepts an RxInvalid signal. If provided; a delayed version will be produced on
        :attr:``complete_out`` after a :attr:``processed_stream`` packet terminates.


    complete_out: Signal(), output
        If :attr:``complete_in`` is provided; this signal provides a delayed version of that signal
        timed so it is strobed after :attr:``processed_stream`` packets complete.
    invalid_out: Signal(), output
        If :attr:``invalid_out`` is provided; this signal provides a delayed version of that signal
        timed so it is strobed after :attr:``processed_stream`` packets complete.

    Parameters
    ----------
    domain: str
        The name of the domain the stream belongs to; defaults to "usb".
    """

    def __init__(self, domain="usb"):

        self._domain = domain

        super().__init__({
            "unprocessed_stream":         In(stream.Signature(8, always_ready=True)),
            "unprocessed_stream_active":  In(1),
            "processed_stream":           Out(stream.Signature(Packet(unsigned(8)), always_ready=True)),

            "complete_in":                In(1),
            "invalid_in":                 In(1),

            "complete_out":               Out(1),
            "invalid_out":                Out(1),
        })


    def elaborate(self, platform):
        m = Module()

        in_stream  = self.unprocessed_stream
        out_stream = self.processed_stream

        # We'll buffer a single byte of the stream, so we can always be one byte ahead.
        buffered_byte = Signal(8)
        is_first_byte = Signal()

        buffered_complete = Signal()
        buffered_invalid  = Signal()

        with m.FSM(domain='usb'):

            # WAIT_FOR_FIRST_BYTE -- we're not actively receiving data, yet. Wait for the
            # first byte of a new packet.
            with m.State('WAIT_FOR_FIRST_BYTE'):
                m.d.usb += [
                    # We have no data to output, so this can't be our first or last bytes...
                    out_stream.p.first  .eq(0),
                    out_stream.p.last   .eq(0),
                    out_stream.valid    .eq(0),

                    # ... and we can't have gotten a complete or invalid strobe that matters to us.
                    buffered_complete     .eq(0),
                    buffered_invalid      .eq(0),
                    self.complete_out     .eq(0),
                    self.invalid_out      .eq(0),
                ]

                # Once we've received our first byte, buffer it, and mark it as our first byte.
                with m.If(in_stream.valid):
                    m.d.usb += [
                        buffered_byte.eq(in_stream.payload),
                        is_first_byte.eq(1)
                    ]
                    m.next = 'RECEIVE_AND_TRANSMIT'

            # RECEIVE_AND_TRANSMIT -- receive incoming bytes, and transmit our buffered bytes.
            # We'll transmit one byte per byte received; ensuring we always retain a single byte --
            # our last byte.
            with m.State('RECEIVE_AND_TRANSMIT'):
                m.d.usb += out_stream.valid.eq(0)

                # Buffer any complete/invalid signals we get while receiving, so we don't output
                # them before we finish outputting our processed stream.
                m.d.usb += [
                    buffered_complete  .eq(buffered_complete | self.complete_in),
                    buffered_invalid   .eq(buffered_invalid  | self.invalid_in)
                ]

                # If we get a new byte, emit our buffered byte, and store the incoming byte.
                with m.If(in_stream.valid):
                    m.d.usb += [
                        # Output our buffered byte...
                        out_stream.p.data   .eq(buffered_byte),
                        out_stream.valid    .eq(1),

                        # indicate whether our current byte was the first byte captured...
                        out_stream.p.first  .eq(is_first_byte),

                        # ... and store the new, incoming byte.
                        buffered_byte       .eq(in_stream.payload),
                        is_first_byte       .eq(0)
                    ]

                # Once we no longer have an active packet, transmit our _last_ byte,
                # and move back to waiting for an active packet.
                with m.If(~self.unprocessed_stream_active):
                    m.d.usb += [

                        # Output our buffered byte...
                        out_stream.p.data   .eq(buffered_byte),
                        out_stream.valid    .eq(1),
                        out_stream.p.first  .eq(is_first_byte),

                        # ... and indicate that it's the last byte in our stream.
                        out_stream.p.last   .eq(1)
                    ]
                    m.next = 'OUTPUT_STROBES'

            with m.State('OUTPUT_STROBES'):
                m.d.usb += [
                    # We've just finished transmitting our processed stream; so clear our data strobes...
                    out_stream.p.first  .eq(0),
                    out_stream.p.last   .eq(0),
                    out_stream.valid    .eq(0),

                    # ... and output our buffered complete/invalid strobes.
                    self.complete_out .eq(buffered_complete),
                    self.invalid_out  .eq(buffered_invalid)
                ]
                m.next = 'WAIT_FOR_FIRST_BYTE'


        if self._domain != "usb":
            m = DomainRenamer({"usb": self._domain})(m)

        return m


class USBRawSuperSpeedPayload(data.StructLayout):
    """ Payload of a raw SuperSpeed stream: a word of symbols, as carried between the PHY and the link layer.

    Each symbol is a byte of ``data`` and a ``ctrl`` bit, which is set when the byte is a control
    (K) symbol rather than data; symbols are least significant first. The default of four symbols
    a word allows the gearing that makes USB3's high-speed signals manageable.

    Parameters
    ----------
    payload_words: int
        The number of symbols in each word.
    """

    def __init__(self, payload_words=4):
        super().__init__({
            "data": unsigned(8 * payload_words),
            "ctrl": unsigned(payload_words),
        })



class SuperSpeedStreamArbiter(StreamArbiter):
    """ Convenience variant of our StreamArbiter that operates on raw SuperSpeed streams in the ``ss`` domain. """

    def __init__(self):
        super().__init__(stream.Signature(USBRawSuperSpeedPayload()), domain="ss")
