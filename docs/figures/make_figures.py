"""Generate the figures in docs/figures/.

    .venv/bin/python docs/figures/make_figures.py

For each of the four reference systems three figures are produced (SVG + PNG):

  <sys>_original  – the original system's own pipeline (hand-written from reading 3rdMem/ source)
  <sys>_plugins   – the GenMem form: the append-only message queue and every Plugin with its rules
                    and subscriptions (generated from systems/<sys>/<sys>.yaml)
  <sys>_flow      – per operation, the rule-level message flow through the queue
                    (generated from systems/<sys>/<sys>.yaml)
"""
from __future__ import annotations

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

from draw import Canvas, Graph, fix, legend, section, text_w, title, wrap  # noqa: E402
from genmem.spec import ERROR_SUFFIX, flow_edges, load_system  # noqa: E402

from originals import ORIGINALS  # noqa: E402

SYSTEMS = {
    "mem0": ("Mem0 2.2.1", "systems/mem0/mem0.yaml"),
    "hindsight": ("Hindsight 1.3.1", "systems/hindsight/hindsight.yaml"),
    "honcho": ("Honcho 3.8.0", "systems/honcho/honcho.yaml"),
    "letta": ("Letta 0.16.8", "systems/letta/letta.yaml"),
}

KIND_CN = {"gate_in": "门控（发）", "gate_out": "门控（收）", "view": "View", "exec": "执行"}
KIND_COL = {"gate_in": ("#dbeafe", "#2563eb"), "gate_out": ("#dcfce7", "#16a34a"),
            "view": ("#fef3c7", "#d97706"), "llm": ("#fce7f3", "#db2777"), "exec": ("#ede9fe", "#7c3aed")}


def style_of(p) -> str:
    if p.kind == "exec":
        return "llm" if p.engine == "llm" else "exec"
    return p.kind


def save(cv: Canvas, name: str):
    with open(os.path.join(HERE, name + ".svg"), "w", encoding="utf-8") as f:
        f.write(cv.svg())
    cv.png(os.path.join(HERE, name + ".png"))
    print(f"  {name}: {cv.w:.0f}x{cv.h:.0f}")


def short_when(w) -> str:
    s = str(w).replace("${", "").replace("}", "")
    return s if len(s) <= 46 else s[:44] + "…"


# =========================================================================== queue + plugins
def plugin_box_lines(p):
    """(header, subheader, [rule lines]) for one plugin box."""
    if p.kind == "gate_in":
        lines = []
        for name, op in p.operations.items():
            params = ", ".join(k + ("?" if d.get("optional") else "") for k, d in op.input.items())
            lines.append(f"• {name}({params})" + (f"  ⏲ 每 {op.schedule.get('every')}s" if op.schedule else ""))
        return p.name, KIND_CN[p.kind] + " · 上层操作", lines
    if p.kind == "view":
        st = p.storage or {}
        idx = ["SQLite"] + (["向量"] if any(t.rstrip("?") == "vector" for t in p.node.values()) else []) \
            + (["FTS5"] if st.get("text") else [])
        sub = f"View · {'Graph' if p.structure == 'graph' else 'List'}[Node] · {len(p.node)} 字段 · {'+'.join(idx)}"
        if p.edges:
            sub += " · 边: " + "/".join(e["type"] for e in p.edges)
    elif p.kind == "exec":
        sub = f"执行 · {p.engine}" + (f" · {p.config.get('model')}" if p.config.get("model") else "")
    else:
        sub = KIND_CN[p.kind]
    lines = []
    for r in p.rules:
        srcs = " | ".join(f"{a}.{b}" for n in r.needs for a, b in [n.sources[0]] if len(n.sources) == 1) if all(
            len(n.sources) == 1 for n in r.needs) else ", ".join(" | ".join(f"{a}.{b}" for a, b in n.sources) for n in r.needs)
        if all(len(n.sources) == 1 for n in r.needs):
            srcs = ", ".join(f"{n.plugin}.{n.rule}" for n in r.needs)
        tag = "（条件）" if r.when is not None else ""
        target = f" ⇒ 返回 {r.returns_for}" if r.returns_for else ""
        lines.append(f"• {r.name}{tag}{target}  ← {srcs}")
    return p.name, sub, lines


