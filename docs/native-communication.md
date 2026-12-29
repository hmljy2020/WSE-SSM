# WSE-SSM 双时钟架构与原生通信

**2026-12-29 · 实验实现**　通过 `--split` 选择三类独立的单时钟 pyCircuit 模型。通过 `--native` 在同一套模型上启用 SSM 退休握手。旧模型仍是默认入口，见[基线架构](architecture.md)。构建和运行命令在 [README](../README.md)，测量和已知偏差见[验证记录](validation.md)。

## 1. 系统边界

每个节点包含一颗 SSM 和一个 pyCircuit Node。所有节点共用 Core 时钟和相位。每个 Node 通过一对异步 FIFO 连接本地 Router。图中只展开一个节点，接收方向同样适用于其他节点。

```mermaid
flowchart TB
    subgraph core["Core 域 · 1.65 GHz"]
        ssm["SSM · ROB / Commit"] <-->|请求与应答| cu["CU · Command FIFO / SHA / SSA / Wait Table"]
        cu <-->|提交与状态| dma["DMA · SQ / TX / RX"]
        ssm <-->|H/V| hv["本地与远程地址分流"]
        hv <-->|本地| arb["SRAM 仲裁与行控制"]
        dma <-->|读源和写目标| arb
        arb <-->|行读写| mem["pyCircuit SRAM · 100 MiB"]
        arb -->|目标写入提交| cu
        hv <-->|远程| ni["Network Interface"]
        ni <-->|远端访存服务| arb
        dma <--> ni
        cu <--> bsp["BSP 同步树"]
    end
    subgraph cdc["C++ host · 每节点一个 NetworkBridge"]
        tx["TX Async FIFO"]
        rx["RX Async FIFO"]
    end
    subgraph noc["NoC 域 · 2 GHz"]
        router["本地 Router"] <--> links["Link 与相邻 Router"]
    end
    ni --> tx --> router
    router --> rx --> ni
```

- **同域路径**包括指令提交、事件寄存器、订阅与唤醒、H/V 本地请求及应答、DMA 读写 SRAM。BSP 首版沿用独立同步树，按 Core 拍归约和广播。所有本地路径均不收取 CDC 延迟。
- **跨域路径**只传网络包。生产者 Push 经源端 TX 和目标端 RX 各跨域一次。远程 H/V 请求及其应答各走一次这样的路径。禁止跨域组合反馈 `ready` 或直接发送事件脉冲。
- **第一阶段范围**为 Subscribe、Wait、WaitAny、WriteNotify 和 BSP。只做生产者显式 Push。沿用 H/V 的远程读写能力，CU 暂不引入 MCOPY.LD、Pull DMA、完整 GQM 或 MSGB。
- **SSM 边界**为通用外部指令握手、线程 stall 和已有访存接口。通信资源、事件语义、分片和路由仲裁由 pyCircuit 维护。host 负责双时钟推进、异步 FIFO 建模和 SSM 回调适配。沿用 ROB Commit 安全点提交，Dispatch 不接 CU 的 `ready`，核内不增加投机通信队列。

## 2. 模块和构建

| 单时钟顶层 | 5×8 满配实例数 | 状态和实现 |
| --- | ---: | --- |
| [NodeDUT](../model/wse/node.py) | 40 | Core 域。实例化 [CU](../model/wse/cu.py)，连接 H/V、[SRAM 仲裁与阵列](../model/wse/bank.py)、[DMA](../model/wse/dma.py)、[NI](../model/wse/ni.py) 和 BSP 端口 |
| [MeshDUT](../model/wse/network.py) | 1 | NoC 域。实例化 [Router 与 Link](../model/wse/router.py)，封装各节点的注入和弹出端口 |
| [BspDUT](../model/wse/bsp.py) | 1 | Core 域。八个槽按参与掩码归约，寄存后广播释放。当前所有活动节点参加所有槽 |

### 从原版 Endpoint 读到双时钟实现

