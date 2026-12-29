# WSE-SSM

[接入架构图](docs/architecture.md) · [接口与时间语义](docs/protocol.md) · [双时钟架构与原生通信](docs/native-communication.md) · [验证记录](docs/validation.md) · [堆叠 SRAM 研究提案](docs/stacked-sram-latency-and-sl2.md)

独立的多核联合仿真工程。每个节点运行一颗原生 SuperScalarModel 核，pyCircuit 生成路由器、链路、写回行控制、通知和 BSP。默认核频率 1.65 GHz，NoC 频率 2 GHz。可选 3×3 和 5×8 网格，节点支持 1 或 4 个硬件线程。

**当前可用范围**　功能版可校验 40 核 FFN 和 40 核 × 4 PE 的 KV 投影。时序版可校验跨行往返和四 PE 数据交换。原生时序核的矩阵乘、已预热接收区的再次读取仍有可复现的数值差异。

## GFSIM 泳道图

[下载 KV 投影和 9 核 FFN 的交互式泳道图、Perfetto 文件和追踪包](https://github.com/hmljy2020/WSE-SSM/releases/tag/gfsim-traces-20261229)。HTML 文件可下载后在本地浏览器打开，无需编译模型。

| 负载 | 核周期 | NoC 周期 | 跨核数据 |
| --- | ---: | ---: | ---: |
| [40 核 DeepSeek KV 投影](docs/swimlanes/ds-kv-5x8.png) · [根核各线程](docs/swimlanes/ds-kv-core0.png) | 16,733 | 20,282 | 624 KiB |
| [40 核 FFN，交错流水](docs/swimlanes/ffn-40.png) | 3,562 | 4,317 | 440 KiB |
| [9 核 FFN，原版](docs/swimlanes/ffn-pipeline.png) | 1,894 | 2,295 | 36 KiB |

**数值校验范围**　以上时序运行均完成通信，数值校验均未通过。泳道图用于诊断，包含通信控制和轮询开销。原生 SSM 矩阵乘偏差的复现方法见[已知问题](docs/validation.md#保留的失败诊断)。

![5×8 Mesh 上的 KV 投影与树形归约](docs/swimlanes/ds-kv-5x8.png)

### FFN 计算与通信重叠

在 5×8 Mesh 上，40 核处理 16 个 token，执行 FP32 两层 FFN（16 → 640 → 16，ReLU），先按行归约 7 轮，再按列归约 4 轮。各方案均传送 440 个 1 KiB 包。

**交错流水版用了 3,562 个核周期，比原版减少 26.5%。** 无屏障对照用了 3,560 个周期，快 2 拍。交错排布使 168 个包（38.2%）与接收端运算重叠，但没有进一步缩短总时间。

| 40 核 ELF 调度 | 核周期 | NoC 周期 | 与接收端运算重叠的包数 |
| --- | ---: | ---: | ---: |
| 原版，每轮 BSP | 4,845 | 5,872 | 0 |
| 展开归约、取消逐轮 BSP，各核同序 | **3,560** | **4,314** | 0 |
| 首列和首行提前订阅 | 3,573 | 4,330 | 67 |
| 首列和首行在加载后订阅 | 3,562 | 4,317 | 62 |
| 交错提前订阅 | 3,573 | 4,330 | 90 |
| 交错流水，加载后订阅 | 3,562 | 4,317 | **168** |

重叠按包统计。从发送端注入到目标 SRAM 写入的区间内，只要接收核的 Cube MAD 或 Vector FMA 有活动，就计入一次。例如，核 0 接收核 7 发来的第 2 轮数据时，完成了第 1 轮向量加法的全部 8 个 FMA 活动周期。

![40 核 FFN 交错流水，展示各核的计算、接收和重叠区间，并放大核 0 的第 2 轮收包](docs/swimlanes/ffn-40.png)

在 3×3 Mesh 上，9 核 FFN（16 → 144 → 16）原版用时 1,894 个核周期。无屏障同序版与加载后订阅版均为 1,534 个周期，分别有 0 和 9 个包重叠。提前订阅版为 1,544 个周期，36 个包中有 12 个重叠。

两种规模的功能版均通过独立数值校验。时序版各调度的逐核 SRAM 快照与各自原版一致，核 0 的首个数值偏差仍在 `0x21002`。仓库随附原版 ELF，表中的其他调度使用实验生成的 ELF。完成构建后，可用以下命令复现原版时序基线。当前固定版本会在数值比较时返回非零退出码。

```bash
python3 scripts/test.py --timing --ffn --mesh-5x8 --jobs 16
python3 scripts/test.py --timing --ffn --jobs 4
```

## 构建

完整构建需要 [LinxISA/SuperScalarModel](https://github.com/LinxISA/SuperScalarModel) 私有仓库的读取权限。主仓库可公开克隆，未获得子模块权限时仍可查看文档和泳道图、运行 `python3 scripts/generate.py --check` 校验 ELF。

从本仓库根目录执行。依赖 Linux 小端主机、Git、Bash、CMake 3.25+、Ninja、Python 3.11+、C++20 和带 MLIR 的 LLVM 22.1.8 开发环境。LLVM 与 MLIR 使用同一套安装，按 [pyCircuit 安装说明](external/pyCircuit/docs/getting-started/installation.md)准备依赖。确认 C++ 标准库支持 `std::barrier` 和 `std::jthread`。

```bash
git submodule update --init
cmake -S . -B build -G Ninja -DWSE_JOBS=16 \
  -DLLVM_DIR="$LLVM_DIR" -DMLIR_DIR="$MLIR_DIR"
cmake --build build
ctest --test-dir build --output-on-failure -j2
```

`LLVM_DIR`、`MLIR_DIR` 分别指向含 LLVMConfig.cmake、MLIRConfig.cmake 的目录。如果本地 LLVM 需要单独指定 zstd，可另传 `-Dzstd_LIBRARY=/path/to/libzstd.a`。本机工作目录的 `source build/env.sh` 可恢复已验证的编译环境，路径配置仅供本机使用。自定义构建目录时给 Python 测试设置对应的绝对路径 `WSE_BUILD`。

构建先从固定的子模块编译 SDK，再分别链接两个网格并生成行为级 C++，最后在独立构建目录中编译原生 SSM 及宿主。检查 `build/noc-*/gfir` 和 `build/noc-*/cpp` 可以追溯每个生成物。SSM 的源码和构建文件保持上游原样。

## 运行与校验

仅运行可信 ELF。时序版的 SSM 允许客体调用宿主系统调用。下列命令调用已保存的 ELF，无需运行生成脚本。

```bash
python3 scripts/test.py --ffn --jobs 4 --check-serial
python3 scripts/test.py --mesh-5x8 --jobs 16 --check-serial
python3 scripts/test.py --kv --jobs 20 --check-serial
python3 scripts/test.py --timing --exchange 40 --jobs 20 --check-serial
```

`--jobs` 只选择宿主仿真线程数。硬件线程数由负载选择，KV 与 exchange 都启用四 PE。串行对照会重跑相同 ELF，比较数据段快照、NoC 事件、周期及模型计数器。数值校验另外用独立参考计算检查。功能版的核步数只适合检查执行顺序。

测试输出在 `build/<case>/` 或 `build/timing-<latency>/<case>/`。其中 `noc.log` 为独立网络事件流，`events.log` 保留 SSM 原始输出，`ram*.bin` 是各核数据段，`summary.json` 保存模型统计，`host.json` 记录墙钟时间及峰值内存。时序版还保存原生 PMU。统计文件在数值比较前写出，请以测试退出码判断成功。FFN 与 KV 只有在所有节点校验通过后才发布 `output.csv`。

## 双时钟与原生通信

默认构建同时提供基线和 `--split`。双时钟模式将 SSM、CU、BSP 和每核 100 MiB SRAM 放在 Core 域，Mesh 在 NoC 域。两侧均用单时钟 pyCircuit 顶层，host 模拟有界异步 FIFO。原生模式通过[独立 SSM 补丁](patches/ssm/README.md)接入实验性外部指令，使用 ROB 退休握手和按线程发射限制。补丁只应用于隔离构建。详见[原版 Endpoint 对照、接口与调度](docs/native-communication.md)。

在上面的构建目录中启用原生模式后，可运行以下检查。

```bash
cmake -S . -B build -DWSE_CORE_INTERFACE=native
cmake --build build
ctest --test-dir build --output-on-failure
python3 scripts/test.py --split --kv -j20 --check-serial
python3 scripts/test.py --split --timing --exchange 40 -j20 --check-serial
python3 scripts/test.py --native --exchange 40 -j20 --check-serial
```

`--native` 自动选择双时钟 gfsim 并生成实验 ELF。以下时序负载用于诊断，当前严格数值校验会返回非零。

```bash
python3 scripts/test.py --native --ffn --mesh-5x8 -j20
python3 scripts/test.py --split --timing --kv -j20
python3 scripts/test.py --native --kv -j20
python3 scripts/test.py --native --kv --large -j20
```

双时钟结果在 `build/split/{functional,timing-2}/<case>/`，原生结果在 `build/native/{single,large}/timing-2/<case>/`。打开 `swimlanes.html` 可离线查看通信泳道，`swimlanes.json` 可导入 Perfetto。以大描述符为例，`python3 scripts/swimlanes.py build/native/large/timing-2/kv-40` 可直接从已有日志重新生成。图中区间含排队时间，空白处不表示核空闲。输出文件与测试状态的关系见[验证记录](docs/validation.md)。

同一负载在双时钟 syscall 和原生模式下运行后，执行 `python3 scripts/compare_communication.py exchange-40` 可逐核比较 SRAM 数据段，并生成 `build/communication.html` 和 `build/communication.json`。可一次指定多个负载，KV 还需要大描述符结果。若存在旧版时序结果也会一并比较。

## 目录与升级

| 路径 | 职责 |
| --- | --- |
| [external](.gitmodules) | 两个固定提交的 Git 子模块。用 `git submodule status` 查看版本 |
| [interfaces](interfaces/) | 宿主请求、应答、跨时钟队列及网格接口 |
| [model/system](model/system/) | 时钟、并行调度、运行和退出 |
| [model/adapters](model/adapters/) | SSM 原生接口和 pyCircuit C++ 端口的适配 |
| [model/wse](model/wse/) | pyCircuit 组件，基于 [WSE-Lite](external/pyCircuit/designs/wse/wse-lite/) 扩展 |
| [generated](generated/) | 已展开的两个网格 Python 源文件和 C++ 端口绑定 |
| [workloads](workloads/README.md) | 功能、时序和诊断用的 391 份 ELF |
| [scripts](scripts/) | 手写指令编码、网格与 ELF 生成、运行、结果校验和 PMU 解析 |
| [tests](tests/) | 独立双时钟、H/V 和原生单核矩阵乘复现 |

上游补齐通信指令后，优先替换 [SSM 适配层](model/adapters/ssm/) 和 [guest 控制序列](scripts/asm/control.py)。保留 Port 事务、时钟、网格和参考计算，先让新旧控制入口跑通同一组往返与四 PE 交换，再更新 gitlink。构建接入点在 [cmake](cmake/)。模型衍生自 PTO-ISA pyCircuit，保留 [BSD 3-Clause 许可](LICENSE)。子模块遵循各自的许可。
