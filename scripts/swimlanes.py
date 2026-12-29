"""Render split NoC logs as self-contained HTML and Perfetto trace events."""

from collections import defaultdict, deque
from html import escape
from json import dumps, loads
from pathlib import Path
from sys import argv

OPS = {6: "Subscribe", 7: "Wait", 8: "WaitAny", 9: "WriteNotify", 12: "BSP"}
STAGES = {
    "Backpressure": "#d3424b",
    "Command": "#4564ae",
    "Wait": "#dd882f",
    "BSP": "#9158b4",
    "Response": "#387a61",
    "DMA + TX queue": "#237aab",
    "TX CDC": "#60aee4",
    "Mesh": "#185a75",
    "RX CDC": "#a188d1",
    "SRAM write": "#078378",
    "Arrival": "#bd3662",
    "ACK": "#667681",
}


def intervals(path):
    """Pair fragments in XY delivery order. CU wakeups share a response FIFO."""
    fifo = defaultdict(deque)
    active, blocked = {}, {}
    for line in path.read_text().splitlines():
        tick, node, event, *rest = line.split()
        t = int(tick)
        i = int(node.split("=")[1])
        k, num = event.split("=")
        v = int(num)
        d = {a: int(b) for a, b in (item.split("=") for item in rest)}
        thread = d.get("tid", 0)
        tag = d.get("tag", 0)
        key = i, thread, tag
        packet = i, v
        if k == "blocked":
            blocked.setdefault(key, t)
        elif k == "accept":
            if key in blocked:
                yield i, 0, "Backpressure", blocked.pop(key), t, OPS[v]
            fifo["cmd", i].append((t, v, thread, tag))
            if v in (7, 8, 12):
                active[key] = t
        elif k == "issue":
            start, op, tid, token = fifo["cmd", i].popleft()
            if op != v:
                raise ValueError("CU issued a command out of order")
            yield i, 0, "Command", start, t, f"{OPS[v]} · T{tid} tag {token}"
        elif k == "wake":
            fifo["wake", i].append(t)
        elif k == "complete" and v in (7, 8, 12):
            wake = fifo["wake", i].popleft()
            name = f"{OPS[v]} · T{thread} tag {tag}"
            yield i, 1, "BSP" if v == 12 else "Wait", active.pop(key), wake, name
            yield i, 1, "Response", wake, t, name + " · CU"
        elif k == "resume":
            yield i, 1, "Response", fifo[
                "rsp", key
            ].popleft(), t, f"{OPS[v]} · T{thread} tag {tag} · SSM"
        elif k == "source":
            fifo["src", packet].append(t)
        elif k == "tx":
            yield i, 2, "DMA + TX queue", fifo[
                "src", packet
            ].popleft(), t, f"ID {v} · {d['bytes']} B"
            fifo["tx", packet].append(t)
        elif k == "inject":
            dest = d["peer"]
            yield i, 2, "TX CDC", fifo["tx", packet].popleft(), t, f"ID {v} → {dest}"
            fifo["mesh", i, dest, v].append(t)
        elif k == "eject":
            src = d["from"]
            yield src, 3, "Mesh", fifo[
                "mesh", src, i, v
            ].popleft(), t, f"ID {v} · {src} → {i}"
            fifo["rx", src, i, v].append(t)
        elif k == "rx":
            src = d["from"]
            yield i, 4, "RX CDC", fifo["rx", src, i, v].popleft(), t, f"ID {v} ← {src}"
            active["write", i] = t
        elif k == "write":
            yield i, 4, "SRAM write", active[
                "write", i
            ], t, f"ID {d['txn']} · {v:#x} · {d['bytes']} B"
            active["write", i] = t
        elif k in ("arrival", "ack"):
            yield i, 4 if k == "arrival" else 2, (
                "Arrival" if k == "arrival" else "ACK"
            ), t, t, f"ID {v}"
        if k == "complete":
            fifo["rsp", key].append(t)
    waiting = any(k[0] != "write" for k in active)
    if blocked or waiting or any(q for k, q in fifo.items() if k[0] != "rsp"):
        raise ValueError(f"incomplete communication trace in {path}")


def render(folder, stats):
    spans = list(intervals(folder / "noc.log"))
    period = stats["core_period"]
    scale = 1e6 / (period * stats["core_hz"])
    labels = ["CU", "Wait / BSP", "DMA / TX", "Mesh", "RX / SRAM"]
    # Overlapping packets and threads get distinct sub-lanes in both exports.
    ends = defaultdict(list)
    rows = []
    events = []
    for i, lane, k, a, b, detail in sorted(spans, key=lambda x: x[3]):
        lanes = ends[i, lane]
        index = next((j for j, end in enumerate(lanes) if end <= a), len(lanes))
        if index == len(lanes):
            lanes.append(0)
        lanes[index] = b
        y = i, lane, index
        rows.append([y, k, a, b, detail])
    names = sorted({tuple(r[0]) for r in rows})
    rank = {name: i for i, name in enumerate(names)}
    tracks = []
    for i, lane, j in names:
        title = f"{i:02}   {labels[lane]}" + (f"  · {j+1}" if j else "")
        tracks.append([title, i])
        events.append(
            dict(
                name="thread_name",
                ph="M",
                pid=1,
                tid=len(tracks),
                args=dict(name=title),
            )
        )
    for row in rows:
        y, k, a, b, detail = row
        row[0] = rank[y]
        events.append(
            dict(
                name=k,
                pid=1,
                tid=row[0] + 1,
                ts=a * scale,
                args=dict(detail=detail, start_tick=a, end_tick=b),
                **(dict(ph="X", dur=(b - a) * scale) if b > a else dict(ph="i", s="t")),
            )
        )
    (folder / "swimlanes.json").write_text(
        dumps(dict(traceEvents=events, displayTimeUnit="ns"))
    )
    case = folder.parent if folder.name == "serial" else folder
    modes = {"single": "Native", "large": "Native 16 KiB", "split": "Split"}
    mode = modes.get(case.parent.parent.name, "Split")
    title = escape(f"{mode} / {case.name} · {stats['backend']}")
    unit = "Core cycle" if stats["backend"] == "gfsim_core" else "Functional step"
    data = dict(
        period=period, end=stats["ticks"], tracks=tracks, rows=rows, colors=STAGES
    )
    text = HTML.replace("@TITLE@", title).replace(
        "@DATA@", dumps(data, ensure_ascii=False)
    )
    text = text.replace("@UNIT@", unit).replace(
        "@SUMMARY@",
        f"{len(stats['cores'])} nodes　{stats['core_cycles']:,} {unit}s　{stats['tiles']:,} tiles　{stats['payload_bytes']:,} B　{stats['arrivals']:,} arrivals",
    )
    (folder / "swimlanes.html").write_text(text)


