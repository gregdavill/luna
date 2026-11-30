#
# This file is part of LUNA.
#
# SPDX-License-Identifier: BSD-3-Clause
""" Link power management commands [USB3.2r1: 7.2.4.2]: a received LGO_U3 / LPMA is decoded by the
packet transmitter; the header receiver answers power state requests with LAU (accept) or LXU
(reject). """

import unittest

from amaranth import *
from amaranth.sim import Simulator

from usb_protocol.types.superspeed import LinkCommand

from luna.gateware.usb.usb3.link.command     import LinkCommandGenerator, LinkCommandDetector
from luna.gateware.usb.usb3.link.transmitter import PacketTransmitter
from luna.gateware.usb.usb3.link.receiver    import HeaderPacketReceiver
from luna.gateware.stream                    import stream_eq


class _Bench(Elaboratable):
    def __init__(self):
        self.host_commands = LinkCommandGenerator()   # the link partner's link commands
        self.transmitter   = PacketTransmitter()      # decodes received link commands
        self.receiver      = HeaderPacketReceiver()   # sends our link commands
        self.decoder       = LinkCommandDetector()    # decodes what the receiver sends
        self.enable        = Signal(init=1)           # the receiver's (link_ready)
        self.source_ready  = Signal(init=1)           # the transmitter takes link commands

    def elaborate(self, platform):
        m = Module()
        m.submodules.host_commands = self.host_commands
        m.submodules.transmitter   = self.transmitter
        m.submodules.receiver      = self.receiver
        m.submodules.decoder       = self.decoder
        m.d.comb += [
            *stream_eq(self.transmitter.sink, self.host_commands.source, ready=False),
            self.host_commands.source.ready.eq(1),
            self.decoder.sink.payload.eq(self.receiver.source.payload),
            self.decoder.sink.valid  .eq(self.receiver.source.valid & self.source_ready),
            self.receiver.source.ready.eq(self.source_ready),
            self.receiver.enable     .eq(self.enable),
        ]
        return m


def simulate(test):
    bench = _Bench()

    async def tb(ctx):
        await test(ctx, bench)

    m = Module()
    m.domains.ss = ClockDomain()
    m.submodules.bench = bench
    sim = Simulator(m)
    sim.add_clock(8e-9, domain="ss")
    sim.add_testbench(tb)
    sim.run()


async def send_command(ctx, bench, command, subtype=0, cycles=20):
    """ The link partner sends a link command; returns the transmitter's strobes seen. """
    gen, tx = bench.host_commands, bench.transmitter
    seen = {"lgo": [], "lpma": 0}
    ctx.set(gen.command, command)
    ctx.set(gen.subtype, subtype)
    ctx.set(gen.generate, 1)
    for _ in range(cycles):
        if ctx.get(gen.done):
            ctx.set(gen.generate, 0)
        if ctx.get(tx.lgo_received):
            seen["lgo"].append(ctx.get(tx.lgo_target))
        seen["lpma"] += ctx.get(tx.lpma_received)
        await ctx.tick("ss")
    ctx.set(gen.generate, 0)
    return seen


async def sent_commands(ctx, bench, cycles, strobe=None):
    """ Link commands the receiver sends over `cycles` (and how often `strobe` was seen). """
    commands, strobes = [], 0
    for _ in range(cycles):
        if ctx.get(bench.decoder.new_command):
            commands.append(LinkCommand(ctx.get(bench.decoder.command)))
        if strobe is not None:
            strobes += ctx.get(strobe)
        await ctx.tick("ss")
    return commands, strobes


class LinkPowerCommandTest(unittest.TestCase):

    def test_lgo_u3_and_lpma_decoded(self):
        async def test(ctx, bench):
            seen = await send_command(ctx, bench, LinkCommand.LGO_U, subtype=3)
            self.assertEqual(seen["lgo"], [3])
            seen = await send_command(ctx, bench, LinkCommand.LGO_U, subtype=1)
            self.assertEqual(seen["lgo"], [1])
            seen = await send_command(ctx, bench, LinkCommand.LPMA)
            self.assertEqual((seen["lgo"], seen["lpma"]), ([], 1))
        simulate(test)

    def test_accept_sends_lau_reject_sends_lxu(self):
        async def test(ctx, bench):
            rx = bench.receiver
            # On enable: the header sequence / credit advertisement first.
            commands, _ = await sent_commands(ctx, bench, 60)
            self.assertEqual(commands, [LinkCommand.LGOOD] + [LinkCommand.LCRD] * 4)

            ctx.set(rx.accept_power_state, 1)
            await ctx.tick("ss")
            ctx.set(rx.accept_power_state, 0)
            commands, lau_sent = await sent_commands(ctx, bench, 20, strobe=rx.lau_sent)
            self.assertEqual((commands, lau_sent), ([LinkCommand.LAU], 1))

            ctx.set(rx.reject_power_state, 1)
            await ctx.tick("ss")
            ctx.set(rx.reject_power_state, 0)
            commands, lau_sent = await sent_commands(ctx, bench, 20, strobe=rx.lau_sent)
            self.assertEqual((commands, lau_sent), ([LinkCommand.LXU], 0))
        simulate(test)

    def test_no_power_state_answer_after_the_link_goes_down(self):
        async def ticks(ctx, count):
            for _ in range(count):
                await ctx.tick("ss")

        async def accept(ctx, rx):
            ctx.set(rx.accept_power_state, 1)
            await ctx.tick("ss")
            ctx.set(rx.accept_power_state, 0)

        async def test(ctx, bench):
            rx = bench.receiver
            # Accepted while a link command is held up, then the link goes down and back up.
            ctx.set(bench.source_ready, 0)
            await ticks(ctx, 10)
            await accept(ctx, rx)
            ctx.set(bench.enable, 0)
            await ticks(ctx, 5)
            ctx.set(bench.enable, 1)
            await ticks(ctx, 5)
            ctx.set(bench.source_ready, 1)
            commands, lau_sent = await sent_commands(ctx, bench, 100, strobe=rx.lau_sent)
            self.assertNotIn(LinkCommand.LAU, commands)
            self.assertEqual(lau_sent, 0)

            # Accepted while the link is down.
            ctx.set(bench.enable, 0)
            await ticks(ctx, 5)
            await accept(ctx, rx)
            ctx.set(bench.enable, 1)
            commands, lau_sent = await sent_commands(ctx, bench, 100, strobe=rx.lau_sent)
            self.assertEqual((commands, lau_sent), ([LinkCommand.LGOOD] + [LinkCommand.LCRD] * 4, 0))
        simulate(test)


if __name__ == "__main__":
    unittest.main()
