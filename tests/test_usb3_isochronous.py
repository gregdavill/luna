#
# This file is part of LUNA.
#
# SPDX-License-Identifier: BSD-3-Clause
""" Protocol-level co-simulation, as in test_usb3_device_cosim, of the isochronous endpoints
[USB3.2r1: 8.12.6] and of an interrupt endpoint:

- isochronous IN (1024B, 2 packets per service interval): NumP packets per ACK TP from its
  sequence number, LPF on the interval's last, the data continuous across intervals, and a
  zero-length packet with LPF when there's no data; no handshakes;
- isochronous OUT: packets delivered without handshakes, a corrupted one dropped;
- interrupt IN (a stream endpoint with an interrupt descriptor): as bulk;
- isochronous and interrupt IN both waiting for the data transmitter.

The isochronous IN endpoint is also tested alone, clocked by `ss` only.
"""

import struct
import unittest

from amaranth import *
from amaranth.sim import Simulator

from usb_protocol.emitters import SuperSpeedDeviceDescriptorCollection
from usb_protocol.types    import USBDirection

from luna.gateware.usb.usb3.device import USBSuperSpeedDevice
from luna.gateware.usb.usb3.protocol.transaction import ACKHeaderPacket
from luna.usb3 import (SuperSpeedStreamInEndpoint, SuperSpeedIsochronousStreamInEndpoint,
    SuperSpeedIsochronousStreamOutEndpoint)

from .test_usb3_device_cosim import (LinkStub, Host, setup_packet, ACK, NRDY, ERDY, SET_ADDRESS,
    SET_CONFIGURATION)

ISO_IN, ISO_OUT, INT_IN = 3, 4, 5
ISO_MPS, ISO_PACKETS, INT_MPS = 1024, 2, 64
ADDRESS = 0x21


def descriptors():
    d = SuperSpeedDeviceDescriptorCollection()
    with d.DeviceDescriptor() as dd:
        dd.idVendor, dd.idProduct, dd.bcdUSB, dd.bMaxPacketSize0 = 0x1209, 0x0001, 3.2, 9
        dd.bNumConfigurations = 1
    with d.ConfigurationDescriptor() as c:
        with c.InterfaceDescriptor() as i:
            i.bInterfaceNumber = 0
            with i.EndpointDescriptor() as e:
                e.bEndpointAddress, e.bmAttributes, e.wMaxPacketSize, e.bInterval = 0x80 | ISO_IN, 0x05, ISO_MPS, 1
                with e.SuperSpeedCompanion() as s:
                    s.bMaxBurst, s.wBytesPerInterval = ISO_PACKETS - 1, ISO_PACKETS * ISO_MPS
            with i.EndpointDescriptor() as e:
                e.bEndpointAddress, e.bmAttributes, e.wMaxPacketSize, e.bInterval = ISO_OUT, 0x05, ISO_MPS, 1
                with e.SuperSpeedCompanion() as s:
                    s.bMaxBurst, s.wBytesPerInterval = ISO_PACKETS - 1, ISO_PACKETS * ISO_MPS
            with i.EndpointDescriptor() as e:
                e.bEndpointAddress, e.bmAttributes, e.wMaxPacketSize, e.bInterval = 0x80 | INT_IN, 0x03, INT_MPS, 4
                with e.SuperSpeedCompanion() as s:
                    s.wBytesPerInterval = INT_MPS
    return d


class Top(Elaboratable):
    def __init__(self):
        self.link        = LinkStub()
        self.iso_source  = Signal(init=1)      # the iso IN source's data: on / off
        self.out_valid   = Signal(4)
        self.out_word    = Signal(32)

    def elaborate(self, platform):
        m = Module()
        dev = USBSuperSpeedDevice(phy=None, sync_frequency=125e6, link_layer=self.link)
        dev.add_standard_control_endpoint(descriptors())
        self.iso_in  = SuperSpeedIsochronousStreamInEndpoint(endpoint_number=ISO_IN,
            max_packet_size=ISO_MPS, packets_per_interval=ISO_PACKETS)
        self.iso_out = SuperSpeedIsochronousStreamOutEndpoint(endpoint_number=ISO_OUT,
            max_packet_size=ISO_MPS)
        self.int_in  = SuperSpeedStreamInEndpoint(endpoint_number=INT_IN, max_packet_size=INT_MPS)
        for endpoint in (self.iso_in, self.iso_out, self.int_in):
            dev.add_endpoint(endpoint)
        m.submodules.usb = DomainRenamer({"sync": "ss"})(dev)

        counter = Signal(32)
        m.d.comb += [self.iso_in.stream.p.data.eq(counter), self.iso_in.stream.valid.eq(self.iso_source),
                     self.iso_in.stream.p.mask.eq(Mux(self.iso_source, 0b1111, 0))]
        with m.If(self.iso_in.stream.ready & self.iso_source):
            m.d.ss += counter.eq(counter + 1)
        int_counter = Signal(32, init=0x10000)
        m.d.comb += [self.int_in.stream.p.data.eq(int_counter), self.int_in.stream.valid.eq(1),
                     self.int_in.stream.p.mask.eq(0b1111)]
        with m.If(self.int_in.stream.ready):
            m.d.ss += int_counter.eq(int_counter + 1)
        m.d.comb += [
            self.iso_out.stream.ready.eq(1),
            self.out_valid.eq(self.iso_out.stream.p.mask),
            self.out_word.eq(self.iso_out.stream.p.data),
        ]
        return m


