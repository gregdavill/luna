#
# This file is part of LUNA.
#
# SPDX-License-Identifier: BSD-3-Clause
""" USB3ControlEndpoint: its TPs never flow control the control transfer. An ACK with NumP 0 to
a SETUP packet would: the host then waits for an ERDY before the data / status stage
[USB3.2r1: 8.12.2], which the control endpoint never sends. Also a whole GET_DESCRIPTOR transfer
through the standard request handler. """

import unittest

from amaranth.sim import Simulator

from luna.gateware.usb.usb3.endpoints.control import USB3ControlEndpoint
from luna.gateware.usb.usb3.request.standard  import StandardRequestHandler

from .test_usb3_standard_requests import descriptors


class ControlEndpointSetupAckTest(unittest.TestCase):

    def test_setup_ack_nump(self):
        dut = USB3ControlEndpoint()
        result = {}

        async def testbench(ctx):
            # A SETUP DP: GET_DESCRIPTOR(Device), 18 bytes.
            words = [0x01000680, 0x00120000]
            ctx.set(dut.interface.rx_header.setup, 1)
            for i, word in enumerate(words):
                ctx.set(dut.interface.rx.valid, 1); ctx.set(dut.interface.rx.p.mask, 0b1111)
                ctx.set(dut.interface.rx.p.first, i == 0)
                ctx.set(dut.interface.rx.p.last, i == len(words) - 1)
                ctx.set(dut.interface.rx.p.data, word)
                await ctx.tick("ss")
            ctx.set(dut.interface.rx.valid, 0); ctx.set(dut.interface.rx.p.mask, 0)
            ctx.set(dut.interface.rx_complete, 1)
            await ctx.tick("ss")
            ctx.set(dut.interface.rx_complete, 0)

            for _ in range(20):
                if ctx.get(dut.interface.handshakes_out.send_ack):
                    result["nump"]     = ctx.get(dut.interface.handshakes_out.number_of_packets)
                    result["sequence"] = ctx.get(dut.interface.handshakes_out.next_sequence)
                    break
                await ctx.tick("ss")

        sim = Simulator(dut)
        sim.add_clock(8e-9, domain="ss")
        sim.add_testbench(testbench)
        sim.run()

        self.assertIn("nump", result, "no ACK for the SETUP packet")
        self.assertEqual(result["nump"], 1)
        self.assertEqual(result["sequence"], 1)


def control_in(setup_words, length, *, abandoned=None):
    """ Runs a control IN transfer through the standard request handler; returns the SETUP
    ACK's NumP, the data stage's bytes and the status ACK's NumP. ``abandoned``: the SETUP words
    of a request run first, whose data stage the transmitter doesn't take before the host gives up
    on it (its words are left in the endpoint's buffers). """
    collection = descriptors(max_burst=8)
    dut = USB3ControlEndpoint()
    dut.add_request_handler(StandardRequestHandler(collection))
    result = {"data": b""}

    async def wait_ack(ctx, cycles=50):
        for i in range(cycles):
            if ctx.get(dut.interface.handshakes_out.send_ack):
                return ctx.get(dut.interface.handshakes_out.number_of_packets)
            if i < cycles - 1:
                await ctx.tick("ss")
        return None

    async def setup(ctx, words):
        # SETUP DP (2 words), then its verdict.
        iface = dut.interface
        ctx.set(iface.rx_header.setup, 1)
        for i, word in enumerate(words):
            ctx.set(iface.rx.valid, 1); ctx.set(iface.rx.p.mask, 0b1111)
            ctx.set(iface.rx.p.first, i == 0)
            ctx.set(iface.rx.p.last, i == len(words) - 1)
            ctx.set(iface.rx.p.data, word)
            await ctx.tick("ss")
        ctx.set(iface.rx.valid, 0); ctx.set(iface.rx.p.mask, 0)
        ctx.set(iface.rx_complete, 1)
        await ctx.tick("ss")
        ctx.set(iface.rx_complete, 0)
        ctx.set(iface.rx_header.setup, 0)
        nump = await wait_ack(ctx)
        await ctx.tick("ss")
        return nump

    async def request_data(ctx):
        # Data stage: the host's ACK TP asking for a packet.
        iface = dut.interface
        ctx.set(iface.handshakes_in.endpoint_number, 0)
        ctx.set(iface.handshakes_in.number_of_packets, 1)
        ctx.set(iface.handshakes_in.ack_received, 1)
        await ctx.tick("ss")
        ctx.set(iface.handshakes_in.ack_received, 0)

    async def testbench(ctx):
        iface = dut.interface
        if abandoned is not None:
            await setup(ctx, abandoned)
            await request_data(ctx)
            for _ in range(30):
                await ctx.tick("ss")

        # (The transmitter takes words from the data stage on: any left over would be sent first.)
        result["setup_nump"] = await setup(ctx, setup_words)
        ctx.set(iface.tx.ready, 1)
        await request_data(ctx)
        data = bytearray()
        for _ in range(200):
            valid = ctx.get(iface.tx.p.mask)
            if valid:
                word = ctx.get(iface.tx.p.data)
                data += bytes((word >> (8 * i)) & 0xFF for i in range(4) if valid & (1 << i))
                if ctx.get(iface.tx.p.last):
                    break
            await ctx.tick("ss")
        result["data"] = bytes(data)
        for _ in range(10):
            await ctx.tick("ss")

        # Status stage: the endpoint registers the STATUS TP for the handler, which answers it in
        # the next cycle.
        ctx.set(iface.handshakes_in.status_received, 1)
        await ctx.tick("ss")
        ctx.set(iface.handshakes_in.status_received, 0)
        result["status_nump"] = await wait_ack(ctx, cycles=1)

    sim = Simulator(dut)
    sim.add_clock(8e-9, domain="ss")
    sim.add_testbench(testbench)
    sim.run()
    return result, collection


class ControlTransferTest(unittest.TestCase):
    def test_get_device_descriptor(self):
        # GET_DESCRIPTOR(Device), wLength 18.
        result, collection = control_in([0x01000680, 0x00120000], 18)
        self.assertEqual(result["setup_nump"], 1, result)
        self.assertEqual(result["data"], bytes(collection.get_descriptor_bytes(1)), result)
        self.assertEqual(result["status_nump"], 1, result)

    def test_abandoned_descriptor_is_dropped(self):
        # A GET_DESCRIPTOR(Configuration) left with its words buffered, then GET_DESCRIPTOR(Device):
        # the new data stage is the device descriptor alone.
        result, collection = control_in([0x01000680, 0x00120000], 18,
            abandoned=[0x02000680, 0x00FF0000])
        self.assertEqual(result["setup_nump"], 1, result)
        self.assertEqual(result["data"], bytes(collection.get_descriptor_bytes(1)), result)
        self.assertEqual(result["status_nump"], 1, result)

    def test_get_configuration_descriptor_truncated(self):
        # GET_DESCRIPTOR(Configuration), wLength 9: the header only.
        result, collection = control_in([0x02000680, 0x00090000], 9)
        self.assertEqual(result["setup_nump"], 1, result)
        self.assertEqual(result["data"], bytes(collection.get_descriptor_bytes(2))[:9], result)


if __name__ == "__main__":
    unittest.main()
