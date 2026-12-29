"""Fabric command IDs and byte addressing, independent of guest encodings."""

import pycircuit as ac

ROUTE = 1
LOCAL = 2
SUBSCRIBE = 6
WAIT = 7
WAIT_ANY = 8
WRITE_NOTIFY = 9
BSP = 12


def bit_offset(offset: ac.u11) -> ac.u14:
    wide: ac.u14 = offset
    return wide << 3


def row_space(offset: ac.u10) -> ac.u11:
    size: ac.u11 = 1024
    used: ac.u11 = offset
    return size - used
