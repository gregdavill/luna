#
# This file is part of LUNA.
#
# SPDX-License-Identifier: BSD-3-Clause
""" SuperSpeedStreamOutEndpoint, bursting, fed through the link layer's packet path: data packets
are framed by RawPacketTransmitter and decoded by DataPacketReceiver, so the endpoint sees real
CRCs and the receiver's timing. The host model sends within the NumP window, re-sends after an ACK
with Retry, and stops on NRDY or NumP = 0 until an ERDY [USB3.2r1: 8.10, 8.11.3, 8.12.1.3].

Checked: data delivered once and in order, with short-packet `last` and ZLPs; one ACK per data
packet, Retry after a CRC error, NRDY when full and ERDY after [Table 8-29]; NumP never above
max_burst, and never decremented by more than one between ACKs other than to 0.
"""

import random
import unittest

from amaranth import *
from amaranth.sim import Simulator

from usb_protocol.types import USBDirection
from usb_protocol.types.superspeed import HeaderPacketType

from luna.gateware.usb.usb3.endpoints.stream import SuperSpeedStreamOutEndpoint
from luna.gateware.usb.usb3.link.transmitter  import RawPacketTransmitter
from luna.gateware.usb.usb3.link.data         import DataPacketReceiver, DataHeaderPacket

EP = 2
MPS = 1024


class _Bench(Elaboratable):
    def __init__(self, max_burst, **ep_kwargs):
        self.tx  = RawPacketTransmitter()
        self.rx  = DataPacketReceiver()
        self.ep  = SuperSpeedStreamOutEndpoint(endpoint_number=EP, max_packet_size=MPS, max_burst=max_burst,
                                               **ep_kwargs)
        self.dph = DataHeaderPacket()
        self.corrupt = Signal(32)      # XORed into the link's data (a bit error)

    def elaborate(self, platform):
        m = Module()
        m.submodules.tx, m.submodules.rx, m.submodules.ep = self.tx, self.rx, self.ep
        iface = self.ep.interface
        m.d.comb += [
            self.tx.header      .eq(self.dph.as_value()),
            self.tx.source.ready.eq(1),
            self.rx.sink.valid  .eq(self.tx.source.valid),
            self.rx.sink.data   .eq(self.tx.source.data ^ self.corrupt),
            self.rx.sink.ctrl   .eq(self.tx.source.ctrl),
            iface.rx            .stream_eq(self.rx.source),
            iface.rx_header     .eq(self.rx.header),
            iface.rx_new_header .eq(self.rx.new_header),
            iface.rx_complete   .eq(self.rx.packet_good),
            iface.rx_invalid    .eq(self.rx.packet_bad),
        ]
        return m


class Host:
    """ Sends DPs `lengths[i]` (data words tagged with the packet index) per the bulk OUT rules. """
    def __init__(self, lengths, max_burst, *, corrupt=()):
        self.lengths, self.max_burst = lengths, max_burst
        self.corrupt = set(corrupt)       # packet indexes sent once with a payload bit error
        self.next_send = 0                # next packet index to send
        self.acked = 0                    # packets acknowledged
        self.window = max_burst           # DPs allowed from `acked` on
        self.flow_controlled = False
        self.halted = False               # STALL received (until ClearFeature)
        self.seq_base = 0                 # packet index with sequence number 0 (ClearFeature)
        self.sent = []                    # (index, corrupted) in send order

    def seq_of(self, index):
        return (index - self.seq_base) % 32

    def index_of(self, seq):
        """ The packet index with sequence number `seq` at or after `acked` (within 32). """
        return self.acked + ((seq - self.seq_of(self.acked)) % 32)

    def clear_halt(self):
        """ ClearFeature(ENDPOINT_HALT): the sequence restarts at 0 from the next packet. """
        self.halted, self.flow_controlled = False, False
        self.next_send = self.seq_base = self.acked
        self.window = self.max_burst

    def on_handshake(self, kind, seq, retry, nump):
        if kind == "STALL":
            self.halted = True
            self.next_send = self.acked
        elif kind == "ACK":
            index = self.index_of(seq)
            self.acked, self.window = index, nump
            if retry:
                self.next_send = index
            self.flow_controlled = (nump == 0)
        elif kind == "NRDY":
            self.flow_controlled = True
            self.next_send = self.acked
        elif kind == "ERDY":
            self.flow_controlled = False
            self.next_send, self.window = self.acked, nump

    def next_packet(self):
        """ (index, length, corrupt) of the next DP to send now, or None. """
        if self.halted or self.flow_controlled or self.next_send >= len(self.lengths):
            return None
        if self.next_send >= self.acked + self.window:
            return None
        index = self.next_send
        self.next_send += 1
        corrupt = index in self.corrupt
        self.corrupt.discard(index)
        self.sent.append((index, corrupt))
        return index, self.lengths[index], corrupt


