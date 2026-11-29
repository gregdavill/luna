#
# This file is part of LUNA.
#
# Copyright (c) 2024 Great Scott Gadgets <info@greatscottgadgets.com>
# SPDX-License-Identifier: BSD-3-Clause
import random
import unittest

from amaranth import ClockDomain, Module
from amaranth.sim import Simulator

from luna.gateware.test.utils import LunaGatewareTestCase, usb_domain_test_case

from amaranth.lib        import wiring
from amaranth.lib.wiring import In, Out
from luna.gateware.interface.ulpi import ULPIControlTranslator, ULPIRegisterWindow, ULPIRxEventDecoder, ULPITransmitTranslator, \
    UTMITranslator

class TestULPIRegisters(LunaGatewareTestCase):
    FRAGMENT_UNDER_TEST = ULPIRegisterWindow

    USB_CLOCK_FREQUENCY = 60e6
    SYNC_CLOCK_FREQUENCY = None

    def initialize_signals(self):
        yield self.dut.ulpi_dir.eq(0)

        yield self.dut.read_request.eq(0)
        yield self.dut.write_request.eq(0)


    @usb_domain_test_case
    def test_idle_behavior(self):
        """ Ensure we apply a NOP whenever we're not actively performing a command. """
        self.assertEqual((yield self.dut.ulpi_data_out), 0)


    @usb_domain_test_case
    def test_register_read(self):
        """ Validates a register read. """

        # Poison the register value with a fail value (0xBD).
        yield self.dut.ulpi_data_in.eq(0xBD)

        # Set up a read request.
        yield self.dut.address.eq(0)
        yield

        # After a read request, we should be busy...
        yield from self.pulse(self.dut.read_request)
        self.assertEqual((yield self.dut.busy), 1)

        # ... and then, since dir is unasserted, we should have a read command.
        yield
        self.assertEqual((yield self.dut.ulpi_data_out), 0b11000000)

        # We should continue to present the command...
        yield from self.advance_cycles(10)
        self.assertEqual((yield self.dut.ulpi_data_out), 0b11000000)
        self.assertEqual((yield self.dut.busy), 1)

        # ... until the host accepts it.
        yield self.dut.ulpi_next.eq(1)
        yield

        # We should then wait for a single bus turnaround cycle before reading.
        yield

        # And then should read whatever value is present.
        yield self.dut.ulpi_data_in.eq(0x07)
        yield
        yield
        self.assertEqual((yield self.dut.read_data), 0x07)

        # Finally, we should return to idle.
        self.assertEqual((yield self.dut.busy), 0)


    @usb_domain_test_case
    def test_interrupted_read(self):
        """ Validates how a register read works when interrupted by a change in DIR. """

        # Set up a read request while DIR is asserted.
        yield self.dut.ulpi_dir.eq(1)
        yield self.dut.address.eq(0)
        yield from self.pulse(self.dut.read_request)

        # We shouldn't try to output anything until DIR is de-asserted.
        yield from self.advance_cycles(1)
        self.assertEqual((yield self.dut.ulpi_out_req), 0)
        yield from self.advance_cycles(10)
        self.assertEqual((yield self.dut.ulpi_out_req), 0)

        # De-assert DIR, and let the platform apply a read command.
        yield self.dut.ulpi_dir.eq(0)
        yield from self.advance_cycles(2)
        self.assertEqual((yield self.dut.ulpi_data_out), 0b11000000)

        # Assert DIR again; interrupting the read. This should bring
        # the platform back to its "waiting for the bus" state.
        yield self.dut.ulpi_dir.eq(1)
        yield from self.advance_cycles(2)
        self.assertEqual((yield self.dut.ulpi_out_req), 0)

        # Clear DIR, and validate that the device starts driving the command again
        yield self.dut.ulpi_dir.eq(0)
        yield from self.advance_cycles(2)
        self.assertEqual((yield self.dut.ulpi_data_out), 0b11000000)

        # Apply NXT so the read can finally continue.
        yield self.dut.ulpi_next.eq(1)
        yield

        # We should then wait for a single bus turnaround cycle before reading.
        yield

        # And then should read whatever value is present.
        yield self.dut.ulpi_data_in.eq(0x07)
        yield
        yield
        self.assertEqual((yield self.dut.read_data), 0x07)

        # Finally, we should return to idle.
        self.assertEqual((yield self.dut.busy), 0)


    @usb_domain_test_case
    def test_register_write(self):

        # Set up a write request.
        yield self.dut.address.eq(0b10)
        yield self.dut.write_data.eq(0xBC)
        yield

        # Starting the request should make us busy.
        yield from self.pulse(self.dut.write_request)
        self.assertEqual((yield self.dut.busy), 1)

        # ... and then, since dir is unasserted, we should have a write command.
        yield
        self.assertEqual((yield self.dut.ulpi_data_out), 0b10000010)

        # We should continue to present the command...
        yield from self.advance_cycles(10)
        self.assertEqual((yield self.dut.ulpi_data_out), 0b10000010)
        self.assertEqual((yield self.dut.busy), 1)

        # ... until the host accepts it.
        yield self.dut.ulpi_next.eq(1)
        yield

        # We should then present the data to be written...
        yield self.dut.ulpi_next.eq(0)
        yield
        self.assertEqual((yield self.dut.ulpi_data_out), 0xBC)

        # ... and continue doing so until the host accepts it...
        yield from self.advance_cycles(10)
        self.assertEqual((yield self.dut.ulpi_data_out), 0xBC)

        yield self.dut.ulpi_next.eq(1)
        yield from self.advance_cycles(2)

        # ... at which point stop should be asserted for one cycle.
        self.assertEqual((yield self.dut.ulpi_stop), 1)
        yield

        # Finally, we should go idle.
        self.assertEqual((yield self.dut.ulpi_stop), 0)
        self.assertEqual((yield self.dut.busy), 0)


