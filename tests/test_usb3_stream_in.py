#
# This file is part of LUNA.
#
# SPDX-License-Identifier: BSD-3-Clause
""" SuperSpeedStreamInEndpoint, bursting, against models of the data packet transmitter, the
handshake generator and the host [USB3.2r1: 8.10, 8.12.1.2]: bursts within the host's NumP window,
re-sending on Retry, NRDY / ERDY flow control, and a ZLP after a stream ending on a full packet. """

import random
import unittest

from amaranth import *
from amaranth.sim import Simulator

from luna.gateware.usb.usb3.endpoints.stream import SuperSpeedStreamInEndpoint

EP = 1
MPS = 1024


class Bench:
    """ Per-cycle models of the endpoint's surroundings; a `host(bench, cycle)` callable decides
    the ACKs. """
    def __init__(self, *, max_burst=4, backpressure=0.0, source_words=None, last_at=None, seed=1, script=None):
        # `script`: instead of the counter stream, these (data, mask, last, end) beats, on an
        # Amaranth stream with `end`.
        self.script = script
        if script is None:
            self.dut = SuperSpeedStreamInEndpoint(endpoint_number=EP, max_packet_size=MPS, max_burst=max_burst)
        else:
            self.dut = SuperSpeedStreamInEndpoint(endpoint_number=EP, max_packet_size=MPS, max_burst=max_burst,
                                                  stream_api="amaranth", end=True)
        self.rng = random.Random(seed)
        self.backpressure = backpressure
        self.source_words = source_words      # None: endless counter stream
        self.last_at = last_at or set()       # word indexes carrying `last`
        self.source_enabled = True
        self.packets = []                     # (seq, data words, length)
        self.events = []                      # ("NRDY"/"ERDY", cycle, nump)
        self._cur = None
        self._idle_hold = 0
        self._hs_busy = 0
        self._hs_kind = None
        self.word = 0

    async def run(self, ctx, cycles, host):
        dut = self.dut
        iface = dut.interface
        self.ctx = ctx                         # (for hosts that drive the endpoint state)
        for cycle in range(cycles):
            if self.script is not None:
                # Source: the script's beats.
                more = self.source_enabled and self.word < len(self.script)
                data, mask, last, end = self.script[self.word] if more else (0, 0, 0, 0)
                ctx.set(dut.stream.valid, int(more))
                ctx.set(dut.stream.p.data, data)
                ctx.set(dut.stream.p.mask, mask)
                ctx.set(dut.stream.p.last, last)
                ctx.set(dut.stream.p.end, end)
            else:
                # Source: counter words.
                more = self.source_enabled and (self.source_words is None or self.word < self.source_words)
                ctx.set(dut.stream.valid, 0b1111 if more else 0)
                ctx.set(dut.stream.data, self.word)
                ctx.set(dut.stream.last, int(self.word in self.last_at))
            # Transmitter model: idle 2 cycles after a packet; back-pressure.
            ready = int(self.rng.random() >= self.backpressure)
            ctx.set(iface.tx.ready, ready)
            ctx.set(iface.tx_idle, int(self._cur is None and self._idle_hold == 0))
            # Host.
            ack = host(self, cycle)
            if ack:
                seq, nump, retry = ack
                ctx.set(iface.handshakes_in.ack_received, 1)
                ctx.set(iface.handshakes_in.endpoint_number, EP)
                ctx.set(iface.handshakes_in.next_sequence, seq)
                ctx.set(iface.handshakes_in.number_of_packets, nump)
                ctx.set(iface.handshakes_in.retry_required, retry)
            else:
                ctx.set(iface.handshakes_in.ack_received, 0)
            # Handshake generator model: done 3 cycles after a request.
            nrdy, erdy = ctx.get(iface.handshakes_out.send_nrdy), ctx.get(iface.handshakes_out.send_erdy)
            stall = ctx.get(iface.handshakes_out.send_stall)
            done = 0
            if self._hs_busy:
                self._hs_busy -= 1
                if self._hs_busy == 0:
                    done = 1
                    self.events.append((self._hs_kind, cycle, ctx.get(iface.handshakes_out.number_of_packets)))
            elif nrdy or erdy or stall:
                self._hs_kind, self._hs_busy = ("STALL" if stall else "NRDY" if nrdy else "ERDY"), 3
            ctx.set(iface.handshakes_out.done, done)

            # Sample the endpoint's outputs (before the clock edge).
            src_taken = ctx.get(dut.stream.ready) and more
            valid = ctx.get(iface.tx.valid)
            if ctx.get(iface.tx_zlp):
                assert self._cur is None and self._idle_hold == 0, "ZLP while the transmitter is busy"
                self.packets.append((ctx.get(iface.tx_sequence_number), [], 0))
                self._idle_hold = 3
            if valid and ready:
                if ctx.get(iface.tx.first):
                    assert self._cur is None, "packet started inside a packet"
                    self._cur = (ctx.get(iface.tx_sequence_number), [], ctx.get(iface.tx_length))
                assert self._cur is not None, "data outside a packet"
                self._cur[1].append(ctx.get(iface.tx.data))
                if ctx.get(iface.tx.last):
                    self.packets.append(self._cur)
                    self._cur, self._idle_hold = None, 2
            elif self._idle_hold and not valid:
                self._idle_hold -= 1
            await ctx.tick("ss")
            if src_taken:
                self.word += 1


