"""A small, dependency-light diagram toolkit: layered (Sugiyama-style) DAG layout + SVG/PNG output.

Only Pillow is needed (PNG); SVG is written by hand.  Used by make_figures.py.
"""
from __future__ import annotations

import math
import os
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

from PIL import Image, ImageDraw, ImageFont

FONT_FILE = os.environ.get("GENMEM_FIG_FONT", "/System/Library/Fonts/Hiragino Sans GB.ttc")
SVG_FONT = "'PingFang SC','Hiragino Sans GB','Microsoft YaHei',sans-serif"
_fonts: Dict[Tuple[int, bool], ImageFont.FreeTypeFont] = {}


def font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    key = (size, bold)
    if key not in _fonts:
        try:
            _fonts[key] = ImageFont.truetype(FONT_FILE, size, index=1 if bold else 0)
        except OSError:
            _fonts[key] = ImageFont.load_default()
    return _fonts[key]


# characters the bundled font lacks → readable fallbacks (applied to SVG and PNG alike)
FALLBACK = {"\u2212": "-", "\u00b2": "^2", "\u21d2": "→", "\u23f2": "定时", "\u2264": "<=", "\u2265": ">="}
_missing: Dict[str, bool] = {}


def _has_glyph(ch: str) -> bool:
    if ch not in _missing:
        f = font(20)
        nd = (f.getbbox("\uffff"), bytes(f.getmask("\uffff")))
        _missing[ch] = ch.isspace() or (f.getbbox(ch), bytes(f.getmask(ch))) != nd
    return _missing[ch]


def fix(s: str) -> str:
    out = []
    for ch in s:
        if _has_glyph(ch):
            out.append(ch)
            continue
        rep = FALLBACK.get(ch)
        if rep is None or not all(_has_glyph(c) for c in rep):
            print(f"warning: font has no glyph for {ch!r} (U+{ord(ch):04X})")
            rep = "?"
        out.append(rep)
    return "".join(out)


def text_w(s: str, size: int, bold: bool = False) -> float:
    return font(size, bold).getlength(fix(s))


def wrap(s: str, size: int, max_w: float, bold: bool = False) -> List[str]:
    """Greedy wrap that works for CJK (char level) and Latin (prefers breaking at spaces / punctuation)."""
    out, cur = [], ""
    for ch in s:
        if text_w(cur + ch, size, bold) <= max_w or not cur:
            cur += ch
            continue
        cut = max(cur.rfind(" "), cur.rfind(","), cur.rfind("，"), cur.rfind("、"))
        if cut > len(cur) * 0.5:
            out.append(cur[: cut + 1].rstrip())
            cur = cur[cut + 1:].lstrip() + ch
        else:
            out.append(cur)
            cur = ch
    if cur:
        out.append(cur)
    return out


# --------------------------------------------------------------------------- primitives
@dataclass
class Prim:
    kind: str                     # rect | cyl | line | path | text | poly
    args: dict


