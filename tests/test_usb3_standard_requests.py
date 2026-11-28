#
# This file is part of LUNA.
#
# SPDX-License-Identifier: BSD-3-Clause
""" The USB3 StandardRequestHandler [USB3.2r1: 9.4], driven at its request interface: GET_STATUS,
SET/CLEAR_FEATURE, GET/SET_INTERFACE, Request Errors, and its endpoint halt and sequence reset
outputs. """

import unittest

from amaranth import *
from amaranth.sim import Simulator

from usb_protocol.emitters import SuperSpeedDeviceDescriptorCollection
from usb_protocol.types import USBRequestType, USBRequestRecipient, USBStandardRequests as R

from luna.gateware.usb.usb3.request.standard import StandardRequestHandler, endpoint_bit

DEVICE, INTERFACE, ENDPOINT = USBRequestRecipient.DEVICE, USBRequestRecipient.INTERFACE, USBRequestRecipient.ENDPOINT
EP_IN, EP_OUT, MPS = 0x81, 0x02, 1024


def descriptors(max_burst=1):
    """ A SuperSpeed device whose interface 0 has a bulk IN and a bulk OUT endpoint. """
    d = SuperSpeedDeviceDescriptorCollection()
    with d.DeviceDescriptor() as dd:
        dd.idVendor, dd.idProduct = 0x1209, 0x0001
        dd.bcdUSB, dd.bMaxPacketSize0 = 3.2, 9
        dd.bNumConfigurations = 1
    with d.ConfigurationDescriptor() as c:
        with c.InterfaceDescriptor() as i:
            i.bInterfaceNumber = 0
            for address in (EP_IN, EP_OUT):
                with i.EndpointDescriptor() as e:
                    e.bEndpointAddress, e.wMaxPacketSize = address, MPS
                    with e.SuperSpeedCompanion() as sc:
                        sc.bMaxBurst = max_burst - 1
    return d


class Host:
    def __init__(self, ctx, dut):
        self.ctx, self.dut = ctx, dut
        self.sequence_resets = 0     # OR of the sequence-reset strobes seen
        self.addresses       = []    # addresses applied by SET_ADDRESS

    async def tick(self):
        iface = self.dut.interface
        self.sequence_resets |= self.ctx.get(iface.endpoint_sequence_reset)
        if self.ctx.get(iface.address_changed):
            self.addresses.append(self.ctx.get(iface.new_address))
        await self.ctx.tick("ss")

    async def request(self, recipient, request, value=0, index=0, length=0, data_in=False):
        """ Returns ("ACK" | "STALL", data stage bytes (IN) or None). """
        ctx, iface = self.ctx, self.dut.interface
        setup = iface.setup
        ctx.set(setup.type, USBRequestType.STANDARD)
        ctx.set(setup.recipient, recipient)
        ctx.set(setup.request, request)
        ctx.set(setup.value, value)
        ctx.set(setup.index, index)
        ctx.set(setup.length, length)
        ctx.set(setup.is_in_request, int(data_in))
        ctx.set(setup.received, 1)
        await self.tick()
        ctx.set(setup.received, 0)
        for _ in range(3):
            await self.tick()
        data = None
        if data_in:
            ctx.set(iface.data_requested, 1)
            stalled = ctx.get(iface.handshakes_out.send_stall)
            await self.tick()
            ctx.set(iface.data_requested, 0)
            if stalled:
                return "STALL", None
            for _ in range(6):
                valid = ctx.get(iface.tx.valid)
                if valid and data is None:
                    # The transmitter takes the word (ready only once valid, as LUNA's does).
                    word = ctx.get(iface.tx.data)
                    count = bin(valid).count("1")
                    data = word.to_bytes(4, "little")[:count]
                    ctx.set(iface.tx.ready, 1)
                await self.tick()
                ctx.set(iface.tx.ready, 0)
        ctx.set(iface.status_requested, 1)
        ack, stall = ctx.get(iface.handshakes_out.send_ack), ctx.get(iface.handshakes_out.send_stall)
        await self.tick()
        ctx.set(iface.status_requested, 0)
        for _ in range(2):
            await self.tick()
        assert ack != stall, (ack, stall)
        return ("ACK" if ack else "STALL"), data

    async def get_status(self, recipient, index=0, status_type=0):
        result, data = await self.request(recipient, R.GET_STATUS, status_type, index, 2, data_in=True)
        return int.from_bytes(data, "little") if result == "ACK" else None