def simulate(bench, cycles, host):
    m = Module()
    m.domains.ss = ClockDomain()
    m.submodules.dut = bench.dut

    async def tb(ctx):
        await bench.run(ctx, cycles, host)

    sim = Simulator(m)
    sim.add_clock(8e-9, domain="ss")
    sim.add_testbench(tb)
    sim.run()
    return bench


def check_stream(packets, first_word=0):
    """ Data packets in order, words continuous, sequence numbers +1 mod 32. """
    word = first_word
    for i, (seq, data, length) in enumerate(packets):
        assert seq == i % 32, f"packet {i}: seq {seq}"
        assert data == list(range(word, word + len(data))), f"packet {i}: data discontinuity"
        assert length == 4 * len(data)
        word += len(data)


def script_packets(script):
    """ The (data words, length) of the packets a script's beats are sent in. """
    packets, words, length = [], [], 0
    for data, mask, last, end in script:
        if end:
            packets.append((words, length))
            words, length = [], 0
            continue
        words.append(data)
        length += bin(mask).count("1")
        if length == MPS:
            packets.append((words, length))
            words, length = [], 0
            if last:
                packets.append(([], 0))
        elif last:
            packets.append((words, length))
            words, length = [], 0
    return packets


def word(value, mask=0b1111, last=0):
    return (value, mask, last, 0)

END = (0, 0, 0, 1)


class SlidingHost:
    """ ACKs each received packet (next sequence), keeping a window of `nump`; starts with a
    request. """
    def __init__(self, nump=4, start=50, retry_at=None):
        self.nump, self.start, self.retry_at = nump, start, retry_at
        self.acked = 0
        self.pending = []
        self.retried = False

    def __call__(self, bench, cycle):
        if cycle == self.start:
            return (0, self.nump, 0)
        # After an ERDY (we were NRDY'd), ask again from the next expected packet.
        erdys = sum(1 for e in bench.events if e[0] == "ERDY")
        if erdys > getattr(self, "erdys", 0):
            self.erdys = erdys
            return (len(bench.packets) % 32, self.nump, 0)
        while self.acked < len(bench.packets):
            seq = bench.packets[self.acked][0]
            self.acked += 1
            self.pending.append(seq)
        if self.pending and cycle % 7 == 0:   # the host ACKs some time after each packet
            seq = self.pending.pop(0)
            if self.retry_at is not None and not self.retried and seq == self.retry_at:
                self.retried = True
                self.pending.clear()
                return (seq, self.nump, 1)    # packet `seq` bad: re-send from it
            return ((seq + 1) % 32, self.nump, 0)
        return None


