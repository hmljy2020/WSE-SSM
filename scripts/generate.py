"""Generate or check the bare-metal ELF files kept in workloads/."""

from argparse import ArgumentParser
from pathlib import Path

from asm.control import Mmio, Service
from asm import exchange, ffn, kv, regression, ring, roundtrip

WORKLOADS = Path(__file__).resolve().parents[1] / "workloads"


def suite(backend):
    for count in (2, 9, 40):
        yield f"exchange-{count}", exchange.images(count, backend)
    for length in (65, 1024):
        yield f"roundtrip-{length}", roundtrip.images(length, backend)
    for count, stride in ((9, 4), (40, 19)):
        yield f"ring-{count}", ring.images(count, stride, backend)
    for rows, cols in ((3, 3), (5, 8)):
        yield f"ffn-{rows * cols}", ffn.images(rows, cols, backend)
    yield "kv-40", kv.images(backend=backend)


def cases():
    yield from suite(Mmio)
    yield from regression.cases()
    yield "timing/warm-inbox", exchange.images(2, Service, warm=True)
    for name, images in suite(Service):
        yield "timing/" + name, images


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="compare without writing")
    parser.add_argument("--output", type=Path, default=WORKLOADS, help="workload root")
    args = parser.parse_args()
    for name, images in cases():
        directory = args.output / name
        width = len(str(len(images) - 1))
        files = {
            directory / f"core{i:0{width}d}.elf": image
            for i, image in enumerate(images)
        }
        if args.check:
            if set(directory.glob("*.elf")) != set(files):
                raise SystemExit(f"Unexpected or missing ELF files in {directory}")
            for path, image in files.items():
                if path.read_bytes() != image:
                    raise SystemExit(f"ELF differs from generated image: {path}")
        else:
            directory.mkdir(parents=True, exist_ok=True)
            for path, image in files.items():
                path.write_bytes(image)
        print(
            f"{'Checked' if args.check else 'Wrote'} {len(files)} ELFs in {directory}"
        )


if __name__ == "__main__":
    main()