class ULPIRxEventDecoderTest(LunaGatewareTestCase):

    USB_CLOCK_FREQUENCY = 60e6
    SYNC_CLOCK_FREQUENCY = None

    def instantiate_dut(self):

        self.ulpi = wiring.Signature({
            "dir":  Out(wiring.Signature({"i": In(1)})),
            "nxt":  Out(wiring.Signature({"i": In(1)})),
            "data": Out(wiring.Signature({"i": In(8)})),
        }).create(path=("ulpi",))

        return ULPIRxEventDecoder(ulpi_bus=self.ulpi)


    def initialize_signals(self):
        yield self.ulpi.dir.i.eq(0)
        yield self.ulpi.nxt.i.eq(0)
        yield self.ulpi.data.i.eq(0)
        yield self.dut.register_operation_in_progress.eq(0)


    @usb_domain_test_case
    def test_decode(self):

        # Provide a test value.
        yield self.ulpi.data.i.eq(0xAB)

        # First, set DIR and NXT at the same time, and verify that we
        # don't register an RxEvent.
        yield self.ulpi.dir.i.eq(1)
        yield self.ulpi.nxt.i.eq(1)

        yield from self.advance_cycles(5)
        self.assertEqual((yield self.dut.last_rx_command), 0x00)

        # Nothing should change when we drop DIR and NXT.
        yield self.ulpi.dir.i.eq(0)
        yield self.ulpi.nxt.i.eq(0)
        yield
        self.assertEqual((yield self.dut.last_rx_command), 0x00)


        # Setting DIR but not NXT should trigger an RxEvent; but not
        # until one cycle of "bus turnaround" has passed.
        yield self.ulpi.dir.i.eq(1)

        yield self.ulpi.data.i.eq(0x12)
        yield
        self.assertEqual((yield self.dut.last_rx_command), 0x00)

        yield self.ulpi.data.i.eq(0b00011110)
        yield from self.advance_cycles(2)

        self.assertEqual((yield self.dut.last_rx_command), 0b00011110)

        # Validate that we're decoding this RxCommand correctly.
        self.assertEqual((yield self.dut.line_state),     0b10)
        self.assertEqual((yield self.dut.vbus_valid),        1)
        self.assertEqual((yield self.dut.rx_active),         1)
        self.assertEqual((yield self.dut.rx_error),          0)
        self.assertEqual((yield self.dut.host_disconnect),   0)


