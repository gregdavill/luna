#
# This file is part of LUNA.
#
# Copyright (c) 2020 Great Scott Gadgets <info@greatscottgadgets.com>
# SPDX-License-Identifier: BSD-3-Clause

"""
This module contains definitions of memory units that work well for USB applications.
"""

from amaranth            import Cat, Elaboratable, Module, ResetSignal, Signal, DomainRenamer
from amaranth.lib        import wiring
from amaranth.lib.wiring import In, Out
from amaranth.lib.cdc    import AsyncFFSynchronizer, FFSynchronizer
from amaranth.lib.memory import Memory
from amaranth.utils      import exact_log2


class TransactionalizedFIFO(wiring.Component):
    """ Transactionalized, buffer first-in-first-out queue.

    This FIFO is "transactionalized", which means that it allows sets of reads and writes to be "undone".
    Effectively, this FIFO allows "rewinding" its read and write pointers to a previous point in time,
    which makes it ideal for USB transmission or receipt; where the protocol can require blocks of data
    to be retransmitted or ignored.

    Attributes
    ----------
    read_data: Signal(width), output
        Contains the next byte in the FIFO. Valid only when :attr:``empty`` is false.
    read_en: Signal(), input
        When asserted, the current :attr:``read_data`` will move to the next value. The data is not
        internally consumed/dequeued until :attr:``read_commit`` is asserted. This read can be "undone"
        by asserting :attr:``read_discard``. Should only be asserted when :attr:``empty`` is false.
    read_commit: Signal(), input
        Strobe; when asserted, any reads performed since the last commit will be "finalized".
        This effectively frees the memory associated with past reads. If this value is tied to '1',
        the read port on this FIFO gracefully degrades to non-transactionalized port.
    read_discard: Signal(), input
        Strobe; when asserted; any reads since the last commit will be "undone", placing the read pointer
        back at the queue position it had after the last :attr:``read_commit`.
    empty: Signal(), output
        Asserted when no data is available in the FIFO. This signal refers to whether data is available to
        read. :attr:``read_commit`` will not change this value; but :attr:``read_discard`` will.


    write_data: Signal(width), input
        Holds the byte to be added to the FIFO when :attr:``write_en`` is asserted.
    write_en: Signal(), input
        When asserted, the current :attr:``write_data`` will be added to the FIFO; but will not be ready for read
        until :attr:``write_commit`` is asserted. This write can be "undone" by asserting :attr:``write_discard``.
        Should only be asserted when :attr:``full`` is false.
    write_commit: Signal(), input
        Strobe; when asserted, any writes reads performed since the last commit will be "finalized".
        This makes the relevant data available for read.
    write_discard: Signal(), input
        Strobe; when asserted; any writes since the last commit will be "undone", placing the write pointer
        back at the queue position it had after the last :attr:``write_commit`. This frees the relevant memory
        for new writes.
    full: Signal(), output
        Asserted when no space is available for writes in the FIFO. :attr:``write_commit`` will not change
        this value; but :attr:``write_discard`` will.

    space_available: Signal(range(0, depth + 1)), output
        Indicates the amount of space available in the FIFO. Useful for knowing whether we can add e.g. an
        entire packet to the FIFO.


    Attributes
    ----------
    width: int
        The width of each entry in the FIFO.
    depth: int
        The number of allowed entries in the FIFO.
    name: str
        The name of the relevant FIFO; to produce nicer debug output.
        If not provided, Amaranth will attempt auto-detection.
    domain: str
        The name of the domain this module should exist in.
    """

    def __init__(self, *, width, depth, name=None, domain="sync"):
        self.width  = width
        self.depth  = depth
        self.name   = name
        self.domain = domain

        super().__init__({
            "read_data":        Out(width),
            "read_en":          In(1),
            "read_commit":      In(1),
            "read_discard":     In(1),
            "empty":            Out(1),

            "write_data":       In(width),
            "write_en":         In(1),
            "write_commit":     In(1),
            "write_discard":    In(1),
            "full":             Out(1),

            "space_available":  Out(range(0, depth + 1)),
        })


    def elaborate(self, platform):
        m = Module()

        # Range shortcuts for internal signals.
        address_range = range(0, self.depth + 1)

        #
        # Core internal "backing store".
        #
        m.submodules[self.name] = memory = Memory(shape=self.width, depth=self.depth + 1, init=[])
        read_port = memory.read_port()
        write_port = memory.write_port()

        # Always connect up our memory's data/en ports to ours.
        m.d.comb += [
            self.read_data  .eq(read_port.data),

            write_port.data .eq(self.write_data),
            write_port.en   .eq(self.write_en & ~self.full)
        ]

        #
        # Write port.
        #

        # We'll track two pieces of data: our _committed_ write position, and our current un-committed write one.
        # This will allow us to rapidly backtrack to our pre-commit position.
        committed_write_pointer = Signal(address_range)
        current_write_pointer   = Signal(address_range)
        m.d.comb += write_port.addr.eq(current_write_pointer)


        # Compute the location for the next write, accounting for wraparound. We'll not assume a binary-sized
        # buffer; so we'll compute the wraparound manually.
        next_write_pointer      = Signal.like(current_write_pointer)
        with m.If(current_write_pointer == self.depth):
            m.d.comb += next_write_pointer.eq(0)
        with m.Else():
            m.d.comb += next_write_pointer.eq(current_write_pointer + 1)


        # If we're writing to the fifo, update our current write position.
        with m.If(self.write_en & ~self.full):
            m.d.sync += current_write_pointer.eq(next_write_pointer)

        # If we're committing a FIFO write, update our committed position.
        with m.If(self.write_commit):
            m.d.sync += committed_write_pointer.eq(current_write_pointer)

        # If we're discarding our current write, reset our current position,
        with m.If(self.write_discard):
            m.d.sync += current_write_pointer.eq(committed_write_pointer)


        #
        # Read port.
        #

        # We'll track two pieces of data: our _committed_ read position, and our current un-committed read one.
        # This will allow us to rapidly backtrack to our pre-commit position.
        committed_read_pointer = Signal(address_range)
        current_read_pointer   = Signal(address_range)


        # Compute the location for the next read, accounting for wraparound. We'll not assume a binary-sized
        # buffer; so we'll compute the wraparound manually.
        next_read_pointer      = Signal.like(current_read_pointer)
        with m.If(current_read_pointer == self.depth):
            m.d.comb += next_read_pointer.eq(0)
        with m.Else():
            m.d.comb += next_read_pointer.eq(current_read_pointer + 1)


        # Our memory always takes a single cycle to provide its read output; so we'll update its address
        # "one cycle in advance". Accordingly, if we're about to advance the FIFO, we'll use the next read
        # address as our input. If we're not, we'll use the current one.
        with m.If(self.read_en & ~self.empty):
            m.d.comb += read_port.addr.eq(next_read_pointer)
        with m.Else():
            m.d.comb += read_port.addr.eq(current_read_pointer)


        # If we're reading from our the fifo, update our current read position.
        with m.If(self.read_en & ~self.empty):
            m.d.sync += current_read_pointer.eq(next_read_pointer)

        # If we're committing a FIFO write, update our committed position.
        with m.If(self.read_commit):
            m.d.sync += committed_read_pointer.eq(current_read_pointer)

        # If we're discarding our current write, reset our current position,
        with m.If(self.read_discard):
            m.d.sync += current_read_pointer.eq(committed_read_pointer)


        #
        # FIFO status.
        #

        # Our FIFO is empty if our read and write pointers are in the same. We'll use the current
        # read position (which leads ahead) and the committed write position (which lags behind).
        m.d.comb += self.empty.eq(current_read_pointer == committed_write_pointer)

        # For our space available, we'll use the current write position (which leads ahead) and our committed
        # read position (which lags behind). This yields two cases: one where the buffer isn't wrapped around,
        # and one where it is.
        with m.If(self.full):
            m.d.comb += self.space_available.eq(0)
        with m.Elif(committed_read_pointer <= current_write_pointer):
            m.d.comb += self.space_available.eq(self.depth - (current_write_pointer - committed_read_pointer))
        with m.Else():
            m.d.comb += self.space_available.eq(committed_read_pointer - current_write_pointer - 1)

        # Our FIFO is full if we don't have any space available.
        m.d.comb += self.full.eq(next_write_pointer == committed_read_pointer)


        # If we're not supposed to be in the sync domain, rename our sync domain to the target.
        if self.domain != "sync":
            m = DomainRenamer({"sync": self.domain})(m)

        return m