def words_of(index, length):
    return [((index & 0xFFFF) << 16) | i for i in range((length + 3) // 4)]


def run(lengths, *, max_burst=4, corrupt=(), consumer_ready=1.0, stall_until=0, cycles=40000, seed=5,
        actions=None, ep_kwargs=None):
    """ `actions`: {cycle: function(ctx, bench, host)} (e.g. control requests' effects).
    `ep_kwargs`: extra endpoint arguments; with `stream_api="amaranth"`, the stream's `end` beats
    are recorded (in "ends", as the number of words delivered before each), and the stream checked
    against the Amaranth stream rules (in "rule_violations"). """
    ep_kwargs = ep_kwargs or {}
    amaranth = ep_kwargs.get("stream_api") == "amaranth"
    bench = _Bench(max_burst, **ep_kwargs)
    host = Host(lengths, max_burst, corrupt=corrupt)
    actions = actions or {}
    rng = random.Random(seed)
    result = {"delivered": [], "lasts": [], "zlps": 0, "handshakes": [], "ends": [], "rule_violations": 0}

    async def tb(ctx):
        tx, ep = bench.tx, bench.ep
        out = ep.interface.handshakes_out
        current, words, position, gap = None, [], 0, 0
        hs_busy, hs_fields = 0, None
        held = None                     # (valid, payload) offered but not taken on the last cycle
        for cycle in range(cycles):
            if cycle in actions:
                actions[cycle](ctx, bench, host)
            # Host: start a packet when the transmitter is free.
            if current is None and gap == 0:
                nxt = host.next_packet()
                if nxt is not None:
                    index, length, corrupt = nxt
                    current, words, position = (index, length, corrupt), words_of(index, length), 0
                    ctx.set(bench.dph.type, HeaderPacketType.DATA)
                    ctx.set(bench.dph.direction, USBDirection.OUT)
                    ctx.set(bench.dph.endpoint_number, EP)
                    ctx.set(bench.dph.data_sequence, host.seq_of(index))
                    ctx.set(bench.dph.data_length, length)
                    ctx.set(bench.dph.setup, 0)
            elif gap:
                gap -= 1
            ctx.set(tx.generate, current is not None)
            if current is not None and position < len(words):
                remaining = current[1] - 4 * position
                ctx.set(tx.data_sink.valid, 0b1111 if remaining >= 4 else (1 << remaining) - 1)
                ctx.set(tx.data_sink.data, words[position])
                ctx.set(tx.data_sink.last, position == len(words) - 1)
            else:
                ctx.set(tx.data_sink.valid, 0)
                ctx.set(tx.data_sink.last, 0)
            # A bit error in one payload word of a corrupted packet.
            corrupting = current is not None and current[2] and position == 1 and ctx.get(tx.data_sink.ready)
            ctx.set(bench.corrupt, 0x00010000 if corrupting else 0)

            # Handshake generator: done 3 cycles after a request (parameters sampled at the request).
            done = 0
            if hs_busy:
                hs_busy -= 1
                if hs_busy == 0:
                    done = 1
                    result["handshakes"].append(hs_fields)
                    host.on_handshake(*hs_fields[:4])
            else:
                for kind, sig in (("ACK", out.send_ack), ("NRDY", out.send_nrdy), ("ERDY", out.send_erdy),
                                  ("STALL", out.send_stall)):
                    if ctx.get(sig):
                        hs_busy = 3
                        hs_fields = (kind, ctx.get(out.next_sequence), ctx.get(out.retry_required),
                                     ctx.get(out.number_of_packets), ctx.get(out.direction))
                        break
            ctx.set(out.done, done)

            # Consumer.
            ready = int(cycle >= stall_until and rng.random() < consumer_ready)
            ctx.set(ep.stream.ready, ready)
            if amaranth:
                p = ep.stream.p
                offered = (ctx.get(ep.stream.valid), ctx.get(Value.cast(ep.stream.payload)))
                # Once offered, a transfer is held, unchanged, until it's taken.
                if held is not None and offered != held:
                    result["rule_violations"] += 1
                held = offered if offered[0] and not ready else None
                if ready and offered[0]:
                    if ep_kwargs.get("end") and ctx.get(p.end):
                        assert (ctx.get(p.mask), ctx.get(p.first), ctx.get(p.last)) == (0, 0, 0)
                        result["ends"].append(len(result["delivered"]))
                    else:
                        result["delivered"].append((ctx.get(p.data), ctx.get(p.mask)))
                        if ctx.get(p.last):
                            result["lasts"].append(len(result["delivered"]) - 1)
            elif ready and ctx.get(ep.stream.valid):
                result["delivered"].append((ctx.get(ep.stream.data), ctx.get(ep.stream.valid)))
                if ctx.get(ep.stream.last):
                    result["lasts"].append(len(result["delivered"]) - 1)
            result["zlps"] += ctx.get(ep.zlp_received)

            sink_ready = ctx.get(tx.data_sink.ready)
            tx_done = ctx.get(tx.done)
            await ctx.tick("ss")
            if current is not None and position < len(words) and sink_ready:
                position += 1
            if tx_done:
                current, gap = None, 1

    m = Module()
    m.domains.ss = ClockDomain()
    m.submodules.bench = bench
    sim = Simulator(m)
    sim.add_clock(8e-9, domain="ss")
    sim.add_testbench(tb)
    sim.run()
    return result, host


def mask(word, valid):
    return word & sum(0xFF << (8 * i) for i in range(4) if (valid >> i) & 1)


def expected_words(lengths):
    """ Expected (valid bytes of) delivered words. """
    out = []
    for index, length in enumerate(lengths):
        for position, word in enumerate(words_of(index, length)):
            remaining = length - 4 * position
            out.append(mask(word, 0b1111 if remaining >= 4 else (1 << remaining) - 1))
    return out


def delivered_words(result):
    """ Valid bytes of the words delivered (invalid byte lanes carry the CRC: don't care). """
    return [mask(word, valid) for word, valid in result["delivered"]]


def check_handshakes(handshakes, max_burst):
    """ Per-spec checks on the device's responses. """
    previous_nump = None
    for kind, seq, retry, nump, direction in handshakes:
        assert direction == USBDirection.OUT, (kind, direction)
        if kind in ("ACK", "ERDY"):
            assert nump <= max_burst, f"NumP {nump} > max burst {max_burst}"
        if kind == "ACK" and not retry:
            if previous_nump is not None and nump != 0:
                assert nump >= previous_nump - 1, f"NumP dropped by more than one: {previous_nump} -> {nump}"
            previous_nump = nump
        elif kind in ("NRDY", "ERDY", "STALL") or retry:
            previous_nump = None        # flow control / retry / halt: a new window


STATE_BIT = 2 * EP                         # OUT endpoint's bit in ep_halted / ep_sequence_reset


def _set_halt(value):
    def action(ctx, bench, host):
        ctx.set(bench.ep.interface.ep_halted, value << STATE_BIT)
    return action


def _sequence_reset(ctx, bench, host):
    """ ClearFeature(ENDPOINT_HALT) (its effect): halt cleared, sequence reset strobe; the host
    restarts its sequence numbers at 0. """
    ctx.set(bench.ep.interface.ep_halted, 0)
    ctx.set(bench.ep.interface.ep_sequence_reset, 1 << STATE_BIT)
    host.clear_halt()


def _sequence_reset_end(ctx, bench, host):
    ctx.set(bench.ep.interface.ep_sequence_reset, 0)


class SuperSpeedStreamOutEndpointTest(unittest.TestCase):
    def test_burst_in_order(self):
        lengths = [MPS] * 40                      # wraps the sequence number
        result, host = run(lengths, max_burst=4)
        self.assertEqual(delivered_words(result), expected_words(lengths))
        acks = [h for h in result["handshakes"] if h[0] == "ACK"]
        self.assertEqual([h[1] for h in acks], [(k + 1) % 32 for k in range(40)], "one ACK per DP, in order")
        self.assertTrue(not any(h[2] for h in acks) and not any(h[0] == "NRDY" for h in result["handshakes"]))
        check_handshakes(result["handshakes"], 4)
        # Bursting: the host had more than one DP outstanding (ACKs carried NumP > 1).
        self.assertGreater(max(h[3] for h in acks), 1)

    def test_crc_error_retry(self):
        lengths = [MPS] * 12
        result, host = run(lengths, max_burst=4, corrupt={5})
        retries = [h for h in result["handshakes"] if h[0] == "ACK" and h[2]]
        self.assertTrue(len(retries) == 1 and retries[0][1] == 5, result["handshakes"])
        self.assertGreaterEqual(retries[0][3], 1)  # NumP: the device can still receive
        self.assertEqual(delivered_words(result), expected_words(lengths))
        # DPs the host had in flight after the bad one were discarded silently (no response): every
        # handshake is accounted for by an accepted DP or the retry.
        self.assertEqual(sum(1 for h in result["handshakes"] if h[0] == "ACK"), len(lengths) + 1)
        check_handshakes(result["handshakes"], 4)

    def test_slow_consumer_flow_control(self):
        lengths = [MPS] * 30
        result, host = run(lengths, max_burst=4, stall_until=12000, cycles=60000)
        kinds = [h[0] for h in result["handshakes"]]
        zero_nump = [h for h in result["handshakes"] if h[0] == "ACK" and h[3] == 0]
        self.assertTrue(("NRDY" in kinds) or zero_nump, "no flow control while the consumer stalled")
        self.assertIn("ERDY", kinds, kinds)
        self.assertEqual(delivered_words(result), expected_words(lengths), "data lost or duplicated")
        check_handshakes(result["handshakes"], 4)

    def test_short_packet_and_zlp(self):
        lengths = [MPS, 10, 0, MPS]
        result, host = run(lengths, max_burst=2)
        self.assertEqual(delivered_words(result), expected_words(lengths))
        words_first = MPS // 4
        self.assertEqual(result["lasts"], [words_first + 2], result["lasts"])  # 10 bytes: 3rd word of packet 1
        self.assertEqual(result["delivered"][words_first + 2][1], 0b0011)
        self.assertEqual(result["zlps"], 1)
        check_handshakes(result["handshakes"], 2)

    def test_zlp_end_beats(self):
        # With `end`, each ZLP is an `end` beat on the stream, after the words before it: here,
        # ending a transfer on a packet boundary, an empty transfer, and the last ZLP.
        ends = {"stream_api": "amaranth", "end": True}
        words = MPS // 4
        lengths = [MPS, 10, 0, MPS, 0, 4, MPS, MPS, 0]
        for consumer_ready in (1.0, 0.5):
            with self.subTest(consumer_ready=consumer_ready):
                result, host = run(lengths, max_burst=2, consumer_ready=consumer_ready, cycles=60000,
                                   ep_kwargs=ends)
                self.assertEqual(delivered_words(result), expected_words(lengths))
                self.assertEqual(result["ends"], [words + 3, 2 * words + 3, 4 * words + 4])
                self.assertEqual(result["lasts"], [words + 2, 2 * words + 3])
                self.assertEqual(result["zlps"], 3)
                self.assertEqual(result["rule_violations"], 0)
                check_handshakes(result["handshakes"], 2)

    def test_amaranth_stream_without_end(self):
        # Without `end`, an Amaranth stream carries the same as a LUNA one; ZLPs only pulse.
        lengths = [MPS, 10, 0, MPS]
        result, host = run(lengths, max_burst=2, consumer_ready=0.5, ep_kwargs={"stream_api": "amaranth"})
        self.assertEqual(delivered_words(result), expected_words(lengths))
        self.assertEqual((result["ends"], result["zlps"], result["rule_violations"]), ([], 1, 0))

    def test_halt_stall_then_clear(self):
        # SetFeature(ENDPOINT_HALT) mid-transfer: DPs get a STALL (discarded) [Table 8-29]; after
        # ClearFeature the host restarts at sequence 0 and the rest is delivered, in order, once.
        lengths = [MPS] * 16
        result, host = run(lengths, max_burst=4, cycles=60000, actions={
            1500: _set_halt(1), 12000: _sequence_reset, 12001: _sequence_reset_end})
        kinds = [h[0] for h in result["handshakes"]]
        self.assertEqual(kinds.count("STALL"), 1, kinds)
        stall_at = kinds.index("STALL")
        self.assertTrue(0 < stall_at < len(lengths), "halted too late or too early for the test")
        self.assertEqual(delivered_words(result), expected_words(lengths))
        # After the clear, ACKs count from sequence 0 again.
        after = [h for h in result["handshakes"][stall_at + 1:] if h[0] == "ACK"]
        self.assertEqual(after[0][1], 1, after[:3])
        check_handshakes(result["handshakes"], 4)

    def test_sequence_reset_keeps_received_packets(self):
        # ClearFeature(ENDPOINT_HALT) with packets received (ACK'd) but not yet delivered (the
        # consumer stalled): they are still delivered, then the new ones, from sequence 0.
        lengths = [MPS] * 20
        result, host = run(lengths, max_burst=4, stall_until=20000, cycles=60000, actions={
            8000: _sequence_reset, 8001: _sequence_reset_end})
        self.assertGreater(host.seq_base, 0, "the reset came before any packet was received")
        self.assertEqual(delivered_words(result), expected_words(lengths), "packets lost or reordered")
        check_handshakes(result["handshakes"], 4)

    def test_configuration_change_while_delivering(self):
        # SetConfiguration (an endpoint reset) while a packet is being delivered, the consumer
        # stalled: that packet is still delivered whole, the rest of the buffer is dropped, and
        # the host restarts from sequence 0.
        lengths = [MPS] * 12

        def reset(ctx, bench, host):
            ctx.set(bench.ep.interface.ep_reset, 1)
            host.clear_halt()

        def reset_end(ctx, bench, host):
            ctx.set(bench.ep.interface.ep_reset, 0)

        result, host = run(lengths, max_burst=2, stall_until=10000, cycles=40000,
            actions={6000: reset, 6001: reset_end})
        self.assertGreater(host.seq_base, 1, "no packet was dropped")
        kept = [0] + list(range(host.seq_base, len(lengths)))
        self.assertEqual(delivered_words(result), [word for i in kept for word in words_of(i, MPS)])
        check_handshakes(result["handshakes"], 2)

    def test_max_burst_8_random_consumer(self):
        lengths = [MPS] * 50 + [100]
        result, host = run(lengths, max_burst=8, consumer_ready=0.7, cycles=60000)
        self.assertEqual(delivered_words(result), expected_words(lengths))
        check_handshakes(result["handshakes"], 8)


if __name__ == "__main__":
    unittest.main()
