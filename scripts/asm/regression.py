"""Two-node BlockISA regressions. Both nodes boot the same image."""

from random import Random
from struct import pack

from .control import Mmio
from .blockisa import (
    BSP,
    FINISH,
    MMIO,
    ND_TO_N8,
    SRC,
    addi,
    block,
    elf,
    finish,
    load_constant,
    lwi,
    setc_ne,
    swi,
    tadd,
    thread_id,
    tload,
    tmatmul,
    tstore,
)
from .kv import leader, per_pe


def tiles():
    # Two 8x128 inputs, their sum, snapshots of the first 16x16, a
    # 16x8 and 2x2 products, and the scalar readback. Leave a trailing guard.
    rng = Random(17)
    data = pack("<2048f", *(rng.randrange(-7, 8) for _ in range(2048)))
    data += b"\xa5" * (4096 + 2 * 1024 + 512 + 128)
    code = block(
        *load_constant(6, MMIO),
        *load_constant(8, SRC),
        *load_constant(9, SRC + 4096),
        *load_constant(10, SRC + 8192),
        *load_constant(11, SRC + 12288),
        *load_constant(12, SRC + 13312),
        *load_constant(13, SRC + 14336),
        *load_constant(16, SRC + 14848),
        addi(17, 0, 64),
    )
    # Update one hot and one cold line, observe the scalar store, then
    # reload the same hot Tile after both nodes have reached the barrier.
    code += tload(8) + tstore(11)
    code += block(*load_constant(4, 0x41000000), swi(4, 9), swi(4, 8))  # 8.0f
    code += block(lwi(5, 8), setc_ne(5, 4), branch=0) + block(swi(5, 16, 16))
    code += Mmio.command(BSP, slot=1) + tload(8) + tstore(12)

    code += block(addi(17, 0, 512))
    code += tload(8, rows=8, cols=128) + tload(9, rows=8, cols=128)
    code += tadd(rows=8, cols=128) + tstore(10, rows=8, cols=128)

    # Reuse the input prefixes as [16,16] and [16,8] matrices.
    code += block(addi(17, 0, 64)) + tload(8)
    code += block(addi(17, 0, 32)) + tload(9, ND_TO_N8, cols=8)
    code += tmatmul(n=8) + tstore(13, cube=True, cols=8)

    # A 2x2 output occupies one 128-byte cell within a 512-byte group.
    code += block(addi(17, 0, 8))
    code += tload(8, rows=2, cols=2) + tload(9, ND_TO_N8, rows=2, cols=2)
    code += tmatmul(2, 2, 2) + tstore(16, cube=True, rows=2, cols=2)
    return elf(code + finish(), data)


def staggered():
    # PE0 leaves early. Unroll the other PEs' increments across the 4 KiB
    # code boundary so their results also depend on correct RW placement.
    code = thread_id(14) + block(*per_pe(16, SRC, 2), lwi(5, 16))
    # PE0 must commit the write in the finisher block, but skip the next
    # block. Stopping one instruction early leaves 10, one block late gives 12.
    code += leader(block(addi(5, 5, 1)) + finish(swi(5, 16)))
    code += block(addi(5, 5, 1), swi(5, 16))
    code += block(addi(5, 5, 1)) * 409 + block(swi(5, 16)) + finish()
    # An unreachable block must not raise a fault during wide retirement.
    code += block(0xFFFFFFFF)
    return elf(code, pack("<4I", 10, 20, 30, 40))


def failure():
    # The other PEs cannot signal success until PE0 has reported failure.
    code = thread_id(14) + leader(finish(status=0x3333))
    code += block(*load_constant(6, FINISH))
    code += block(lwi(5, 6), (5 << 15) | 0x75, branch=0)  # SETC.EQI r5, 0
    return elf(code + finish(), bytes(4))


def cases():
    yield "regression-tiles", [tiles()]
    yield "regression-pe", [staggered()]
    yield "regression-failure", [failure()]
