"""Run the saved BlockISA workloads and compare every byte of the SRAM dumps."""

from argparse import ArgumentParser
from csv import writer
from os import environ
from pathlib import Path
from struct import iter_unpack, pack, unpack_from
from subprocess import run
from time import perf_counter

from metrics import check_metrics

ROOT = Path(__file__).resolve().parents[1]
OUT = Path(environ.get("WSE_BUILD", ROOT / "build"))
SRC = 0x20000
DST = 0x207FC
TILE = 1024
INBOX = 3 * TILE
HISTORY = 4 * TILE


def initial_data(path):
    """Read the example's SRAM data from its ELF64 PT_LOAD segment."""
    image = path.read_bytes()
    (phoff,) = unpack_from("<Q", image, 32)
    stride, count = unpack_from("<HH", image, 54)
    for i in range(count):
        kind, _, offset, addr, _, size = unpack_from("<II4Q", image, phoff + i * stride)
        if kind == 1 and addr == SRC:
            return image[offset : offset + size]
    raise ValueError(f"No data segment at {SRC:#x} in {path}")


def host_command(args, four_pe, jobs):
    executable = "wse-ssm-5x8" if args.mesh_5x8 else "wse-ssm"
    if args.split:
        executable = "wse-split-" + ("5x8" if args.mesh_5x8 else "3x3")
    options = ["--four-pe"] if four_pe else []
    if jobs is not None:
        options += ["--jobs", str(jobs)]
    if args.timing:
        executable += "-timing"
        options += [
            "--native" if args.native else "--service",
            "--latency",
            str(args.latency),
        ]
    if args.native:
        return [OUT / "native/bin" / executable, *options]
    return [OUT / "bin" / executable, *options]


def run_host(args, paths, folder, size, four_pe, jobs):
    count = len(paths)
    env = environ.copy()
    env.setdefault("GFRUN_CORE_PMU_REPORT", "0")
    if args.timing:
        env.update(
            GFSIM_CORE_PMU_DIR=str(folder),
            GFSIM_CORE_PMU_REPORT="1",
            GFSIM_CORE_CHECK_QUEUES="1",
            GFSIM_CORE_CHECK_PHASE="1",
            GFSIM_CORE_CHECK_PHASE_STRICT="1",
        )
        for i in range(count):
            (folder / f"core_{i}_pmu.log").unlink(missing_ok=True)
    folder.mkdir(parents=True, exist_ok=True)
    for name in ("summary.json", "host.json", "swimlanes.json", "swimlanes.html"):
        (folder / name).unlink(missing_ok=True)
    dumps = [folder / f"ram{i}.bin" for i in range(count)]
    for path in dumps:
        path.unlink(missing_ok=True)
    with (folder / "events.log").open("w") as events:
        start = perf_counter()
        run(
            [
                *host_command(args, four_pe, jobs),
                *(["--mesh-first"] if args.split and folder.name == "serial" else []),
                "--trace",
                folder / "noc.log",
                *paths,
                str(SRC),
                str(size),
                folder / "ram",
            ],
            env=env,
            check=True,
            timeout=7200 if args.timing and four_pe else 1800 if args.timing else 180,
            stdout=events,
        )
        elapsed = perf_counter() - start
    print(f"{folder.name} simulator wall time: {elapsed:.2f} s", flush=True)
    return [path.read_bytes() for path in dumps], elapsed


