#
# This file is part of LUNA.
#
# Copyright (c) 2020 Great Scott Gadgets <info@greatscottgadgets.com>
# SPDX-License-Identifier: BSD-3-Clause
""" Request components shared between USB2 and USB3. """

from amaranth          import *
from amaranth.lib      import data


class SetupPacket(data.Struct):
    """ The content of a setup packet, as parsed by a setup decoder; create with ``Signal(SetupPacket)``.

    Fields are in the order of the packet's bytes, least significant bit first, so the first 64 bits
    are the setup packet as received.

    Fields (all produced by the setup parser; read-only for others):
        is_in_request -- High if the current request is an 'in' request.
        type[2]       -- Request type for the current request.
        recipient[5]  -- Recipient of the relevant request.

        request[8]    -- Request number.
        value[16]     -- Value argument for the setup request.
        index[16]     -- Index argument for the setup request.
        length[16]    -- Length of the relevant setup request.

        received      -- Strobe; indicates that a new setup packet has been received,
                         and thus this data has been updated.
    """

    # Byte 1
    recipient:      5
    type:           2
    is_in_request:  1

    # Byte 2
    request:        8

    # Byte 3/4
    value:         16

    # Byte 5/6
    index:         16

    # Byte 7/8
    length:        16

    # Control signaling.
    received:       1

