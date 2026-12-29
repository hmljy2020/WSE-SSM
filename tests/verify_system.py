"""Check two-node round trips with serial and parallel functional cores."""

from os import environ
from pathlib import Path
from struct import pack_into
from subprocess import run

ROOT = Path(__file__).resolve().parents[1]
BUILD = Path(environ.get("WSE_BUILD", ROOT / "build"))
SRC, DST, REPLY = 0x20000, 0x207FC, 0x21000
SIZE = REPLY - SRC + 8
NOC_HZ = 2_000_000_000
# Core and NoC periods in ticks. At 1.65 and 2 GHz the timebase is 66 GHz.
PERIODS = {2_000_000_000: (1, 1), 1_650_000_000: (40, 33)}


def golden(length):
    # Reconstruct both data segments, including every untouched guard byte.
    sender = bytearray((37 * i + 13) % 256 for i in range(SIZE))
    receiver = bytearray(b"\xa5" * SIZE)
    value = 35 + 7
    pack_into("<I", sender, 0, value)
    receiver[DST - SRC : DST - SRC + length] = sender[:length]
    pack_into("<I", receiver, REPLY - SRC, value + 57)
    pack_into("<II", sender, REPLY - SRC, value + 57, 3)  # WaitAny returns SPR 3.
    return sender, receiver


def check_log(path, length, core_period, noc_period, core_phase, noc_phase):
    lines = path.read_text().splitlines()
    summary = dict(item.split("=", 1) for item in lines[-1].split())
    tick = int(summary["ticks"])
    steps = tuple(map(int, summary["steps"].split(",")))
    if tick <= 0 or (
        (tick - core_phase) % core_period and (tick - noc_phase) % noc_period
    ):
        raise AssertionError(f"{path}: simulation ended off a clock edge at {tick}")

    for line in lines:
        if line[:1].isdigit() and (int(line.split()[0]) - noc_phase) % noc_period:
            raise AssertionError(f"NoC event off clock edge: {line}")
    # The final timestamp is inclusive.
    expected = {
        "tiles": 2,
        "payload_bytes": length + 4,
        "core_cycles": (tick - core_phase) // core_period + 1,
        "noc_cycles": (tick - noc_phase) // noc_period + 1,
    }
    for key, value in expected.items():
        if int(summary[key]) != value:
            raise AssertionError(f"{path}: {key}={summary[key]}, expected {value}")
    if len(steps) != 2 or not all(0 < n <= expected["core_cycles"] for n in steps):
        raise AssertionError(f"{path}: invalid per-core step counts {steps}")

    events = [line for line in lines if line[:1].isdigit()]
    return tick, steps, events


def simulate(length, core_hz, jobs):
    phases = (13, 7) if length == 65 and core_hz != NOC_HZ else (0, 0)
    workload = ROOT / "workloads" / f"roundtrip-{length}"
    folder = (
        BUILD / "verify_system" / workload.name / f"core-{core_hz}" / f"jobs-{jobs}"
    )
    folder.mkdir(parents=True, exist_ok=True)
    dumps = [folder / f"ram{i}.bin" for i in range(2)]
    for path in dumps:
        path.unlink(missing_ok=True)
    with (folder / "events.log").open("w") as log:
        run(
            [
                BUILD / "bin" / "wse-ssm",
                "--jobs",
                str(jobs),
                "--core-hz",
                str(core_hz),
                "--noc-hz",
                str(NOC_HZ),
                "--core-phase",
                str(phases[0]),
                "--noc-phase",
                str(phases[1]),
                workload / "core0.elf",
                workload / "core1.elf",
                hex(SRC),
                str(SIZE),
                folder / "ram",
            ],
            env=dict(environ, GFRUN_CORE_PMU_REPORT="0"),
            stdout=log,
            check=True,
            timeout=180,
        )

    for node, expected in enumerate(golden(length)):
        path = dumps[node]
        actual = path.read_bytes()
        if len(actual) != SIZE:
            raise AssertionError(f"{path}: got {len(actual)} bytes, expected {SIZE}")
        if actual != expected:
            i = next(i for i, byte in enumerate(actual) if byte != expected[i])
            raise AssertionError(
                f"{path} at {SRC + i:#x}: got {actual[i]:#04x}, expected {expected[i]:#04x}"
            )
    return check_log(folder / "events.log", length, *PERIODS[core_hz], *phases)


def main():
    for length in (65, 1024):
        for core_hz in PERIODS:
            serial = simulate(length, core_hz, 1)
            parallel = simulate(length, core_hz, 2)
            if serial != parallel:
                raise AssertionError(
                    f"{length} B at {core_hz} Hz: serial and parallel events or cycles differ"
                )
            print(
                f"PASS {length} B, core {core_hz} Hz, NoC 2 GHz, jobs 1/2, ticks={serial[0]}"
            )


if __name__ == "__main__":
    main()
