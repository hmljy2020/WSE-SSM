"""Cross-check the mesh event log with each SSM timing core's PMU."""

from json import dumps


def fields(line):
    return {
        key: int(value) for key, value in (item.split("=") for item in line.split())
    }


def pmu(path):
    counts = {}
    for line in path.read_text().splitlines():
        key, _, value = line.partition(":")
        key = key.strip(" .|-")
        if value.strip().isdigit():
            counts[key] = int(value)
        elif key.endswith(" CUBE ExecCycles/TileOp"):
            counts[key] = float(value)
    return counts


def check_metrics(folder, count, latency, tiles, payload, ops, four_pe=False):
    cores = []
    threads = [[] for _ in range(count)]
    summary = {}
    for line in (folder / "events.log").read_text().splitlines():
        if line.startswith("ticks="):
            summary = fields(line.partition(" steps=")[0])
        elif line.startswith("core="):
            cores.append(fields(line))
        elif line.startswith("node="):
            thread = fields(line)
            threads[thread.pop("node")].append(thread)
    if (summary["tiles"], summary["payload_bytes"]) != (tiles, payload):
        raise AssertionError(f"unexpected NoC traffic in {folder}")
    if latency is None:
        return summary
    if len(cores) != count:
        raise AssertionError("missing core statistics")

    for i, core in enumerate(cores):
        counters = pmu(folder / f"core_{i}_pmu.log")
        if (
            core["core"] != i
            or counters["wrapper_accepted"] != core["reads"] + core["writes"]
            or counters["wrapper_retired"] != core["replies"]
            or counters["wrapper_outstanding"]
            or counters["wrapper_faults"]
        ):
            raise AssertionError(f"core {i}: H/V requests did not drain cleanly")
        measured = []
        for unit in ("Cube", "Vector", "TLSU"):
            value = counters[f"{unit} Execute Tileop Counter"]
            core[unit.lower()] = value
            measured.append(value)
        expected = ops(i) if callable(ops) else ops
        if tuple(measured) != expected:
            raise AssertionError(
                f"core {i}: measured {measured}, expected {expected} tile ops"
            )
        if four_pe:
            if sorted(t["pe"] for t in threads[i]) != list(range(4)) or any(
                sum(t[key] for t in threads[i]) != core[key]
                for key in ("insts", "blocks")
            ):
                raise AssertionError(f"core {i}: missing thread retirement")
            core["threads"] = threads[i]
            if not expected[0]:
                continue  # A scalar-only SPMD program has no Cube work.
            # Scheduling is dynamic. Check that all four physical Cubes ran
            # and overlapped, using the union and sum of their busy cycles.
            cycles = [counters[f"PE{p} CUBE ExecCycles/TileOp"] for p in range(4)]
            active = counters["Cube Active Wall Cycles (union)"]
            busy = counters["Cube Busy Resource-Cycles (PE-summed)"]
            if (
                not all(value > 0 for value in cycles)
                or not 0 < active < busy <= 4 * active
            ):
                raise AssertionError(f"core {i}: missing parallel Cube execution")
            core["cube_cycles_per_op"] = cycles
            core["cube_active_cycles"] = active
            core["cube_busy_pe_cycles"] = busy
    summary.update(latency=latency, cores=cores)
    (folder / "summary.json").write_text(dumps(summary, indent=2) + "\n")
    print(
        f"{folder.name} @ {latency} cycles H/V latency: {summary['ticks']} cycles, "
        f"{tiles} tiles, {payload} B, {sum(c['insts'] for c in cores)} retired instructions",
        flush=True,
    )
    return summary