def run(script, max_cycles=200_000):
    top  = Top()
    host = Host(top)
    result = {}

    async def testbench(ctx):
        ctx.set(top.link.trained, 1)
        ctx.set(top.link.ready, 1)
        for _ in range(10):
            await ctx.tick("ss")
        await host.control_out(ctx, setup_packet(0x00, SET_ADDRESS, ADDRESS))
        host.address = ADDRESS
        await host.control_out(ctx, setup_packet(0x00, SET_CONFIGURATION, 1))
        await script(host, ctx, top, result)
        result["done"] = True

    sim = Simulator(top)
    sim.add_clock(8e-9, domain="ss")
    sim.add_process(host.collect)
    sim.add_testbench(testbench)
    sim.run_until(max_cycles * 8e-9)
    assert result.get("done"), result
    return result


def run_iso_in(dut, action, cycles):
    """ Clocks an isochronous IN endpoint alone, in `ss` only (no `sync` clock): a word counter is
    its source, and the transmitter takes every word. `action(ctx, cycle)` drives the rest, before
    each clock edge. Returns the packets sent: (sequence number, EOB, words); no words for a ZLP. """
    interface, packets = dut.interface, []

    async def testbench(ctx):
        word = 0
        ctx.set(interface.tx.ready, 1)
        ctx.set(interface.tx_idle, 1)
        ctx.set(dut.stream.valid, 1); ctx.set(dut.stream.p.mask, 0b1111)
        for cycle in range(cycles):
            ctx.set(dut.stream.p.data, word)
            action(ctx, cycle)
            word += ctx.get(dut.stream.ready)
            header = (ctx.get(interface.tx_sequence_number), ctx.get(interface.tx_end_of_burst), [])
            if ctx.get(interface.tx_zlp):
                packets.append(header)
            if ctx.get(interface.tx.valid):
                if ctx.get(interface.tx.p.first):
                    packets.append(header)
                packets[-1][2].append(ctx.get(interface.tx.p.data))
            await ctx.tick("ss")

    sim = Simulator(dut)
    sim.add_clock(8e-9, domain="ss")
    sim.add_testbench(testbench)
    sim.run()
    return packets


def ack(ctx, dut, strobe, *, sequence=0, nump=1):
    """ An ACK TP for the isochronous IN endpoint `dut` when `strobe`; none otherwise. """
    handshakes = dut.interface.handshakes_in
    ctx.set(handshakes.ack_received, strobe)
    ctx.set(handshakes.endpoint_number, dut._endpoint_number)
    ctx.set(handshakes.direction, USBDirection.IN)
    ctx.set(handshakes.next_sequence, sequence)
    ctx.set(handshakes.number_of_packets, nump)


