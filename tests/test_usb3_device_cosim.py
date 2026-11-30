#
# This file is part of LUNA.
#
# SPDX-License-Identifier: BSD-3-Clause
""" Protocol-level co-simulation of a USBSuperSpeedDevice (control endpoint with the standard
requests, a bulk IN endpoint bursting a counter, a bulk OUT endpoint), against a host model at the
link layer's protocol-side interface (`LinkStub`). Everything above the link layer is the real
gateware, so every TP's address, endpoint, NumP and sequence number is checked as a host would see
it.

The host enumerates the device (GET_DESCRIPTOR at address 0, SET_ADDRESS, the configuration and
BOS descriptors at the new address, SET_CONFIGURATION, GET_CONFIGURATION), then runs a bulk IN
burst and a bulk OUT burst.
"""

import struct
import unittest

from amaranth import *
from amaranth.sim import Simulator

from amaranth.lib import stream
from luna.gateware.stream        import Packet
from luna.gateware.usb.usb3.device import USBSuperSpeedDevice
from luna.gateware.usb.usb3.link.data import DataHeaderPacket
from luna.gateware.usb.usb3.link.header import HeaderQueue
from luna.gateware.usb.usb3.protocol.transaction import ACKHeaderPacket, StatusHeaderPacket
from luna.usb3 import SuperSpeedStreamInEndpoint, SuperSpeedStreamOutEndpoint

from .test_usb3_standard_requests import descriptors, EP_IN, EP_OUT, MPS

BULK_EP, BULK_OUT_EP, BULK_MPS = EP_IN & 0x7F, EP_OUT, MPS

TRANSACTION, DATA, ITP = 4, 8, 12               # header packet types
ACK, NRDY, ERDY, STATUS, STALL = 1, 2, 3, 4, 5  # TP subtypes
PING, PING_RESPONSE = 7, 8
MAX_BURST = 8
ADDRESS   = 0x12


def pack(layout, **fields):
    value, position = 0, 0
    for name, width in layout:
        value |= (fields.pop(name, 0) & ((1 << width) - 1)) << position
        position += width
    assert not fields, fields
    return value


def unpack(layout, value):
    fields, position = {}, 0
    for name, width in layout:
        fields[name] = (value >> position) & ((1 << width) - 1)
        position += width
    return fields


class LinkStub(Elaboratable):
    """ The link layer's protocol-side interface (as USB3LinkLayer's), driven by the host model. """
    def __init__(self):
        self.header_sink               = HeaderQueue().create()  # device -> host
        self.header_source             = HeaderQueue().create()  # host -> device
        self.data_source               = stream.Signature(Packet(unsigned(32), mask=4)).create()
        self.data_header_from_host     = DataHeaderPacket()
        self.data_source_complete      = Signal()
        self.data_source_invalid       = Signal()
        self.data_source_new_header    = Signal()
        self.data_sink                 = stream.Signature(Packet(unsigned(32), mask=4)).create()
        self.data_sink_send_zlp        = Signal()
        self.data_sink_sequence_number = Signal(5)
        self.data_sink_endpoint_number = Signal(4)
        self.data_sink_length          = Signal(range(1024 + 1))
        self.data_sink_direction       = Signal()
        self.data_sink_end_of_burst    = Signal()
        self.data_sink_idle            = Signal()
        self.current_address           = Signal(7)
        self.trained                   = Signal()
        self.ready                     = Signal()
        self.in_reset                  = Signal()
        self.usb2_bus_reset            = Signal()
        self.ss_disabled               = Signal()
        self.ss_training               = Signal()

    def elaborate(self, platform):
        return Module()


