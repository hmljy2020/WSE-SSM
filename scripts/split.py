"""Build the single-clock pyCircuit models and their host bindings."""

from pathlib import Path
import argparse
import subprocess
import sys
import re

from topology import connections, reduce_bsp

ROOT = Path(__file__).resolve().parents[1]


def topology(rows, cols, bsp):
    nodes = range(rows * cols)
    name = "BspDUT" if bsp else "MeshDUT"
    types = ("BspRequest", "ac.u8") if bsp else ("Port", "Result")
    s = [
        "import pycircuit as ac",
        (
            "from wse.bsp import BspRequest, BspSync, combine"
            if bsp
            else "from wse.router import Link\nfrom wse.network import Port, Result, Endpoint"
        ),
    ]
    s += ["@ac.module", f"def {name}("]
    s.extend(f"    p{i}: {types[0]}," for i in nodes)
    if bsp:
        s += [") -> ac.u8:"]

        tree = reduce_bsp([f"p{i}" for i in nodes])
        s += [f"    return BspSync({tree})"]
    else:
        s += [") -> tuple[" + ", ".join(["Result"] * len(nodes)) + "]:"]
        edges = {}
        calls = []
        for i, x, y, ports in connections(rows, cols):
            edges.update(dict.fromkeys(ports))
            calls.append(f"    r{i} = Endpoint(p{i}, {x}, {y}, {', '.join(ports)})")
        s += [f"    {e} = Link()" for e in edges] + calls
        s += ["    return " + ", ".join(f"r{i}" for i in nodes)]
    return "\n".join(s) + "\n"


def insert_at(source, marker, replacement):
    if source.count(marker) != 1:
        raise ValueError(f"expected a unique pyCircuit binding point {marker!r}")
    return source.replace(marker, replacement)


def bind(cpp, name):
    # The emitter assumes a single top per executable. Isolate generated
    # symbols in separate translation units, retaining shared packet types.
    sources = sorted((cpp / "sources/wse").glob("*.cpp"))
    if len(sources) > 1:
        primary = cpp / f"sources/wse/{name}.cpp"
        primary.write_text("\n".join(path.read_text() for path in sources))
    for path in [
        cpp / "pycircuit_support.hpp",
        cpp / "pycircuit_system.hpp",
        cpp / f"sources/wse/{name}.hpp",
        cpp / f"sources/wse/{name}.cpp",
    ]:
        s = path.read_text()
        s = re.sub(r"\bpyc_(gfir_module_\d+|root|dut|behavior)\b", rf"{name}_\1", s)
        if name == "node":
            if path.name == "pycircuit_support.hpp":
                # Bind the single 100 MiB array by shape. Instance names are
                # compiler-generated and change when the hierarchy moves.
                banks = re.findall(
                    r"SyncMemory<gfsim::Bits<8192>, 17, 102400, 1> (\w+);", s
                )
                if len(banks) != 1:
                    raise ValueError(f"expected one Node SRAM, found {banks}")
                bank = banks[0]
                marker = "class SyncMemory {"
                s = insert_at(
                    s,
                    marker,
                    marker
                    + "\npublic:\n  auto &pv_rows() { return current_.memory; }\nprivate:",
                )
            if path.name == "node.hpp":
                marker = "  void Work() override;"
                s = insert_at(
                    s,
                    marker,
                    marker
                    + f"\n  auto &pv_rows() {{ return pyc_body.{bank}.pv_rows(); }}",
                )
            if path.name == "pycircuit_system.hpp":
                marker = "  void drive("
                s = insert_at(
                    s,
                    marker,
                    "  auto &pv_rows() { return root_->pv_rows(); }\n" + marker,
                )
        path.write_text(s)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("build", type=Path)
    p.add_argument("target", choices=["node", "mesh", "barrier"])
    p.add_argument("shape", nargs="?", default="3x3")
    args = p.parse_args()
    name = args.target
    rows, cols = map(int, args.shape.split("x"))
    build = args.build.resolve()
    out = build / "split" / (name if name == "node" else f"{name}-{args.shape}")
    out.mkdir(parents=True, exist_ok=True)
    tool = build / "sdk/bin/pycircuit"
    units = []

    def unit(src):
        key = src.stem
        includes = [v for u in units for v in ("-I", u)]
        subprocess.run(
            [
                tool,
                "compile",
                "-c",
                src,
                "--source-root",
                src.parent,
                "--package-prefix",
                "wse",
                *includes,
                "-o",
                out / key,
                "--replace",
            ],
            check=True,
        )
        units.append(out / key)

    for key in {
        "node": [
            "isa",
            "router",
            "ssa",
            "sha",
            "bsp",
            "command",
            "dma",
            "cu",
            "ni",
            "bank",
            "node",
        ],
        "mesh": ["router", "network"],
        "barrier": ["bsp"],
    }[name]:
        unit(ROOT / f"model/wse/{key}.py")
    if name != "node":
        src = out / f"{name}.py"
        src.write_text(topology(rows, cols, name == "barrier"))
        unit(src)
        ins = ", ".join(f"&v.p{i}" for i in range(rows * cols))
        code = f"""#pragma once
#include "pycircuit_system.hpp"
#include <array>
constexpr unsigned Columns={cols}, Capacity={cols*rows};
static auto pins({name}_dut::Inputs &v) {{ return std::array{{{ins}}}; }}
"""
        if name == "mesh":
            outputs = ", ".join(f"&v.result_{i}" for i in range(rows * cols))
            code += f"static auto pins(const mesh_dut::Outputs &v) {{ return std::array{{{outputs}}}; }}\n"
        (out / "ports.hpp").write_text(code)
    top = {"node": "NodeDUT", "mesh": "MeshDUT", "barrier": "BspDUT"}[name]
    subprocess.run(
        [
            tool,
            "link",
            *units,
            "--top",
            f"wse.{name}.{top}",
            "--target",
            "gfir",
            "-o",
            out / "gfir",
            "--replace",
        ],
        check=True,
    )
    with (out / "cpp.json").open("w") as stream:
        subprocess.run(
            [
                str(tool) + "-emit",
                out / "gfir/design.gfir.mlir",
                "--input-stage",
                "gfir",
                "--target",
                "cpp",
            ],
            stdout=stream,
            check=True,
        )
    subprocess.run(
        [
            sys.executable,
            ROOT
            / "external/pyCircuit/tests/compiler/lit/CodeGen/Inputs/unpack_bundle.py",
            out / "cpp.json",
            out / "cpp",
        ],
        check=True,
    )
    bind(out / "cpp", name)


if __name__ == "__main__":
    main()
