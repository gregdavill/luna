#
# This file is part of LUNA.
#
# Copyright (c) 2020 Great Scott Gadgets <info@greatscottgadgets.com>
# SPDX-License-Identifier: BSD-3-Clause
""" Utilities for building USB3 descriptors into gateware. """

from amaranth                          import *
from amaranth.lib        import wiring
from amaranth.lib.wiring import In, Out
from usb_protocol.emitters.descriptors import DeviceDescriptorCollection

from ...stream                         import SuperSpeedStreamInterface
from ....stream.generator              import ConstantStreamGenerator


class GetDescriptorHandler(wiring.Component):
    """ Gateware that handles responding to GetDescriptor requests.

    Currently does not support descriptors in multiple languages.

    Attributes
    ----------
    value: Signal(16), input
        The value field associated with the Get Descriptor request. Contains the descriptor type and index.
        Decoded into a register: it must be set at least a cycle before ``start`` (it's the SETUP
        packet's, set long before the data stage).
    length: Signal(16), input
        The length field associated with the Get Descriptor request.
        Determines the maximum amount allowed in a response.

    start: Signal(), input
        Strobe that indicates when a descriptor should be transmitted.

    tx: stream_type(), output stream
        Stream that carries our output descriptor data.
    tx_length: Signal(16), output
        The actual length of the descriptor to be sent. At SuperSpeed, used for header generation.

    stall: Signal(), output
        Strobe; pulsed if a STALL handshake should be generated, instead of a response.

    Parameters
    ----------
    domain: string
        The clock domain this generator should belong to. Defaults to ''.
    stream_type: StreamInterface, or subclass
        The type of stream we'll be multiplexing.
    """

    def __init__(self, descriptor_collection: DeviceDescriptorCollection, *,
        usb_domain="ss", stream_type=SuperSpeedStreamInterface):
        """
        Parameters
        ----------
        descriptor_collection: DeviceDescriptorCollection
            The DeviceDescriptorCollection containing the descriptors to use for this device.
        usb_domain: string
            The name of the domain to use for USB data exchange.
        stream_type: StreamInterface subclass
            The type of the stream to be used to carry descriptor data.
        """
        self._domain      = usb_domain
        self._descriptors = descriptor_collection
        self._stream_type = stream_type

        super().__init__({
            "value":      In(16),
            "length":     In(16),

            "start":      In(1),

            "tx":         Out((stream_type()).signature),
            "tx_length":  Out(16),
            "stall":      Out(1),
        })


    def elaborate(self, platform):
        m = Module()

        # Collection that will store each of our descriptor-generation submodules.
        descriptor_generators = {}

        #
        # Create our constant-stream generators for each of our descriptors.
        #
        probe = self._stream_type()
        lanes = len(probe.valid)
        for type_number, index, raw_descriptor in self._descriptors:

            # Create the generator...
            generator = ConstantStreamGenerator(raw_descriptor, domain=self._domain,
                data_width=len(probe.payload), mask=lanes if lanes > 1 else None, max_length_width=16)
            descriptor_generators[(type_number, index)] = generator

            # ... and attach it to this module.
            m.submodules += generator


        #
        # Connect up each of our generators. The one `value` names is decoded into a register (one
        # bit per generator; none set if no descriptor matches): `value` is set by the SETUP packet,
        # long before `start` (the data stage), and decoding it combinationally put it on the paths
        # through the generators' ROM addressing and into the stall handshake (125MHz timing).
        #
        # (Reset-less: the SETUP that resets this handler, as the standard request handler does,
        # also sets `value`, and the selection follows it in the next cycle.)
        generators = list(descriptor_generators.values())
        select     = Signal(len(generators), reset_less=True)
        m.d.sync  += select.eq(Cat(self.value == (type_number << 8 | index)
            for type_number, index in descriptor_generators))

        selected        = self._stream_type()
        selected_length = Signal(16)

        def pick(values):
            """ The selected generator's value (an AND-OR mux: `select` is one-hot or zero). """
            result = 0
            for bit, value in zip(select, values):
                result = result | Mux(bit, value, 0)
            return result

        for bit, generator in zip(select, generators):
            m.d.comb += [
                generator.start        .eq(self.start & bit),
                generator.max_length   .eq(self.length),
                generator.stream.ready .eq(selected.ready & bit),
            ]
        # (Our generators' streams have a valid byte `mask` where our stream has lanes of `valid`.)
        def fields(stream):
            return {"valid": stream.p.mask if lanes > 1 else stream.valid,
                    "first": stream.p.first, "last": stream.p.last, "payload": stream.p.data}
        for field in ('valid', 'first', 'last', 'payload'):
            m.d.comb += getattr(selected, field).eq(pick(fields(generator.stream)[field]
                for generator in generators))
        m.d.comb += selected_length.eq(pick(generator.output_length for generator in generators))

        # If none of our descriptors match, stall any request that comes in.
        m.d.comb += self.stall.eq(self.start & ~select.any())

        #
        # Buffer the output stream (two entries, skid style) to improve timings: the generators'
        # ready is then a register, so the endpoint's ready doesn't reach their ROM addressing.
        #
        skid        = self._stream_type()
        skid_length = Signal(16)
        skid_full   = Signal()
        m.d.comb += selected.ready.eq(~skid_full)

        with m.If(~self.tx.valid.any() | self.tx.ready):
            with m.If(skid_full):
                m.d.sync += [
                    self.tx               .stream_eq(skid, omit={'ready'}),
                    self.tx_length        .eq(skid_length),
                    skid_full             .eq(0),
                ]
            with m.Else():
                m.d.sync += [
                    self.tx               .stream_eq(selected, omit={'ready'}),
                    self.tx_length        .eq(selected_length),
                ]
        with m.Elif(selected.valid.any() & ~skid_full):
            m.d.sync += [
                skid                      .stream_eq(selected, omit={'ready'}),
                skid_length               .eq(selected_length),
                skid_full                 .eq(1),
            ]

        # Convert our sync domain to the domain requested by the user, if necessary.
        if self._domain != "sync":
            m = DomainRenamer({"sync": self._domain})(m)

        return m