class FastAsyncFIFO(wiring.Component):
    """ Clock domain crossing FIFO whose read side runs from registers.

    :class:`amaranth.lib.fifo.AsyncFIFO` derives ``r_rdy`` from a combinational compare of its Gray
    code pointers, and feeds that into the read address of its memory. With a fast read clock, such
    as the ECP5 SerDes' 250MHz PIPE clock, that path doesn't meet timing. Here, the ``w_rdy`` and
    ``r_rdy`` flags are registers, computed a cycle ahead from the next pointer values, and the read
    address is the read pointer register. In exchange, each flag takes a cycle longer to see a change
    made on the other side.

    The memory is read asynchronously (LUT RAM, on most FPGAs), so ``r_data`` holds the oldest entry
    whenever ``r_rdy`` is asserted. The ports and resets otherwise behave as :class:`AsyncFIFO`'s:
    the write domain's reset empties the FIFO, and is reported on ``r_rst``; a read domain reset
    leaves the FIFO's contents alone. There are no level outputs.

    Parameters
    ----------
    width: int
        The width of each entry.
    depth: int
        The number of entries; a power of two, at least 2.
    w_domain: str
        The write clock domain.
    r_domain: str
        The read clock domain.

    Attributes
    ----------
    w_data: Signal(width), input
    w_en: Signal(), input
    w_rdy: Signal(), output
        Write port. ``w_data`` is written on each cycle that has both ``w_en`` and ``w_rdy`` asserted.
    r_data: Signal(width), output
    r_en: Signal(), input
    r_rdy: Signal(), output
        Read port. ``r_data`` is consumed on each cycle that has both ``r_en`` and ``r_rdy`` asserted.
    r_rst: Signal(), output
        Asserted, for at least one read domain cycle, after the write domain's reset has emptied
        the FIFO.
    """

    def __init__(self, *, width, depth, w_domain="write", r_domain="read"):
        if depth < 2 or depth & (depth - 1):
            raise ValueError(f"FIFO depth must be a power of two, at least 2, not {depth}")

        self.width     = width
        self.depth     = depth
        self._w_domain = w_domain
        self._r_domain = r_domain

        super().__init__({
            "w_data":  In(width),
            "w_en":    In(1),
            "w_rdy":   Out(1),

            "r_data":  Out(width),
            "r_en":    In(1),
            "r_rdy":   Out(1),
            "r_rst":   Out(1),
        })


    def elaborate(self, platform):
        m = Module()

        w_domain = self._w_domain
        r_domain = self._r_domain

        # The pointers carry one more bit than the address, to tell a full FIFO from an empty one.
        address_bits = exact_log2(self.depth)
        pointer_bits = address_bits + 1

        m.submodules.storage = storage = Memory(shape=self.width, depth=self.depth, init=[])
        write_port = storage.write_port(domain=w_domain)
        read_port  = storage.read_port(domain="comb")

        # The read pointers aren't reset by the read domain's reset, which would leave them out of
        # step with the write pointer; the write domain's reset moves them instead (below).
        r_bin  = Signal(pointer_bits, reset_less=True)
        r_gray = Signal(pointer_bits, reset_less=True)

        #
        # Write side.
        #
        w_bin   = Signal(pointer_bits)
        w_gray  = Signal(pointer_bits)
        w_full  = Signal()

        # The read pointer, in the write domain.
        w_r_gray = Signal(pointer_bits)
        m.submodules.r_gray_cdc = FFSynchronizer(r_gray, w_r_gray, o_domain=w_domain)

        # The FIFO is full when the write pointer is the read pointer with its top two bits inverted.
        full_gray   = Cat(w_r_gray[:-2], ~w_r_gray[-2:])

        do_write    = self.w_en & ~w_full
        w_bin_next  = (w_bin + 1)[:pointer_bits]
        w_gray_next = _to_gray(w_bin_next)

        m.d.comb += [
            self.w_rdy        .eq(~w_full),
            write_port.addr   .eq(w_bin[:address_bits]),
            write_port.data   .eq(self.w_data),
            write_port.en     .eq(do_write),
        ]
        with m.If(do_write):
            m.d[w_domain] += [
                w_bin   .eq(w_bin_next),
                w_gray  .eq(w_gray_next),
                w_full  .eq(w_gray_next == full_gray),
            ]
        with m.Else():
            m.d[w_domain] += w_full.eq(w_gray == full_gray)

        #
        # Read side.
        #
        r_empty = Signal(init=1)

        # The write pointer, in the read domain.
        r_w_gray = Signal(pointer_bits)
        m.submodules.w_gray_cdc = FFSynchronizer(w_gray, r_w_gray, o_domain=r_domain)

        # The write domain's reset reaches the read domain asserted asynchronously, and released
        # synchronously. While it's asserted, the read pointer follows the write pointer, which
        # empties the FIFO.
        w_reset = ResetSignal(w_domain, allow_reset_less=True)
        r_reset = Signal()
        m.submodules.reset_cdc = AsyncFFSynchronizer(w_reset, r_reset, o_domain=r_domain)

        do_read     = self.r_en & self.r_rdy
        r_bin_next  = (r_bin + 1)[:pointer_bits]
        r_gray_next = _to_gray(r_bin_next)

        m.d.comb += [
            self.r_rdy        .eq(~r_empty & ~r_reset),
            read_port.addr    .eq(r_bin[:address_bits]),
            self.r_data       .eq(read_port.data),
        ]
        with m.If(r_reset):
            m.d[r_domain] += [
                r_bin       .eq(_from_gray(r_w_gray)),
                r_gray      .eq(r_w_gray),
                r_empty     .eq(1),
                self.r_rst  .eq(1),
            ]
        with m.Elif(do_read):
            m.d[r_domain] += [
                r_bin       .eq(r_bin_next),
                r_gray      .eq(r_gray_next),
                r_empty     .eq(r_gray_next == r_w_gray),
                self.r_rst  .eq(0),
            ]
        with m.Else():
            m.d[r_domain] += [
                r_empty     .eq(r_gray == r_w_gray),
                self.r_rst  .eq(0),
            ]

        return m


def _to_gray(value):
    return value ^ (value >> 1)


def _from_gray(value):
    bits = [value[-1]]
    for bit in reversed(value[:-1]):
        bits.insert(0, bits[0] ^ bit)
    return Cat(*bits)