class IsochronousCosimTest(unittest.TestCase):
    def test_isochronous_in(self):
        async def script(host, ctx, top, result):
            for _ in range(2 * ISO_MPS // 4 + 50):             # (the buffer fills)
                await ctx.tick("ss")
            words = []
            for interval in range(3):
                # Service interval: ACK TP, sequence 0, NumP 2 -> 2 full DPs, sequence 0 and 1, LPF on 1.
                await host.send_tp(ctx, ACKHeaderPacket, subtype=ACK, endpoint_number=ISO_IN, direction=1,
                    data_sequence=0, number_of_packets=ISO_PACKETS)
                packets = [await host.wait_dp(ctx) for _ in range(ISO_PACKETS)]
                self.assertEqual([(p["endpoint"], p["sequence"], p["eob"], len(p["data"])) for p in packets], [(ISO_IN, 0, 0, ISO_MPS), (ISO_IN, 1, 1, ISO_MPS)], packets)
                words += struct.unpack(f"<{2 * ISO_MPS // 4}I", b"".join(p["data"] for p in packets))
                for _ in range(2 * ISO_MPS // 4 + 50):
                    await ctx.tick("ss")
            self.assertEqual(words, list(range(words[0], words[0] + len(words))), "counter not continuous")

            # A request split over two ACK TPs (Seq Num[i+1] = Seq Num[i] + NumP[i]).
            await host.send_tp(ctx, ACKHeaderPacket, subtype=ACK, endpoint_number=ISO_IN, direction=1,
                data_sequence=0, number_of_packets=1)
            first = await host.wait_dp(ctx)
            await host.send_tp(ctx, ACKHeaderPacket, subtype=ACK, endpoint_number=ISO_IN, direction=1,
                data_sequence=1, number_of_packets=1)
            second = await host.wait_dp(ctx)
            self.assertEqual((first["sequence"], first["eob"], second["sequence"], second["eob"]), (0, 0, 1, 1))

            # No data: once the buffer (2 packets) is drained, a zero-length packet, LPF set, ends the
            # interval; no handshakes ever.
            ctx.set(top.iso_source, 0)
            for _ in range(2 * ISO_MPS // 4 + 50):
                await ctx.tick("ss")
            full = 0
            for _ in range(3):
                await host.send_tp(ctx, ACKHeaderPacket, subtype=ACK, endpoint_number=ISO_IN, direction=1,
                    data_sequence=0, number_of_packets=ISO_PACKETS)
                packet = await host.wait_dp(ctx)
                if packet["zlp"]:
                    break
                self.assertEqual(len(packet["data"]), ISO_MPS)
                full += 1
                if not packet["eob"]:
                    self.assertEqual(len((await host.wait_dp(ctx))["data"]), ISO_MPS)
                    full += 1
                for _ in range(50):
                    await ctx.tick("ss")
            self.assertTrue(packet["zlp"] and packet["eob"] and packet["sequence"] == 0, packet)
            self.assertLessEqual(full, 2, full)
            await host.quiet(ctx)
            self.assertEqual(ctx.get(top.iso_in.zlps_sent), 1)

        run(script)

    def test_isochronous_out_and_interrupt_in(self):
        async def script(host, ctx, top, result):
            # Isochronous OUT: 2 DPs delivered, no handshake; a corrupted one dropped.
            sent = list(range(2 * ISO_MPS // 4))
            for sequence in range(2):
                chunk = sent[sequence * ISO_MPS // 4:(sequence + 1) * ISO_MPS // 4]
                await host.send_dp(ctx, ISO_OUT, sequence, struct.pack(f"<{len(chunk)}I", *chunk))
            await host.quiet(ctx)
            self.assertEqual(host.out, sent, (len(host.out), host.out[:4]))

            link = host.link
            await host.send_dp(ctx, ISO_OUT, 0, bytes(64))
            ctx.set(link.data_source_invalid, 0)
            # (send_dp signalled a good CRC; corrupt the next one instead.)
            ctx.set(link.data_header_from_host.endpoint_number, ISO_OUT)
            ctx.set(link.data_header_from_host.data_length, 8)
            ctx.set(link.data_source.p.data, 0xDEADBEEF)
            ctx.set(link.data_source.valid, 1); ctx.set(link.data_source.p.mask, 0b1111)
            ctx.set(link.data_source.p.first, 1)
            ctx.set(link.data_source.p.last, 1)
            ctx.set(link.data_source_new_header, 1)
            await ctx.tick("ss")
            ctx.set(link.data_source.valid, 0); ctx.set(link.data_source.p.mask, 0)
            ctx.set(link.data_source_new_header, 0)
            await ctx.tick("ss")
            ctx.set(link.data_source_invalid, 1)
            await ctx.tick("ss")
            ctx.set(link.data_source_invalid, 0)
            await host.quiet(ctx)
            self.assertTrue(len(host.out) == len(sent) + 64 // 4 and 0xDEADBEEF not in host.out)
            self.assertTrue(ctx.get(top.iso_out.dropped) == 1 and ctx.get(top.iso_out.packets) == 3)

            # Interrupt IN (a stream endpoint with an interrupt descriptor): data on the ACK TP
            # (after an NRDY / ERDY if nothing is buffered yet), as bulk.
            await host.send_tp(ctx, ACKHeaderPacket, subtype=ACK, endpoint_number=INT_IN, direction=1,
                data_sequence=0, number_of_packets=1)
            for _ in range(100):
                await ctx.tick("ss")
            if host.tps and not host.dps:
                host.check_tp(await host.wait_tp(ctx), NRDY, INT_IN, direction=1)
                host.check_tp(await host.wait_tp(ctx, timeout=2000), ERDY, INT_IN, direction=1)
                await host.send_tp(ctx, ACKHeaderPacket, subtype=ACK, endpoint_number=INT_IN, direction=1,
                    data_sequence=0, number_of_packets=1)
            dp = await host.wait_dp(ctx)
            self.assertTrue(dp["endpoint"] == INT_IN and dp["sequence"] == 0 and len(dp["data"]) == INT_MPS, dp)
            # (The counter's words, contiguous; what was buffered before SET_CONFIGURATION is dropped.)
            words = struct.unpack(f"<{INT_MPS // 4}I", dp["data"])
            self.assertTrue(list(words) == list(range(words[0], words[0] + len(words))) and words[0] >= 0x10000)

        run(script)

    def test_isochronous_and_interrupt_in_together(self):
        async def script(host, ctx, top, result):
            for _ in range(2 * ISO_MPS // 4 + 50):             # (the buffers fill)
                await ctx.tick("ss")
            # Both endpoints wait for the transmitter while the first isochronous packet goes out.
            await host.send_tp(ctx, ACKHeaderPacket, subtype=ACK, endpoint_number=ISO_IN, direction=1,
                data_sequence=0, number_of_packets=ISO_PACKETS)
            await host.send_tp(ctx, ACKHeaderPacket, subtype=ACK, endpoint_number=INT_IN, direction=1,
                data_sequence=0, number_of_packets=1)
            packets = [await host.wait_dp(ctx) for _ in range(3)]
            self.assertEqual(sorted((p["endpoint"], p["sequence"], len(p["data"])) for p in packets),
                [(ISO_IN, 0, ISO_MPS), (ISO_IN, 1, ISO_MPS), (INT_IN, 0, INT_MPS)])
            for endpoint in (ISO_IN, INT_IN):
                data  = b"".join(p["data"] for p in packets if p["endpoint"] == endpoint)
                words = struct.unpack(f"<{len(data) // 4}I", data)
                self.assertEqual(list(words), list(range(words[0], words[0] + len(words))), endpoint)
            await host.quiet(ctx)

        run(script)


class IsochronousInEndpointTest(unittest.TestCase):
    def test_ss_domain_only(self):
        dut = SuperSpeedIsochronousStreamInEndpoint(endpoint_number=ISO_IN, max_packet_size=64,
            packets_per_interval=2)
        packets = run_iso_in(dut, lambda ctx, cycle: ack(ctx, dut, cycle == 100, nump=2), cycles=200)
        self.assertEqual(packets, [(0, 0, list(range(16))), (1, 1, list(range(16, 32)))])

    def test_endpoint_reset_mid_packet(self):
        # An endpoint reset (SetConfiguration) while a packet goes out: the packet ends whole, the
        # rest of the request is dropped, and the next request is served as usual.
        dut = SuperSpeedIsochronousStreamInEndpoint(endpoint_number=ISO_IN, max_packet_size=64,
            packets_per_interval=4)

        def action(ctx, cycle):
            ack(ctx, dut, cycle in (100, 300), nump=3 if cycle == 100 else 1)
            ctx.set(dut.interface.ep_reset, cycle == 110)

        packets = run_iso_in(dut, action, cycles=400)
        self.assertEqual(packets, [(0, 0, list(range(16))), (0, 0, list(range(16, 32)))])

    def test_last_packet_flag_at_32_packets(self):
        with self.assertRaises(ValueError):
            SuperSpeedIsochronousStreamInEndpoint(endpoint_number=ISO_IN, packets_per_interval=33)
        dut = SuperSpeedIsochronousStreamInEndpoint(endpoint_number=ISO_IN, max_packet_size=64,
            packets_per_interval=32)
        packets = run_iso_in(dut, lambda ctx, cycle: ack(ctx, dut, cycle == 100, sequence=30, nump=2),
            cycles=200)
        self.assertEqual([(sequence, eob) for sequence, eob, _ in packets], [(30, 0), (31, 1)])


if __name__ == "__main__":
    unittest.main()