def simulate(
    args, case, count, tiles, ops, payload=None, *, four_pe=False, shared_image=False
):
    paths = sorted(
        (ROOT / "workloads" / ("timing" if args.timing else "") / case).glob(
            "core*.elf"
        )
    )
    if args.native:
        from asm import exchange, ffn, kv, ring, roundtrip
        from asm.native import Collective, Large, Native

        if case.startswith("roundtrip-"):
            images = roundtrip.images(int(case.split("-")[1]), Native)
        elif case.startswith("exchange-") or case == "warm-inbox":
            images = exchange.images(count, Collective, warm=case == "warm-inbox")
        elif case.startswith("kv-"):
            images = kv.images(count, Large if args.large else Collective)
        elif case.startswith("ffn-"):
            images = ffn.images(*((5, 8) if count == 40 else (3, 3)), Native)
        elif case.startswith("ring-"):
            images = ring.images(count, 19 if count == 40 else 4, Native)
        else:
            raise ValueError(case)
        directory = args.output / case / "elf"
        directory.mkdir(parents=True, exist_ok=True)
        paths = []
        for i, image in enumerate(images):
            path = directory / f"core{i:02}.elf"
            path.write_bytes(image)
            paths.append(path)
    if shared_image:
        (image,) = paths
        paths = [image] * count
    if len(paths) != count:
        raise ValueError(f"{case} requires {count} ELF files, found {len(paths)}")
    data = [initial_data(path) for path in paths]

    def execute(folder, jobs):
        dumps, elapsed = run_host(args, paths, folder, len(data[0]), four_pe, jobs)
        stats = check_metrics(
            folder,
            count,
            args.latency,
            tiles,
            payload or tiles * TILE,
            ops,
            four_pe,
            jobs,
            elapsed,
        )
        if args.split:
            from swimlanes import render

            render(folder, stats)
            expected = 39 if args.large else tiles
            if stats["descriptors"] != expected:
                raise AssertionError(
                    f"expected {expected} DMA completions, got {stats['descriptors']}"
                )
            if stats["arrivals"] != expected:
                raise AssertionError(
                    f"expected {expected} Arrivals, got {stats['arrivals']}"
                )
        return dumps, stats, elapsed

    folder = args.output / case
    received, stats, elapsed = execute(folder, args.jobs)
    if args.check_serial:
        serial = folder / "serial"
        reference, counters, baseline = execute(serial, 1)
        for i in range(count):
            compare(i, received[i], reference[i])
        if (
            stats != counters
            or (folder / "noc.log").read_bytes() != (serial / "noc.log").read_bytes()
        ):
            raise AssertionError(f"{case}: counters or NoC events differ from serial")
        print(
            f"PASS {case} matches serial, speedup {baseline / elapsed:.2f}x", flush=True
        )
    return data, received


def compare(node, actual, expected):
    if len(actual) != len(expected):
        raise AssertionError(f"core {node}: truncated SRAM dump")
    if actual != expected:
        offset = next(i for i, value in enumerate(actual) if value != expected[i])
        raise AssertionError(
            f"core {node} at {SRC + offset:#x}: got {actual[offset]:#04x}, "
            f"expected {expected[offset]:#04x}"
        )


def tile_reference(data):
    a = list(unpack_from("<1024f", data))
    b = list(unpack_from("<1024f", data, 4096))
    before = a[:256]
    a[0] = b[0] = 8
    total = [x + y for x, y in zip(a, b, strict=True)]
    product = multiply(a, b, n=8)
    small = multiply(a, b, m=2, k=2, n=2)
    result = fp32(a + b + total + before + a[:256] + product + small + [8], scale=1)
    return result + data[len(result) :]  # The trailing guard stays untouched.


def check_regressions(args):
    data, received = simulate(
        args, "regression-tiles", 2, 0, (2, 1, 13), shared_image=True
    )
    expected = tile_reference(data[0])
    for node, actual in enumerate(received):
        compare(node, actual, expected)
    print("PASS scalar store visibility, 8x128 TADD and 16x8 and 2x2 N8 products")

    image = ROOT / "workloads/regression-failure/core0.elf"
    for jobs in [args.jobs, 1] if args.check_serial else [args.jobs]:
        result = run(
            [*host_command(args, True, jobs), image, image],
            env=dict(environ, GFRUN_CORE_PMU_REPORT="0", GFSIM_CORE_PMU_REPORT="0"),
            capture_output=True,
            text=True,
            timeout=60,
        )
        if result.returncode != 1 or "finisher" not in result.stderr.lower():
            raise AssertionError(
                f"expected finisher failure, got exit {result.returncode}\n"
                f"{result.stdout}{result.stderr}"
            )
    print("PASS PE0 failure reported")

    _, received = simulate(
        args, "regression-pe", 2, 0, (0, 0, 0), four_pe=True, shared_image=True
    )
    # Known input words are independent of the RW offset in the ELF header.
    words = pack("<4I", 10 + 1, 20 + 410, 30 + 410, 40 + 410)
    for node, actual in enumerate(received):
        compare(node, actual, words)
    print("PASS multi-page ELF and staggered four-PE completion")