原来的 [Endpoint](../model/wse/endpoint.py) 把命令、同步、存储和路由放在一起。双时钟路径按下表拆开。两条路径共享下列模块，基线仍可单独编译和回归。

| 原版入口 | 双时钟路径 | 复用或变化 |
| --- | --- | --- |
| `Endpoint.complete` | `CU.control` | 沿用 [ISA](../model/wse/isa.py) 的操作号，增加命令队列、每线程等待项和应答仲裁 |
| `SHA.Subscribe / notify`、`SSA.Reserve / Ready / Consume` | [SHA](../model/wse/sha.py)、[SSA](../model/wse/ssa.py) | 共用计数器、订阅槽和事件相位逻辑。基线保留同拍旁路，CU 在一条规则内先处理到达，再登记订阅 |
| [SramController.service](../model/wse/sram.py) | `bank.SramController.service` | 保留每个 Beat 最多处理一行的约定和地址计算。新增四路仲裁、同步读捕获与真实存储阵列，DMA 只在写完全部分片后通知 |
| `LocalFIFO / Router / Link` | `network.Endpoint` | 复用路由器与链路，给本地 FIFO 增加可读、可写状态，连接跨域端口 |
| `BspSync / combine` | `BspDUT` | 复用同步树，在 Core 域单独驱动 |

[生成脚本](../scripts/split.py)与[基线脚本](../scripts/topology.py)共用邻接关系和 BSP 归约函数，生成 3×3 或 5×8 的 Mesh 接线和 BSP 树。三个顶层独立 compile、link、emit，输出在 `build/split/{node,mesh-*,barrier-*}/` 下的 `gfir/` 和 `cpp/`。Node 跨形状复用。生成器为每个顶层重命名同名根符号，用独立翻译单元编译。绑定和目标定义见 [cmake/split.cmake](../cmake/split.cmake)。未挂核的 Router 继续参与转发。

[ELF 和 PV 读写](../model/adapters/pycircuit/node.cpp)绑定到 Node 内同步 Memory 的真实字节。为此只在构建目录的 C++ bundle 上增加 `pv_rows()`，绑定依赖当前 pyCircuit 生成布局。升级编译器时需要复核绑定。PV 在 Node 求值之外执行，无需额外走时钟。SSM 的 Work/Xfer 先于当拍 Node，PV 先看到此前提交的内容。时序 H/V 和 DMA 经过 SRAM 仲裁。双时钟模式下没有第二份 host SRAM。

## 3. 通用指令握手

SSM 侧的标记识别、发射限制、冲刷、退休握手和结果写回都在[外部指令补丁](../patches/ssm/0001-external-channel.patch)中。补丁定义通用的 `ExternalChannel`，WSE 操作号和寄存器语义由 [CommandChannel](../model/adapters/ssm/channel.hpp) 解释。[隔离构建](../scripts/native.sh)只在本地临时克隆上应用补丁，核对文件清单和修改前后 Git 对象 ID，再生成 `build/native/src`。详见[补丁维护说明](../patches/ssm/README.md)。原生入口仅用于 gfsim。裸核、基线和双时钟 syscall 构建均使用原始 SSM。

[实验汇编器](../scripts/asm/native.py)用独立块内四条 `ADDI r1,rs,imm` 承载外部指令，rs 依次取 r2…r5。立即数为 `0x600 | flags | op`，位 8 表示四 PE 协同，位 7 请求应答，位 6 限制后续发射，位 5 要求 release，低四位为操作码。该编码在实验模式中保留，载体仍计入 SSM 退休指令数，r1 为临时寄存器。它尚未采用最终 WSE 机器码。通信不调用 socket 或运行接收轮询循环，退出仍走原有 ACRC。

| op | 模式 | r2、r3、r4、r5 的输入 | 完成条件 |
| --- | --- | --- | --- |
| 6 Subscribe | POST | Counter、累计目标、SPR | 命令入队且资源已预留 |
| 7 Wait | REQ + 发射屏障 | SPR | 消费事件，将 SPR 号写回 r2 |
| 8 WaitAny | REQ + 发射屏障 | 非零 SPR 掩码 | 消费就绪集合中编号最小的一项并返回编号 |
| 9 WriteNotify | REQ + release | 源、目标、节点及 Counter、形状 | 分配后返回 TransID，资源不足返回 64 位全 1 |
| 12 BSP | REQ + 发射屏障 | Slot | 到齐释放，返回 0 |

