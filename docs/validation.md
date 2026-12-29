# 验证记录

2026-12-29，Linux AArch64，Python 3.11.16，Clang 与 LLVM/MLIR 22.1.8，libstdc++ 14。源码版本为本工程 `05d44bf`，SSM `050c0a7bdddd1d2e4bebd1c6470e839457088dda`，pyCircuit `152593da6816b02f78f83dc552c3c1baf398bb19`。

## 通过的检查

在工作目录和全新本地克隆中分别执行 [README](../README.md) 的构建和 CTest 命令，两处均通过 8/8。干净克隆使用本地 Git 对象初始化固定的两个子模块，独立编译 SDK、网格、核模型和宿主。未验证从远端下载的权限。两个子模块的 Git 工作树保持干净。

- memory 校验同频和异频、单槽队列、应答背压、两个源复用编号、远程跨行、稀疏及全零掩码、Wait 和 BSP 阻塞期间的访存。
- sources 逐字节核验全部 391 份 ELF。另行执行了 `python3 scripts/topology.py --check`、Black、Ruff 和 clang-format 检查。
- roundtrip 用独立数据生成器校验 65 B 与 1024 B 跨行往返、同频和异频、非零相位、串并行时钟计数及事件。
- functional、timing 和 exchange 覆盖功能往返、九核环归约与 FFN、时序往返、双核四 PE 交换和串行对照。
- native 运行上游 gfrun_core_hosted、gfsim_core_wrapper 和 gfsim_core_boot。direct_boot 将上游 matmul_fp8_directboot.elf 直接加载到四 PE 时序宿主，仅检查启动、访存排空和正常退出。
- 独立构建并执行上游 WSE-Lite 的 3×3 和 5×8 build.sh 与 verify.py，均通过。当前集成使用 GFIR 行为级 C++，未进行 RTL 仿真或物理 CDC 签核。

### 40 核扩展检查

使用 [README 的命令](../README.md#运行与校验)，另执行 `python3 scripts/test.py --exchange 40 --jobs 20 --check-serial`。默认频率和两级同步。所有行的串并行快照、NoC 事件文件和模型计数器一致。墙钟时间为一次测量，期间有其他构建或测试并行执行。

| 负载 | 宿主线程 | 并行 / 串行用时 | 核步数或周期 | NoC 周期 | 通知包 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 功能 Ring | 16 | 24.26 / 26.61 s | 5929 步 | 7186 | 1560 |
| 功能 FFN | 16 | 5.27 / 6.17 s | 1322 步 | 1602 | 440 |
| 功能 KV | 20 | 12.83 / 15.33 s | 3096 步 | 3752 | 624 |
| 功能四 PE 交换 | 20 | 1.27 / 1.82 s | 266 步 | 322 | 160 |
| 时序四 PE 交换 | 20 | 17.65 / 49.91 s | 1074 周期 | 1301 | 160 |

功能 FFN 为 16 个 token，16 → 640 → 16，含 ReLU，检查所有分片、11 轮归约与完整输出。KV 投影为 FP32 [8,5120] × [5120,512]，K 按 40 核拆分，N 按四个硬件线程拆分，逐节点检查局部乘积、左右子树和根节点 4096 个结果。

时序交换有 160 个活跃硬件线程，实际发送 163840 B，312 跳，4992 个累计链路占用周期，退休 65555 条指令。最后一个时刻为 42920 tick，约 650.30 ns。此测量包含当前 guest 控制指令和轮询的成本。它验证了该通信程序的行为，不能用于推导 FFN 或 KV 的算力。

## 保留的失败诊断

以下命令各自应独立执行。它们保留正常的正确性判据，当前依赖版本均返回非零，未计入通过的 CTest。

```bash
python3 tests/matmul.py
python3 scripts/test.py --timing --ffn --jobs 4
python3 scripts/test.py --timing --kv --jobs 20
python3 scripts/test.py --timing --warm-inbox --jobs 2 --check-serial
python3 scripts/test.py --regression --jobs 2 --check-serial
```

1. **原生单核矩阵乘**。使用 SSM 自带 LoopbackSoc 和单 PE gfsim_core，完全脱离联合宿主和 NoC。从功能 FFN 的 ELF 取两个输入，执行两条 TLOAD、TMATMUL.F32 和 TSTORE，178 周期正常退出，31 个应答排空。首元素为 0.71875，独立参考为 −1.484375，256 个 FP32 均不符。原生输出 1 KiB 与九核时序 FFN 核 0 在 0x21000 的第一层结果逐字节相同。相同位置的功能输出与参考逐字节相同。该复现可用于定位 SSM 的布局转换路径，尚未确定具体内部根因。
2. **时序 FFN 与 KV**。九核 FFN 传递 36 包，首个偏差字节为 0x21002。40 核 KV 完成 624 包、16733 个核周期和 20282 个 NoC 周期，根节点 4095/4096 个 FP32 不符。此轮每核都有四线程退休，但 40 个节点均未测得多个物理 Cube 并行忙碌。两项的时序结果只用于定位问题。
3. **热收件区**。两个节点先读取各自 4 KiB 的收件区，再经 BSP、远端发送、Wait 后复制到另一块初始值为 0x5a 的区域。两端收件区均逐字节匹配对端发来的数据，复制结果却均为旧值 0xa5。缓存可见性留给上游核模型。接入层没有代替核更新副本。
4. **历史四 PE 独立停机**。标量与 Tile 回归及失败码传播通过。原生 TEST_FINISHER 采用整核结束语义，历史用例期望 PE0 结束块中的后续写入，实测首字为 10，期望 11。独立 PE 退出不在当前接口保证内。常规四 PE 负载在结束前先完成客体同步。