def check_roundtrip(args, length):
    data, received = simulate(args, f"roundtrip-{length}", 2, 2, (0, 0, 0), length + 4)
    a, b = map(bytearray, data)
    a[:4] = pack("<I", 42)
    b[DST - SRC : DST - SRC + length] = a[:length]
    b[-8:-4] = pack("<I", 99)
    a[-8:] = pack("<II", 99, 3)
    compare(0, received[0], a)
    compare(1, received[1], b)
    print(f"PASS {length} B round trip, 35 + 7 + 57 = 99, WaitAny = 3", flush=True)


def check_exchange(args):
    count = 2 if args.warm_inbox else args.exchange
    args.mesh_5x8 = count == 40
    data, received = simulate(
        args,
        "warm-inbox" if args.warm_inbox else f"exchange-{count}",
        count,
        4 * count,
        (0, 0, 24 if args.warm_inbox else 16),
        four_pe=True,
    )
    for i, ram in enumerate(received):
        expected = bytearray(data[i])
        expected[32:64] = pack("<8I", 1, 2, 3, 4, 1, 2, 3, 4)
        if not args.timing:
            expected[64:72] = pack("<II", 1, 1)
        expected[8192:12288] = data[i][4096:8192]
        expected[12288:20480] = data[i - 1][4096:8192] * 2
        compare(i, ram, expected)
    print(f"PASS {count} nodes, four PE copies and exchange of {4*count} panels")


def matrix_product(data):
    # Both inputs are multiples of 1/8. Compute the reference in units of 1/64
    # with integer arithmetic, including all partial sums.
    return multiply(unpack_matrix(data, 1), unpack_matrix(data, 2))


def fp32(values, scale=64):
    return pack(f"<{len(values)}f", *(value / scale for value in values))


def check_ring(args, count, stride):
    rounds = count - 1
    data, received = simulate(
        args, f"ring-{count}", count, count * rounds, (1, rounds, 3 * count)
    )
    products = [matrix_product(image) for image in data]
    lanes = range(16 * 16)
    total = [sum(product[j] for product in products) for j in lanes]
    for i, actual in enumerate(received):
        # Each partial sum covers this node and the preceding nodes on the ring.
        # The final inbox excludes this node's own contribution.
        expected = bytearray(data[i][:INBOX])
        expected += fp32([total[j] - products[i][j] for j in lanes])
        partial = [0] * len(lanes)
        for hop in range(count):
            incoming = products[(i - hop * stride) % count]
            partial = [partial[j] + incoming[j] for j in lanes]
            expected += fp32(partial)
        expected += b"\xa5" * TILE
        compare(i, actual, expected)
        final = HISTORY + (count - 1) * TILE
        if actual[final : final + TILE] != fp32(total):
            raise AssertionError(f"core {i} did not reduce all products")
    print(
        f"PASS {count} cores, {count-1} rounds, {count*count*len(lanes)} FP32 results, "
        f"all cores hold the sum of all {count} matrix products",
        flush=True,
    )


def unpack_matrix(image, offset, size=256):
    values = unpack_from(f"<{size}f", image, offset * TILE)
    return [int(x * 8) for x in values]


def multiply(a, b, k=16, n=16, m=16):
    return [
        sum(a[row * k + p] * b[p * n + col] for p in range(k))
        for row in range(m)
        for col in range(n)
    ]


