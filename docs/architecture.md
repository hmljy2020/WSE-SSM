# SSM 接入 WSE-Lite 的工程架构

WSE-SSM 是一个独立的 Git superproject。它通过两个子模块固定 SuperScalarModel（SSM）和 pyCircuit 的版本。**SSM 执行核内指令，pyCircuit 建模核间通信，C++ 宿主按两个时钟域推进仿真。** 两侧的适配器都放在本工程内，上游源码保持原样。

## 1. 整体架构

下图以 40 核配置为例。每个核拥有独立的 SSM 适配器和 Port。所有节点连接到同一张 pyCircuit 网格。

```text
                WSE-SSM Superproject
┌─────────────────────────────────────────────────────┐
│       C++ System Simulator · ELF / PMU / Clock      │
│                                                     │
│   SSM Core 0       SSM Core 1          SSM Core 39  │
│    (4 PE)           (4 PE)      ...     (4 PE)      │
│       ↕                ↕                   ↕        │
│   SSM Adapter      SSM Adapter         SSM Adapter  │
│       ↕                ↕                   ↕        │
│    Port 0           Port 1      ...     Port 39     │
│ ──────┼────────────────┼───────────────────┼─── CDC │
│       ↕                ↕                   ↕        │
│   ┌─────────────────────────────────────────────┐   │
│   │          pyCircuit Adapter · Fabric         │   │
│   └────────────────────┬────────────────────────┘   │
│                        ↕                            │
│   ┌─────────────────────────────────────────────┐   │
│   │       WSE-Lite Mesh · pyCircuit → C++       │   │
│   │    Endpoint / Router / Link / FIFO / BSP    │   │
│   └─────────────────────────────────────────────┘   │
└─────────────────────────────────────────────────────┘
```

功能版使用 `gfrun_core`，时序版使用 `gfsim_core`。两者共用 [Port](../interfaces/port.hpp)、[Fabric](../model/adapters/pycircuit/fabric.cpp) 和网格模型。功能核的步数用于核对执行顺序。分析核周期和 PMU 时使用时序版，并先确认负载通过数值校验。

## 2. 单个节点内部

一个节点对应一颗 SSM 核。图中启用了四个硬件线程，单线程配置也使用同一套接入接口。

```text
           ┌────────────────────────────────────┐
           │         SuperScalarNPU Core        │
           │       PE0    PE1    PE2    PE3     │
           │  Scalar / Vector / Cube / TLSU     │
           └─────────────────┬──────────────────┘
                             ↕
                  SSM Adapter · SocEndpoint
                ┌────────────┼──────────────┐
                ↕            ↕              ↕
  1.65 GHz     PV           H/V          Command
                │            ↕              ↕
  ──────────────┼─────── TX/RX FIFO ── Cmd/Reply ── CDC
                │            ↕              ↕
  2.00 GHz      │      Fabric · pyCircuit Adapter
                │                   ↕
                │       ┌───────────┴─────────────────────┐
                │       │            Endpoint             │
                │       │   SHA / SSA / BSP port          │
                │       │                                 │
                │       │             TX FIFO ──┐         │
                │       │                       ↓         │
                │       │   SRAM Ctrl ← RX FIFO ← Router ─┼─↔ N/S/E/W
                │       └───────┬─────────────────────────┘
                │               ↓ row grant
                └─────↔ Local SRAM (100 MiB)
```

| 路径 | 用途 | 接入方式 |
| --- | --- | --- |
| PV | 装载 ELF、本地功能访问 | 通过 `soc_intf` 直接读写本节点 SRAM |
| H/V | 时序访存 | 两条通道各有跨域请求和应答 FIFO。本地请求交给行控制器，远程请求与应答经过网格 |
| Command | Send、Subscribe、Wait、WaitAny、BSP | 功能版通过 PV MMIO 提交，时序版通过 ACRC1 服务提交。每核最多一条未完成命令 |

**以一次 Send 为例**，发送端适配器从本地 SRAM 取出数据，Endpoint 将 Tile 注入路由器。发送端此时即可收到完成应答。目标端按行写回，最后一行提交时 SHA 更新计数器，达到订阅目标后通知 SSA，接收核的 Wait 才能完成。ACRC1 服务只传递命令和完成值，跨核数据经过网格。

每个 Port 持有一份 SRAM 字节数组，pyCircuit 决定目标端的行授权和通知时序。缓存可见性由 SSM 负责。Wait 保证目标 SRAM 已写回，已缓存地址的再次读取仍有[已知限制](validation.md)。

## 3. 多核拓扑