class Canvas:
    def __init__(self):
        self.prims: List[Prim] = []
        self.w = 0.0
        self.h = 0.0

    def add(self, kind, **args):
        if "s" in args:
            args["s"] = fix(args["s"])
        self.prims.append(Prim(kind, args))

    def extend(self, x1, y1):
        self.w = max(self.w, x1)
        self.h = max(self.h, y1)

    # ---------------- svg
    def svg(self, pad: float = 20) -> str:
        W, H = self.w + 2 * pad, self.h + 2 * pad
        o = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{W:.0f}" height="{H:.0f}" '
             f'viewBox="0 0 {W:.0f} {H:.0f}" font-family="{SVG_FONT}">',
             '<defs>' + "".join(
                 f'<marker id="ah{c[1:]}" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" '
                 f'orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" fill="{c}"/></marker>'
                 for c in sorted({p.args.get("color", "#555") for p in self.prims if p.kind == "path"})) + '</defs>',
             f'<rect width="{W:.0f}" height="{H:.0f}" fill="#ffffff"/>',
             f'<g transform="translate({pad},{pad})">']
        for p in self.prims:
            a = p.args
            if p.kind == "rect":
                dash = ' stroke-dasharray="6 4"' if a.get("dash") else ""
                o.append(f'<rect x="{a["x"]:.1f}" y="{a["y"]:.1f}" width="{a["w"]:.1f}" height="{a["h"]:.1f}" '
                         f'rx="{a.get("r", 0):.1f}" fill="{a.get("fill", "none")}" stroke="{a.get("stroke", "none")}" '
                         f'stroke-width="{a.get("sw", 1.2)}"{dash}/>')
            elif p.kind == "cyl":
                x, y, w, h, e = a["x"], a["y"], a["w"], a["h"], a["e"]
                o.append(f'<path d="M{x},{y + e} A{w / 2},{e} 0 0 1 {x + w},{y + e} L{x + w},{y + h - e} '
                         f'A{w / 2},{e} 0 0 1 {x},{y + h - e} Z" fill="{a["fill"]}" stroke="{a["stroke"]}" stroke-width="1.3"/>')
                o.append(f'<path d="M{x},{y + e} A{w / 2},{e} 0 0 0 {x + w},{y + e}" fill="none" '
                         f'stroke="{a["stroke"]}" stroke-width="1.3"/>')
            elif p.kind == "poly":
                pts = " ".join(f"{px:.1f},{py:.1f}" for px, py in a["pts"])
                o.append(f'<polygon points="{pts}" fill="{a["fill"]}" stroke="{a["stroke"]}" stroke-width="1.3"/>')
            elif p.kind == "path":
                d = _svg_path(a["pts"])
                dash = ' stroke-dasharray="6 4"' if a.get("dash") else ""
                mk = f' marker-end="url(#ah{a.get("color", "#555")[1:]})"' if a.get("arrow", True) else ""
                if a.get("both"):
                    mk += f' marker-start="url(#ah{a.get("color", "#555")[1:]})"'
                o.append(f'<path d="{d}" fill="none" stroke="{a.get("color", "#555")}" '
                         f'stroke-width="{a.get("sw", 1.4)}"{dash}{mk}/>')
            elif p.kind == "text":
                anchor = {"l": "start", "c": "middle", "r": "end"}[a.get("align", "c")]
                wt = ' font-weight="bold"' if a.get("bold") else ""
                if a.get("bg"):
                    tw = text_w(a["s"], a["size"], a.get("bold"))
                    bx = a["x"] - (tw / 2 if a.get("align", "c") == "c" else 0)
                    o.append(f'<rect x="{bx - 3:.1f}" y="{a["y"] - a["size"] * 0.62:.1f}" width="{tw + 6:.1f}" '
                             f'height="{a["size"] * 1.3:.1f}" fill="{a["bg"]}" rx="3"/>')
                o.append(f'<text x="{a["x"]:.1f}" y="{a["y"]:.1f}" font-size="{a["size"]}" fill="{a.get("color", "#111")}" '
                         f'text-anchor="{anchor}" dominant-baseline="central"{wt}>{_esc(a["s"])}</text>')
        o.append("</g></svg>")
        return "\n".join(o)

    # ---------------- png
    def png(self, path: str, pad: float = 20, scale: float = 2.0) -> None:
        W, H = int((self.w + 2 * pad) * scale), int((self.h + 2 * pad) * scale)
        img = Image.new("RGB", (W, H), "white")
        d = ImageDraw.Draw(img)
        S = lambda v: v * scale  # noqa: E731
        T = lambda x, y: (S(x + pad), S(y + pad))  # noqa: E731
        for p in self.prims:
            a = p.args
            if p.kind == "rect":
                x0, y0 = T(a["x"], a["y"])
                x1, y1 = T(a["x"] + a["w"], a["y"] + a["h"])
                if a.get("dash"):
                    if a.get("fill", "none") != "none":
                        d.rounded_rectangle([x0, y0, x1, y1], radius=S(a.get("r", 0)), fill=a["fill"])
                    _dashed_rect(d, x0, y0, x1, y1, a.get("stroke", "#999"), int(S(a.get("sw", 1.2))))
                else:
                    d.rounded_rectangle([x0, y0, x1, y1], radius=S(a.get("r", 0)),
                                        fill=None if a.get("fill", "none") == "none" else a["fill"],
                                        outline=None if a.get("stroke", "none") == "none" else a["stroke"],
                                        width=max(1, int(round(S(a.get("sw", 1.2))))))
            elif p.kind == "cyl":
                x, y, w, h, e = a["x"], a["y"], a["w"], a["h"], a["e"]
                x0, y0 = T(x, y)
                x1, y1 = T(x + w, y + h)
                ee = S(e)
                lw = max(1, int(S(1.3)))
                d.rectangle([x0, y0 + ee, x1, y1 - ee], fill=a["fill"])
                d.ellipse([x0, y1 - 2 * ee, x1, y1], fill=a["fill"], outline=a["stroke"], width=lw)
                d.rectangle([x0 + lw, y0 + ee, x1 - lw, y1 - ee], fill=a["fill"])
                d.line([x0, y0 + ee, x0, y1 - ee], fill=a["stroke"], width=lw)
                d.line([x1, y0 + ee, x1, y1 - ee], fill=a["stroke"], width=lw)
                d.ellipse([x0, y0, x1, y0 + 2 * ee], fill=a["fill"], outline=a["stroke"], width=lw)
            elif p.kind == "poly":
                d.polygon([T(px, py) for px, py in a["pts"]], fill=a["fill"], outline=a["stroke"])
            elif p.kind == "path":
                pts = _sample(a["pts"])
                col = a.get("color", "#555")
                lw = max(1, int(round(S(a.get("sw", 1.4)))))
                spts = [T(x, y) for x, y in pts]
                if a.get("dash"):
                    _dashed_poly(d, spts, col, lw, S(6), S(4))
                else:
                    d.line(spts, fill=col, width=lw, joint="curve")
                if a.get("arrow", True):
                    _arrowhead(d, spts[-2], spts[-1], col, S(8))
                if a.get("both"):
                    _arrowhead(d, spts[1], spts[0], col, S(8))
            elif p.kind == "text":
                f = font(int(round(S(a["size"]))), a.get("bold", False))
                tw = f.getlength(a["s"])
                x, y = T(a["x"], a["y"])
                al = a.get("align", "c")
                x0 = x - tw / 2 if al == "c" else (x - tw if al == "r" else x)
                if a.get("bg"):
                    d.rounded_rectangle([x0 - S(3), y - S(a["size"] * 0.62), x0 + tw + S(3),
                                         y + S(a["size"] * 0.68)], radius=S(3), fill=a["bg"])
                d.text((x0, y), a["s"], font=f, fill=a.get("color", "#111"), anchor="lm")
        img.save(path)