def check_ffn(args, rows, cols):
    count = rows * cols
    width = 16 * count
    rounds = rows + cols - 2
    case = f"ffn-{count}"
    result = args.output / case / "output.csv"
    result.unlink(missing_ok=True)
    # Two GEMMs, ReLU, and 4 loads + 3 stores before the reduction.
    # Each round adds one TADD and another 2 loads + 1 store.
    ops = (2, 1 + rounds, 7 + 3 * rounds)
    data, received = simulate(args, case, count, count * rounds, ops)
    x = unpack_matrix(data[0], 1)
    up = [unpack_matrix(image, 2) for image in data]
    down = [unpack_matrix(image, 3) for image in data]
    if any(unpack_matrix(image, 1) != x for image in data):
        raise AssertionError("different inputs across FFN shards")

    # Join columns of W_up and rows of W_down. This dense reference never
    # follows the Mesh or its reduction order. Inputs are in units of 1/8.
    w_up = [
        v for row in range(16) for part in up for v in part[row * 16 : row * 16 + 16]
    ]
    w_down = [v for part in down for v in part]
    raw = multiply(x, w_up, n=width)
    hidden = [max(v, 0) for v in raw]
    output = multiply(hidden, w_down, k=width)

    def shard(matrix, i):
        return [v for j, v in enumerate(matrix) if j // 16 % count == i]

    partials = [multiply(shard(hidden, i), down[i]) for i in range(count)]

    def total(indices):
        return [sum(partials[i][j] for i in indices) for j in range(16 * 16)]

    for i, actual in enumerate(received):
        row, col = divmod(i, cols)
        # Each sum covers a contiguous group of shards, ending here.
        # Row rounds add one previous column, column rounds a full row.
        line = [row * cols + (col - hop) % cols for hop in range(cols)]
        grid = [
            (row - hop) % rows * cols + x for hop in range(rows) for x in range(cols)
        ]
        sums = [partials[i]]
        inboxes = []
        for members, stride in ((line, 1), (grid, cols)):
            for end in range(2 * stride, len(members) + 1, stride):
                sums.append(total(members[:end]))
                inboxes.append(total(members[stride:end]))
        if sums[-1] != output:
            raise AssertionError("inconsistent dense and sharded FFN references")
        expected = bytearray(data[i][: 4 * TILE])
        expected += fp32(shard(raw, i))
        expected += fp32(shard(hidden, i))
        for values in sums + inboxes:
            expected += fp32(values, 512)
        expected += b"\xa5" * TILE
        compare(i, actual, expected)
    # Publish a real SRAM tile only after all replicas passed the comparison.
    start = (6 + rounds) * TILE
    with result.open("w", newline="") as out:
        writer(out, lineterminator="\n").writerows(
            iter_unpack("<16f", received[0][start : start + TILE])
        )
    print(
        f"PASS {count}-core FP32 FFN, 16 tokens, 16 -> {width} -> 16, "
        f"ReLU, {rounds} rounds, all outputs match dense reference",
        flush=True,
    )


def check_kv(args):
    case = "kv-40"
    count = 40
    result = args.output / case / "output.csv"
    result.unlink(missing_ok=True)

    def ops(i):
        children = min(2, max(0, count - 2 * i - 1))
        # Each PE loads X and W, computes one matmul and stores the product.
        # A parent also loads its partial and each child, then stores the sum.
        extra = children + 2 if children else 0
        return 4, 4 * children, 4 * (3 + extra)

    data, received = simulate(args, case, count, 16 * (count - 1), ops, four_pe=True)
    partials = []
    for image in data:
        x = unpack_matrix(image, 4, 8 * 128)
        panels = []
        for pe in range(4):
            weights = unpack_matrix(image, 8 + 64 * pe, 128 * 128)
            panels.extend(multiply(x, weights, m=8, k=128, n=128))
        partials.append(panels)

    # Check the root against the sum of all K shards independent of the tree.
    total = fp32(list(map(sum, zip(*partials, strict=True))))
    partial, left, right, output = (offset * TILE for offset in (264, 280, 296, 312))
    actual = received[0][output : output + len(total)]
    if actual != total:
        wrong = sum(
            actual[i : i + 4] != total[i : i + 4] for i in range(0, len(total), 4)
        )
        raise AssertionError(f"KV projection at root: {wrong}/4096 FP32 outputs differ")
    subtrees = {}
    for i in reversed(range(count)):
        expected = bytearray(data[i])
        expected[32:64] = pack("<8I", 1, 2, 3, 4, 1, 2, 3, 4)
        expected[64:72] = pack("<II", int(2 * i + 1 < count), int(i > 0))
        expected[partial:left] = fp32(partials[i])
        terms = [partials[i]]
        for child, start in ((2 * i + 1, left), (2 * i + 2, right)):
            if child < count:
                terms.append(subtrees[child])
                expected[start : start + len(total)] = fp32(subtrees[child])
        subtrees[i] = list(map(sum, zip(*terms, strict=True)))
        if len(terms) > 1:
            expected[output : output + len(total)] = fp32(subtrees[i])
        compare(i, received[i], expected)

    # Read the actual four consecutive [8,128] SRAM panels as [8,512].
    with result.open("w", newline="") as out:
        csv = writer(out, lineterminator="\n")
        for row in range(8):
            csv.writerow(
                value
                for pe in range(4)
                for value in unpack_from(
                    "<128f", received[0], output + (pe * 8 + row) * 512
                )
            )
    print(
        "PASS 40 cores x 4 PEs, FP32 KV projection [8,5120] x [5120,512], "
        "all partials, inboxes and 4096 outputs match",
        flush=True,
    )


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument(
        "-j", "--jobs", type=int, help="host threads for core simulation (1 for serial)"
    )
    parser.add_argument(
        "--check-serial",
        action="store_true",
        help="rerun serially and compare SRAM, events and counters",
    )
    parser.add_argument("--mesh-5x8", action="store_true", help="use the 40-core mesh")
    workload = parser.add_mutually_exclusive_group()
    workload.add_argument(
        "--warm-inbox",
        action="store_true",
        help="probe timing reads of a previously loaded inbox",
    )
    workload.add_argument("--exchange", type=int, choices=(2, 9, 40))
    workload.add_argument(
        "--roundtrip", action="store_true", help="run just the two round trips"
    )
    workload.add_argument(
        "--regression", action="store_true", help="run two-node Tile and PE checks"
    )
    workload.add_argument("--ffn", action="store_true", help="run just the FFN")
    workload.add_argument(
        "--kv", action="store_true", help="run the 5x8 four-PE KV projection"
    )
    parser.add_argument(
        "--timing", action="store_true", help="run gfsim_core with PMU checks"
    )
    parser.add_argument(
        "--latency", type=int, help="H/V latency in cycles for --timing (default 2)"
    )
    parser.add_argument(
        "--split", action="store_true", help="use single-clock DUTs and host CDC"
    )
    parser.add_argument(
        "--native",
        action="store_true",
        help="experimental external instructions on split gfsim",
    )
    parser.add_argument(
        "--large",
        action="store_true",
        help="one native descriptor per KV reduction edge",
    )
    args = parser.parse_args()
    if args.large and not (args.native and args.kv):
        parser.error("--large requires --native --kv")
    if args.native:
        args.split = args.timing = True
    if args.jobs is not None and args.jobs < 1:
        parser.error("--jobs requires a positive thread count")
    if args.latency is not None:
        if not args.timing or args.latency < 1:
            parser.error("--latency requires --timing and a positive cycle count")
    elif args.timing:
        args.latency = 2
    args.output = OUT / f"timing-{args.latency}" if args.timing else OUT
    if args.split:
        args.output = (
            OUT
            / "split"
            / ("timing-" + str(args.latency) if args.timing else "functional")
        )
    if args.native:
        args.output = (
            OUT
            / "native"
            / ("large" if args.large else "single")
            / f"timing-{args.latency}"
        )
    if args.warm_inbox and not args.timing:
        parser.error("--warm-inbox requires --timing")
    if args.exchange or args.warm_inbox:
        check_exchange(args)
        raise SystemExit(0)
    if args.roundtrip:
        check_roundtrip(args, 65)
        check_roundtrip(args, 1024)
        raise SystemExit(0)
    if args.regression:
        if args.timing:
            parser.error(
                "historical per-PE finisher probes use the functional MMIO protocol"
            )
        check_regressions(args)
        raise SystemExit(0)
    if args.kv:
        args.mesh_5x8 = True
        check_kv(args)
        raise SystemExit(0)
    if not args.ffn:
        if args.mesh_5x8:
            check_ring(args, 40, 19)
        else:
            check_roundtrip(args, 65)
            check_roundtrip(args, 1024)
            check_ring(args, 9, 4)
    rows, cols = (5, 8) if args.mesh_5x8 else (3, 3)
    check_ffn(args, rows, cols)
