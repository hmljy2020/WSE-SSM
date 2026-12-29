# WSE-SSM 裸机负载

每个子目录保存可直接运行的 BlockISA ELF，包含指令、参数和输入数据。
按核编号排序传入，四十核文件名使用两位编号。双核回归的两个节点复用同一份 ELF，各自拥有独立 SRAM。

以下目录名默认指功能版。时序版位于 [timing](timing/)，采用 ACRC1 服务协议。三项 regression 仅用于功能版。

| 负载 | ELF 文件 | 验证内容 | 每核 SRAM 快照 |
| --- | --- | --- | --- |
| [roundtrip-65](roundtrip-65/) | `core0.elf` 至 `core1.elf` | 65 B 跨行写入、回传和 WaitAny | 4104 B |
| [roundtrip-1024](roundtrip-1024/) | `core0.elf` 至 `core1.elf` | 1024 B 跨行写入、回传和 WaitAny | 4104 B |
| [ring-9](ring-9/) | `core0.elf` 至 `core8.elf` | 3×3 Mesh 的 8 轮归约 | 14336 B |
| [ring-40](ring-40/) | `core00.elf` 至 `core39.elf` | 5×8 Mesh 的 39 轮归约 | 46080 B |
| [ffn-9](ffn-9/) | `core0.elf` 至 `core8.elf` | 16 → 144 → 16 的两层 FFN | 16384 B |
| [ffn-40](ffn-40/) | `core00.elf` 至 `core39.elf` | 16 → 640 → 16 的两层 FFN | 30720 B |
| [kv-40](kv-40/) | `core00.elf` 至 `core39.elf` | 40 核 × 4 PE 的 KV 投影，归约至核 0 | 339968 B |
| [regression-tiles](regression-tiles/) | `core0.elf` | 标量写与 Tile 读的一致性、M16 加法、N8 矩阵乘 | 14976 B |
| [regression-pe](regression-pe/) | `core0.elf` | 历史独立停机假设，当前原生核在首个 finisher 就整核停止 | 16 B |
| [regression-failure](regression-failure/) | `core0.elf` | PE0 报错时整次仿真应失败 | 无 |
| [exchange-2](exchange-2/)、[exchange-9](exchange-9/)、[exchange-40](exchange-40/) | 每核一份 | 四个 PE 各复制 1 KiB，再发送给下一节点并读回前一节点的数据 | 20608 B |
| [timing/warm-inbox](timing/warm-inbox/) | 两份 | 在远端覆盖前读取收件区，检测核再次加载时的可见性 | 24704 B |

## 直接运行

从仓库根目录执行。每个进程依次接收按节点编号排列的 ELF。可在最后追加起始地址、长度、输出前缀以保存每个节点的 SRAM 片段。

```bash
build/bin/wse-ssm --nodes 2 workloads/roundtrip-65/core*.elf 0x20000 4104 build/ram
build/bin/wse-ssm-5x8 --jobs 20 --four-pe workloads/kv-40/core*.elf
build/bin/wse-ssm-5x8-timing --jobs 20 --four-pe --service --latency 2 \
    --trace build/exchange.log workloads/timing/exchange-40/core*.elf
```

功能版使用 MMIO 与整核 test finisher。时序版服务 ELF 必须配合 `--service`。原生 SSM 直接启动、自行退出且不使用服务的程序可省略该选项。使用 [测试脚本](../scripts/test.py) 获得独立数值校验。

## 重新生成

```bash
python3 scripts/generate.py --check
python3 scripts/topology.py --check
```

去掉 `--check` 会重建并写回对应的文件。ELF 生成仅依赖 Python 标准库。网格生成还使用 Black 24.10.0 和 clang-format 21.1.8。代码与原始输入位于 [scripts/asm](../scripts/asm/)，随机数种子固定。每份 ELF 包含独立的 RX、RW 段，入口为 0x1000，测试数据从 0x20000 开始。
