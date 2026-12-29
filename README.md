# WSE-SSM

WSE-SSM 是一个多核时序模拟器。它把 SuperScalarModel（SSM）的 gfsim 时序核接入 pyCircuit 实现的二维 Mesh，支持 3×3 和 5×8 两种拓扑。每个核执行独立的 ELF，可以从指令提交一路跟踪到远端 SRAM 写入、事件唤醒和后续计算。

[架构与协议](docs/architecture.md) · [回归与性能验证](docs/validation.md) · [已知问题](docs/issues/README.md) · [SSM 补丁](patches/ssm/README.md)

## 一次跨核传输如何完成

1. 接收核用 `Subscribe` 订阅到达计数。发送核执行 `WriteNotify`，在 ROB 退休点向通信单元（CU）提交命令。遇到反压时，核保留请求直到 CU 接收。
2. 发送端 DMA 从本地 SRAM 读取数据，经 Mesh 推送到目标节点。目标端完成 SRAM 写入后更新到达计数。
3. 计数达到订阅目标时，CU 置位事件。接收核执行 `Wait` 消费事件，若事件尚未就绪，发起等待的线程停顿。其他线程和网络仍可前进。

| 实现 | 职责 |
| --- | --- |
| [SSM 时序核与适配器](model/adapters/ssm/) | 执行指令、处理退休握手和线程停顿，通过 H/V 端口访存 |
| [pyCircuit 节点](model/wse/node.py) · Core 域，默认 1.65 GHz | [CU](model/wse/cu.py) 管理订阅和事件，[DMA](model/wse/dma.py) 搬运数据，[SRAM](model/wse/sram.py) 按 4 个 Bank 仲裁，每个 Bank 每拍 128 B |
| [pyCircuit 网络](model/wse/network.py) · NoC 域，默认 2 GHz | [Router 和 Link](model/wse/router.py) 负责包转发 |
| [C++ 仿真主循环](model/system/simulator.cpp) | 推进两个时钟域，通过每个节点的[异步 FIFO](model/system/network_bridge.hpp) 交换网络包 |

## 构建与测试

需要小端 Linux、Git、CMake 3.25+、Ninja、Python 3.11+、C++20 工具链，以及版本匹配的 LLVM 和 MLIR 22.1.8。请确认有两个子模块的读取权限。

```bash
git submodule update --init --recursive
cmake -S . -B build -G Ninja -DWSE_JOBS=8
cmake --build build
ctest --test-dir build --output-on-failure
```

构建脚本在隔离副本中应用[通用外部指令补丁](patches/ssm/0001-external-channel.patch)，保留上游工作树。若依赖未被自动发现，可在配置时指定 `-DLLVM_DIR=...`、`-DMLIR_DIR=...` 和 `-Dzstd_LIBRARY=...`。使用其他构建目录时，将 `WSE_BUILD` 设为其绝对路径。

## 运行模拟

```bash
python3 scripts/test.py --roundtrip --check-serial
python3 scripts/test.py --exchange 40 -j20 --check-serial
python3 scripts/test.py --help
```

[运行脚本](scripts/test.py)自动生成逐核 ELF，支持往返、四 PE 交换、FFN、Ring、KV 和 MLA。用 `-j` 设置宿主线程数，`--check-serial` 会额外以单线程反转同沿时钟的求值次序，比较逐核 SRAM、统计和 NoC 日志。

## 最新结果 · 5×8 Mesh 上的 40 核 FFN

```bash
python3 scripts/test.py --ffn --mesh-5x8 -j20
```

[FFN 程序](scripts/asm/ffn.py)以 FP32 计算 `Y = ReLU(X × W_up) × W_down`。输入为 16 个 token，特征维度为 `16 → 640 → 16`。每核负责 16 个隐藏通道，先完成两次局部矩阵乘和中间的 ReLU，再沿行归约 7 轮、沿列归约 4 轮。每轮每核发送 1 KiB，最后每个核都应得到完整的 16×16 输出。

**通信数据一致，数值校验失败。** 这次运行使用提交 [ba374f7](https://github.com/hmljy2020/WSE-SSM/commit/ba374f7966ffd88dbf090799921db3c1df210227)，每核启用 1 个 PE，H/V 入口延迟为 2 个 Core 周期。

| 指标 | 实测结果 |
| --- | --- |
| 全网仿真时间 | 2951 个 Core 周期，3576 个 NoC 周期，约 1.788 µs |
| 全网 Tile 操作 | Cube 80 次，Vector 480 次，TLSU 1600 次 |
| 跨核传输 | 440 次 WriteNotify，440 次 Arrival，有效载荷共 440 KiB |
| 收件区逐字节比对 | 440 / 440 均与对应发送端的 SRAM 数据一致 |
| 最终输出 | 40 核输出彼此一致，但每份输出的 256 个 FP32 元素均与数学参考不符 |

![核 0 的 FFN 泳道图，左侧两次矩阵乘，随后是 7 轮行归约和 4 轮列归约](docs/ffn-40.svg)

核 0 的两次 Cube 计算都在归约开始前结束。图中 Send 和 Receive 标出各自数据包从注入到离开 Mesh 的时间，Wait 从 CU 接收等待命令计到事件唤醒。11 轮 Wait 合计 849 个 Core 周期。

[独立参考校验](scripts/reference.py)在核 0 的首个矩阵乘结果中发现差异，首个不符字节位于 `0x21002`。该偏差可在[独立 SSM 时序核上复现](docs/issues/matmul.md)。脚本保留非零退出码，只有全量校验通过才写出 `output.csv`。

### 查看本次运行的轨迹

默认结果目录为 `build/results/latency-2/ffn-40/`。直接打开 `swimlanes.html` 查看通信泳道，或将 `swimlanes.json` 导入 Perfetto。`summary.json` 保存仿真统计，`core_*_pmu.log`、`noc.log` 和 `ram*.bin` 分别保存核计数器、通信事件和逐核 SRAM 数据段。

上图使用了额外采集的 gfsim 核内轨迹。采集前后，仿真统计、NoC 日志和 40 份 SRAM 数据逐字节一致。如果已有配套的 `core0.json` 至 `core39.json`，可以用以下命令重新生成包含核内执行单元的泳道图。

```bash
python3 scripts/swimlanes.py build/results/latency-2/ffn-40 --core-traces /path/to/core-traces
```