def _esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _bezier_segments(pts: Sequence[Tuple[float, float]]):
    """Smooth curve through points: horizontal tangents at the ends, Catmull-Rom inside."""
    n = len(pts)
    if n == 2:
        (x0, y0), (x1, y1) = pts
        if abs(x1 - x0) >= abs(y1 - y0) * 0.6:
            dx = (x1 - x0) / 2
            return [(pts[0], (x0 + dx, y0), (x1 - dx, y1), pts[1])]
        dy = (y1 - y0) / 2
        return [(pts[0], (x0, y0 + dy), (x1, y1 - dy), pts[1])]
    segs = []
    for i in range(n - 1):
        p0 = pts[i - 1] if i > 0 else (pts[0][0] - (pts[1][0] - pts[0][0]), pts[0][1])
        p1, p2 = pts[i], pts[i + 1]
        p3 = pts[i + 2] if i + 2 < n else (pts[-1][0] + (pts[-1][0] - pts[-2][0]), pts[-1][1])
        c1 = (p1[0] + (p2[0] - p0[0]) / 6, p1[1] + (p2[1] - p0[1]) / 6)
        c2 = (p2[0] - (p3[0] - p1[0]) / 6, p2[1] - (p3[1] - p1[1]) / 6)
        segs.append((p1, c1, c2, p2))
    return segs


def _svg_path(pts) -> str:
    segs = _bezier_segments(pts)
    d = f"M{segs[0][0][0]:.1f},{segs[0][0][1]:.1f}"
    for _, c1, c2, p in segs:
        d += f" C{c1[0]:.1f},{c1[1]:.1f} {c2[0]:.1f},{c2[1]:.1f} {p[0]:.1f},{p[1]:.1f}"
    return d


def _sample(pts, k: int = 16):
    out = []
    for p0, c1, c2, p1 in _bezier_segments(pts):
        for i in range(k + 1):
            t = i / k
            mt = 1 - t
            out.append((mt ** 3 * p0[0] + 3 * mt * mt * t * c1[0] + 3 * mt * t * t * c2[0] + t ** 3 * p1[0],
                        mt ** 3 * p0[1] + 3 * mt * mt * t * c1[1] + 3 * mt * t * t * c2[1] + t ** 3 * p1[1]))
    return out