class ControlTranslatorTest(LunaGatewareTestCase):

    USB_CLOCK_FREQUENCY = 60e6
    SYNC_CLOCK_FREQUENCY = None

    def instantiate_dut(self):
        self.reg_window = ULPIRegisterWindow()
        return ULPIControlTranslator(register_window=self.reg_window, own_register_window=True)


    def initialize_signals(self):
        dut = self.dut

        # Initialize our register signals to their default values.
        yield dut.xcvr_select.eq(1)
        yield dut.dm_pulldown.eq(1)
        yield dut.dp_pulldown.eq(1)
        yield dut.use_external_vbus_indicator.eq(0)
        yield dut.bus_idle.eq(1)


    @usb_domain_test_case
    def test_multiwrite_behavior(self):

        # Give our initialization some time to settle,
        # and verify that we haven't initiated anyting in that interim.
        yield from self.advance_cycles(10)
        self.assertEqual((yield self.reg_window.write_request), 0)

        # Change signals that span two registers.
        yield self.dut.op_mode.eq(0b11)
        yield self.dut.dp_pulldown.eq(0)
        yield self.dut.dm_pulldown.eq(0)
        yield
        yield

        # Once we've changed these, we should start trying to apply
        # our new value to the function control register.
        self.assertEqual((yield self.reg_window.address),      0x04)
        self.assertEqual((yield self.reg_window.write_data),   0b01011001)

        # which should occur until the data and address are accepted.
        yield self.reg_window.ulpi_next.eq(1)
        yield from self.wait_until(self.reg_window.done, timeout=10)
        yield
        yield

        # We should then experience a write to the function control register.
        self.assertEqual((yield self.reg_window.address),      0x0A)
        self.assertEqual((yield self.reg_window.write_data),   0b00000000)

        # Wait for that action to complete..
        yield self.reg_window.ulpi_next.eq(1)
        yield from self.wait_until(self.reg_window.done, timeout=10)
        yield
        yield

        # After which we shouldn't be trying to write anything at all.
        self.assertEqual((yield self.reg_window.address),       0)
        self.assertEqual((yield self.reg_window.write_data),    0)
        self.assertEqual((yield self.reg_window.write_request), 0)


