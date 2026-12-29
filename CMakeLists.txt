cmake_minimum_required(VERSION 3.25)
project(WseSsm LANGUAGES NONE)
include(CTest)
find_package(Python3 3.11 REQUIRED COMPONENTS Interpreter)
set(WSE_JOBS 8 CACHE STRING "Parallel compile jobs per toolchain")
set(pyc "${CMAKE_CURRENT_SOURCE_DIR}/external/pyCircuit")
set(ssm "${CMAKE_CURRENT_SOURCE_DIR}/external/SuperScalarModel")
set(out "${CMAKE_CURRENT_BINARY_DIR}")
foreach(src IN ITEMS "${pyc}" "${ssm}")
    if(NOT EXISTS "${src}/CMakeLists.txt")
        message(FATAL_ERROR "Missing ${src}. Run git submodule update --init")
    endif()
endforeach()
set(sdk_args)
foreach(name LLVM_DIR MLIR_DIR zstd_LIBRARY zstd_INCLUDE_DIR CMAKE_PREFIX_PATH)
    if(DEFINED ${name})
        list(APPEND sdk_args "-D${name}=${${name}}")
    endif()
endforeach()
# Always let the two upstream build systems check their own dependencies.
# The model stamps below avoid a full re-emission on a host-only edit.
add_custom_target(sdk
    COMMAND ${CMAKE_COMMAND} -S "${pyc}" -B "${out}/pyc" -G Ninja
        -DCMAKE_BUILD_TYPE=Release "-DCMAKE_INSTALL_PREFIX=${out}/sdk"
        "-DPython3_EXECUTABLE=${Python3_EXECUTABLE}"
        -DPYC_PACKAGE_BUNDLE_RUNTIME_DEPS=OFF ${sdk_args}
    COMMAND ${CMAKE_COMMAND} --build "${out}/pyc" -j ${WSE_JOBS} --target install
    USES_TERMINAL VERBATIM)
# Submodule checkouts use a gitfile. Watch the actual detached HEAD so
# advancing the compiler gitlink invalidates emitted C++ artifacts.
find_package(Git REQUIRED)
execute_process(COMMAND ${GIT_EXECUTABLE} -C "${pyc}" rev-parse --absolute-git-dir
    OUTPUT_VARIABLE pyc_git OUTPUT_STRIP_TRAILING_WHITESPACE COMMAND_ERROR_IS_FATAL ANY)
file(GLOB model CONFIGURE_DEPENDS model/wse/*.py)
set(stamps)
foreach(shape IN ITEMS 3x3 5x8)
    set(stamp "${out}/noc-${shape}/stamp")
    add_custom_command(OUTPUT "${stamp}"
        COMMAND ${CMAKE_COMMAND} -E env "WSE_BUILD=${out}" bash "${CMAKE_CURRENT_SOURCE_DIR}/scripts/noc.sh" "${shape}"
        COMMAND ${CMAKE_COMMAND} -E touch "${stamp}"
        DEPENDS sdk ${model} "generated/mesh_${shape}/fabric.py" scripts/noc.sh .gitmodules
            "${pyc_git}/HEAD" "${pyc}/tests/compiler/lit/CodeGen/Inputs/unpack_bundle.py"
        VERBATIM)
    list(APPEND stamps "${stamp}")
endforeach()
add_custom_target(meshes DEPENDS ${stamps})
add_custom_target(simulators ALL
    COMMAND ${CMAKE_COMMAND} -S "${ssm}" -B "${out}/ssm" -G Ninja
        -DCMAKE_BUILD_TYPE=Release -DBUILD_GFRUN_CORE=ON -DBUILD_GFSIM_CORE=ON
        -DDISABLE_DEBUG_SYMBOLS=ON "-DWSE_ROOT=${CMAKE_CURRENT_SOURCE_DIR}"
        "-DWSE_BUILD=${out}" "-DCMAKE_PROJECT_blockisa-model_INCLUDE=${CMAKE_CURRENT_SOURCE_DIR}/cmake/inject.cmake"
        "-DCMAKE_RUNTIME_OUTPUT_DIRECTORY=${out}/bin"
        "-DCMAKE_LIBRARY_OUTPUT_DIRECTORY=${out}/lib" "-DCMAKE_ARCHIVE_OUTPUT_DIRECTORY=${out}/lib"
    COMMAND ${CMAKE_COMMAND} --build "${out}/ssm" -j ${WSE_JOBS} --target
        wse-ssm wse-ssm-timing wse-ssm-5x8 wse-ssm-5x8-timing wse-memory-test wse-native-matmul
        gfsim_core_boot_test gfsim_core_wrapper_test gfrun_core_hosted_test
    DEPENDS meshes USES_TERMINAL VERBATIM)
add_test(NAME memory COMMAND "${out}/bin/wse-memory-test")
add_test(NAME sources COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/scripts/generate.py" --check)
add_test(NAME roundtrip COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/verify_system.py")
add_test(NAME functional COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/scripts/test.py" --jobs 4 --check-serial)
add_test(NAME timing COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/scripts/test.py" --jobs 2 --timing --roundtrip --check-serial)
add_test(NAME exchange COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/scripts/test.py" --exchange 2 --timing --jobs 2 --check-serial)
add_test(NAME native COMMAND ${CMAKE_CTEST_COMMAND} --test-dir "${out}/ssm"
    --output-on-failure --no-tests=error -R "^(gfsim_core_(boot|wrapper)|gfrun_core_hosted)$")
set_tests_properties(roundtrip functional timing exchange PROPERTIES ENVIRONMENT "WSE_BUILD=${out}")
add_test(NAME direct_boot COMMAND "${out}/bin/wse-ssm-timing" --nodes 1 --four-pe
    "${ssm}/common_inc/superscalarNpuSim/testdata/matmul_fp8_directboot.elf")
set_tests_properties(direct_boot PROPERTIES ENVIRONMENT "GFSIM_CORE_PMU_REPORT=0")