def run(test, configured=True, skiplist=()):
    dut = StandardRequestHandler(descriptors(max_burst=8), skiplist=skiplist)

    async def tb(ctx):
        ctx.set(dut.interface.active_config, 1 if configured else 0)
        await test(Host(ctx, dut), ctx, dut)

    m = Module()
    m.domains.ss = ClockDomain()
    m.submodules.dut = dut
    sim = Simulator(m)
    sim.add_clock(8e-9, domain="ss")
    sim.add_testbench(tb)
    sim.run()


class StandardRequestHandlerTest(unittest.TestCase):
    def test_endpoint_halt(self):
        async def test(host, ctx, dut):
            halted = lambda: ctx.get(dut.interface.endpoint_halted)
            self.assertEqual(await host.get_status(ENDPOINT, EP_IN), 0)
            self.assertEqual((await host.request(ENDPOINT, R.SET_FEATURE, 0, EP_IN))[0], "ACK")
            self.assertEqual(halted(), 1 << endpoint_bit(EP_IN))
            self.assertEqual(await host.get_status(ENDPOINT, EP_IN), 1)
            self.assertEqual(await host.get_status(ENDPOINT, EP_OUT), 0)
            host.sequence_resets = 0
            self.assertEqual((await host.request(ENDPOINT, R.CLEAR_FEATURE, 0, EP_IN))[0], "ACK")
            self.assertEqual(halted(), 0)
            self.assertEqual(host.sequence_resets, 1 << endpoint_bit(EP_IN))
            # ClearFeature(ENDPOINT_HALT) resets the sequence even when not halted [9.4.5].
            host.sequence_resets = 0
            self.assertEqual((await host.request(ENDPOINT, R.CLEAR_FEATURE, 0, EP_OUT))[0], "ACK")
            self.assertEqual(host.sequence_resets, 1 << endpoint_bit(EP_OUT))
            # Endpoint 0: no functional stall; clearing is accepted, setting is a request error.
            self.assertEqual((await host.request(ENDPOINT, R.CLEAR_FEATURE, 0, 0x00))[0], "ACK")
            self.assertEqual((await host.request(ENDPOINT, R.SET_FEATURE, 0, 0x80))[0], "STALL")
            self.assertEqual(await host.get_status(ENDPOINT, 0x80), 0)
            # Unknown endpoints: request error.
            self.assertEqual((await host.request(ENDPOINT, R.SET_FEATURE, 0, 0x83))[0], "STALL")
            self.assertEqual((await host.request(ENDPOINT, R.CLEAR_FEATURE, 0, 0x01))[0], "STALL")
            self.assertIsNone(await host.get_status(ENDPOINT, 0x82))
            # SetConfiguration clears halts.
            self.assertEqual((await host.request(ENDPOINT, R.SET_FEATURE, 0, EP_OUT))[0], "ACK")
            self.assertEqual(halted(), 1 << endpoint_bit(EP_OUT))
            self.assertEqual((await host.request(DEVICE, R.SET_CONFIGURATION, 1))[0], "ACK")
            await host.tick()
            self.assertEqual(halted(), 0)
        run(test)

    def test_device_status_and_features(self):
        async def test(host, ctx, dut):
            self.assertEqual(await host.get_status(DEVICE), 0)  # bus powered, nothing enabled
            self.assertEqual((await host.request(DEVICE, R.SET_FEATURE, 48))[0], "ACK")  # U1_ENABLE
            self.assertEqual((await host.request(DEVICE, R.SET_FEATURE, 49))[0], "ACK")  # U2_ENABLE
            self.assertEqual(await host.get_status(DEVICE), 0b01100)
            self.assertEqual((await host.request(DEVICE, R.CLEAR_FEATURE, 48))[0], "ACK")
            self.assertEqual((await host.request(DEVICE, R.SET_FEATURE, 50))[0], "ACK")  # LTM_ENABLE
            self.assertEqual(await host.get_status(DEVICE), 0b11000)
            self.assertEqual((await host.request(DEVICE, R.SET_FEATURE, 1))[0], "STALL")  # remote wakeup (SS: reserved)
            self.assertEqual((await host.request(DEVICE, R.SET_FEATURE, 48, index=1))[0], "STALL")
            self.assertIsNone(await host.get_status(DEVICE, status_type=1))  # PTM status: unsupported
        run(test)

    def test_interfaces(self):
        async def test(host, ctx, dut):
            self.assertEqual(await host.get_status(INTERFACE, 0), 0)
            self.assertIsNone(await host.get_status(INTERFACE, 1))
            result, data = await host.request(INTERFACE, R.GET_INTERFACE, 0, 0, 1, data_in=True)
            self.assertEqual((result, data), ("ACK", b"\x00"))
            self.assertEqual((await host.request(INTERFACE, R.GET_INTERFACE, 0, 1, 1, data_in=True))[0], "STALL")
            self.assertEqual((await host.request(INTERFACE, R.SET_FEATURE, 0, 0x0200))[0], "ACK")  # FUNCTION_SUSPEND
            # SetInterface: the interface's endpoints are reinitialized (halt cleared, sequence reset).
            self.assertEqual((await host.request(ENDPOINT, R.SET_FEATURE, 0, EP_IN))[0], "ACK")
            host.sequence_resets = 0
            self.assertEqual((await host.request(INTERFACE, R.SET_INTERFACE, 0, 0))[0], "ACK")
            self.assertEqual(host.sequence_resets, (1 << endpoint_bit(EP_IN)) | (1 << endpoint_bit(EP_OUT)))
            self.assertEqual(ctx.get(dut.interface.endpoint_halted), 0)
            self.assertEqual((await host.request(INTERFACE, R.SET_INTERFACE, 1, 0))[0], "STALL")  # no alternate 1
            self.assertEqual((await host.request(INTERFACE, R.SET_INTERFACE, 0, 1))[0], "STALL")  # no interface 1
        run(test)

    def test_address_state_restrictions(self):
        async def test(host, ctx, dut):
            self.assertEqual(await host.get_status(DEVICE), 0)
            self.assertEqual(await host.get_status(ENDPOINT, 0x00), 0)
            self.assertIsNone(await host.get_status(ENDPOINT, EP_IN))
            self.assertIsNone(await host.get_status(INTERFACE, 0))
            self.assertEqual((await host.request(DEVICE, R.SET_FEATURE, 48))[0], "STALL")
            self.assertEqual((await host.request(ENDPOINT, R.SET_FEATURE, 0, EP_IN))[0], "STALL")
            self.assertEqual((await host.request(ENDPOINT, R.CLEAR_FEATURE, 0, 0x00))[0], "ACK")
            self.assertEqual((await host.request(INTERFACE, R.SET_INTERFACE, 0, 0))[0], "STALL")
        run(test, configured=False)

    @staticmethod
    def string_3(setup):
        """ A skiplist entry: GET_DESCRIPTOR(string 3), left to another handler. """
        return (setup.request == R.GET_DESCRIPTOR) & (setup.value == 0x0303)

    async def send_setup(self, host, ctx, dut, request, value, length):
        """ Sends only the SETUP of a device-to-host request. """
        setup = dut.interface.setup
        ctx.set(setup.type, USBRequestType.STANDARD)
        ctx.set(setup.recipient, DEVICE)
        ctx.set(setup.request, request)
        ctx.set(setup.value, value)
        ctx.set(setup.length, length)
        ctx.set(setup.is_in_request, 1)
        ctx.set(setup.received, 1)
        await host.tick()
        ctx.set(setup.received, 0)

    async def assert_silent(self, host, ctx, dut):
        """ Runs a data stage and a status stage, and checks that the handler answers neither. """
        iface = dut.interface
        for strobe in (iface.data_requested, iface.status_requested):
            ctx.set(strobe, 1)
            for _ in range(4):
                self.assertFalse(ctx.get(iface.tx.valid))
                self.assertFalse(ctx.get(iface.handshakes_out.send_ack))
                self.assertFalse(ctx.get(iface.handshakes_out.send_stall))
                await host.tick()
                ctx.set(strobe, 0)

    def test_skiplist(self):
        # A skiplisted request gets no data and no handshake from this handler.
        async def test(host, ctx, dut):
            await self.send_setup(host, ctx, dut, R.GET_DESCRIPTOR, 0x0303, 255)
            await self.assert_silent(host, ctx, dut)

            # The other requests are still handled, GET_DESCRIPTOR included.
            self.assertEqual(await host.get_status(DEVICE), 0)
            result, data = await host.request(DEVICE, R.GET_DESCRIPTOR, 0x0100, 0, 18, data_in=True)
            self.assertEqual((result, data), ("ACK", bytes([18, 1, 0x20, 0x03])))
        run(test, skiplist=[self.string_3])

    def test_skiplist_mid_request(self):
        # The host gives up on a GET_DESCRIPTOR after its SETUP, leaving this handler mid-request,
        # and sends a skiplisted request: that one still gets nothing from this handler.
        async def test(host, ctx, dut):
            await self.send_setup(host, ctx, dut, R.GET_DESCRIPTOR, 0x0100, 18)
            for _ in range(4):
                await host.tick()
            await self.send_setup(host, ctx, dut, R.GET_DESCRIPTOR, 0x0303, 255)
            await self.assert_silent(host, ctx, dut)

            # The next request is this handler's again.
            self.assertEqual(await host.get_status(DEVICE), 0)
        run(test, skiplist=[self.string_3])

    def test_setup_restarts_a_request(self):
        # The host gives up on a GET_DESCRIPTOR after its SETUP, and sets the address.
        async def test(host, ctx, dut):
            await self.send_setup(host, ctx, dut, R.GET_DESCRIPTOR, 0x0100, 18)
            for _ in range(4):
                await host.tick()
            self.assertEqual((await host.request(DEVICE, R.SET_ADDRESS, 5))[0], "ACK")
            self.assertEqual(host.addresses, [5])
        run(test)

    async def take_words(self, host, ctx, dut, count):
        """ Starts a data stage a few cycles after the SETUP, and takes only its first ``count``
        words. """
        iface = dut.interface
        for _ in range(3):
            await host.tick()
        ctx.set(iface.data_requested, 1)
        await host.tick()
        ctx.set(iface.data_requested, 0)
        for _ in range(10):
            if ctx.get(iface.tx.valid) and count:
                ctx.set(iface.tx.ready, 1)
                count -= 1
            else:
                ctx.set(iface.tx.ready, 0)
            await host.tick()
        ctx.set(iface.tx.ready, 0)

    def test_setup_abandons_a_descriptor(self):
        # The host gives up on a configuration descriptor two words in; a device descriptor read
        # next starts at its own first byte.
        async def test(host, ctx, dut):
            await self.send_setup(host, ctx, dut, R.GET_DESCRIPTOR, 0x0200, 255)
            await self.take_words(host, ctx, dut, 2)
            result, data = await host.request(DEVICE, R.GET_DESCRIPTOR, 0x0100, 0, 18, data_in=True)
            self.assertEqual((result, data), ("ACK", bytes([18, 1, 0x20, 0x03])))
        run(test)

    def test_setup_abandons_a_status_word(self):
        # The host gives up on a GET_STATUS without taking its word. The next GET_STATUS offers
        # nothing before its data stage.
        async def test(host, ctx, dut):
            iface = dut.interface
            await self.send_setup(host, ctx, dut, R.GET_STATUS, 0, 2)
            await self.take_words(host, ctx, dut, 0)
            await self.send_setup(host, ctx, dut, R.GET_STATUS, 0, 2)
            for _ in range(4):
                self.assertFalse(ctx.get(iface.tx.valid))
                await host.tick()
            self.assertEqual(await host.get_status(DEVICE), 0)
        run(test)


if __name__ == "__main__":
    unittest.main()