STATE_BIT = 2 * EP + 1                    # IN endpoint's bit in ep_halted / ep_sequence_reset


class SuperSpeedStreamInEndpointTest(unittest.TestCase):
    def test_burst_window(self):
        host = SlidingHost(nump=4)
        bench = simulate(Bench(max_burst=4), 6000, host)
        pkts = bench.packets
        self.assertGreaterEqual(len(pkts), 15, len(pkts))
        check_stream(pkts)
        # An endless stream: every packet is full-sized.
        self.assertTrue(all(length == MPS for _, _, length in pkts))

    def test_burst_without_intermediate_acks(self):
        # The host ACKs only once a whole window (NumP packets) has arrived: a stop-and-wait endpoint
        # would deadlock after one packet; a bursting one sends each window back to back.
        NUMP = 4
        state = {"erdys": 0, "next": 0}

        def host(b, cycle):
            erdys = sum(1 for e in b.events if e[0] == "ERDY")
            if cycle == 20 or erdys > state["erdys"]:
                state["erdys"] = erdys
                return (len(b.packets) % 32, NUMP, 0)
            if len(b.packets) >= state["next"] + NUMP:
                state["next"] += NUMP
                return (state["next"] % 32, NUMP, 0)
            return None

        bench = simulate(Bench(max_burst=4), 8000, host)
        self.assertGreaterEqual(len(bench.packets), 20, len(bench.packets))
        check_stream(bench.packets)

    def test_burst_with_backpressure(self):
        bench = simulate(Bench(max_burst=8, backpressure=0.3), 8000, SlidingHost(nump=8))
        self.assertGreaterEqual(len(bench.packets), 12)
        check_stream(bench.packets)

    def test_retry(self):
        host = SlidingHost(nump=4, retry_at=2)
        bench = simulate(Bench(max_burst=4), 8000, host)
        pkts = bench.packets
        seqs = [seq for seq, _, _ in pkts]
        first_retry = seqs.index(2, seqs.index(2) + 1)       # packet 2 sent twice
        original = {seq: data for seq, data, _ in pkts[:first_retry]}
        for seq, data, _ in pkts[first_retry:first_retry + 2]:
            self.assertEqual(data, original[seq], f"re-sent packet {seq} differs")
        # After the retry, the stream continues from packet 2, in order, continuous.
        resent = pkts[first_retry:]
        for i, (seq, data, _) in enumerate(resent):
            self.assertEqual(seq, (2 + i) % 32)
            self.assertEqual(data[0], (2 + i) * 256)

    def test_flow_control_nrdy_erdy(self):
        bench = Bench(max_burst=4)
        bench.source_enabled = False
        state = {"phase": 0}

        def host(b, cycle):
            if cycle == 20:
                return (0, 4, 0)                  # request, nothing to send yet -> NRDY
            if cycle == 200:
                b.source_enabled = True
            erdy = [e for e in b.events if e[0] == "ERDY"]
            if erdy and state["phase"] == 0:
                state["phase"] = 1
                state["at"] = cycle + 10
            if state["phase"] == 1 and cycle == state["at"]:
                state["phase"] = 2
                return (0, 4, 0)                  # the host asks again after the ERDY
            return None

        simulate(bench, 3000, host)
        kinds = [e[0] for e in bench.events]
        self.assertEqual(kinds[:2], ["NRDY", "ERDY"], bench.events)
        self.assertGreaterEqual(bench.events[1][2], 1)  # ERDY NumP
        self.assertTrue(not any(seq for seq, _, _ in bench.packets[:1]) and len(bench.packets) >= 4)
        check_stream(bench.packets[:4])
        self.assertTrue(bench.events[0][1] < 200 < bench.events[1][1])  # ERDY only once data was there

    def test_zlp_after_full_packet(self):
        # Exactly one packet of data (256 words), `last` on its final word: DP 1024 + ZLP.
        bench = Bench(max_burst=2, source_words=256 + 10, last_at={255})
        simulate(bench, 3000, SlidingHost(nump=2, start=600))
        pkts = bench.packets
        self.assertTrue(pkts[0][2] == MPS and pkts[0][0] == 0)
        self.assertEqual(pkts[1], (1, [], 0), pkts[1][:1] + (pkts[1][2],))

    def test_end_beats(self):
        # With `end`: a short packet, a full packet and a ZLP, a ZLP alone (an empty transfer), a
        # short packet ended by `last` (two lanes in its last word), and a ZLP after it.
        script = [word(0x100 + i) for i in range(10)] + [END] + \
                 [word(0x200 + i) for i in range(256)] + [END] + [END] + \
                 [word(0x300), word(0x301), word(0x302, mask=0b0011, last=1)] + [END]
        expected = script_packets(script)
        self.assertEqual([length for _, length in expected], [40, MPS, 0, 0, 10, 0])
        for backpressure in (0.0, 0.3):
            with self.subTest(backpressure=backpressure):
                bench = Bench(max_burst=2, backpressure=backpressure, script=script)
                simulate(bench, 8000, SlidingHost(nump=2, start=600))
                self.assertEqual([seq for seq, _, _ in bench.packets], list(range(len(expected))))
                self.assertEqual([(data, length) for _, data, length in bench.packets], expected)

    def test_halt_stall_and_sequence_reset(self):
        # Halted (SetFeature(ENDPOINT_HALT)) during a stream: no new packets; the next request, once
        # every packet sent is acknowledged, gets a STALL [Table 8-27]. ClearFeature: the sequence
        # restarts at 0 [9.4.5]; the host asks again from 0 and gets packets.
        state = {"phase": 0, "acked": 0}
        nump = 4

        def host(b, cycle):
            ctx = b.ctx
            if cycle == 600:                        # (the ring has packets by then: no NRDY/ERDY)
                return (0, nump, 0)
            if state["phase"] == 0 and len(b.packets) >= 6:
                ctx.set(b.dut.interface.ep_halted, 1 << STATE_BIT)
                state["phase"], state["halt_packets"] = 1, len(b.packets)
            if state["phase"] == 1 and any(e[0] == "STALL" for e in b.events):
                state["phase"], state["stall_packets"] = 2, len(b.packets)
                # ClearFeature(ENDPOINT_HALT): halt cleared, sequence reset strobe.
                ctx.set(b.dut.interface.ep_halted, 0)
                ctx.set(b.dut.interface.ep_sequence_reset, 1 << STATE_BIT)
                state["reset_at"] = cycle
                return None
            if state["phase"] == 2:
                if cycle == state["reset_at"] + 1:
                    ctx.set(b.dut.interface.ep_sequence_reset, 0)
                if cycle == state["reset_at"] + 1200:  # (the dropped ring has refilled)
                    state["phase"], state["acked"] = 3, 0
                    b.reset_index = len(b.packets)
                    return (0, nump, 0)             # a new transfer, from sequence 0
                return None
            # ACK each packet received, some time after (keeps requesting: NumP > 0).
            base = b.reset_index if state["phase"] == 3 else 0
            if state["acked"] < len(b.packets) - base and cycle % 5 == 0:
                state["acked"] += 1
                return (state["acked"] % 32, nump, 0)
            return None

        bench = simulate(Bench(max_burst=4), 8000, host)
        self.assertEqual(state["phase"], 3, state)
        stalls = [e for e in bench.events if e[0] == "STALL"]
        self.assertEqual(len(stalls), 1, bench.events)
        # No new packet after the halt, other than one already being sent.
        self.assertLessEqual(state["stall_packets"], state["halt_packets"] + 1, state)
        check_stream(bench.packets[:state["stall_packets"]])
        after = bench.packets[bench.reset_index:]
        self.assertGreaterEqual(len(after), 4)
        self.assertEqual([seq for seq, _, _ in after[:4]], [0, 1, 2, 3], "sequence not restarted at 0")


if __name__ == "__main__":
    unittest.main()
