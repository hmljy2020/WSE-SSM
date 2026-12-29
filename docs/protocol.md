# 接口与时间语义

[接入架构图](architecture.md) 展示了节点内部连接、网格拓扑和双时钟调度流程。

## 分层

```text
BlockISA ELF
  └─ gfrun_core / SuperScalarNpuCore (gfsim_core)
       └─ SocEndpoint : soc_intf
            ├─ PV 装载、本地数据和功能 MMIO
            ├─ 时序 H/V 请求与响应
            └─ 可替换的客体命令服务
                  ↓
         Port / Crossing   ↔   Fabric
                                  └─ pyCircuit Mesh
                                       ├─ Endpoint / SSA / SHA / BSP
                                       ├─ Router / Link / FIFO
                                       └─ SramController → 行授权 → SRAM
```

[core.cpp](../model/adapters/ssm/core.cpp) 加载 ELF64 的 PT_LOAD 并清零 BSS。功能版使用原生 factory。时序版通过上游 C++ 构造函数传入 `core.soc_enable=true` 与 100 MiB 的 `core.wrapper_sram_bytes`，由原生 core_wrapper 发起访存。两个后端分别链接，使用同一个上游 [soc_intf.h](../external/SuperScalarModel/common_inc/soc_intf.h)。没有向子模块写入替代源文件。

每个节点只有一份 SRAM 字节存储，归宿主 Port 所有。pyCircuit 决定网格路由、接收、分行、行服务及事件时序。主线程按授权读写这份数组。PV 访问不计 H/V 请求，核模型决定哪些访问走 PV。发送命令从本地 SRAM 取源字节，源端这次快照没有额外的 SRAM 读端口竞争模型。接收端的数据提交由网格和行控制器计时。

## 时钟与并行

- `--core-hz 1650000000 --noc-hz 2000000000` 为默认值。整数时间单位是两个频率最小公倍数的倒数。默认 66 GHz，对应核周期 40 tick、NoC 周期 33 tick，1320 tick 内各有 33 和 40 个上升沿。仿真直接跳到下一个沿。
- `--core-phase`、`--noc-phase` 以 tick 指定首个上升沿，默认均为 0，范围为各自的一个周期内。最终时间戳包含该时刻各域的有效沿。复位发生在计数前。
- `--stages 2` 表示发送后严格晚于当前时刻的第 2 个目标域上升沿才可见。两个域同沿时先执行核，再推进 NoC，同沿新入队事务不能直接穿过 CDC。返回信用按反向时钟同步。队列模拟可见性和背压，不模拟亚稳态。
- 每核每条 H/V 通道有请求与应答队列，`--depth 8`。接收请求时预留应答额度，核取走应答后才能再次占用。时序请求的 `--latency L` 在同步后附加 L−1 个 NoC 周期，宿主默认 1，测试脚本默认 2。路由等待、目标行服务及应答跨域另计。
- `--jobs J` 默认 1。每个核由固定宿主线程负责。所有活动核完成 Work 且没有报错后才进入 Xfer，再由主线程收取命令和执行 NoC。停机节点仍参与转发。最后一个核退出后要检查未完成的 H/V 事务、通知和命令。`--limit` 默认 100000 个核沿。
- `--trace PATH` 单独记录按 tick 排序的命令完成和通知写回，便于逐字节比较串并行输出。H/V 统计从各核 PMU 与宿主交叉校验。打印的 `link_cycles` 是所有方向链路的占用拍数总和，多个链路可同时工作。

## 地址与包

每节点独立的本地空间为 [0, 100 MiB)。时序端口还接受 `0x100000000 + node * 0x8000000 + offset`，仅低 100 MiB 有效。PV 装载只访问本地。远程地址由接口级测试覆盖，现有 ELF 使用发送命令进行跨核通信。

| 操作 | 可见效果 |
| --- | --- |
| RREQ → RDAT | 目标 SRAM 读取 1 到 256 B，携带原事务标识返回数据 |
| WDAT → WRSP | 按相对起点的 256 位字节掩码写入，最后一行生效后应答。全零掩码仍返回 WRSP |
| WriteNotify | 1 到 1024 B，注入成功时发送方完成，接收端最后一次行写入才递增计数器 |
| Subscribe、Wait、WaitAny | 四个计数器和四个 SPR。WaitAny 从掩码内选择最低编号的已就绪 SPR 并消费 |
| BSP | 八个槽位，运行中的配置将所有已实例化的核加入每个槽位。未实例化的物理位置不参与 |

H/V 按 `(address / 128) % 2` 分流。交易以 `(src_id, txn_id)` 标识，宿主在接受时复制有效载荷和掩码。跨节点 RREQ、WDAT 及其应答都走网格。没有跨通道的顺序保证，后续读需观察先前写入时应先等待 WRSP。广播接口未实现。

节点编号为 `y * columns + x`。路由顺序为 X 后 Y，每方向 64 B/NoC 周期，按有效载荷向上取整。读请求和写应答各占一拍。路由器五输入轮询，链路和本地 FIFO 深度均为 2。每个节点每拍最多服务一个 1024 B 行片段。跨行写不具备整包原子性。等待事件期间保留偶数拍用于访存，BSP 使用全网一致的四拍窗口，前两拍用于到达与释放，后两拍允许访存。

## 两个客体控制入口

功能版 MMIO 从 `0x10000000` 开始，每 8 B 一个 32 位寄存器。下表地址均为字节偏移。每个核只允许一条未完成命令。填写字段后最后写 Cmd，轮询 Busy，完成后读取 Result。

| 偏移 | 字段 |
| --- | --- |
| 0、8、16、24 | Src、Dst、Peer、Length |
| 32、40、48、56 | Counter、Target、Spr、Cmd |
| 64、72、80、88 | Busy、Result、Mask、Slot |

命令号为 Subscribe 6、Wait 7、WaitAny 8、Send 9、BSP 12。功能版向 `0x10009000` 写入 `0x5555` 是原生整核测试结束信号。四 PE 必须先在客体程序内汇合。当前 exchange 和 KV 在所有 PE 完成写回后执行会合。任一 PE 提前结束的程序不能据此判断其他 PE 已完成。

时序核可将标量请求合并为缓存行访问。当前时序负载使用 `--service`，通过 SSM 现有 ACRC1 系统调用传递命令。每核独占一个非阻塞 Unix SOCK_SEQPACKET socketpair，客体在 0x1e080 读取其句柄。启动时保留 [0x1e000, 0x1e100)。客体以 write(64) 传出 96 B 的同布局描述符，以 read(63) 将 4 B 完成值读入 0x1e048，最后用 exit(93) 退出。四线程采用原生同步调用。轮询没有应答时 SSM 可能打印 errno 11。socket 只传控制，所有跨节点数据经过 pyCircuit。该控制序列的指令与轮询成本计入时序结果，未来原生 WSE 指令的开销需要重新测量。

## 缓存边界

接入层没有实现缓存一致性、snoop、flush 或 invalidate，也不修改 SSM 的缓存和寄存器。Wait 只保证对应通知在目标 SRAM 提交。核是否能重新加载已缓存地址由 SSM 决定。当前时序 exchange 使用首次读取的收件区。预热后再覆盖的独立诊断见[验证记录](validation.md)。
