#
# This file is part of LUNA.
#
# SPDX-License-Identifier: BSD-3-Clause
""" USB2 standard requests [USB2.0: 9.4] on a full device: Request Errors, endpoint halts and data
toggle resets. """

from luna.gateware.test            import usb_domain_test_case
from luna.gateware.test.usb2       import USBDeviceTest
from luna.gateware.test.contrib    import usb_packet

from luna.gateware.usb.usb2        import USBPacketID
from luna.gateware.usb.usb2.device import USBDevice
from luna.gateware.usb.usb2.endpoints.stream import USBStreamInEndpoint, USBStreamOutEndpoint
from luna.gateware.usb.usb2.endpoints.status import USBSignalInEndpoint

from usb_protocol.emitters         import DeviceDescriptorCollection
from usb_protocol.types            import USBStandardRequests

GET_STATUS, CLEAR_FEATURE, SET_FEATURE = 0, 1, 3
GET_INTERFACE, SET_INTERFACE           = 10, 11
ENDPOINT_HALT, DEVICE_REMOTE_WAKEUP    = 0, 1

EP_IN, EP_OUT   = 0x81, 0x02
EP_STATUS       = 0x84
MAX_PACKET_SIZE = 8
IN_BYTE         = 0x5A
STATUS_BYTE     = 0xA5


