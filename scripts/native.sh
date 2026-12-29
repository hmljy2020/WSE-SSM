#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
out=$(realpath "${WSE_BUILD:-$PWD/build}")
native=$out/native
python3 scripts/native_ssm.py "$native/src"
cmake -S "$native/src" -B "$native/ssm" -G Ninja -DCMAKE_BUILD_TYPE=Release \
  -DBUILD_GFRUN_CORE=ON -DBUILD_GFSIM_CORE=ON -DDISABLE_DEBUG_SYMBOLS=ON \
  -DWSE_ROOT="$PWD" -DWSE_BUILD="$out" -DWSE_NATIVE=ON \
  -DCMAKE_PROJECT_blockisa-model_INCLUDE="$PWD/cmake/inject.cmake" \
  -DCMAKE_RUNTIME_OUTPUT_DIRECTORY="$native/bin" \
  -DCMAKE_LIBRARY_OUTPUT_DIRECTORY="$native/lib" -DCMAKE_ARCHIVE_OUTPUT_DIRECTORY="$native/lib"
cmake --build "$native/ssm" -j "${WSE_JOBS:-12}" --target wse-split-3x3-timing wse-split-5x8-timing