def draw_plugin_box(cv, p, x, y, w, measure_only=False):
    name, sub, lines = plugin_box_lines(p)
    fill, stroke = KIND_COL[style_of(p)]
    body = [l2 for l in lines for l2 in wrap(fix(l), 12, w - 24)]
    subl = wrap(fix(sub), 12, w - 24)
    h = 16 + 22 + len(subl) * 17 + 6 + len(body) * 17 + 10
    if measure_only:
        return h
    cv.add("rect", x=x, y=y, w=w, h=h, r=10, fill="#ffffff", stroke=stroke, sw=1.6)
    cv.add("rect", x=x, y=y, w=w, h=30 + len(subl) * 17, r=10, fill=fill, stroke=stroke, sw=1.6)
    cv.add("text", x=x + 12, y=y + 17, s=name, size=15, bold=True, align="l")
    for i, s in enumerate(subl):
        cv.add("text", x=x + 12, y=y + 36 + i * 17, s=s, size=12, color="#444", align="l")
    ty = y + 30 + len(subl) * 17 + 14
    for s in body:
        cv.add("text", x=x + 12 + (0 if s.startswith("•") else 10), y=ty, s=s, size=12, color="#222", align="l")
        ty += 17
    return h


def fig_plugins(key):
    label, path = SYSTEMS[key]
    sysm = load_system(os.path.join(ROOT, path))
    cv = Canvas()
    y = title(cv, 0, 0, f"{label} — GenMem 形式：消息队列 + Plugin",
              [f"由 {path} 自动生成。所有 Plugin 只通过只追加的消息队列协作：规则按 <plugin>.<rule> 订阅消息（← 后为订阅的来源，"
               "“|” 为多来源），触发后向队列发出一条输出消息。",
               "门控（发）把上层调用写成第一条消息（新 op_id）；门控（收）等到同一 op_id 的结果消息后返回给上层。"])
    y = legend(cv, 0, y, [("gate_in", "门控（发）"), ("view", "View（私有存储）"), ("llm", "执行 · llm"),
                          ("exec", "执行 · embedding / rrf / rerank / transform"), ("gate_out", "门控（收）")])
    top = [p for p in sysm.plugins if p.kind == "gate_in"] + [p for p in sysm.plugins if p.kind == "exec"]
    bottom = [p for p in sysm.plugins if p.kind == "view"] + [p for p in sysm.plugins if p.kind == "gate_out"]
    W, gap = 330, 26
    ncol = max(len(top), len(bottom))
    total_w = ncol * W + (ncol - 1) * gap
    th = [draw_plugin_box(cv, p, 0, 0, W, True) for p in top]
    bh = [draw_plugin_box(cv, p, 0, 0, W, True) for p in bottom]
    y += 10
    row1_bottom = y + max(th)
    arrow_len = 46
    band_y = row1_bottom + arrow_len
    band_h = 64
    row2_top = band_y + band_h + arrow_len

    def xs(n):
        start = (total_w - (n * W + (n - 1) * gap)) / 2
        return [start + i * (W + gap) for i in range(n)]

    for p, h, x in zip(top, th, xs(len(top))):
        draw_plugin_box(cv, p, x, row1_bottom - h, W)
        cx = x + W / 2
        cv.add("path", pts=[(cx - 18, row1_bottom + 2), (cx - 18, band_y - 2)], color="#2563eb")
        cv.add("text", x=cx - 26, y=(row1_bottom + band_y) / 2, s="发", size=12, color="#2563eb", align="r")
        if p.kind != "gate_in":
            cv.add("path", pts=[(cx + 18, band_y - 2), (cx + 18, row1_bottom + 2)], color="#16a34a")
            cv.add("text", x=cx + 26, y=(row1_bottom + band_y) / 2, s="收", size=12, color="#16a34a", align="l")
    for p, h, x in zip(bottom, bh, xs(len(bottom))):
        draw_plugin_box(cv, p, x, row2_top, W)
        cx = x + W / 2
        cv.add("path", pts=[(cx - 18, band_y + band_h + 2), (cx - 18, row2_top - 2)], color="#16a34a")
        cv.add("text", x=cx - 26, y=(band_y + band_h + row2_top) / 2, s="收", size=12, color="#16a34a", align="r")
        if p.kind != "gate_out":
            cv.add("path", pts=[(cx + 18, row2_top - 2), (cx + 18, band_y + band_h + 2)], color="#2563eb")
            cv.add("text", x=cx + 26, y=(band_y + band_h + row2_top) / 2, s="发", size=12, color="#2563eb", align="l")
    # the queue band
    cv.add("rect", x=-6, y=band_y, w=total_w + 12, h=band_h, r=12, fill="#e5e7eb", stroke="#374151", sw=2)
    cells = ["seq", "plugin", "rule", "op_id", "content (JSON)", "inputs", "ts"]
    cv.add("text", x=14, y=band_y + 20, s="消息队列（只追加 · 唯一的真实消息来源）", size=16, bold=True, align="l")
    cx = 14
    for c in cells:
        cw = text_w(c, 12) + 18
        cv.add("rect", x=cx, y=band_y + 36, w=cw, h=20, r=4, fill="#ffffff", stroke="#9ca3af", sw=1)
        cv.add("text", x=cx + cw / 2, y=band_y + 46, s=c, size=12, color="#374151")
        cx += cw + 6
    nmsg = sum(len(p.rules) for p in sysm.plugins) + sum(len(p.operations) for p in sysm.plugins)
    cv.add("text", x=total_w - 8, y=band_y + 32,
           s=f"{len(sysm.plugins)} 个 Plugin · {nmsg} 种消息来源（plugin.rule）· 另有每条规则的 #error 消息",
           size=12, color="#374151", align="r")
    cv.extend(total_w + 6, row2_top + max(bh))
    save(cv, f"{key}_plugins")