class Top(Elaboratable):
    def __init__(self):
        self.link      = LinkStub()
        self.out_valid = Signal()
        self.out_word  = Signal(32)

    def elaborate(self, platform):
        m = Module()
        self.descriptors = descriptors(max_burst=MAX_BURST)
        self.dev = dev = USBSuperSpeedDevice(phy=None, sync_frequency=125e6, link_layer=self.link)
        self.control = dev.add_standard_control_endpoint(self.descriptors)
        ep_in  = SuperSpeedStreamInEndpoint(endpoint_number=BULK_EP, max_packet_size=BULK_MPS,
            max_burst=MAX_BURST)
        ep_out = SuperSpeedStreamOutEndpoint(endpoint_number=BULK_OUT_EP, max_packet_size=BULK_MPS,
            max_burst=MAX_BURST)
        dev.add_endpoint(ep_in)
        dev.add_endpoint(ep_out)
        m.submodules.usb = DomainRenamer({"sync": "ss"})(dev)

        # IN: a 32-bit counter; OUT: words out, always accepted.
        counter = Signal(32)
        m.d.comb += [ep_in.stream.p.data.eq(counter), ep_in.stream.valid.eq(1), ep_in.stream.p.mask.eq(0b1111)]
        with m.If(ep_in.stream.ready):
            m.d.ss += counter.eq(counter + 1)
        m.d.comb += [
            ep_out.stream.ready  .eq(1),
            self.out_valid       .eq(ep_out.stream.valid & ep_out.stream.p.mask.all()),
            self.out_word        .eq(ep_out.stream.p.data),
        ]
        return m


