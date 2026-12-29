# WSE-SSM

[架构与协议](docs/architecture.md) · [回归与已知问题](docs/validation.md) · [SSM 补丁](patches/ssm/README.md)

每个节点运行一个 gfsim 时序核和一个 pyCircuit Node。SSM 在 ROB 退休点通过原生指令接口提交命令。CU、DMA、SRAM 和 BSP 运行在 Core 域，Router 和 Link 运行在 NoC 域。支持 3×3 和 5×8 网格。

跨行往返和多核四 PE 交换有完整校验。**时序核的矩阵乘和热收件区读取仍有已知偏差**，相关负载会在数值比较时返回非零退出码。

## 构建和测试

需要 Linux 小端主机、Git、CMake 3.25+、Ninja、Python 3.11+、支持 C++20 的工具链，以及同一套 LLVM 和 MLIR 22.1.8 开发环境。两个子模块都需要读取权限。参见 [pyCircuit 安装说明](external/pyCircuit/docs/getting-started/installation.md)。

```bash
git submodule update --init --recursive
cmake -S . -B build -G Ninja -DWSE_JOBS=8
cmake --build build
ctest --test-dir build --output-on-failure
```

如果 CMake 无法自动找到 LLVM、MLIR 或 zstd，可在配置时传入 `-DLLVM_DIR=...`、`-DMLIR_DIR=...` 和 `-Dzstd_LIBRARY=...`。构建过程将[通用外部指令补丁](patches/ssm/0001-external-channel.patch)应用到隔离副本，保留上游工作树。使用其他构建目录时，将 `WSE_BUILD` 设为该目录的绝对路径。

## 运行

```bash
python3 scripts/test.py --roundtrip --check-serial
python3 scripts/test.py --exchange 40 -j20 --check-serial

# 以下为诊断用例，当前会报告数值差异
python3 scripts/test.py --ffn
python3 scripts/test.py --ffn --mesh-5x8 -j20
python3 scripts/test.py --ring
python3 scripts/test.py --kv -j20
python3 scripts/test.py --kv --large -j20
python3 scripts/test.py --warm-inbox
python3 tests/matmul.py
```

省略负载参数时运行 65 B 和 1024 B 往返。`--exchange` 可选 2、9、40 核。FFN 和 Ring 默认 9 核，`--mesh-5x8` 选择 40 核。KV 固定用 40 核，`--large` 将每条归约边的 16 次 1 KiB 发送合为一个 16 KiB 描述符。`-j` 设置模拟核的宿主线程数，`--check-serial` 额外用单线程交换同沿时钟的求值次序，比较 SRAM、统计和通信日志。

[运行脚本](scripts/runner.py)按需生成 ELF。默认 H/V 入口延迟为 2 个 Core 周期，结果写到 `build/results/latency-2/<case>/`。例如 40 核交换的结果目录是 `build/results/latency-2/exchange-40/`。

| 文件 | 用途 |
| --- | --- |
| `elf/core*.elf` | 每个节点的程序和输入 |
| `events.log`、`core_*_pmu.log`、`noc.log` | 运行记录、核计数器、逐事件通信轨迹 |
| `summary.json`、`host.json` | 模拟统计和宿主开销 |
| `swimlanes.html`、`swimlanes.json` | 离线泳道图和 Perfetto 轨迹 |
| `ram*.bin` | 逐核 SRAM 数据段 |
| `output.csv` | 仅在 FFN 或 KV 全量数值校验通过后生成 |

可直接回放已生成的 ELF，也可从日志重新生成泳道图。

```bash
case_dir=build/results/latency-2/exchange-40
build/bin/wse-5x8 --four-pe --jobs 20 --latency 2 --trace build/replay.log "$case_dir"/elf/core*.elf
python3 scripts/swimlanes.py "$case_dir"
```

## 代码入口

- [NodeDUT](model/wse/node.py) 连接各 pyCircuit 模块，先读 [CU](model/wse/cu.py)、[DMA](model/wse/dma.py) 和 [SRAM](model/wse/sram.py) 可以跟踪一次 Push。
- [SSM 适配器](model/adapters/ssm/channel.hpp) 解释寄存器参数，[访存接口](model/adapters/ssm/soc_endpoint.hpp) 对接 PV 和 H/V。
- [仿真主循环](model/system/simulator.cpp) 推进时钟和各核，[Fabric](model/adapters/pycircuit/fabric.cpp) 调度两个域，[NetworkBridge](model/system/network_bridge.hpp) 模拟跨域 FIFO。
- [指令生成](scripts/asm/native.py)、[数值参考](scripts/reference.py)、[PMU 核对](scripts/metrics.py) 和 [泳道图](scripts/swimlanes.py) 各自独立。

简化前的模型、工作负载和历史实验可在提交 `6b92b91` 中查阅。
