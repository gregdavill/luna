#
# This file is part of LUNA.
#
# Copyright (c) 2020 Great Scott Gadgets <info@greatscottgadgets.com>
# SPDX-License-Identifier: BSD-3-Clause
""" USB3 link-layer abstraction."""

import math

from amaranth import *
from amaranth.lib        import stream, wiring
from amaranth.lib.wiring import In, Out

from ....interface.pipe import TXDeemphMode
from ...stream          import USBRawSuperSpeedPayload, SuperSpeedStreamArbiter
from ....stream         import stream_eq
from ....stream.future  import Packet
from ..physical.coding  import IDL

from .idle         import IdleHandshakeHandler
from .ltssm        import LTSSMController
from .header       import HeaderQueue, HeaderQueueArbiter
from .receiver     import HeaderPacketReceiver
from .transmitter  import PacketTransmitter
from .timers       import LinkMaintenanceTimers
from .ordered_sets import TSTransceiver
from .data         import DataPacketReceiver, DataPacketTransmitter, DataHeaderPacket
from .compliance   import CompliancePatternEmitter


class USB3LinkLayer(wiring.Component):
    """ Abstraction encapsulating the USB3 link layer hardware.

    Performs the lower-level data manipulations associated with transporting USB3 packets
    from place to place.

    """

    # Debug event strobes (``debug_events`` bits, in order).
    DEBUG_EVENTS = [
        "recovery_timer",       # No link command received for the recovery timeout.
        "recovery_rx_seq",      # Header packet received with a bad sequence number.
        "recovery_lcrd_seq",    # LCRD received out of sequence.
        "recovery_lgood_seq",   # LGOOD received out of sequence.
        "recovery_hp_timeout",  # PENDING_HP_TIMER timeout (header packet not acknowledged).
        "ts1",                  # TS1 detected (in U0: the link partner entered Recovery).
        "lbad_received",        # LBAD received: retry of the unacknowledged header packets.
        "lbad_sent",            # Bad header packet received: LBAD sent.
        "u3_entry",             # U3 entered (LGO_U3 accepted).
    ]

    def __init__(self, *, physical_layer, ss_clock_frequency=125e6, ss_disabled_fallback=False):
        self._physical_layer  = physical_layer
        self._clock_frequency = ss_clock_frequency
        self._ss_disabled_fallback = ss_disabled_fallback


        # SuperSpeed availability, for a USB 2.0 interface (see LTSSMController: ss_disabled_fallback).
        super().__init__({
            "usb2_bus_reset":             In(1),                  # i
            "ss_disabled":                Out(1),                 # o
            "ss_training":                Out(1),                 # o

            # Header packet exchanges.
            "header_sink":                In(HeaderQueue()),
            "header_source":              Out(HeaderQueue()),

            # Data packet exchange interface.
            "data_source":                Out(stream.Signature(Packet(unsigned(32), mask=4))),
            "data_header_from_host":      Out(DataHeaderPacket.get_layout()),
            "data_source_complete":       Out(1),
            "data_source_invalid":        Out(1),
            "data_source_new_header":     Out(1),                 # Strobe: data_header_from_host updated.

            "data_sink":                  In(stream.Signature(Packet(unsigned(32), mask=4))),
            "data_sink_send_zlp":         In(1),
            "data_sink_sequence_number":  In(5),
            "data_sink_endpoint_number":  In(4),
            "data_sink_length":           In(range(1024 + 1)),
            "data_sink_direction":        In(1),
            "data_sink_end_of_burst":     In(1),
            "data_sink_idle":             Out(1),                 # Data transmitter ready for a new packet.

            # Device state for header packets
            "current_address":            In(7),

            # Status signals.
            "trained":                    Out(1),
            "ready":                      Out(1),
            "in_reset":                   Out(1),

            # Test and debug signals.
            "ltssm_state":                Out(range(len(LTSSMController.STATES))),  # LTSSMController.STATES index.
            # Debug event strobes, one bit per DEBUG_EVENTS entry.
            "debug_events":               Out(len(self.DEBUG_EVENTS)),
            # Debug: header packet transmit credits available, and packets not yet acknowledged (LGOOD).
            "debug_tx_credits":           Out(3),
            "debug_tx_pending":           Out(3),
            "disable_scrambling":         In(1),
            "enable_compliance":          In(1),
        })


    def elaborate(self, platform):
        m = Module()
        physical_layer = self._physical_layer

        # Mark ourselves as always consuming physical-layer packets.
        m.d.comb += physical_layer.source.ready.eq(1)

        #
        # Compliance pattern generation
        #
        m.submodules.compliance_emitter = compliance_emitter = CompliancePatternEmitter()

        #
        # Training Set Detectors/Emitters
        #
        training_set_source = stream.Signature(USBRawSuperSpeedPayload()).create()

        m.submodules.ts = ts = TSTransceiver()
        m.d.comb += [
            # Note: we bring the physical layer's "raw" (non-descrambled) source to the TS detector,
            # as we'll still need to detect non-scrambled TS1s and TS2s if they arrive during normal
            # operation.
            *stream_eq(ts.sink, physical_layer.raw_source, ready=False),
            *stream_eq(training_set_source, ts.source)
        ]



        #
        # Idle handshake / logical idle detection.
        #
        m.submodules.idle = idle = IdleHandshakeHandler()
        m.d.comb += stream_eq(idle.sink, physical_layer.source, ready=False)


        #
        # U0 Maintenance Timers
        #
        m.submodules.timers = timers = LinkMaintenanceTimers(ss_clock_frequency=self._clock_frequency)


        #
        # Link Training and Status State Machine (LTSSM)
        #
        m.submodules.ltssm = ltssm = LTSSMController(ss_clock_frequency=self._clock_frequency,
            ss_disabled_fallback=self._ss_disabled_fallback)
        m.d.comb += [
            ltssm.usb2_bus_reset  .eq(self.usb2_bus_reset),
            self.ss_disabled      .eq(ltssm.ss_disabled),
            self.ss_training      .eq(ltssm.ss_training),
        ]

        # Register link_ready: the LTSSM decodes it from its state, and it enables most of the link
        # layer (125MHz timing).
        link_ready = Signal()
        m.d.ss += link_ready.eq(ltssm.link_ready)

        tx_deemph = Mux(compliance_emitter.disable_deemph,
                        TXDeemphMode.DEEMPH_NONE,
                        TXDeemphMode.DEEMPH_3P5DB)

        m.d.comb += [
            ltssm.phy_ready                      .eq(physical_layer.ready),

            # For now, we'll consider ourselves in USB reset iff we detect reset signaling.
            # This should be expanded; ideally to also consider e.g. loss of VBUS on some devices.
            ltssm.in_usb_reset                   .eq(physical_layer.lfps_reset_detected | ~physical_layer.vbus_present),

            # Link Partner Detection
            physical_layer.perform_rx_detection  .eq(ltssm.perform_rx_detection),
            ltssm.link_partner_detected          .eq(physical_layer.link_partner_detected),
            ltssm.no_link_partner_detected       .eq(physical_layer.no_link_partner_detected),

            # Pass down our link controls to the physical layer.
            physical_layer.tx_deemph             .eq(tx_deemph),
            physical_layer.tx_electrical_idle    .eq(ltssm.tx_electrical_idle),
            physical_layer.tx_ones_zeros         .eq(compliance_emitter.tx_ones_zeros),
            physical_layer.engage_terminations   .eq(ltssm.engage_terminations),
            physical_layer.invert_rx_polarity    .eq(ltssm.invert_rx_polarity),
            physical_layer.train_equalizer       .eq(ltssm.train_equalizer),

            # LFPS control.
            ltssm.lfps_polling_detected          .eq(physical_layer.lfps_polling_detected),
            physical_layer.send_lfps_polling     .eq(ltssm.send_lfps_polling | compliance_emitter.send_lfps_polling),
            physical_layer.loopback              .eq(ltssm.act_as_loopback),
            ltssm.lfps_cycles_sent               .eq(physical_layer.lfps_cycles_sent),
            ltssm.lfps_signaling_present         .eq(physical_layer.lfps_signaling_present),
            physical_layer.send_lfps_wake        .eq(ltssm.send_lfps_wake),

            # Training set detectors
            ltssm.tseq_detected                  .eq(ts.tseq_detected),
            ltssm.ts1_detected                   .eq(ts.ts1_detected),
            ltssm.inverted_ts1_detected          .eq(ts.inverted_ts1_detected),
            ltssm.ts2_detected                   .eq(ts.ts2_detected),
            ltssm.hot_reset_requested            .eq(ts.hot_reset_requested),
            ltssm.loopback_requested             .eq(ts.loopback_requested),
            ltssm.no_scrambling_requested        .eq(ts.no_scrambling_requested),

            # Training set emitters
            ts.send_tseq_burst                   .eq(ltssm.send_tseq_burst),
            ts.send_ts1_burst                    .eq(ltssm.send_ts1_burst),
            ts.send_ts2_burst                    .eq(ltssm.send_ts2_burst),
            ts.request_hot_reset                 .eq(ltssm.request_hot_reset),
            ts.request_no_scrambling             .eq(ltssm.request_no_scrambling),
            ltssm.ts_burst_complete              .eq(ts.burst_complete),

            # Scrambling control.
            physical_layer.enable_scrambling     .eq(ltssm.enable_scrambling),

            # Idle detection.
            idle.enable                          .eq(ltssm.perform_idle_handshake),
            ltssm.idle_handshake_complete        .eq(idle.idle_handshake_complete),

            # Link maintainance.
            timers.enable                        .eq(link_ready),

            # Status signaling.
            self.trained                         .eq(link_ready),
            self.in_reset                        .eq(ltssm.request_hot_reset | ltssm.in_usb_reset),
            self.ltssm_state                     .eq(ltssm.state),

            # Test and debug.
            ltssm.disable_scrambling             .eq(self.disable_scrambling),
            ltssm.enable_compliance_scrambling   .eq(compliance_emitter.enable_scrambling),
            compliance_emitter.enable            .eq(ltssm.emit_compliance_pattern),
            compliance_emitter.lfps_ping_detected.eq(physical_layer.lfps_ping_detected),
        ]


        #
        # Packet transmission path.
        # Accepts packets from the protocol and link layers, and transmits them.
        #

        # Transmit header multiplexer.
        m.submodules.hp_mux = hp_mux = HeaderQueueArbiter()
        hp_mux.add_producer(self.header_sink)

        # Core transmitter.
        m.submodules.transmitter = transmitter = PacketTransmitter()
        m.d.comb += [
            self.debug_tx_credits           .eq(transmitter.credits_available),
            self.debug_tx_pending           .eq(transmitter.packets_to_send),
            *stream_eq(transmitter.sink, physical_layer.source, ready=False),
            transmitter.enable              .eq(link_ready),
            transmitter.usb_reset           .eq(self.in_reset),

            *stream_eq(transmitter.queue, hp_mux.source),

            # Link state management handling.
            timers.link_command_received  .eq(transmitter.link_command_received),
            self.ready                    .eq(transmitter.bringup_complete),
        ]



        #
        # Header Packet Rx Path.
        # Receives header packets and forwards them up to the protocol layer.
        #
        m.submodules.header_rx = header_rx = HeaderPacketReceiver()
        m.d.comb += [
            *stream_eq(header_rx.sink, physical_layer.source, ready=False),
            header_rx.enable                 .eq(link_ready),
            header_rx.usb_reset              .eq(self.in_reset),

            # Bring our header packet interface to the protocol layer.
            *stream_eq(self.header_source, header_rx.queue),

            # Keepalive handling.
            timers.link_command_transmitted  .eq(header_rx.source.valid),
            header_rx.keepalive_required     .eq(timers.schedule_keepalive),
            timers.packet_received           .eq(header_rx.packet_received),

            # Transmitter event path.
            header_rx.retry_required         .eq(transmitter.retry_required),
            transmitter.lrty_pending         .eq(header_rx.lrty_pending),
            header_rx.retry_received         .eq(transmitter.retry_received),

            # Power management [USB3.2r1: 7.2.4.2]: an upstream port shall accept LGO_U3 (LAU);
            # U1/U2 aren't supported here, and are rejected (LXU).
            header_rx.accept_power_state     .eq(transmitter.lgo_received & (transmitter.lgo_target == 3)),
            header_rx.reject_power_state     .eq(transmitter.lgo_received & (transmitter.lgo_target != 3)),
        ]

        # U3 entry [USB3.2r1: 7.2.4.2.4]: after our LAU, send nothing more, and enter U3 on LPMA or
        # once PM_ENTRY_TIMER (8us) expires. A TS1 first means the LAU was lost; Recovery cancels it.
        pm_entry_cycles = int(math.ceil(8e-6 * self._clock_frequency))
        u3_entry        = Signal()
        pm_entry_timer  = Signal(range(pm_entry_cycles + 1))
        with m.If(~link_ready):
            m.d.ss += [u3_entry.eq(0), pm_entry_timer.eq(0)]
        with m.Elif(header_rx.lau_sent):
            m.d.ss += [u3_entry.eq(1), pm_entry_timer.eq(0)]
        with m.Elif(u3_entry):
            m.d.ss += pm_entry_timer.eq(pm_entry_timer + 1)
            with m.If(transmitter.lpma_received | (pm_entry_timer == pm_entry_cycles)):
                m.d.comb += ltssm.enter_u3.eq(1)
                m.d.ss += u3_entry.eq(0)


        #
        # Link Recovery Control
        #
        # Registered, as timer expiries and link errors feed the LTSSM's transitions (125MHz timing).
        m.d.ss += ltssm.trigger_link_recovery.eq(
            timers.transition_to_recovery |
            header_rx.recovery_required   |
            transmitter.recovery_required
        )
        m.d.comb += self.debug_events.eq(Cat(
            timers.transition_to_recovery,
            header_rx.recovery_required,
            transmitter.debug_recovery_causes,
            ts.ts1_detected,
            transmitter.retry_required,
            header_rx.bad_packet_received,
            ltssm.enter_u3,
        ))

        #
        # Data packet handlers.
        #

        # Receiver.
        m.submodules.data_rx = data_rx = DataPacketReceiver()
        m.d.comb += [
            *stream_eq(data_rx.sink, physical_layer.source, ready=False),

            # Data interface to Protocol layer.
            *stream_eq(self.data_source, data_rx.source),
            self.data_header_from_host  .eq(data_rx.header),
            self.data_source_new_header .eq(data_rx.new_header),
        ]
        # Register the packet's verdict, the receiver's combinational CRC check (125MHz timing).
        m.d.ss += [
            self.data_source_complete   .eq(data_rx.packet_good),
            self.data_source_invalid    .eq(data_rx.packet_bad),
        ]

        # Transmitter.
        m.submodules.data_tx = data_tx = DataPacketTransmitter()
        hp_mux.add_producer(data_tx.header_source)

        m.d.comb += [
            *stream_eq(transmitter.data_sink, data_tx.data_source),

            # Device state information.
            data_tx.address          .eq(self.current_address),

            # Data interface from Protocol layer.
            *stream_eq(data_tx.data_sink, self.data_sink),
            data_tx.send_zlp         .eq(self.data_sink_send_zlp),
            data_tx.sequence_number  .eq(self.data_sink_sequence_number),
            data_tx.endpoint_number  .eq(self.data_sink_endpoint_number),
            data_tx.data_length      .eq(self.data_sink_length),
            data_tx.direction        .eq(self.data_sink_direction),
            data_tx.end_of_burst     .eq(self.data_sink_end_of_burst),
            self.data_sink_idle      .eq(data_tx.idle)
        ]


        #
        # Transmit stream arbiter.
        #
        m.submodules.stream_arbiter = arbiter = SuperSpeedStreamArbiter()

        # Add each of our streams to our arbiter, from highest to lowest priority. The compliance
        # pattern and training sets are never sent while paused; opting them out of `pause` keeps
        # the LTSSM off the SKP scheduling logic (125MHz timing).
        arbiter.add_stream(compliance_emitter.source, pausable=False)
        arbiter.add_stream(training_set_source, pausable=False)
        arbiter.add_stream(header_rx.source)
        # Send pending link commands before the next packet. The header receiver drops `valid`
        # between commands, and a packet starting in that gap delays the rest by up to ~2us. The
        # hold is registered (125MHz timing): a packet starting in the cycle commands fall due
        # goes first, delaying them by one packet at most.
        transmitter_hold = Signal()
        m.d.ss += transmitter_hold.eq(header_rx.link_commands_pending)
        arbiter.add_stream(transmitter.source, hold=transmitter_hold)

        # SKP ordered sets are due after each packet [USB3.2r1: 6.4.3.1], but only go out in logical
        # idle; while they're due, don't start another packet or link command. Once U3 entry has
        # begun, send nothing more. The SKP pause is registered (125MHz timing): a burst starting in
        # the cycle SKPs fall due goes first.
        skp_pause = Signal()
        m.d.ss   += skp_pause.eq(link_ready & physical_layer.skp_pending)
        m.d.comb += arbiter.pause.eq(skp_pause | u3_entry)

        # If we're idle, send logical idle.
        with m.If(arbiter.idle):
            m.d.comb += [
                # Drive our idle stream with our IDL value (0x00)...
                physical_layer.sink.valid    .eq(1),
                physical_layer.sink.p.data   .eq(IDL.value),
                physical_layer.sink.p.ctrl   .eq(IDL.ctrl),

                # Let the physical layer know it can insert CTC skips whenever data is being accepted
                # from our logical idle stream.
                physical_layer.can_send_skp  .eq(1)
            ]

        # Otherwise, output our stream data.
        with m.Else():
            m.d.comb += stream_eq(physical_layer.sink, arbiter.source)

        # The arbiter's ready is the physical layer's, idle or not; our sources only look at `ready`
        # while `valid`. Gating it with `idle` put every stream's valid on every other stream's
        # ready (125MHz timing).
        m.d.comb += arbiter.source.ready.eq(physical_layer.sink.ready)



        return m
