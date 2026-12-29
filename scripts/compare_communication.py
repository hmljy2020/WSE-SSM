"""Compare split communication runs, including every byte of every data dump."""

from argparse import ArgumentParser
from html import escape
from json import dumps, loads
from os import environ
from pathlib import Path
from statistics import mean

from swimlanes import intervals

ROOT = Path(__file__).resolve().parents[1]
GROUPS = {
    "A": ("基线 syscall", ""),
    "B": ("双时钟 syscall", "split"),
    "C": ("原生指令", "native/single"),
    "D": ("原生 16 KiB", "native/large"),
}


def compare(build, case, latency):
    data = []
    baseline = None
    traffic = None
    for group, (label, prefix) in GROUPS.items():
        if group == "D" and case != "kv-40":
            continue
        path = build / prefix / f"timing-{latency}" / case
        if group == "A" and not (path / "summary.json").exists():
            continue
        stats = loads((path / "summary.json").read_text())
        host = loads((path / "host.json").read_text())
        count = len(stats["cores"])
        dumps_by_core = [(path / f"ram{i}.bin").read_bytes() for i in range(count)]
        if not all(dumps_by_core):
            raise ValueError(f"{path} contains an empty SRAM dump")
        current = [stats[k] for k in ("tiles", "payload_bytes", "core_hz", "noc_hz")]
        if baseline is None:
            baseline, traffic = dumps_by_core, current
        if traffic != current or len(baseline) != count:
            raise ValueError(f"workloads or clock rates differ in {case}")
        for i, (actual, reference) in enumerate(
            zip(dumps_by_core, baseline, strict=True)
        ):
            if actual != reference:
                raise ValueError(f"{case} group {group} core {i} differs from baseline")
        wait = []
        mesh = []
        if group != "A":
            for _, _, stage, a, b, _ in intervals(path / "noc.log"):
                cycles = (b - a) / stats["core_period"]
                if stage == "Wait":
                    wait.append(cycles)
                if stage == "Mesh":
                    mesh.append(cycles)
            if len(mesh) != stats["tiles"] or stats["descriptors"] != stats["arrivals"]:
                raise ValueError(f"{case} group {group} incomplete transfers")
        data.append(
            dict(
                case=case,
                group=group,
                label=label,
                cores=count,
                cycles=stats["core_cycles"],
                tiles=stats["tiles"],
                bytes=stats["payload_bytes"],
                arrivals=stats.get("arrivals"),
                commands=stats.get("commands"),
                wait=mean(wait) if wait else None,
                mesh=mean(mesh) if mesh else None,
                instructions=sum(c["insts"] for c in stats["cores"]),
                wall=host["wall_seconds"],
                rss=host["peak_rss_kib"] / 1048576,
                output=(
                    (path / "output.csv").is_file()
                    if case.startswith(("ffn-", "kv-"))
                    else None
                ),
                path=path.relative_to(build).as_posix(),
            )
        )
    return data


def page(groups):
    parts = [
        """<!doctype html><html lang="zh"><meta charset="utf-8">
<title>WSE · 通信对照</title>
<style>
body{background:#f1f5f8;color:#1a3547;margin:3vw;font:15px system-ui}h2{margin:30px 0 10px}
div{overflow:auto;border-radius:10px}table{background:#fff;white-space:nowrap;border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}
td,th{padding:12px 14px;text-align:right;border-bottom:1px solid #e4ebef}
th{background:#173f51;color:white;font-size:13px}td:first-child,th:first-child{text-align:left}
a{color:#046e85}small{color:#657883}b{color:#a03826}td:nth-child(2){font-weight:700}
</style><h1>WSE · 通信对照</h1>
<p>各组逐核 SRAM 数据段一致。正确性以各次测试退出状态为准。矩阵负载通过独立数值校验后才发布 CSV。</p>
<small>耗时以 Core 拍计。Wait 为接受到唤醒的平均时长，Mesh 为单个 Push 分片注入到弹出的平均时长。两者可能重叠。横线表示没有对应观测。</small>"""
    ]
    for runs in groups:
        first = runs[0]
        parts.append(
            f"""<h2>{escape(first['case'])}　<small>{first['cores']} 核 · {first['tiles']} tiles · {first['bytes']:,} B</small></h2>
<div><table><tr><th>模式</th><th>Core 拍</th><th>退休指令</th><th>CU 命令</th><th>Arrival</th><th>Wait</th><th>Mesh</th><th>墙钟 s</th><th>RSS GiB</th><th>矩阵输出</th><th>追踪</th></tr>"""
        )
        peak = max(r["cycles"] for r in runs)
        for r in runs:
            folder = escape(r["path"], quote=True)
            trace = (
                "—"
                if r["group"] == "A"
                else f'<a href="{folder}/swimlanes.html">泳道图</a> · <a href="{folder}/swimlanes.json">Perfetto</a>'
            )
            output = (
                "—"
                if r["output"] is None
                else (
                    f'<a href="{folder}/output.csv">CSV</a>'
                    if r["output"]
                    else "<b>未发布</b>"
                )
            )
            pct = 100 * r["cycles"] / peak
            parts.append(
                f"""<tr><td>{r['group']} · {r['label']}</td>
<td style="background:linear-gradient(to right,#bce1da {pct}%,transparent {pct}%)">{r['cycles']:,}</td><td>{r['instructions']:,}</td>"""
            )
            for k in ("commands", "arrivals", "wait", "mesh", "wall", "rss"):
                value = r[k]
                cell = (
                    "—"
                    if value is None
                    else (
                        f"{value:,.2f}"
                        if k in ("wait", "mesh", "wall", "rss")
                        else str(value)
                    )
                )
                parts.append(f"<td>{cell}</td>")
            parts.append(f"<td>{output}</td><td>{trace}</td></tr>")
        parts.append("</table></div>")
    return "".join(parts) + "</html>"


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument(
        "cases",
        nargs="+",
        choices=[
            "roundtrip-65",
            "roundtrip-1024",
            "exchange-2",
            "exchange-40",
            "ffn-9",
            "ffn-40",
            "kv-40",
        ],
    )
    parser.add_argument("--latency", type=int, default=2)
    args = parser.parse_args()
    build = Path(environ.get("WSE_BUILD", ROOT / "build"))
    groups = [compare(build, case, args.latency) for case in args.cases]
    (build / "communication.json").write_text(
        dumps(groups, indent=2, ensure_ascii=False) + "\n"
    )
    result = build / "communication.html"
    result.write_text(page(groups))
    print(
        f"Matched all SRAM data dumps for {len(groups)} workloads. Report in {result}"
    )