class USB2StandardRequestTest(USBDeviceTest):
    """ :meta private: """

    FRAGMENT_UNDER_TEST = USBDevice
    FRAGMENT_ARGUMENTS  = {'handle_clocking': False}

    def initialize_signals(self):
        yield self.utmi.line_state.eq(0b01)
        yield self.dut.connect.eq(1)
        yield self.utmi.tx_ready.eq(1)

        # The IN endpoint always has data (full packets of IN_BYTE); the OUT endpoint's data is
        # read with read_out_data().
        yield self.in_ep.stream.valid.eq(1)
        yield self.in_ep.stream.payload.eq(IN_BYTE)
        yield self.out_ep.stream.ready.eq(0)
        yield self.status_ep.signal.eq(STATUS_BYTE)


    def provision_dut(self, dut):
        self.descriptors = descriptors = DeviceDescriptorCollection()

        with descriptors.DeviceDescriptor() as d:
            d.idVendor           = 0x1209
            d.idProduct          = 0x0001
            d.bNumConfigurations = 1

        with descriptors.ConfigurationDescriptor() as c:
            with c.InterfaceDescriptor() as i:
                i.bInterfaceNumber = 0
                for address in (EP_IN, EP_OUT, EP_STATUS):
                    with i.EndpointDescriptor() as e:
                        e.bEndpointAddress = address
                        e.wMaxPacketSize   = MAX_PACKET_SIZE

        dut.add_standard_control_endpoint(descriptors)

        self.in_ep  = USBStreamInEndpoint(endpoint_number=EP_IN & 0x7F, max_packet_size=MAX_PACKET_SIZE)
        self.out_ep = USBStreamOutEndpoint(endpoint_number=EP_OUT, max_packet_size=MAX_PACKET_SIZE)
        self.status_ep = USBSignalInEndpoint(width=8, endpoint_number=EP_STATUS & 0x7F)
        dut.add_endpoint(self.in_ep)
        dut.add_endpoint(self.out_ep)
        dut.add_endpoint(self.status_ep)


    #
    # Helpers.
    #

    def get_status(self, recipient, index=0):
        """ GET_STATUS: the status (int), or the handshake that ended it (STALL). """
        handshake, data = yield from self.control_request_in(0x80 | recipient, GET_STATUS,
            index=index, length=2)
        if handshake != USBPacketID.ACK:
            return handshake
        return data[0] | data[1] << 8

    def no_data_request(self, recipient, request, value=0, index=0):
        """ A request without a data stage: DATA1 (the status ZLP) or STALL. """
        pid = yield from self.control_request_out(recipient, request, value=value, index=index)
        return pid

    def read_out_data(self):
        """ Reads the bytes the OUT endpoint has received. """
        data = []
        yield self.out_ep.stream.ready.eq(1)
        yield
        while (yield self.out_ep.stream.valid):
            data.append((yield self.out_ep.stream.payload))
            yield
        yield self.out_ep.stream.ready.eq(0)
        yield
        return data

    def ping(self, endpoint):
        # usb_packet.token_packet can't make a PING; build one with the same layout.
        bits  = usb_packet.encode_pid(USBPacketID.PING)
        bits += "{0:07b}".format(self.address)[::-1]
        bits += "{0:04b}".format(endpoint)[::-1]
        bits += "{0:05b}".format(usb_packet.crc5_token(self.address, endpoint))[::-1]
        yield from self.provide_bits(bits)
        response = yield from self.receive_packet()
        yield from self.interpacket_delay()
        return USBPacketID.from_byte(response)

    def configure(self):
        yield from self.set_address(0x12)
        pid = yield from self.set_configuration(1)
        self.assertEqual(pid, USBPacketID.DATA1)


    #
    # Tests.
    #

    @usb_domain_test_case
    def test_request_errors(self):
        STALL, DATA1 = USBPacketID.STALL, USBPacketID.DATA1
        yield from self.set_address(0x12)

        # Address state: device and endpoint zero only [9.4.5].
        self.assertEqual((yield from self.get_status(0)), 0)
        self.assertEqual((yield from self.get_status(2, 0x00)), 0)
        self.assertEqual((yield from self.get_status(1, 0)), STALL)
        self.assertEqual((yield from self.get_status(2, EP_IN)), STALL)
        self.assertEqual((yield from self.no_data_request(2, SET_FEATURE, ENDPOINT_HALT, EP_IN)), STALL)

        # A configuration that doesn't exist [9.4.7]; the device stays in the Address state.
        self.assertEqual((yield from self.set_configuration(2)), STALL)
        handshake, configuration = yield from self.get_configuration()
        self.assertEqual(configuration, [0])

        pid = yield from self.set_configuration(1)
        self.assertEqual(pid, DATA1)

        # Configured: interfaces and endpoints in the configuration only.
        self.assertEqual((yield from self.get_status(1, 0)), 0)
        self.assertEqual((yield from self.get_status(1, 1)), STALL)
        self.assertEqual((yield from self.get_status(2, EP_IN)), 0)
        self.assertEqual((yield from self.get_status(2, EP_OUT)), 0)
        self.assertEqual((yield from self.get_status(2, 0x83)), STALL)
        self.assertEqual((yield from self.get_status(2, 0x01)), STALL)

        # Features: only ENDPOINT_HALT; not on endpoint zero (clearing it is a no-op).
        self.assertEqual((yield from self.no_data_request(0, SET_FEATURE, DEVICE_REMOTE_WAKEUP)), STALL)
        # TEST_MODE (Test_Packet): high speed only [7.1.20]; this device is at full speed.
        self.assertEqual((yield from self.no_data_request(0, SET_FEATURE, 2, 4 << 8)), STALL)
        self.assertEqual((yield from self.no_data_request(2, SET_FEATURE, ENDPOINT_HALT, 0x00)), STALL)
        self.assertEqual((yield from self.no_data_request(2, CLEAR_FEATURE, ENDPOINT_HALT, 0x00)), DATA1)
        self.assertEqual((yield from self.no_data_request(1, SET_FEATURE, 0, 0)), STALL)
        self.assertEqual((yield from self.no_data_request(2, CLEAR_FEATURE, ENDPOINT_HALT, 0x83)), STALL)

        # ... and a request after a STALLed one is answered (the handler doesn't wait for an ACK).
        handshake, data = yield from self.get_descriptor(1, length=18)
        self.assertEqual(handshake, USBPacketID.ACK)
        self.assertEqual(bytes(data), self.descriptors.get_descriptor_bytes(1))

        # Interfaces: alternate setting 0 only [9.4.4, 9.4.10].
        handshake, data = yield from self.control_request_in(0x81, GET_INTERFACE, index=0, length=1)
        self.assertEqual((handshake, data), (USBPacketID.ACK, [0]))
        handshake, data = yield from self.control_request_in(0x81, GET_INTERFACE, index=1, length=1)
        self.assertEqual(handshake, STALL)
        self.assertEqual((yield from self.no_data_request(1, SET_INTERFACE, 0, 0)), DATA1)
        self.assertEqual((yield from self.no_data_request(1, SET_INTERFACE, 1, 0)), STALL)
        self.assertEqual((yield from self.no_data_request(1, SET_INTERFACE, 0, 1)), STALL)

        # Unsupported standard requests (SYNCH_FRAME) [9.2.7].
        handshake, data = yield from self.control_request_in(0x82, USBStandardRequests.SYNCH_FRAME,
            index=EP_IN, length=2)
        self.assertEqual(handshake, STALL)


    @usb_domain_test_case
    def test_in_endpoint_halt(self):
        yield from self.configure()

        pid, data = yield from self.in_transaction(endpoint=1, data_pid=USBPacketID.DATA0)
        self.assertEqual(data, [IN_BYTE] * MAX_PACKET_SIZE)

        # Halted: STALL (no data), and GET_STATUS reports it [9.4.5].
        self.assertEqual((yield from self.no_data_request(2, SET_FEATURE, ENDPOINT_HALT, EP_IN)), USBPacketID.DATA1)
        self.assertEqual((yield from self.get_status(2, EP_IN)), 1)
        self.assertEqual((yield from self.get_status(2, EP_OUT)), 0)
        for _ in range(2):
            pid, data = yield from self.in_transaction(endpoint=1)
            self.assertEqual((pid, data), (USBPacketID.STALL, None))

        # Cleared: data again, the toggle back to DATA0.
        self.assertEqual((yield from self.no_data_request(2, CLEAR_FEATURE, ENDPOINT_HALT, EP_IN)), USBPacketID.DATA1)
        self.assertEqual((yield from self.get_status(2, EP_IN)), 0)
        pid, data = yield from self.in_transaction(endpoint=1, data_pid=USBPacketID.DATA0)
        self.assertEqual(data, [IN_BYTE] * MAX_PACKET_SIZE)
        pid, data = yield from self.in_transaction(endpoint=1, data_pid=USBPacketID.DATA1)

        # ClearFeature(ENDPOINT_HALT) resets the toggle even when not halted [9.4.5] ...
        yield from self.no_data_request(2, CLEAR_FEATURE, ENDPOINT_HALT, EP_IN)
        pid, data = yield from self.in_transaction(endpoint=1, data_pid=USBPacketID.DATA0)

        # ... and so do SetConfiguration and SetInterface [9.1.1.5].
        yield from self.set_configuration(1)
        pid, data = yield from self.in_transaction(endpoint=1, data_pid=USBPacketID.DATA0)
        yield from self.no_data_request(1, SET_INTERFACE, 0, 0)
        pid, data = yield from self.in_transaction(endpoint=1, data_pid=USBPacketID.DATA0)

        # SetConfiguration clears halts.
        yield from self.no_data_request(2, SET_FEATURE, ENDPOINT_HALT, EP_IN)
        yield from self.set_configuration(1)
        self.assertEqual((yield from self.get_status(2, EP_IN)), 0)
        pid, data = yield from self.in_transaction(endpoint=1, data_pid=USBPacketID.DATA0)
        self.assertEqual(data, [IN_BYTE] * MAX_PACKET_SIZE)


    @usb_domain_test_case
    def test_out_endpoint_halt(self):
        DATA0, DATA1, ACK, STALL = USBPacketID.DATA0, USBPacketID.DATA1, USBPacketID.ACK, USBPacketID.STALL
        yield from self.configure()

        self.assertEqual((yield from self.out_transaction(1, 2, 3, endpoint=2, data_pid=DATA0)), ACK)
        self.assertEqual((yield from self.read_out_data()), [1, 2, 3])

        # Halted: OUT data and PING are STALLed, and the data isn't accepted.
        self.assertEqual((yield from self.no_data_request(2, SET_FEATURE, ENDPOINT_HALT, EP_OUT)), DATA1)
        self.assertEqual((yield from self.get_status(2, EP_OUT)), 1)
        self.assertEqual((yield from self.get_status(2, EP_IN)), 0)
        self.assertEqual((yield from self.out_transaction(4, 5, endpoint=2, data_pid=DATA1)), STALL)
        self.assertEqual((yield from self.ping(2)), STALL)
        self.assertEqual((yield from self.read_out_data()), [])

        # Cleared: the toggle is back to DATA0 (a DATA0 packet is accepted, not skipped).
        self.assertEqual((yield from self.no_data_request(2, CLEAR_FEATURE, ENDPOINT_HALT, EP_OUT)), DATA1)
        self.assertEqual((yield from self.ping(2)), ACK)
        self.assertEqual((yield from self.out_transaction(6, endpoint=2, data_pid=DATA0)), ACK)
        self.assertEqual((yield from self.read_out_data()), [6])

        # SetConfiguration resets the toggle: DATA0 is accepted again (the endpoint expects DATA1).
        yield from self.set_configuration(1)
        self.assertEqual((yield from self.out_transaction(7, endpoint=2, data_pid=DATA0)), ACK)
        self.assertEqual((yield from self.read_out_data()), [7])

        # A repeated DATA0 (a lost ACK, from the endpoint's view) is ACK'd and skipped [8.6.3].
        self.assertEqual((yield from self.out_transaction(8, endpoint=2, data_pid=DATA0)), ACK)
        self.assertEqual((yield from self.read_out_data()), [])

        # ... SetInterface too.
        yield from self.no_data_request(1, SET_INTERFACE, 0, 0)
        self.assertEqual((yield from self.out_transaction(9, endpoint=2, data_pid=DATA0)), ACK)
        self.assertEqual((yield from self.read_out_data()), [9])


    @usb_domain_test_case
    def test_status_endpoint_halt(self):
        DATA0, STALL = USBPacketID.DATA0, USBPacketID.STALL
        endpoint = EP_STATUS & 0x7F
        yield from self.configure()

        pid, data = yield from self.in_transaction(endpoint=endpoint, data_pid=DATA0)
        self.assertEqual(data, [STATUS_BYTE])

        # Halted: STALL; cleared: the toggle back to DATA0.
        yield from self.no_data_request(2, SET_FEATURE, ENDPOINT_HALT, EP_STATUS)
        pid, data = yield from self.in_transaction(endpoint=endpoint)
        self.assertEqual((pid, data), (STALL, None))
        yield from self.no_data_request(2, CLEAR_FEATURE, ENDPOINT_HALT, EP_STATUS)
        pid, data = yield from self.in_transaction(endpoint=endpoint, data_pid=DATA0)

        # SetConfiguration and SetInterface reset the toggle too.
        yield from self.set_configuration(1)
        pid, data = yield from self.in_transaction(endpoint=endpoint, data_pid=DATA0)
        yield from self.no_data_request(1, SET_INTERFACE, 0, 0)
        pid, data = yield from self.in_transaction(endpoint=endpoint, data_pid=DATA0)
