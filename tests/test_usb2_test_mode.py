#
# This file is part of LUNA.
#
# SPDX-License-Identifier: BSD-3-Clause
""" USB2 test modes [USB2.0: 7.1.20, 9.4.9] on a full high-speed device: SetFeature(TEST_MODE),
then Test_J / Test_K / Test_SE0_NAK / Test_Packet on the UTMI bus. """

from luna.gateware.test            import usb_domain_test_case
from luna.gateware.test.usb2       import USBDeviceTest
from luna.gateware.test.contrib    import usb_packet

from luna.gateware.usb.usb2        import USBPacketID, USBSpeed
from luna.gateware.usb.usb2.device import USBDevice, TEST_PACKET_BYTES as TEST_PACKET, TEST_PACKET_GAP
from luna.gateware.usb.usb2.reset  import USBResetSequencer
from luna.gateware.usb.usb2.endpoints.stream import USBStreamInEndpoint

from usb_protocol.emitters         import DeviceDescriptorCollection

SET_FEATURE, CLEAR_FEATURE, TEST_MODE = 3, 1, 2
TEST_J, TEST_K, TEST_SE0_NAK, TEST_PACKET_SELECTOR = 1, 2, 3, 4
LINE_SE0, LINE_J, LINE_K = 0b00, 0b01, 0b10

# Reset sequencer delays, squeezed so the high-speed handshake fits a simulation.
FAST_RESET_TIMING = {
    "_CYCLES_5_MICROSECONDS":   20,
    "_CYCLES_2P5_MICROSECONDS": 10,
    "_CYCLES_2_MILLISECONDS":   40,
    "_CYCLES_2P5_MILLISECONDS": 2000,
    "_CYCLES_3_MILLISECONDS":   600,
}