class ULPITransmitTranslatorTest(unittest.TestCase):
    """ The transmit translator, between a UTMI source and a PHY that takes a byte at each edge with NXT. """

    def transmit(self, packets, *, nxt=lambda cycle: True, bus_idle=lambda cycle: True, op_mode=0, gap=4):
        """ Sends each packet in turn, with tx_valid low for ``gap`` cycles before each. The PHY asserts
        NXT in the cycles ``nxt`` picks, while we drive a byte; and has the bus itself in cycles where
        ``bus_idle`` is false. Returns what the PHY saw: (cycle, byte) for each byte it took, and
        (cycle, "STP", byte) for each stop. """
        dut = ULPITransmitTranslator()
        m = Module()
        m.domains.usb = ClockDomain()
        m.submodules.dut = dut
        seen = []

        async def testbench(ctx):
            ctx.set(dut.op_mode, op_mode)
            queue = [list(packet) for packet in packets]
            wait  = gap

            for cycle in range(400):
                outputs = data, stp, driving = \
                    ctx.get(dut.ulpi_data_out), ctx.get(dut.ulpi_stp), ctx.get(dut.ulpi_out_req)

                phy_nxt = nxt(cycle) and driving and not stp
                ctx.set(dut.ulpi_nxt, phy_nxt)
                ctx.set(dut.bus_idle, bus_idle(cycle))

                sending = bool(queue) and not wait
                ctx.set(dut.tx_valid, sending)
                ctx.set(dut.tx_data, queue[0][0] if sending else 0x5A)

                # Our outputs are registers: none of the inputs we've just set reach them before the edge.
                self.assertEqual((ctx.get(dut.ulpi_data_out), ctx.get(dut.ulpi_stp), ctx.get(dut.ulpi_out_req)),
                    outputs)

                if stp:
                    seen.append((cycle, "STP", data))
                elif phy_nxt and bus_idle(cycle):
                    seen.append((cycle, data))

                if sending and ctx.get(dut.tx_ready):
                    queue[0].pop(0)
                    if not queue[0]:
                        queue.pop(0)
                        wait = gap
                elif wait:
                    wait -= 1

                await ctx.tick("usb")

        sim = Simulator(m)
        sim.add_clock(1 / 60e6, domain="usb")
        sim.add_testbench(testbench)
        sim.run()
        return seen


    def transfers(self, seen):
        """ Splits what the PHY saw into (bytes, byte driven with STP) pairs, checking that each STP
        comes in the cycle after the PHY took the transfer's last byte. """
        transfers, current = [], []
        for event in seen:
            if event[1] == "STP":
                self.assertEqual(event[0], current[-1][0] + 1)
                transfers.append(([byte for _, byte in current], event[2]))
                current = []
            else:
                current.append(event)
        self.assertEqual(current, [])
        return transfers


    def test_transmit(self):
        # The transmit command carries the PID; each byte after it follows the PHY taking the last.
        rng   = random.Random(0)
        draws = [rng.random() < 0.3 for _ in range(400)]
        patterns = {
            "every cycle": lambda cycle: True,
            "every fifth": lambda cycle: cycle % 5 == 0,
            "random":      lambda cycle: draws[cycle],
        }
        for name, nxt in patterns.items():
            with self.subTest(nxt=name):
                seen = self.transmit([[0xC3, 0x11, 0x22, 0x33]], nxt=nxt)
                self.assertEqual(self.transfers(seen), [([0x43, 0x11, 0x22, 0x33], 0x00)])


    def test_handshake(self):
        # A packet of only a PID: its transmit command, then STP.
        self.assertEqual(self.transfers(self.transmit([[0xD2]])), [([0x42], 0x00)])


    def test_no_bit_stuffing(self):
        # A NOPID command, with every byte after it; the stop drives 0xFF, for a bit-stuff error.
        seen = self.transmit([[0x00, 0x00, 0x00]], op_mode=0b10, nxt=lambda cycle: cycle % 3 == 0)
        self.assertEqual(self.transfers(seen), [([0x40, 0x00, 0x00, 0x00], 0xFF)])


    def test_command_waits_for_bus(self):
        # Our command is on the bus from cycle 5. NXT while the PHY has the bus is part of its own
        # transfer; the command is only taken once the bus is ours again.
        seen = self.transmit([[0xC3, 0x11]], nxt=lambda cycle: cycle >= 8,
            bus_idle=lambda cycle: not 6 <= cycle < 12)
        self.assertEqual(seen[0], (12, 0x43))
        self.assertEqual(self.transfers(seen), [([0x43, 0x11], 0x00)])


    def test_next_transmission_waits_for_stop(self):
        # tx_valid falls for one cycle between packets, while the PHY has yet to take the first
        # packet's last byte; the packets stay separate.
        seen = self.transmit([[0xC3, 0x11], [0x4B, 0x22]], gap=1, nxt=lambda cycle: cycle % 8 == 0)
        self.assertEqual(self.transfers(seen), [([0x43, 0x11], 0x00), ([0x4B, 0x22], 0x00)])