class Host:
    """ Host model: TPs and DPs in through the link stub; the device's TPs, DPs and OUT words are
    collected by `collect` (a process). """

    def __init__(self, top):
        self.top     = top
        self.link    = top.link
        self.address = 0
        self.tps     = []       # (dw0, dw1, dw2) from the device
        self.lmps    = []       # link management packets from the device (set aside)
        self.dps     = []       # dicts: endpoint, sequence, length, direction, eob, zlp, data
        self.out     = []       # OUT words delivered to the endpoint's stream

    async def collect(self, ctx):
        link = self.link
        ctx.set(link.header_sink.ready, 1)
        ctx.set(link.data_sink.ready, 1)
        ctx.set(link.data_sink_idle, 1)
        current = None
        async for clk_edge, rst, *values in ctx.tick("ss").sample(
                link.header_sink.valid, link.header_sink.payload.dw0, link.header_sink.payload.dw1,
                link.header_sink.payload.dw2, link.data_sink.p.mask, link.data_sink.p.data,
                link.data_sink.p.first, link.data_sink.p.last, link.data_sink_send_zlp,
                link.data_sink_endpoint_number, link.data_sink_sequence_number,
                link.data_sink_length, link.data_sink_direction, link.data_sink_end_of_burst,
                self.top.out_valid, self.top.out_word):
            (hv, dw0, dw1, dw2, dv, data, first, last, zlp, ep, seq, length, direction, eob,
                out_valid, out_word) = values
            if hv:
                self.tps.append((dw0, dw1, dw2))
            fields = dict(endpoint=ep, sequence=seq, length=length, direction=direction, eob=eob)
            if zlp:
                self.dps.append(dict(fields, zlp=True, data=b""))
            if dv:
                if first or current is None:
                    current = dict(fields, zlp=False, data=bytearray())
                current["data"] += bytes((data >> (8 * i)) & 0xFF for i in range(4) if dv & (1 << i))
                if last:
                    current["data"] = bytes(current["data"])
                    self.dps.append(current)
                    current = None
            if out_valid:
                self.out.append(out_word)
            # As DataPacketTransmitter: not idle from the cycle after a packet's first word (or a
            # ZLP) until the cycle after its stream's `valid` drops.
            ctx.set(link.data_sink_idle, not (dv or zlp))

    # --- sending -----------------------------------------------------------------------------

    async def send_tp(self, ctx, packet, **fields):
        hq = self.link.header_source
        dw0 = pack(packet.DW0_LAYOUT, type=TRANSACTION, device_address=self.address)
        dw1 = pack(packet.DW1_LAYOUT, **{k: v for k, v in fields.items() if k in dict(packet.DW1_LAYOUT)})
        dw2 = pack(packet.DW2_LAYOUT, **{k: v for k, v in fields.items() if k in dict(packet.DW2_LAYOUT)})
        ctx.set(hq.payload.dw0, dw0)
        ctx.set(hq.payload.dw1, dw1)
        ctx.set(hq.payload.dw2, dw2)
        ctx.set(hq.valid, 1)
        for _ in range(100):
            await ctx.tick("ss")
            if ctx.get(hq.ready):
                break
        else:
            raise AssertionError("TP not accepted")
        ctx.set(hq.valid, 0)
        await ctx.tick("ss")

    async def send_header(self, ctx, dw0, dw1=0, dw2=0):
        """ Sends a raw header packet. """
        hq = self.link.header_source
        ctx.set(hq.payload.dw0, dw0)
        ctx.set(hq.payload.dw1, dw1)
        ctx.set(hq.payload.dw2, dw2)
        ctx.set(hq.valid, 1)
        for _ in range(100):
            await ctx.tick("ss")
            if ctx.get(hq.ready):
                break
        else:
            raise AssertionError("header packet not accepted")
        ctx.set(hq.valid, 0)
        await ctx.tick("ss")

    async def send_dp(self, ctx, endpoint, sequence, payload, *, setup=False, direction=0):
        link = self.link
        header = link.data_header_from_host
        for name, value in dict(type=DATA, device_address=self.address, data_sequence=sequence,
                direction=direction, endpoint_number=endpoint, setup=int(setup),
                data_length=len(payload)).items():
            ctx.set(getattr(header, name), value)
        words = [payload[i:i + 4] for i in range(0, len(payload), 4)]
        for i, word in enumerate(words):
            ctx.set(link.data_source.p.data, int.from_bytes(word.ljust(4, b"\0"), "little"))
            ctx.set(link.data_source.valid, 1)
            ctx.set(link.data_source.p.mask, (1 << len(word)) - 1)
            ctx.set(link.data_source.p.first, i == 0)
            ctx.set(link.data_source.p.last, i == len(words) - 1)
            ctx.set(link.data_source_new_header, i == 0)
            await ctx.tick("ss")
        ctx.set(link.data_source.valid, 0); ctx.set(link.data_source.p.mask, 0)
        ctx.set(link.data_source_new_header, 0)
        await ctx.tick("ss")                     # (the CRC word)
        ctx.set(link.data_source_complete, 1)
        await ctx.tick("ss")
        ctx.set(link.data_source_complete, 0)
        for _ in range(6):                       # (the gap to the next packet: 6+ words)
            await ctx.tick("ss")

    # --- receiving ---------------------------------------------------------------------------

    async def wait_tp(self, ctx, timeout=400):
        for _ in range(timeout):
            # (Link management packets -- the device's Port Capability LMP after U0 -- aside.)
            while self.tps and (self.tps[0][0] & 0x1F) != TRANSACTION:
                self.lmps.append(self.tps.pop(0))
            if self.tps:
                dw0, dw1, dw2 = self.tps.pop(0)
                tp = unpack(ACKHeaderPacket.DW1_LAYOUT, dw1)
                tp.update(unpack(ACKHeaderPacket.DW0_LAYOUT, dw0))
                return tp
            await ctx.tick("ss")
        raise AssertionError("no TP from the device")

    async def wait_dp(self, ctx, timeout=2000):
        for _ in range(timeout):
            if self.dps:
                return self.dps.pop(0)
            await ctx.tick("ss")
        raise AssertionError(("no DP from the device", [(hex(a), hex(b)) for a, b, _ in self.tps]))

    async def quiet(self, ctx, cycles=300):
        """ Checks for no TP or DP from the device for `cycles` (LMPs aside). """
        for _ in range(cycles):
            await ctx.tick("ss")
        tps = [tp for tp in self.tps if (tp[0] & 0x1F) == TRANSACTION]
        assert not tps and not self.dps, ([(hex(a), hex(b)) for a, b, _ in tps], self.dps)

    def check_tp(self, tp, subtype, endpoint, **expect):
        assert tp["type"] == TRANSACTION, tp
        assert tp["subtype"] == subtype, tp
        assert tp["device_address"] == self.address, ("TP from the wrong address", tp, self.address)
        assert tp["endpoint_number"] == endpoint, tp
        for name, value in expect.items():
            assert tp[name] == value, (name, tp)

    # --- control transfers -------------------------------------------------------------------

    async def setup_stage(self, ctx, request):
        await self.send_dp(ctx, 0, 0, request, setup=True)
        self.check_tp(await self.wait_tp(ctx), ACK, 0, number_of_packets=1, data_sequence=1)

    async def status_stage(self, ctx):
        await self.send_tp(ctx, StatusHeaderPacket, subtype=STATUS, endpoint_number=0)
        self.check_tp(await self.wait_tp(ctx), ACK, 0)

    async def control_in(self, ctx, request):
        await self.setup_stage(ctx, request)
        # IN data stage: ACK TP (sequence 0, NumP 1) -> the device's DP; ACK it (sequence 1, NumP 0).
        await self.send_tp(ctx, ACKHeaderPacket, subtype=ACK, endpoint_number=0, data_sequence=0,
            number_of_packets=1)
        dp = await self.wait_dp(ctx)
        assert dp["endpoint"] == 0 and dp["sequence"] == 0, dp
        await self.send_tp(ctx, ACKHeaderPacket, subtype=ACK, endpoint_number=0, data_sequence=1,
            number_of_packets=0)
        await self.status_stage(ctx)
        return dp["data"]

    async def control_out(self, ctx, request):
        await self.setup_stage(ctx, request)
        await self.status_stage(ctx)


