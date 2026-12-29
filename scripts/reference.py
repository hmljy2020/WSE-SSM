"""Independent numerical references and full SRAM image comparisons."""

from csv import writer
from struct import iter_unpack, pack, unpack_from

from asm.blockisa import SRC

DST = 0x207FC
TILE = 1024
INBOX = 3 * TILE
HISTORY = 4 * TILE


def compare(node, actual, expected):
    if len(actual) != len(expected):
        raise AssertionError(f"core {node}: truncated SRAM dump")
    if actual != expected:
        offset = next(i for i, value in enumerate(actual) if value != expected[i])
        raise AssertionError(
            f"core {node} at {SRC + offset:#x}: got {actual[offset]:#04x}, "
            f"expected {expected[offset]:#04x}"
        )


def roundtrip(data, received, length):
    a, b = map(bytearray, data)
    a[:4] = pack("<I", 42)
    b[DST - SRC : DST - SRC + length] = a[:length]
    b[-8:-4] = pack("<I", 99)
    a[-8:] = pack("<II", 99, 3)
    compare(0, received[0], a)
    compare(1, received[1], b)
    print(f"PASS {length} B round trip, 35 + 7 + 57 = 99, WaitAny = 3", flush=True)


def exchange(data, received):
    count = len(received)
    for i, ram in enumerate(received):
        expected = bytearray(data[i])
        expected[32:64] = pack("<8I", 1, 2, 3, 4, 1, 2, 3, 4)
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


def ring(data, received, stride):
    count = len(received)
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


def ffn(data, received, rows, cols, result):
    count = rows * cols
    width = 16 * count
    rounds = rows + cols - 2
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


def kv(data, received, result):
    count = len(received)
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