# =========================================================================== per-operation flows
def op_graph(sysm, op_name):
    gin = next(g for g in sysm.gate_in if op_name in g.operations)
    flow = flow_edges(sysm)
    start = (gin.name, op_name)
    plugins = {p.name: p for p in sysm.plugins}
    gate_ops = {(g.name, o) for g in sysm.gate_in for o in g.operations}
    handoff = {}   # rule → other operation whose flow it also starts (drawn as a terminal)
    seen, stack, edges = {start}, [start], []
    while stack:
        cur = stack.pop()
        if cur in handoff:
            continue
        for src in (cur, (cur[0], cur[1] + ERROR_SUFFIX)):
            for nxt in sorted(flow.get(src, ())):
                p = plugins[nxt[0]]
                if p.kind == "gate_out":
                    r = p.rule(nxt[1])
                    if (r.returns_for or r.name) != op_name:
                        continue
                edges.append((cur, nxt, src[1].endswith(ERROR_SUFFIX)))
                if p.kind != "gate_out" and nxt not in seen:
                    other = [s2[1] for n2 in p.rule(nxt[1]).needs for s2 in n2.sources
                             if s2 in gate_ops and s2 != start]
                    if other:
                        handoff[nxt] = other[0]
                if nxt not in seen:
                    seen.add(nxt)
                    stack.append(nxt)
    g = Graph()
    for pn, rn in [start] + sorted(seen - {start}, key=lambda s: [p.name for p in sysm.plugins].index(s[0])):
        p = plugins[pn]
        if p.kind == "gate_in":
            g.node(f"{pn}.{rn}", rn, "门控（发） " + pn, style="gate_in")
            continue
        r = p.rule(rn)
        sub = [f"{pn} · {KIND_CN[p.kind]}" + (f" · {p.engine}" if p.kind == "exec" else "")]
        if r.when is not None:
            sub.append("when " + short_when(r.when))
        if (pn, rn) in handoff:
            sub.append(f"→ 后续流程同 {handoff[(pn, rn)]} 操作")
        g.node(f"{pn}.{rn}", rn, *sub, style=style_of(p))
    for a, b, err in edges:
        g.edge(f"{a[0]}.{a[1]}", f"{b[0]}.{b[1]}", label="#error" if err else "",
               dash=err, color="#dc2626" if err else "#555")
    g.layout(rank_gap=56, node_gap=16, max_w=200)
    for e in g.edges:
        if e.rev:
            e.color = "#7c3aed"
    return g