def setup_packet(bm_request_type, request, value=0, index=0, length=0):
    return struct.pack("<BBHHH", bm_request_type, request, value, index, length)


GET_DESCRIPTOR, SET_ADDRESS, GET_CONFIGURATION, SET_CONFIGURATION = 6, 5, 8, 9
SET_SEL, SET_ISOCH_DELAY = 48, 49


def run_cosim(script, max_cycles=200_000):
    top  = Top()
    host = Host(top)
    result = {}

    async def testbench(ctx):
        ctx.set(top.link.trained, 1)
        ctx.set(top.link.ready, 1)
        for _ in range(10):
            await ctx.tick("ss")
        await script(host, ctx, top, result)

    sim = Simulator(top)
    sim.add_clock(8e-9, domain="ss")
    sim.add_process(host.collect)
    sim.add_testbench(testbench)
    sim.run_until(max_cycles * 8e-9)
    assert result.get("done"), result
    return result


class DeviceCosimTest(unittest.TestCase):
    def test_enumeration_and_bulk(self):
        async def script(host, ctx, top, result):
            d = top.descriptors

            # Enumeration, address 0 -> ADDRESS.
            device = await host.control_in(ctx, setup_packet(0x80, GET_DESCRIPTOR, 0x0100, 0, 64))
            self.assertEqual(device, bytes(d.get_descriptor_bytes(1)), device)
            await host.control_out(ctx, setup_packet(0x00, SET_ADDRESS, ADDRESS))   # status from 0
            host.address = ADDRESS
            config = bytes(d.get_descriptor_bytes(2))
            self.assertEqual(await host.control_in(ctx, setup_packet(0x80, GET_DESCRIPTOR, 0x0200, 0, 9)), config[:9])
            self.assertEqual(await host.control_in(ctx, setup_packet(0x80, GET_DESCRIPTOR, 0x0200, 0, len(config))), config)
            bos = bytes(d.get_descriptor_bytes(15))
            self.assertEqual(await host.control_in(ctx, setup_packet(0x80, GET_DESCRIPTOR, 0x0F00, 0, len(bos))), bos)
            await host.control_out(ctx, setup_packet(0x00, SET_CONFIGURATION, 1))
            self.assertEqual(await host.control_in(ctx, setup_packet(0x80, GET_CONFIGURATION, 0, 0, 1)), b"\x01")

            # Bulk IN: an ACK TP (sequence 0, NumP 4) -> 4 DPs, sequence 0..3, the counter continuous.
            # (Right after SET_CONFIGURATION the endpoint has nothing buffered yet: NRDY, then ERDY when
            # it has -- the host then asks again.)
            await host.send_tp(ctx, ACKHeaderPacket, subtype=ACK, endpoint_number=BULK_EP, direction=1,
                data_sequence=0, number_of_packets=4)
            for _ in range(100):
                await ctx.tick("ss")
            if host.tps:
                host.check_tp(await host.wait_tp(ctx), NRDY, BULK_EP, direction=1)
                erdy = await host.wait_tp(ctx, timeout=2000)
                host.check_tp(erdy, ERDY, BULK_EP, direction=1)
                self.assertGreaterEqual(erdy["number_of_packets"], 1, erdy)
                for _ in range(4 * BULK_MPS // 4):     # (let it buffer the burst)
                    await ctx.tick("ss")
                await host.send_tp(ctx, ACKHeaderPacket, subtype=ACK, endpoint_number=BULK_EP,
                    direction=1, data_sequence=0, number_of_packets=4)
            packets = [await host.wait_dp(ctx) for _ in range(4)]
            self.assertEqual([p["sequence"] for p in packets], [0, 1, 2, 3], packets)
            self.assertTrue(all(p["endpoint"] == BULK_EP and len(p["data"]) == BULK_MPS for p in packets))
            words = struct.unpack(f"<{4 * BULK_MPS // 4}I", b"".join(p["data"] for p in packets))
            self.assertEqual(list(words), list(range(words[0], words[0] + len(words))), "counter not continuous")
            await host.send_tp(ctx, ACKHeaderPacket, subtype=ACK, endpoint_number=BULK_EP, direction=1,
                data_sequence=4, number_of_packets=0)

            # Bulk OUT: 3 DPs (sequence 0..2) -> an ACK each (sequence 1..3), the words delivered.
            sent = list(range(3 * BULK_MPS // 4))
            for sequence in range(3):
                chunk = sent[sequence * BULK_MPS // 4:(sequence + 1) * BULK_MPS // 4]
                await host.send_dp(ctx, BULK_OUT_EP, sequence, struct.pack(f"<{len(chunk)}I", *chunk))
                tp = await host.wait_tp(ctx)
                host.check_tp(tp, ACK, BULK_OUT_EP, data_sequence=sequence + 1)
                self.assertTrue(0 < tp["number_of_packets"] <= MAX_BURST, tp)
            for _ in range(500):
                await ctx.tick("ss")
            self.assertEqual(host.out, sent, (len(host.out), host.out[:4]))

            # Nothing else was sent.
            self.assertTrue(not host.tps and not host.dps, (host.tps, host.dps))
            result["done"] = True

        run_cosim(script)

    def test_itp(self):
        async def script(host, ctx, top, result):
            # An ITP: bus interval counter 0x1ABC, delta 0x0123 [USB3.2r1: 8.7].
            await host.send_header(ctx, ITP | (0x1ABC << 5) | (0x0123 << 19))
            await ctx.tick("ss")
            self.assertEqual(ctx.get(top.dev.bus_interval), 0x1ABC)
            await host.quiet(ctx)
            result["done"] = True

        run_cosim(script)

    def test_ping(self):
        async def script(host, ctx, top, result):
            # PING -> PING_RESPONSE, its endpoint and direction copied [USB3.2r1: 8.5.7].
            await host.send_tp(ctx, ACKHeaderPacket, subtype=PING, endpoint_number=BULK_EP, direction=1)
            host.check_tp(await host.wait_tp(ctx), PING_RESPONSE, BULK_EP, direction=1)
            await host.quiet(ctx)
            result["done"] = True

        run_cosim(script)

    def test_set_isoch_delay_and_sel(self):
        async def script(host, ctx, top, result):
            handler = top.control.standard_request_handler

            # SET_ISOCH_DELAY (wValue: ns) [USB3.2r1: 9.4.11].
            await host.control_out(ctx, setup_packet(0x00, SET_ISOCH_DELAY, 0x1234))
            self.assertEqual(ctx.get(handler.isochronous_delay), 0x1234)

            # SET_SEL (6 bytes: U1SEL, U1PEL, U2SEL, U2PEL) [9.4.12]: SETUP, the OUT data DP, STATUS.
            await host.setup_stage(ctx, setup_packet(0x00, SET_SEL, 0, 0, 6))
            await host.send_dp(ctx, 0, 0, bytes([0x0A, 0x0B, 0x34, 0x12, 0x78, 0x56]))
            host.check_tp(await host.wait_tp(ctx), ACK, 0, data_sequence=1)
            await host.status_stage(ctx)
            self.assertEqual((ctx.get(handler.u1_sel), ctx.get(handler.u1_pel), ctx.get(handler.u2_sel),
                ctx.get(handler.u2_pel)), (0x0A, 0x0B, 0x1234, 0x5678))
            result["done"] = True

        run_cosim(script)


if __name__ == "__main__":
    unittest.main()
