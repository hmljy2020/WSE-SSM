"""Generate and check separate 3x3 or 5x8 FFN ELF sets.

Run python3 scripts/ffn_overlap.py --mesh-5x8 --timing --schedule pipeline.
The original FFN images supply all input bytes and remain unchanged.
"""

from argparse import ArgumentParser
from pathlib import Path

import test as checks
from asm import blockisa as isa
from asm import ffn
from asm.control import Mmio, Service


def kernel(node, backend, schedule, rows=3, cols=3):
    row, col = divmod(node, cols)
    horizontal, vertical = cols - 1, rows - 1
    rounds = horizontal + vertical
    # The first receiver on each ring has the longest incoming route.
    # Stripe also arms alternating receivers on the shorter routes.
    early = [col == 0] * horizontal + [row == 0] * vertical
    if schedule in ("stripe", "pipeline"):
        # Keep the final sender on an odd-length ring out of the early
        # group, so its transfer can overlap work at the first receiver.
        def alternate(index, extent):
            return index % 2 == 0 and (schedule == "stripe" or index < extent - 1)

        early = [alternate(col, cols)] * horizontal + [alternate(row, rows)] * vertical
    if schedule == "uniform":
        early = [False] * rounds

    # Assign disjoint counters to the two axes. Within one axis packets
    # come from one predecessor via the same FIFO path. Alternate between
    # two counters and increase the target on reuse. Each Wait consumes its
    # SPR before it is rearmed. Each packet still has a unique inbox.
    slots = []
    for axis, count in enumerate((horizontal, vertical)):
        for step in range(count):
            slots.append((2 * axis + step % 2, 1 + step // 2))

    def subscribe(r):
        counter, target = slots[r]
        return backend.command(
            isa.SUBSCRIBE, counter=counter, target=target, spr=counter
        )

    code = isa.block(
        *isa.load_constant(6, backend.base),
        *isa.load_constant(7, isa.SRC),
        *isa.load_constant(8, ffn.X),
        *isa.load_constant(9, ffn.UP),
        *isa.load_constant(10, ffn.DOWN),
        *isa.load_constant(11, ffn.RAW),
        *isa.load_constant(12, ffn.HIDDEN),
        *isa.load_constant(13, ffn.PARTIAL),
        isa.addi(17, 0, 64),
    )
    code += isa.tload(8) + isa.tload(9, isa.ND_TO_N8)
    code += isa.tmatmul() + isa.tstore(11, cube=True)
    code += isa.trelu() + isa.tstore(12)
    # In pipeline mode issue both down-projection loads before the first
    # subscription, allowing the TLSU to run during the control sequence.
    after_loads = schedule in ("late", "pipeline")
    if early[0] and not after_loads:
        code += subscribe(0)
    code += isa.tload(12) + isa.tload(10, isa.ND_TO_N8)
    if early[0] and after_loads:
        code += subscribe(0)
    code += isa.tmatmul() + isa.tstore(13, cube=True)

    for r, (counter, _) in enumerate(slots):
        axis = int(r >= horizontal)
        # r8 is the fixed local contribution for this axis. r9 is the
        # unique inbox. r10 is the outgoing sum, r11 the next sum.
        code += isa.block(
            *isa.load_constant(8, ffn.PARTIAL + horizontal * axis * ffn.TILE),
            *isa.load_constant(9, ffn.PARTIAL + (rounds + 1 + r) * ffn.TILE),
            *isa.load_constant(10, ffn.PARTIAL + r * ffn.TILE),
            isa.addi(11, 10, ffn.TILE),
        )
        code += backend.command(
            isa.SEND,
            isa.swi(10, 6),
            isa.swi(9, 6, 8),
            isa.lwi(4, 7, axis * 4),
            isa.swi(4, 6, 16),
            length=ffn.TILE,
            counter=counter,
        )
        if not early[r]:
            code += subscribe(r)
        code += isa.tload(8) + backend.command(isa.WAIT, spr=counter)
        if r + 1 < rounds and early[r + 1]:
            code += subscribe(r + 1)
        # Only load the incoming tile once this round's Wait has returned.
        code += isa.tload(9) + isa.tadd() + isa.tstore(11)
    return code + backend.finish()


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--timing", action="store_true")
    parser.add_argument("--mesh-5x8", action="store_true")
    parser.add_argument("--check-serial", action="store_true")
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument(
        "--schedule",
        choices=("overlap", "late", "uniform", "stripe", "pipeline"),
        default="overlap",
    )
    args = parser.parse_args()
    if args.jobs < 1:
        parser.error("--jobs requires a positive thread count")
    backend = Service if args.timing else Mmio
    variant = Path("timing") if args.timing else Path()
    rows, cols = (5, 8) if args.mesh_5x8 else (3, 3)
    count = rows * cols
    relative = Path("workloads") / variant / f"ffn-{count}"
    folder = "ffn-overlap-40" if args.mesh_5x8 else "ffn-overlap"
    experiment = checks.OUT / folder / args.schedule
    target = experiment / relative
    target.mkdir(parents=True, exist_ok=True)
    for i in range(count):
        name = f"core{i:0{len(str(count - 1))}d}.elf"
        data = checks.initial_data(checks.ROOT / relative / name)
        code = kernel(i, backend, args.schedule, rows, cols)
        (target / name).write_bytes(isa.elf(code, data))
    print(f"Generated {target}", flush=True)
    # Use the unmodified FFN reference, including all intermediate tiles,
    # guard bytes, packet counts and PMU checks. Only redirect ELF lookup.
    checks.ROOT = experiment
    args.latency = 2 if args.timing else None
    args.output = experiment / ("timing-2" if args.timing else "functional")
    checks.check_ffn(args, rows, cols)


if __name__ == "__main__":
    main()