def fig_flow(key):
    label, path = SYSTEMS[key]
    sysm = load_system(os.path.join(ROOT, path))
    cv = Canvas()
    y = title(cv, 0, 0, f"{label} — GenMem 形式：各操作的消息流",
              [f"由 {path} 自动生成。每个方框是一条规则（plugin · 类型），每条箭头是一条经由消息队列传递的消息：上游规则发出 "
               "plugin.rule，下游订阅它的规则在同一 op_id 上收齐输入后触发。",
               "紫色虚线 = 有界循环（由 when 终止）；红色虚线 = 订阅 #error 失败消息；门控（收）之后仍在继续的分支 = 后续分支（同一 op_id）。"])
    y = legend(cv, 0, y, [("gate_in", "门控（发）"), ("view", "View 规则"), ("llm", "执行 · llm"),
                          ("exec", "执行 · 其他引擎"), ("gate_out", "门控（收）"), ("edge", "消息"),
                          ("edge_loop", "循环"), ("edge_err", "#error")]) + 8
    panels = []
    for op in sysm.operations():
        g = op_graph(sysm, op)
        panels.append((op, g))
    maxw = max(g.width for _, g in panels)
    maxw = max(maxw, 1400)
    rows, cur, curw = [], [], 0.0
    for op, g in panels:
        w = g.width + 60
        if cur and curw + w > maxw + 60:
            rows.append(cur)
            cur, curw = [], 0.0
        cur.append((op, g))
        curw += w
    if cur:
        rows.append(cur)
    for row in rows:
        x = 0.0
        rh = 0.0
        for op, g in row:
            gi, spec = sysm.operations()[op]
            params = ", ".join(spec.input)
            yy = section(cv, x, y, f"{op}({params})", "定时操作" if spec.schedule else "")
            g.draw(cv, x, yy + 6)
            rh = max(rh, (yy + 6 + g.height) - y)
            x += g.width + 70
        y += rh + 30
    save(cv, f"{key}_flow")


# =========================================================================== original pipelines
def fig_original(key):
    spec = ORIGINALS[key]
    cv = Canvas()
    y = title(cv, 0, 0, f"{spec['title']} — 原系统流程", spec["subtitle"])
    y = legend(cv, 0, y, [("input", "上层接口"), ("step", "代码步骤"), ("llm", "LLM 调用"),
                          ("exec", "嵌入 / 检索 / 打分"), ("store", "存储"), ("output", "返回"),
                          ("edge_loop", "循环 / 后台")]) + 8
    panels = []
    for p in spec["panels"]:
        g = Graph()
        for nid, style, t, *sub in p["nodes"]:
            g.node(nid, t, *sub, style=style)
        for e in p["edges"]:
            a, b = e[0], e[1]
            lab = e[2] if len(e) > 2 else ""
            loop = len(e) > 3 and e[3] == "loop"
            g.edge(a, b, label=lab, dash=loop, color="#7c3aed" if loop else "#555")
        g.layout(rank_gap=60, node_gap=18, max_w=260)
        for ed in g.edges:
            if ed.rev:
                ed.color = "#7c3aed"
        panels.append((p, g))
    maxw = max(max(g.width for _, g in panels), 1400)
    rows, cur, curw = [], [], 0.0
    for p, g in panels:
        w = g.width + 60
        if cur and curw + w > maxw + 60:
            rows.append(cur)
            cur, curw = [], 0.0
        cur.append((p, g))
        curw += w
    if cur:
        rows.append(cur)
    for row in rows:
        x, rh = 0.0, 0.0
        for p, g in row:
            yy = section(cv, x, y, p["name"], p.get("note", ""))
            g.draw(cv, x, yy + 6)
            rh = max(rh, yy + 6 + g.height - y)
            x += g.width + 70
        y += rh + 30
    save(cv, f"{key}_original")


if __name__ == "__main__":
    keys = sys.argv[1:] or list(SYSTEMS)
    for k in keys:
        print(k)
        fig_original(k)
        fig_plugins(k)
        fig_flow(k)
