"""C++ emitter adaptations for multiple DUTs and access to the Node's PV rows."""

import re


def insert(path, marker, replacement):
    source = path.read_text()
    if source.count(marker) != 1:
        raise ValueError(
            f"expected a unique pyCircuit binding point {marker!r} in {path}"
        )
    path.write_text(source.replace(marker, replacement))


def expose_sram(cpp):
    # Instance names are compiler-generated. Bind by the unique 100 MiB shape.
    support = cpp / "pycircuit_support.hpp"
    banks = re.findall(
        r"SyncMemory<gfsim::Bits<8192>, 17, 102400, 1> (\w+);", support.read_text()
    )
    if len(banks) != 1:
        raise ValueError(f"expected one Node SRAM, found {banks}")
    marker = "class SyncMemory {"
    insert(
        support,
        marker,
        marker + "\npublic:\n  auto &pv_rows() { return current_.memory; }\nprivate:",
    )
    marker = "  void Work() override;"
    insert(
        cpp / "sources/wse/node.hpp",
        marker,
        marker + f"\n  auto &pv_rows() {{ return pyc_body.{banks[0]}.pv_rows(); }}",
    )
    marker = "  void drive("
    insert(
        cpp / "pycircuit_system.hpp",
        marker,
        "  auto &pv_rows() { return root_->pv_rows(); }\n" + marker,
    )


def bind(cpp, name):
    # The emitter assumes a single top per executable. Isolate generated
    # symbols in separate translation units, retaining shared packet types.
    source = cpp / f"sources/wse/{name}.cpp"
    parts = sorted(source.parent.glob("*.cpp"))
    if len(parts) > 1:
        source.write_text("\n".join(part.read_text() for part in parts))
    for path in [
        cpp / "pycircuit_support.hpp",
        cpp / "pycircuit_system.hpp",
        source.with_suffix(".hpp"),
        source,
    ]:
        path.write_text(
            re.sub(
                r"\bpyc_(gfir_module_\d+|root|dut|behavior)\b",
                rf"{name}_\1",
                path.read_text(),
            )
        )
    if name == "node":
        expose_sram(cpp)


def ports(out, name, rows, cols):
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