工程保留了 [3×3](../generated/mesh_3x3/fabric.py) 和 [5×8](../generated/mesh_5x8/fabric.py) 两张展开的网格。下图中每个编号代表一个节点，每条线代表两个方向独立的链路。完整配置为 40 核、160 个硬件线程。

```text
  00 ── 01 ── 02 ── 03 ── 04 ── 05 ── 06 ── 07
  │     │     │     │     │     │     │     │
  08 ── 09 ── 10 ── 11 ── 12 ── 13 ── 14 ── 15
  │     │     │     │     │     │     │     │
  16 ── 17 ── 18 ── 19 ── 20 ── 21 ── 22 ── 23
  │     │     │     │     │     │     │     │
  24 ── 25 ── 26 ── 27 ── 28 ── 29 ── 30 ── 31
  │     │     │     │     │     │     │     │
  32 ── 33 ── 34 ── 35 ── 36 ── 37 ── 38 ── 39
```

[Router](../model/wse/router.py) 采用 XY 路由。例如从 09 到 27，依次经过 09 → 10 → 11 → 19 → 27。每条单向链路每个 NoC 周期传输 64 B，在 2 GHz 下理论带宽为 128 GB/s。每个节点有独立的 SHA、SSA 和 SRAM 行控制器。网格级 BSP 同步单元汇总各节点的到达状态，再广播释放信号。

## 4. 双时钟与并行调度

[时钟模型](../model/system/clock.hpp) 使用整数 tick。默认时间基准为 66 GHz，每 tick 约 15.15 ps，核周期为 40 tick，NoC 周期为 33 tick。每经过 1320 tick，核和 NoC 分别走过 33 和 40 个周期。

```text
            next edge = min(core, NoC)
                         │
                 Core edge due?
                   │ yes     │ no
                   ↓         │
            publish replies  │
                   ↓         │
         parallel Core Work  │
                   ↓         │
             barrier / check │
                   ↓         │
         parallel Core Xfer  │
                   ↓         │
           collect commands  │
                   └────┬────┘
                        ↓
                 NoC edge due?
                   │ yes     │ no
                   ↓         │
             Fabric.step()   │
              main thread    │
                   └────┬────┘
                        ↓
              advance / drain check
```

[系统调度器](../model/system/simulator.cpp) 在两域同沿时先推进核，再推进 NoC。默认两级同步，跨域消息最早在发布之后的第二个目标域上升沿可见。同沿发布的消息不能在该沿被另一侧消费。

[CorePool](../model/system/scheduler.hpp) 将每颗核固定分配给一个宿主线程。所有活动核完成 Work 并通过检查后才进入 Xfer。主线程负责推进整张网格。参数 `--jobs` 控制宿主线程数，`--four-pe` 控制每核的硬件线程配置。

## 5. 工程目录

```text
WSE-SSM/
├── external/                    Git 子模块
│   ├── SuperScalarModel/
│   └── pyCircuit/
├── interfaces/                  共享事务和网格接口
│   ├── port.hpp
│   └── fabric.hpp
├── model/
│   ├── system/                  时钟、并行调度与仿真入口
│   │   ├── clock.hpp
│   │   ├── scheduler.hpp
│   │   └── simulator.cpp
│   ├── adapters/
│   │   ├── ssm/                 原生核、soc_intf 与命令服务
│   │   └── pycircuit/           驱动生成的网格并处理行授权
│   └── wse/                     pyCircuit 硬件组件
│       ├── endpoint.py
│       ├── isa.py
│       ├── router.py
│       ├── sram.py
│       ├── sha.py
│       ├── ssa.py
│       └── bsp.py
├── generated/                   展开的网格源码与 C++ 端口绑定
│   ├── mesh_3x3/
│   └── mesh_5x8/
├── workloads/                   可直接运行的 ELF
├── scripts/                     指令编码、生成与验证脚本
├── tests/                       独立接口测试与原生核复现
└── docs/                        架构、协议与验证记录
```

## 6. 上游提供原生 WSE 接口后的迁移

```text
          Current                     Proposed
      MMIO / ACRC1                Native WSE API
            │                            │
       SSM Adapter                 SSM Adapter
            └─────────────┬──────────────┘
                          ↓
                   Port / CDC
                          ↕
                  Fabric / Endpoint
                          ↕
                    WSE-Lite Mesh
```

先对照上游的命令、完成和访存顺序语义，确认能否直接映射到现有 Port。若语义兼容，主要改动集中在 [SSM 适配器](../model/adapters/ssm/) 和[负载控制序列](../scripts/asm/control.py)。复用现有网格、时钟和数值参考，用同一组跨行往返及四 PE 交换验证新旧入口。控制指令与轮询成本会变化，应重新测量性能。

[构建与运行](../README.md) · [接口与时间语义](protocol.md) · [验证记录](validation.md)
