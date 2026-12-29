"""Run the first FFN product on a standalone SSM timing core with LoopbackSoc."""

import sys
from argparse import ArgumentParser
from os import environ
from pathlib import Path
from struct import pack, unpack, unpack_from
from subprocess import run

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from asm import blockisa as isa  # noqa: E402

X, UP, OUTPUT = 0x20400, 0x20800, 0x21000
TILE = 16 * 16 * 4


def inputs():
    """Extract only the two contiguous operand tiles from the saved ELF64."""
    raw = (ROOT / "workloads/ffn-9/core0.elf").read_bytes()
    (phoff,) = unpack_from("<Q", raw, 32)
    stride, count = unpack_from("<HH", raw, 54)
    for i in range(count):
        kind, _, offset, addr, _, size = unpack_from("<II4Q", raw, phoff + i * stride)
        if kind == 1 and addr <= X and UP + TILE <= addr + size:
            base = offset + X - addr
            return raw[base : base + 2 * TILE]
    raise ValueError("FFN input tiles not found")


def program():
    code = isa.block(
        *isa.load_constant(8, X),
        *isa.load_constant(9, UP),
        *isa.load_constant(11, OUTPUT),
        isa.addi(17, 0, 64),
    )
    code += isa.tload(8) + isa.tload(9, isa.ND_TO_N8)
    code += isa.tmatmul() + isa.tstore(11, cube=True)
    # X1 = exit(93), A0 = 0. C.BSTART.SYS, ACRC1, BSTOP.
    code += isa.block(isa.addi(21, 0, 93), isa.addi(2, 0, 0))
    return code + pack("<HIII", 0x0840, 0x0010302B, 1, 0x21)


def reference(data):
    # FFN inputs are multiples of 1/8. All products and sums are exact in FP64.
    x, up = unpack("<256f", data[:TILE]), unpack("<256f", data[TILE:])
    values = [
        sum(x[i * 16 + k] * up[k * 16 + j] for k in range(16))
        for i in range(16)
        for j in range(16)
    ]
    return pack("<256f", *values)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument(
        "--runner", type=Path, default=ROOT / "build/bin/wse-native-matmul"
    )
    parser.add_argument("--output", type=Path, default=ROOT / "build/native-matmul")
    args = parser.parse_args()
    folder = args.output
    folder.mkdir(parents=True, exist_ok=True)
    code, data, result = (
        folder / name for name in ("code.bin", "inputs.bin", "result.bin")
    )
    result.unlink(missing_ok=True)
    operands = inputs()
    expected = reference(operands)
    code.write_bytes(program())
    data.write_bytes(operands.ljust(OUTPUT + TILE - X, b"\xa5"))
    (folder / "expected.bin").write_bytes(expected)
    run(
        [args.runner, code, data, result],
        env=dict(environ, GFSIM_CORE_BOOT="baremetal", GFSIM_CORE_PMU_REPORT="0"),
        check=True,
        timeout=60,
    )
    actual = result.read_bytes()
    if len(actual) != TILE:
        raise SystemExit(f"Expected a {TILE} B result, got {len(actual)} B")
    wrong = [i for i in range(TILE) if expected[i] != actual[i]]
    if wrong:
        mismatches = len({i // 4 for i in wrong})
        first = wrong[0]
        row, col = divmod(first // 4, 16)
        (got,) = unpack_from("<f", actual, first & ~3)
        (want,) = unpack_from("<f", expected, first & ~3)
        raise SystemExit(
            f"FAIL {mismatches}/256 FP32 outputs, first differing byte at {OUTPUT+first:#x}, "
            f"product[{row},{col}] got {got}, expected {want}"
        )
    print("PASS all 256 FP32 outputs match X @ W_up")


if __name__ == "__main__":
    main()