def _arrowhead(d, p0, p1, col, size):
    ang = math.atan2(p1[1] - p0[1], p1[0] - p0[0])
    a1, a2 = ang + math.pi - 0.42, ang + math.pi + 0.42
    d.polygon([p1, (p1[0] + size * math.cos(a1), p1[1] + size * math.sin(a1)),
               (p1[0] + size * math.cos(a2), p1[1] + size * math.sin(a2))], fill=col)


def _dashed_poly(d, pts, col, lw, on, off):
    draw, left = True, on
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        seg = math.hypot(x1 - x0, y1 - y0)
        pos = 0.0
        while pos < seg:
            step = min(left, seg - pos)
            if draw:
                t0, t1 = pos / seg, (pos + step) / seg
                d.line([(x0 + (x1 - x0) * t0, y0 + (y1 - y0) * t0), (x0 + (x1 - x0) * t1, y0 + (y1 - y0) * t1)],
                       fill=col, width=lw)
            pos += step
            left -= step
            if left <= 1e-6:
                draw = not draw
                left = on if draw else off


def _dashed_rect(d, x0, y0, x1, y1, col, lw):
    _dashed_poly(d, [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)], col, lw, 12, 8)


# --------------------------------------------------------------------------- graph model
STYLES = {
    # shape, fill, stroke
    "gate_in": ("pill", "#dbeafe", "#2563eb"),
    "gate_out": ("pill", "#dcfce7", "#16a34a"),
    "view": ("box", "#fef3c7", "#d97706"),
    "llm": ("box", "#fce7f3", "#db2777"),
    "exec": ("box", "#ede9fe", "#7c3aed"),
    "step": ("box", "#f3f4f6", "#6b7280"),
    "store": ("cyl", "#fff7ed", "#c2410c"),
    "input": ("pill", "#dbeafe", "#2563eb"),
    "output": ("pill", "#dcfce7", "#16a34a"),
    "dummy": ("none", "none", "none"),
}


@dataclass
class Node:
    id: str
    title: str
    sub: List[str] = field(default_factory=list)
    style: str = "step"
    w: float = 0
    h: float = 0
    x: float = 0     # centre
    y: float = 0
    layer: int = 0

    def measure(self, max_w: float = 230):
        if self.style == "dummy":
            self.w, self.h = 2, 18
            return
        tl = wrap(fix(self.title), 14, max_w, True)
        sl = [l for s in self.sub for l in wrap(fix(s), 12, max_w)]
        self._lines = [(t, 14, True) for t in tl] + [(t, 12, False) for t in sl]
        w = max(text_w(t, sz, b) for t, sz, b in self._lines)
        self.w = max(w + 24, 70)
        self.h = sum(sz * 1.35 for _, sz, _ in self._lines) + 16
        if STYLES[self.style][0] == "cyl":
            self.h += 14


@dataclass
class Edge:
    a: str
    b: str
    label: str = ""
    dash: bool = False
    color: str = "#555"
    rev: bool = False
    pts: List[Tuple[float, float]] = field(default_factory=list)


