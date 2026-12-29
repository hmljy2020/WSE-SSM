"""DeepSeek V4.1 KV projection. K is sharded by node and N by hardware thread."""

from random import Random
from struct import pack

from .control import Mmio, Register
from .blockisa import (
    ND_TO_N8,
    SEND,
    SRC,
    SUBSCRIBE,
    WAIT,
    add,
    addi,
    block,
    elf,
    load_constant,
    lwi,
    setc_ne,
    slli,
    swi,
    tadd,
    thread_id,
    tload,
    tmatmul,
    tstore,
)

# The first 12 bytes describe the parent, its counter, and its inbox.
LOADED, READY, ARRIVED, SENT = 32, 48, 64, 68
X = SRC + 4096
WEIGHTS = X + 4096
PARTIAL = WEIGHTS + 4 * 65536
LEFT = PARTIAL + 16384
RIGHT = LEFT + 16384
SUM = RIGHT + 16384


def per_pe(rd, base, shift):
    # r14 is THREAD_ID. A PE owns 64 KiB of weights and 4 KiB of output.
    return [*load_constant(rd, base), slli(15, 14, shift), add(rd, rd, 15)]


def leader(code):
    # Other PEs branch over the node's single MMIO command stream.
    return block(setc_ne(14, 0), branch=12 + len(code)) + code


def wait_word(offset, value):
    return block(lwi(5, 7, offset), addi(4, 0, value), setc_ne(5, 4), branch=0)


def rendezvous(offset):
    # r16 = SRC + 4 * THREAD_ID. Each PE publishes to a distinct word.
    code = block(addi(5, 14, 1), swi(5, 16, offset))
    for pe in range(4):
        code += wait_word(offset + 4 * pe, pe + 1)
    return code


def release(offset):
    return block(addi(4, 0, 1), swi(4, 7, offset))


def receive(children, backend):
    code = b""
    for child in range(children):
        code += backend.command(
            SUBSCRIBE, counter=child + 1, target=1 if backend.large else 16, spr=2
        )
        code += backend.command(WAIT, spr=2)
    if backend.lockstep:
        return code + release(ARRIVED)
    return leader(code + release(ARRIVED)) + wait_word(ARRIVED, 1)


def reduce_tiles(children):
    # Elementwise TADD sees a whole 16x64 M16 band. The bytes before and
    # after the reduction are in the original contiguous 8x128 row order.
    code = block(*per_pe(8, PARTIAL, 12), *per_pe(10, SUM, 12), addi(17, 0, 256))
    code += tload(8, cols=64, four_pe=True)
    for inbox in (LEFT, RIGHT)[:children]:
        code += block(*per_pe(9, inbox, 12))
        code += tload(9, cols=64, four_pe=True) + tadd(cols=64, four_pe=True)
    return code + tstore(10, cols=64, four_pe=True)


def send(source, backend):
    # One 16 KiB descriptor or sixteen 1 KiB descriptors cover the same panels.
    code = block(
        lwi(4, 7),
        backend.peer(),  # PEER
        lwi(4, 7, 4),
        backend.counter(),  # COUNTER
        lwi(12, 7, 8),  # destination
        *load_constant(11, source),
        addi(4, 0, 1024),
        backend.length(),
        addi(13, 0, 0),
        addi(18, 0, 1 if backend.large else 16),
    )
    loop = len(code)
    code += backend.command(SEND, src=Register(11), dst=Register(12))
    code += block(
        addi(11, 11, 1024),
        addi(12, 12, 1024),
        addi(13, 13, 1),
        setc_ne(13, 18),
        branch=loop - len(code),
    )
    if backend.lockstep:
        return code + release(SENT)
    return leader(code + release(SENT)) + wait_word(SENT, 1)


def kernel(children, root, backend):
    code = thread_id(14)
    code += block(
        *load_constant(6, backend.base),
        *load_constant(7, SRC),
        *per_pe(16, SRC, 2),
        *load_constant(8, X),
        *per_pe(9, WEIGHTS, 16),
        *per_pe(10, PARTIAL, 12),
        addi(17, 0, 512),
    )
    code += tload(8, rows=8, cols=128, four_pe=True)
    code += tload(9, ND_TO_N8, rows=128, cols=128, four_pe=True)
    # Make all four matmuls ready together after the shared TLSU loads.
    code += rendezvous(LOADED)
    code += tmatmul(8, 128, 128, four_pe=True)
    code += tstore(10, cube=True, rows=8, cols=128, four_pe=True)
    if children:
        code += receive(children, backend) + reduce_tiles(children)
    code += rendezvous(READY)
    if not root:
        code += send(SUM if children else PARTIAL, backend)
    return code + backend.finish()


def images(count=40, backend=Mmio):
    rng = Random(1017)

    def matrix(rows, cols):
        return pack(
            f"<{rows*cols}f", *(rng.randrange(-8, 9) / 8 for _ in range(rows * cols))
        )

    result = []
    for i in range(count):
        children = min(2, max(0, count - 2 * i - 1))
        parent = (i - 1) // 2 if i else 0
        counter = 1 if i % 2 else 2
        dest = LEFT if i % 2 else RIGHT
        data = pack("<3I", parent, counter, dest).ljust(4096, b"\0")
        data += matrix(8, 128)
        data += b"".join(matrix(128, 128) for _ in range(4))
        data += b"\xa5" * (4 * 16384 + 4096)
        result.append(elf(kernel(children, i == 0, backend), data))
    return result
