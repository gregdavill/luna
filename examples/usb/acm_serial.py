#!/usr/bin/env python3
#
# This file is part of LUNA.
#
# Copyright (c) 2020-2024 Great Scott Gadgets <info@greatscottgadgets.com>
# SPDX-License-Identifier: BSD-3-Clause

from amaranth            import Elaboratable, Module
from amaranth.lib        import wiring

from luna                import top_level_cli
from luna.full_devices   import USBSerialDevice


class USBSerialDeviceExample(Elaboratable):
    """ Device that acts as a 'USB-to-serial' loopback using our premade gateware. """

    def elaborate(self, platform):
        m = Module()

        # Generate our domain clocks/resets.
        m.submodules.car = platform.clock_domain_generator()

        # Create our USB-to-serial converter.
        ulpi = platform.request(platform.default_usb_connection)
        m.submodules.usb_serial = usb_serial = \
                USBSerialDevice(bus=ulpi, idVendor=0x1209, idProduct=0x0001)

        # Place the streams into a loopback configuration...
        wiring.connect(m, usb_serial.rx, usb_serial.tx)

        # ... and always connect by default.
        m.d.comb += usb_serial.connect.eq(1)

        return m

if __name__ == "__main__":
    top_level_cli(USBSerialDeviceExample)