class Graph:
    def __init__(self):
        self.nodes: Dict[str, Node] = {}
        self.edges: List[Edge] = []

    def node(self, id, title, *sub, style="step"):
        if id not in self.nodes:
            self.nodes[id] = Node(id, title, [s for s in sub if s], style)
        return self.nodes[id]

    def edge(self, a, b, label="", dash=False, color="#555"):
        if a != b and not any(e.a == a and e.b == b for e in self.edges):
            self.edges.append(Edge(a, b, label, dash, color))

    # ------------------------------------------------------------------ layout (left → right)
    def layout(self, rank_gap=70, node_gap=22, max_w=230):
        for n in self.nodes.values():
            n.measure(max_w)
        order = list(self.nodes)
        succ: Dict[str, List[str]] = {k: [] for k in order}
        for e in self.edges:
            succ[e.a].append(e.b)
        # 1. cycle removal (DFS back edges reversed)
        state: Dict[str, int] = {}
        back = set()

        def dfs(u):
            state[u] = 1
            for v in succ[u]:
                if state.get(v) == 1:
                    back.add((u, v))
                elif not state.get(v):
                    dfs(v)
            state[u] = 2

        for u in order:
            if not state.get(u):
                dfs(u)
        dag = []
        for e in self.edges:
            if (e.a, e.b) in back:
                e.rev = True
                dag.append((e.b, e.a, e))
            else:
                dag.append((e.a, e.b, e))
        # 2. longest-path layering
        preds: Dict[str, List[str]] = {k: [] for k in order}
        for a, b, _ in dag:
            preds[b].append(a)
        layer: Dict[str, int] = {}

        def lay(u, seen=()):
            if u in layer:
                return layer[u]
            layer[u] = 0 if not preds[u] else 1 + max(lay(p) for p in preds[u])
            return layer[u]

        for u in order:
            lay(u)
        # pull nodes towards their successors (shorter edges)
        for _ in range(2):
            for u in reversed(order):
                ss = [layer[b] for a, b, _ in dag if a == u]
                if ss and not preds[u]:
                    layer[u] = max(layer[u], min(ss) - 1)
        # 3. dummies
        self.chains: List[Tuple[Edge, List[str]]] = []
        nid = 0
        adj: List[Tuple[str, str]] = []
        for a, b, e in dag:
            chain = [a]
            for L in range(layer[a] + 1, layer[b]):
                did = f"__d{nid}"
                nid += 1
                self.nodes[did] = Node(did, "", style="dummy")
                self.nodes[did].measure()
                layer[did] = L
                chain.append(did)
            chain.append(b)
            for x, y in zip(chain, chain[1:]):
                adj.append((x, y))
            self.chains.append((e, chain))
        for k, v in layer.items():
            self.nodes[k].layer = v
        nL = max(layer.values()) + 1 if layer else 0
        layers: List[List[str]] = [[] for _ in range(nL)]
        for k in list(self.nodes):
            layers[layer[k]].append(k)
        up: Dict[str, List[str]] = {k: [] for k in self.nodes}
        down: Dict[str, List[str]] = {k: [] for k in self.nodes}
        for x, y in adj:
            down[x].append(y)
            up[y].append(x)
        # 4. ordering (barycentre sweeps)
        pos = {k: i for L in layers for i, k in enumerate(L)}
        for it in range(16):
            rng = range(1, nL) if it % 2 == 0 else range(nL - 2, -1, -1)
            for L in rng:
                nb = up if it % 2 == 0 else down
                def key(k):
                    ps = [pos[p] for p in nb[k]]
                    return sum(ps) / len(ps) if ps else pos[k]
                layers[L].sort(key=key)
                for i, k in enumerate(layers[L]):
                    pos[k] = i
        # 5. coordinates
        x = 0.0
        for L in layers:
            wmax = max(self.nodes[k].w for k in L)
            for k in L:
                self.nodes[k].x = x + wmax / 2
            x += wmax + rank_gap
        for L in layers:
            y = 0.0
            for k in L:
                n = self.nodes[k]
                n.y = y + n.h / 2
                y += n.h + node_gap
        for it in range(24):
            rng = range(nL) if it % 2 == 0 else range(nL - 1, -1, -1)
            for L in rng:
                want = {}
                for k in layers[L]:
                    nb = up[k] + down[k]
                    want[k] = sum(self.nodes[p].y for p in nb) / len(nb) if nb else self.nodes[k].y
                self._place(layers[L], want, node_gap)
        ys = [n.y - n.h / 2 for n in self.nodes.values()]
        dy = -min(ys) if ys else 0
        for n in self.nodes.values():
            n.y += dy
        # 6. edge points
        for e, chain in self.chains:
            ns = [self.nodes[c] for c in chain]
            if e.rev:   # back-edge: leave from the bottom, run under every node it spans, enter from below
                src, dst = self.nodes[e.a], self.nodes[e.b]
                lo, hi = min(src.layer, dst.layer), max(src.layer, dst.layer)
                low = max(n.y + n.h / 2 for n in self.nodes.values() if lo <= n.layer <= hi) + 22
                # leave at the bottom-right corner, enter at the bottom-left one: vertical runs stay in layer gaps
                sx, dx = src.x + src.w / 2, dst.x - dst.w / 2
                e.pts = [(sx - 12, src.y + src.h / 2), (sx + 8, low), (dx - 8, low), (dx + 12, dst.y + dst.h / 2)]
                continue
            pts = [(ns[0].x + ns[0].w / 2, ns[0].y)]
            pts += [(n.x, n.y) for n in ns[1:-1]]
            pts.append((ns[-1].x - ns[-1].w / 2, ns[-1].y))
            e.pts = pts
        self.width = max([n.x + n.w / 2 for n in self.nodes.values()]
                         + [x for e in self.edges for x, _ in e.pts], default=0)
        self.height = max([n.y + n.h / 2 for n in self.nodes.values()]
                          + [y for e in self.edges for _, y in e.pts], default=0) + 20

    def _place(self, L, want, gap):
        """Place nodes of one layer at desired y, keeping order and minimum gaps (pool-adjacent violators)."""
        blocks = []  # each: [ids, top_target]
        for k in L:
            n = self.nodes[k]
            blocks.append([[k], want[k] - n.h / 2, n.h])
            while len(blocks) > 1:
                b1, b2 = blocks[-2], blocks[-1]
                if b1[1] + b1[2] + gap <= b2[1]:
                    break
                ids = b1[0] + b2[0]
                total = b1[2] + gap + b2[2]
                # target top: average of members' desired tops
                tops, acc = [], 0.0
                for i in ids:
                    tops.append(want[i] - self.nodes[i].h / 2 - acc)
                    acc += self.nodes[i].h + gap
                blocks[-2:] = [[ids, sum(tops) / len(tops), total]]
        for ids, top, _ in blocks:
            y = top
            for i in ids:
                n = self.nodes[i]
                n.y = y + n.h / 2
                y += n.h + gap

    # ------------------------------------------------------------------ draw
    def draw(self, cv: Canvas, ox: float, oy: float):
        for e in self.edges:
            pts = [(x + ox, y + oy) for x, y in e.pts]
            cv.add("path", pts=pts, color=e.color, dash=e.dash or e.rev)
        for n in self.nodes.values():
            if n.style == "dummy":
                continue
            shape, fill, stroke = STYLES[n.style]
            x0, y0 = n.x - n.w / 2 + ox, n.y - n.h / 2 + oy
            if shape == "cyl":
                cv.add("cyl", x=x0, y=y0, w=n.w, h=n.h, e=7, fill=fill, stroke=stroke)
            else:
                cv.add("rect", x=x0, y=y0, w=n.w, h=n.h, r=(n.h / 2 if shape == "pill" and n.h < 48 else 8),
                       fill=fill, stroke=stroke, sw=1.4)
            ty = y0 + 8 + (14 if shape == "cyl" else 0)
            for t, sz, b in n._lines:
                ty += sz * 1.35 / 2
                cv.add("text", x=n.x + ox, y=ty, s=t, size=sz, bold=b, color="#111" if b else "#444")
                ty += sz * 1.35 / 2
        for e in self.edges:
            if e.label and e.pts:
                pts = _sample([(x + ox, y + oy) for x, y in e.pts], 8)
                mx, my = pts[len(pts) // 2]
                cv.add("text", x=mx, y=my, s=e.label, size=11, color=e.color, bg="#ffffff")
        cv.extend(ox + self.width, oy + self.height)


# --------------------------------------------------------------------------- figure helpers
def title(cv: Canvas, x, y, s, sub=None):
    cv.add("text", x=x, y=y, s=s, size=22, bold=True, align="l")
    if sub:
        for i, line in enumerate(sub if isinstance(sub, list) else [sub]):
            cv.add("text", x=x, y=y + 26 + i * 19, s=line, size=13, color="#555", align="l")
    return y + 26 + (len(sub if isinstance(sub, list) else [sub]) * 19 if sub else 0) + 14


def section(cv: Canvas, x, y, s, note=""):
    cv.add("rect", x=x, y=y - 13, w=5, h=26, r=2, fill="#374151")
    cv.add("text", x=x + 14, y=y, s=s, size=17, bold=True, align="l")
    if note:
        cv.add("text", x=x + 22 + text_w(s, 17, True), y=y + 1, s=note, size=12, color="#666", align="l")
    return y + 26


def legend(cv: Canvas, x, y, items: List[Tuple[str, str]]):
    for style, label in items:
        shape, fill, stroke = STYLES[style] if style in STYLES else ("line", "none", style)
        if style.startswith("edge"):
            col = {"edge": "#555", "edge_err": "#dc2626", "edge_loop": "#7c3aed", "edge_or": "#0891b2"}[style]
            cv.add("path", pts=[(x, y), (x + 34, y)], color=col, dash=style != "edge")
            x += 42
        elif shape == "cyl":
            cv.add("cyl", x=x, y=y - 10, w=26, h=20, e=4, fill=fill, stroke=stroke)
            x += 32
        else:
            cv.add("rect", x=x, y=y - 9, w=26, h=18, r=9 if shape == "pill" else 4, fill=fill, stroke=stroke)
            x += 32
        cv.add("text", x=x, y=y, s=label, size=12, color="#333", align="l")
        x += text_w(label, 12) + 22
    cv.extend(x, y + 12)
    return y + 26