WriteNotify 的前两个操作数各用低 32 位表示本地字节地址，高 32 位表示相应行步长。r4 的低 8 位为目的节点，位 9…8 为 Counter。r5 的低 32 位为每行字节数，高 32 位为行数减一。总有效载荷为 1 B 至 128 KiB。[SoC 适配器](../model/adapters/ssm/channel.hpp)检查范围并转换成 CU 字段。无效编码、越界、重复占用 SPR 等是模拟器协议错误，尚无架构异常返回。

### 从分配到退休

1. 标量分配阶段按线程和 ROB 块记录标记，保存重命名后的源操作数引用。冲刷撤销标记。Wait、WaitAny 和 BSP 限制同线程年轻块和标量指令发射。WriteNotify 保留年轻访存和依赖 r2 的消费者，允许独立计算。Subscribe 无发射屏障。
2. 最老的不可回滚块在 Work 请求退休。只有到达此处的标记能在 Commit 送出，反压时保持载荷和块位置。release 利用现有 SSM 写缓冲排空和缓存写穿。阻塞期间所有核继续 Work/Xfer。
3. 每核共享一个请求口和一个应答口。请求包含 op、2 位 tid、8 位 tag、是否需应答和四个 64 位操作数。核锁存一次请求，适配器向 Node 保持请求直至接收，下一 Core 沿向核确认。POST 随后可退休。REQ 只提交一次，等待匹配 tid、tag 的 64 位结果。写回使用标记块 r2 对应的物理寄存器，并通过 IEX 的数据转发接口更新已捕获该源的队列项。确认和下一次提交分拍进行。
4. 每线程最多一条已提交未应答的 REQ。线程间轮转选择，允许跨线程乱序完成。显式协同块要求各 PE 到达同一 PC 和模式，由线程 0 提交一次并广播结果。独立指令使用各自的 Tag。Tag 在同线程完成前不会复用。DMA 在途数独立于指令在途数。

## 4. CU、事件和传输

[命令接口](../model/wse/command.py)用 `mode` 表示应答时机。设备无需识别指令来自 syscall 还是外部通道。

| 模式 | 使用场景 | 硬件完成条件 |
| --- | --- | --- |
| `POSTED` | 原生 Subscribe | 接受时预留资源，无返回包 |
| `EXECUTE` | 原生 WriteNotify、兼容 Subscribe、两种入口的 Wait、WaitAny 和 BSP | 命令执行或等到事件后由 CU 返回结果 |
| `TRANSMIT` | 兼容 Send | NI 送出最后一片时同步给出本地应答 |

`NodeDUT.output` 优先发送已排队的 CU 应答。兼容 Send 的末片通过本地 `Outbound.completion` 携带线程和标签。应答口被占用时，NI 保留该末片，仍可发送独立返回队列里的包。应答和末片在同一拍握手，只有 Tile 进入 TX Bridge。