class UTMITranslatorOutputTest(unittest.TestCase):
    """ The translator at its ULPI pins. """

    def simulate(self, testbench):
        ulpi = wiring.Signature({
            "data": Out(wiring.Signature({"i": In(8), "o": Out(8), "oe": Out(1)})),
            "nxt":  Out(wiring.Signature({"i": In(1)})),
            "stp":  Out(wiring.Signature({"o": Out(1)})),
            "dir":  Out(wiring.Signature({"i": In(1)})),
        }).create(path=("ulpi",))
        utmi = UTMITranslator(ulpi=ulpi, handle_clocking=False)
        m = Module()
        m.domains.usb = ClockDomain()
        m.submodules.utmi = utmi

        async def run(ctx):
            await testbench(ctx, ulpi, utmi)

        sim = Simulator(m)
        sim.add_clock(1 / 60e6, domain="usb")
        sim.add_testbench(run)
        sim.run()


    def test_random_inputs(self):
        # The data and STP lines come from registers: none of the inputs reach them between clock edges.
        rng = random.Random(0)

        async def testbench(ctx, ulpi, utmi):
            for _ in range(3000):
                outputs = ctx.get(ulpi.data.o), ctx.get(ulpi.stp.o)
                ctx.set(ulpi.dir.i,   rng.random() < 0.2)
                ctx.set(ulpi.nxt.i,   rng.random() < 0.5)
                ctx.set(ulpi.data.i,  rng.randrange(256))
                ctx.set(utmi.tx_valid, rng.random() < 0.7)
                ctx.set(utmi.tx_data, rng.randrange(256))
                if rng.random() < 0.02:
                    ctx.set(utmi.op_mode, rng.randrange(4))
                self.assertEqual((ctx.get(ulpi.data.o), ctx.get(ulpi.stp.o)), outputs)
                await ctx.tick("usb")

        self.simulate(testbench)


    def exchange(self, *, packets, op_modes):
        """ Sends ``packets`` and makes ``op_modes`` changes, each at a cycle of its own (a dict, by
        cycle), to a PHY that takes a byte every third cycle; returns the transfers the PHY saw, as
        (bytes, byte driven with STP). Cycles count from when the translator has finished any register
        writes it makes at start-up. """
        transfers = []

        async def testbench(ctx, ulpi, utmi):
            # The PHY's register reset values: nothing to write until op_mode changes.
            ctx.set(utmi.xcvr_select, 0b01)
            ctx.set(utmi.dp_pulldown, 1)
            ctx.set(utmi.dm_pulldown, 1)

            packet  = []
            current = None
            start   = None
            quiet   = 0
            for cycle in range(400):
                data, stp = ctx.get(ulpi.data.o), ctx.get(ulpi.stp.o)

                # The PHY: a transfer starts with a command, and ends with STP.
                nxt = 0
                if stp and current is not None:
                    transfers.append((current, data))
                    current = None
                elif not stp and (current is not None or data != 0) and cycle % 3 == 0:
                    nxt = 1
                    current = (current or []) + [data]
                ctx.set(ulpi.nxt.i, nxt)

                quiet = 0 if ctx.get(utmi.busy) else quiet + 1
                if start is None and quiet == 8:
                    start = cycle
                    transfers.clear()
                if start is not None:
                    packet = packets.get(cycle - start, packet)
                    if cycle - start in op_modes:
                        ctx.set(utmi.op_mode, op_modes[cycle - start])
                ctx.set(utmi.tx_valid, bool(packet))
                ctx.set(utmi.tx_data, packet[0] if packet else 0)

                self.assertEqual((ctx.get(ulpi.data.o), ctx.get(ulpi.stp.o)), (data, stp))
                if packet and ctx.get(utmi.tx_ready):
                    packet = packet[1:]
                await ctx.tick("usb")

        self.simulate(testbench)
        return transfers


    def test_transmit_and_register_write(self):
        # A transmit, a register write (from an op_mode change) and another transmit.
        transfers = self.exchange(packets={20: [0xC3, 0x11, 0x22], 130: [0x4B]}, op_modes={70: 0b01})
        self.assertEqual(transfers, [
            ([0x43, 0x11, 0x22], 0x00),
            ([0x84, 0b01001001], 0x00),
            ([0x4B], 0x00),
        ])


    def test_register_write_goes_first(self):
        # A register write and a transmit, wanted in the same cycle: the write goes first, so the
        # transmit runs in the mode it was sent with.
        with self.subTest("normal"):
            transfers = self.exchange(packets={20: [0xC3, 0x11]}, op_modes={20: 0b01})
            self.assertEqual(transfers, [([0x84, 0b01001001], 0x00), ([0x43, 0x11], 0x00)])

        # As a test mode's J or K starts: bit stuffing disabled, and the transmit begins.
        with self.subTest("no bit stuffing"):
            transfers = self.exchange(packets={20: [0x00, 0x00, 0x00]}, op_modes={20: 0b10})
            self.assertEqual(transfers, [([0x84, 0b01010001], 0x00), ([0x40, 0x00, 0x00, 0x00], 0xFF)])