class USB2TestModeTest(USBDeviceTest):
    """ :meta private: """

    FRAGMENT_UNDER_TEST = USBDevice
    FRAGMENT_ARGUMENTS  = {'handle_clocking': False}

    @classmethod
    def setUpClass(cls):
        cls._saved_timing = {name: getattr(USBResetSequencer, name) for name in FAST_RESET_TIMING}
        for name, value in FAST_RESET_TIMING.items():
            setattr(USBResetSequencer, name, value)

    @classmethod
    def tearDownClass(cls):
        for name, value in cls._saved_timing.items():
            setattr(USBResetSequencer, name, value)

    def initialize_signals(self):
        yield self.utmi.line_state.eq(LINE_J)
        yield self.dut.connect.eq(1)
        yield self.utmi.tx_ready.eq(1)
        yield self.in_ep.stream.valid.eq(1)
        yield self.in_ep.stream.payload.eq(0x5A)

    def provision_dut(self, dut):
        # A high-speed device on a high-speed UTMI PHY (60MHz).
        dut.always_fs  = False
        dut.data_clock = 60e6

        self.descriptors = descriptors = DeviceDescriptorCollection()
        with descriptors.DeviceDescriptor() as d:
            d.idVendor           = 0x1209
            d.idProduct          = 0x0001
            d.bNumConfigurations = 1
        with descriptors.ConfigurationDescriptor() as c:
            with c.InterfaceDescriptor() as i:
                i.bInterfaceNumber = 0
                with i.EndpointDescriptor() as e:
                    e.bEndpointAddress = 0x81
                    e.wMaxPacketSize   = 512
        dut.add_standard_control_endpoint(descriptors)
        self.in_ep = USBStreamInEndpoint(endpoint_number=1, max_packet_size=512)
        dut.add_endpoint(self.in_ep)


    #
    # Helpers.
    #

    def high_speed_handshake(self):
        """ A bus reset and the chirp handshake [USB2.0: 7.1.7.5], leaving the line at J: with
        the shortened timers, a held SE0 would look like another reset. """
        utmi = self.utmi
        yield utmi.line_state.eq(LINE_SE0)
        # The device chirps (a K: TxValid, OpMode 10) ...
        for _ in range(500):
            yield
            if (yield utmi.tx_valid) and (yield utmi.op_mode) == 0b10:
                break
        else:
            self.fail("no device chirp")
        while (yield utmi.tx_valid):
            yield
        # ... and the host answers with K-J pairs.
        for _ in range(3):
            for line in (LINE_K, LINE_J):
                yield utmi.line_state.eq(line)
                yield from self.advance_cycles(15)
        yield from self.advance_cycles(5)
        self.assertEqual((yield self.dut.speed), USBSpeed.HIGH)
        self.assertEqual((yield utmi.term_select), 0)

    def set_test_mode(self, selector):
        pid = yield from self.control_request_out(0x00, SET_FEATURE, value=TEST_MODE, index=selector << 8)
        return pid

    def enter(self, selector):
        yield from self.high_speed_handshake()
        yield from self.set_address(0x23)
        self.assertEqual((yield from self.set_test_mode(selector)), USBPacketID.DATA1)
        yield from self.advance_cycles(10)

    def assert_high_speed_utmi(self, op_mode):
        self.assertEqual((yield self.utmi.xcvr_select), USBSpeed.HIGH)
        self.assertEqual((yield self.utmi.term_select), 0)
        self.assertEqual((yield self.utmi.op_mode), op_mode)


    #
    # Tests.
    #

    @usb_domain_test_case
    def test_request_errors(self):
        STALL = USBPacketID.STALL
        yield from self.high_speed_handshake()
        yield from self.set_address(0x23)

        # Selector 5 (Test_Force_Enable: hub ports only) and reserved selectors; a non-zero
        # wIndex low byte; ClearFeature(TEST_MODE) (it can't be cleared) [9.4.9].
        for selector in (0, 5, 6, 0xC0):
            self.assertEqual((yield from self.set_test_mode(selector)), STALL)
        pid = yield from self.control_request_out(0x00, SET_FEATURE, value=TEST_MODE, index=TEST_J << 8 | 1)
        self.assertEqual(pid, STALL)
        pid = yield from self.control_request_out(0x00, CLEAR_FEATURE, value=TEST_MODE, index=TEST_J << 8)
        self.assertEqual(pid, STALL)

        # ... none of which entered a test mode: the device still answers.
        handshake, data = yield from self.get_descriptor(1, length=18)
        self.assertEqual(handshake, USBPacketID.ACK)


    @usb_domain_test_case
    def test_j(self):
        yield from self.enter(TEST_J)
        for _ in range(3):
            yield from self.assert_high_speed_utmi(0b10)
            self.assertEqual((yield self.utmi.tx_valid), 1)
            self.assertEqual((yield self.utmi.tx_data), 0xFF)
            yield from self.advance_cycles(100)


    @usb_domain_test_case
    def test_k(self):
        yield from self.enter(TEST_K)
        yield from self.assert_high_speed_utmi(0b10)
        self.assertEqual((yield self.utmi.tx_valid), 1)
        self.assertEqual((yield self.utmi.tx_data), 0x00)


    @usb_domain_test_case
    def test_se0_nak(self):
        yield from self.enter(TEST_SE0_NAK)
        yield from self.assert_high_speed_utmi(0b00)

        # Any IN token at our address gets a NAK (an endpoint with data, endpoint zero, one that
        # doesn't exist) ...
        for endpoint in (1, 0, 5):
            pid, data = yield from self.in_transaction(endpoint=endpoint)
            self.assertEqual((pid, data), (USBPacketID.NAK, None))

        # ... nothing else gets a response ...
        yield from self.send_token(USBPacketID.OUT, endpoint=0)
        yield from self.interpacket_delay()
        yield from self.send_data(USBPacketID.DATA0, 1, 2)
        for _ in range(200):
            self.assertEqual((yield self.utmi.tx_valid), 0)
            yield

        # ... and the mode survives a long SE0 (what the reset sequencer takes as a reset or
        # suspend): still high speed, still our address, still NAKing.
        yield self.utmi.line_state.eq(LINE_SE0)
        yield from self.advance_cycles(3000)
        yield self.utmi.line_state.eq(LINE_J)
        yield from self.advance_cycles(10)
        yield from self.assert_high_speed_utmi(0b00)
        pid, data = yield from self.in_transaction(endpoint=1)
        self.assertEqual((pid, data), (USBPacketID.NAK, None))


    @usb_domain_test_case
    def test_packet(self):
        # The constant is the spec's packet: DATA0, the 53-byte payload, its CRC16 [7.1.20].
        self.assertEqual(TEST_PACKET[0], 0xC3)
        self.assertEqual(TEST_PACKET[-2:], usb_packet.crc16(TEST_PACKET[1:-2]))

        yield from self.enter(TEST_PACKET_SELECTOR)
        yield from self.assert_high_speed_utmi(0b00)

        # Record the UTMI transmit stream with TxReady held high (the harness drops it after each
        # packet), and split it into packets and gaps.
        yield self.utmi.tx_ready.eq(1)
        samples = []
        for _ in range(4 * (len(TEST_PACKET) + TEST_PACKET_GAP)):
            samples.append(((yield self.utmi.tx_valid), (yield self.utmi.tx_data)))
            yield
        runs = []
        for valid, data in samples:
            if not runs or runs[-1][0] != valid:
                runs.append((valid, []))
            runs[-1][1].append(data)

        # (The first and last runs may be cut short by the recording window.)
        packets = [data for valid, data in runs[1:-1] if valid]
        gaps    = [len(data) for valid, data in runs[1:-1] if not valid]
        self.assertGreaterEqual(len(packets), 2, runs)
        for packet in packets:
            self.assertEqual(packet, TEST_PACKET)
        for gap in gaps:
            self.assertEqual(gap, TEST_PACKET_GAP)