- 命令 FIFO 和应答 FIFO 各 4 项。Subscribe 在握手时预留 SPR 和正在登记的 Counter，有序出队后写入目标。每核 4 个 SPR 和 4 个 32 位累计 Counter。重复使用 SPR 前必须消费原事件。数据先到时注册直接检查累计值，同拍到达时使用更新后的计数。
- Wait Table 每线程一项。Wait 和 BSP 出队入表后释放命令槽。每个 Core 沿轮查一个线程，命中且应答 FIFO 有空间时，消费一次事件并写入应答，优先于本拍命令出队。应答反压期间保留状态。BSP 使用按槽释放位，同一节点每个槽每轮只提交一次。
- DMA SQ 深度 8。发送侧用 32 位 TransID 的低 3 位索引在途槽，完整编号校验 ACK。下一槽尚忙或 SQ 满时原生 Send 返回全 1，软件只重试这种提交失败，既不分配编号也不发布分片。兼容入口等待资源。
- 读源按行和列递增，单个网络 Tile 最多 1024 B。Push 包的 offset 与 enables 的位 8…2 组成分片号，位 0 标记末片，位 1 保留。接收端按源节点和事务槽统计写完的分片。末片给出总数，全部提交后才发一次 Arrival 和一个 kind 5 ACK。允许末片先写完，依赖可靠、无重复传输。发送端收到 ACK 后回收槽位。
- **源区生命周期**　原生返回 TransID 仅代表受理。程序须保留源区到 DMA 读完，当前没有单独的本地完成查询指令。兼容入口的 Send 在最后一个分片进入 TX Bridge 后返回。接收端的 Wait 以目标 SRAM 写入为准，不负责使 SSM 已缓存的旧副本失效。

### 沿一条 65 B Push 读代码

运行 `python3 scripts/test.py --native --roundtrip`，查看 `build/native/single/timing-2/roundtrip-65/noc.log`。下表取默认频率下第一程的实测 tick。源核为 0，目标核为 1，每个 Core 周期有 40 tick。

| tick | 日志 | 状态由谁推进 |
| ---: | --- | --- |
| 3600 → 3640 | 核 1 `accept=6` → `issue=6` | CU 先预留 SPR，再登记订阅。POST 到此无需应答 |
| 4160 → 4200 | 核 1 `accept=7` → `issue=7` | Wait 进入线程 0 的等待项，命令 FIFO 可以继续出队 |
| 7120 → 7200 | 核 0 `issue=9` → `complete=9 result=0` → `resume=9` | DMA 分配 TransID 0，CU 返回编号，SSM 接收结果 |
| 7320 → 7640 | `tx` → `inject` → `eject` → `rx` | 两端 Bridge 和 Mesh 传输该分片 |
| 7680 → 7760 | 核 1 `write` 4 B、61 B → `arrival=0` | SRAM 跨行写入，RxEngine 确认事务 0 的分片已全部提交，向 CU 送一次通知 |
| 7840 → 7920 | 核 1 `wake` → `complete=7 result=2` → `resume=7` | CU 消费 SPR 2，经应答 FIFO 返回，SSM 接收结果 |
| 8120 | 核 0 `ack=0` | SQ 回收事务 0 的在途槽 |

由此可以分别定位源核取得编号、目标核解除等待、源端回收槽位三个时刻。双时钟 syscall 入口的同一用例在 tick 11520 同时出现 `tx=0` 和 `complete=9`，对应表中的 `TRANSMIT` 模式。

## 5. 数据通路与时钟

每节点 `ac.sync_mem` 共 102400 行，每行 1024 B，即 100 MiB。H/V 每条通道单次 1 至 256 B，入口预留返回容量。每个 Core 沿从 H、V、网络接收和 DMA 读源中轮转选择可服务的请求。单个事务依次经历选择、行访问、同步读捕获（仅读取）和完成。跨行逐段执行，写掩码按字节处理。控制器未做每拍接收一整行的流水化。双时钟的 `--latency` 按 Core 周期设置 H/V 入口延迟，旧模型按 NoC 周期设置，两者的总访存时延不可直接等同。

本地地址和指向本节点的全局地址直接进入 SRAM。远程 H/V 沿用 GlobalBase 和 Window，RREQ、WDAT 和 RDAT、WRSP 都经过 Mesh。TX 队列 4 项，返回队列 8 项，按包轮转。TX 无空位时远程请求让出仲裁，网络请求在开始服务前检查返回空间。RX 与 TX 之间仍共享物理路由资源，尚无独立虚通道或全网无死锁证明。

