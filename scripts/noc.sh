#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
shape=${1:-3x3}
build=${WSE_BUILD:-"$PWD/build"}
out="$build/noc-$shape"
sdk="$build/sdk"
compiler="$sdk/bin/pycircuit"
mkdir -p "$out"
units=()
imports=()
compile_unit() {
    local root=$1 package=$2 path=$3
    local unit="$out/$path"
    "$compiler" compile -c "$root/$path.py" --source-root "$root" \
        --package-prefix "$package" "${imports[@]}" -o "$unit" --replace
    units+=("$unit")
    imports+=(-I "$unit")
}
for name in isa router ssa sha sram bsp endpoint; do
    compile_unit "$PWD/model/wse" wse "$name"
done
compile_unit "$PWD/generated/mesh_$shape" wse fabric
"$compiler" link "${units[@]}" --top wse.fabric.Mesh --target gfir -o "$out/gfir" --replace
"$sdk/bin/pycircuit-emit" "$out/gfir/design.gfir.mlir" --input-stage gfir --target cpp > "$out/cpp.json"
python3 external/pyCircuit/tests/compiler/lit/CodeGen/Inputs/unpack_bundle.py "$out/cpp.json" "$out/cpp"