HTML = """<!doctype html><html lang="zh"><meta charset="utf-8"><title>@TITLE@</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#f3f6f9;color:#18364c;font:14px system-ui}
header{padding:18px 24px 10px}h2{margin:0 0 6px;font-size:19px}small{color:#54697e}
nav,#legend{display:flex;align-items:center;gap:12px;flex-wrap:wrap;margin-top:12px}
#legend{font-size:12px}b{display:inline-block;height:10px;width:10px;border-radius:3px;margin-right:5px}
main{position:relative;overflow:auto;background:white;margin:0 20px;border:1px solid #d6dfe6}
#area{position:relative}#axis,#labels{position:sticky;background:#eff4fa;z-index:2;font:12px monospace}
#axis{top:0;height:25px}#labels{left:0;width:134px;white-space:pre;line-height:21px}
#axis span,#plot,i{position:absolute}#axis span{top:5px}#plot{top:25px;left:134px}
i{height:15px;min-width:2px;border-radius:2px;cursor:crosshair}i:hover{outline:2px solid #163547;z-index:1}
#tip{font:13px monospace;color:#105b67}button,select{padding:4px 8px}
</style><header><h2>@TITLE@</h2>@SUMMARY@　<small>只展示通信。空白区不代表核空闲。数值校验见测试结果。</small>
<div id="legend"></div><nav>@UNIT@　<select id="filter"><option value="-1">所有节点</option></select>
<button id="fit">全部时间</button><button id="focus">通信区间</button>缩放<input type="range" id="zoom" min="0" max="8" step=".25" value="0">
<span id="tip">悬停查看起止拍和事务</span></nav></header>
<main><div id="area"><div id="axis"></div><div id="labels"></div><div id="plot"></div></div></main>
<script>
const d=@DATA@, $=id=>document.getElementById(id), view=document.querySelector("main");
const rows=d.rows, p=d.period;
for(const [key,c] of Object.entries(d.colors))$('legend').innerHTML+='<span><b style="background:'+c+'"></b>'+key+'</span>';
for(const i of new Set(d.tracks.map(r=>r[1])))$('filter').add(new Option("Node "+i,i));
let crop=true;
function paint(){
 view.style.height=Math.max(240,innerHeight-view.offsetTop-16)+"px";
 let pick=+$('filter').value, y={}, n=0, labels="";
 d.tracks.forEach(([name,i],k)=>{if(pick<0||i==pick){y[k]=n++; labels+='<div style="padding-left:10px;background:'+(i%2?'#edf3fa':'#f8fafb')+'">'+name+'</div>'}});
 $('labels').innerHTML=labels;
 let list=rows.filter(r=>r[0] in y);
 let start=0,end=d.end;
 if(crop&&list.length){start=Math.max(0,Math.min(...list.map(r=>r[2]))-4*p);end=Math.max(...list.map(r=>r[3]))+4*p}
 let width=(view.clientWidth-160)*2**(+$('zoom').value), scale=width/Math.max(1,end-start);
 $('area').style.width=width+134+"px";
 let step=10**Math.ceil(Math.log10(75/(p*scale)));
 if(step*p*scale>380)step/=5;else if(step*p*scale>175)step/=2;
 let axis="";
 for(let x=Math.ceil(start/p/step)*step;x<end/p;x+=step)axis+='<span style="left:'+(134+(x*p-start)*scale)+'px">'+ +x.toFixed(2)+'</span>';
 $('axis').innerHTML=axis;
 let plot=$('plot');
 plot.style.cssText='width:'+width+'px;height:'+n*21+'px;background:repeating-linear-gradient(#dce5ed 0 1px,transparent 1px 21px)';
 plot.innerHTML=list.map(([track,k,a,b,desc])=>'<i data-info="'+d.tracks[track][0]+' · '+k+' · '+desc+' | '+(a/p).toFixed(2)+' – '+(b/p).toFixed(2)+' ('+((b-a)/p).toFixed(2)+' @UNIT@s)" style="background:'+d.colors[k]+';top:'+(y[track]*21+3)+'px;left:'+((a-start)*scale)+'px;width:'+((b-a)*scale)+'px"></i>').join('');
}
$('plot').onmouseover=e=>{if(e.target.dataset.info)$('tip').textContent=e.target.dataset.info};
$('zoom').oninput=paint;$('filter').onchange=paint;
for(const key of ['fit','focus'])$(key).onclick=()=>{crop=key=='focus';$('zoom').value=0;view.scrollLeft=0;paint()};
window.onresize=paint;paint();
</script></html>"""

if __name__ == "__main__":
    for folder in map(Path, argv[1:]):
        render(folder, loads((folder / "summary.json").read_text()))