[NetworkBridge](../model/system/network_bridge.hpp)每节点维护 TX、RX 两个有界 FIFO。默认各 4 项，两级同步。写端握手占槽后，数据从严格晚于写入时刻的第 S 个读域沿起可见。读走后，信用从严格晚于读出时刻的第 S 个写域沿起可复用。Core 1.65 GHz 和 NoC 2 GHz 对应 40 和 33 tick，零相位时 TX 在 tick 0 写入，最早 tick 66 读走，tick 120 归还槽位。每方向 Link 按 64 B/NoC 拍序列化，1 KiB 每跳占 16 拍。Bridge 不重复收取序列化时间。

## 6. Host 调度、排空与调试

[Simulator](../model/system/simulator.cpp)使用[整数时钟](../model/system/clock.hpp)。每个 Core 沿先发布上一拍结果，所有活动核完成 Work 后才执行 Xfer。收集兼容命令后，[双域驱动](../model/adapters/pycircuit/split.cpp)冻结 Bridge 两端沿前状态。只在相应上升沿推进 Node 和 BSP 或 Mesh，最后统一提交读写意图。相同 tick 的数据和信用不能直通。BSP 使用已寄存的到达和释放信号。pyCircuit 由主线程驱动，`--jobs` 控制 SSM 并行度。

[SSM 回调适配器](../model/adapters/ssm/soc_endpoint.hpp)保留每拍 H/V 请求限制、入口延迟、容量和在途事务匹配。[Node 绑定](../model/adapters/pycircuit/node.cpp)在回调与引脚之间转换数据，按 DUT 给出的端口授权和应答推进队列。SRAM 选路、发送完成、DMA ACK、订阅计数和唤醒都由 pyCircuit 决定。`Fabric::observeCore` 和 `observeMesh` 单独记录握手与统计，估算出的链路占用不参与时序控制。

所有核停机后继续运行至 H/V 和应答、CU、DMA、Mesh、FIFO 与在途信用排空。就绪和已预留的 SPR 掩码单列。超时输出 PC、时刻、发送与接收占用、待唤醒线程、DMA 槽和 BSP 等状态。双域宿主支持 `--core-hz`、`--noc-hz`、`--core-phase`、`--noc-phase`、`--bridge-depth`、`--stages`。相位以 tick 计，`--depth` 单独设置 H/V 容量。测试脚本指定 `--check-serial` 时对照运行还会加 `--mesh-first`，交换同沿时两个域的求值次序。

## 7. 验收和对照

[存储测试](../tests/memory.cpp)覆盖跨行、掩码、异频和反压。[协议测试](../tests/split.cpp)覆盖信用时序、同拍订阅与到达、POST 反压、发送拥塞、末片完成与 CU 应答争用、独立等待、逆序分片、二维步长、SQ 满和槽位复用。[原生线程测试](../tests/native.py)验证错误路径、四线程独立结果和本地时序对 NoC 频率及相位的独立性。[原生压力测试](../tests/native_pressure.py)以 500 MHz NoC、单槽 Bridge 运行九次 8 KiB 传输，校验满队列失败、重试和 TransID 写回。仿真采用 GFIR 行为模型，CDC 不模拟亚稳态。

| 组别 | 入口 | 5×8 KV 每条 16 KiB 归约边 |
| --- | --- | --- |
| A | 旧模型 syscall | 16 次发送、16 个 Tile、16 次 Arrival |
| B | 双时钟 syscall | 同 A，DMA 从真实 SRAM 读源 |
| C | 双时钟原生 | 同 B，提交后返回 TransID |
| D | 双时钟原生大描述符 | 1 次发送、16 个 Tile、1 次 Arrival，订阅目标相应调整 |

`noc.log` 使用统一 tick。每次运行在数值检查前写出 [HTML 和 Perfetto 泳道图](../scripts/swimlanes.py)。Wait 从 CU 接受到 wake，Response 从 wake 到 CU 应答，原生入口还显示至 SSM 消费的区间。Mesh 按源节点展示注入至弹出的整体时间，含排队。链路占用在 `summary.json` 汇总。图中不推断核内计算、逐跳轨迹或逐指令退休时间。数值失败时只用于诊断，禁止把图或 PMU 当作数值通过证据。
