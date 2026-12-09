"""View plugin action executor (spec §6.4).

Each action in a rule's ``do`` list is a mapping with exactly one action key; the other keys
are parameters (``as`` names the result).  All values are evaluated with the expression
language first.  Store actions and extraction actions may be mixed freely.
"""
from __future__ import annotations

import json
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import expr as X
from .spec import Plugin, VIEW_ACTIONS
from .storage import NodeStore


class ViewError(Exception):
    pass


_OPS = {
    "eq": lambda a, b: a == b,
    "ne": lambda a, b: a != b,
    "gt": lambda a, b: a is not None and b is not None and a > b,
    "gte": lambda a, b: a is not None and b is not None and a >= b,
    "lt": lambda a, b: a is not None and b is not None and a < b,
    "lte": lambda a, b: a is not None and b is not None and a <= b,
    "in": lambda a, b: a in (b or []) if not isinstance(a, list) else bool(set(map(_h, a)) & set(map(_h, b or []))),
    "nin": lambda a, b: a not in (b or []),
    "contains": lambda a, b: (b in a) if isinstance(a, (list, str)) else False,
    "icontains": lambda a, b: isinstance(a, str) and str(b).lower() in a.lower(),
    "exists": lambda a, b: (a is not None) == bool(b),
}


def _h(x):
    return json.dumps(x, sort_keys=True) if isinstance(x, (dict, list)) else x


def match_where(node: Dict[str, Any], where: Optional[Dict[str, Any]]) -> bool:
    if not where:
        return True
    for k, cond in where.items():
        if k == "and":
            if not all(match_where(node, c) for c in cond):
                return False
            continue
        if k == "or":
            if not any(match_where(node, c) for c in cond):
                return False
            continue
        if k == "not":
            if match_where(node, cond):
                return False
            continue
        val = node.get(k)
        if isinstance(cond, dict) and cond and all(op in _OPS for op in cond):
            for op, arg in cond.items():
                if not _OPS[op](val, arg):
                    return False
        elif isinstance(cond, list) and not isinstance(val, list):
            if val not in cond:
                return False
        else:
            if val != cond:
                return False
    return True


def _as_list(v: Any) -> List[Any]:
    if v is None:
        return []
    return v if isinstance(v, list) else [v]


def _ids(v: Any) -> List[str]:
    out = []
    for x in _as_list(v):
        if isinstance(x, dict):
            x = x.get("node_id")
        if x is not None:
            out.append(str(x))
    return out


class ViewRuntime:
    def __init__(self, plugin: Plugin, store: NodeStore):
        self.plugin = plugin
        self.store = store
        self._seq = 0
        self._counter = 0
        self._op_id = ""
        self._ts = ""

    # ------------------------------------------------------------------ helpers
    def begin_message(self, seq: int, op_id: str, ts: str) -> None:
        if seq != self._seq:
            self._seq, self._counter = seq, 0
        self._op_id, self._ts = op_id, ts

    def _new_id(self) -> str:
        nid = f"{self._seq}.{self._counter}"
        self._counter += 1
        while self.store.get(nid) is not None:  # extremely defensive
            nid = f"{self._seq}.{self._counter}"
            self._counter += 1
        return nid

    def _out(self, node: Optional[Dict[str, Any]], with_vectors: bool = False, **extra) -> Optional[Dict[str, Any]]:
        if node is None:
            return None
        d = {k: v for k, v in node.items() if with_vectors or k not in self.store.vector_fields}
        if with_vectors:
            for f in self.store.vector_fields:
                d[f] = self.store.vector(node["node_id"], f)
        d.update(extra)
        return d

    def _candidates(self, where: Optional[Dict[str, Any]]) -> Optional[set]:
        if not where:
            return None
        return {n["node_id"] for n in self.store.all() if match_where(n, where)}

    # ------------------------------------------------------------------ run
    def run(self, steps: List[Dict[str, Any]], ctx: Dict[str, Any]) -> Dict[str, Any]:
        named: Dict[str, Any] = {}
        for step in steps or []:
            action = next(k for k in step if k in VIEW_ACTIONS)
            if "when" in step and not X.eval_condition(step["when"], ctx):
                if step.get("as") and ("else" in step or step["as"] not in ctx):
                    ctx[step["as"]] = named[step["as"]] = X.evaluate(step.get("else"), ctx)
                continue
            result = self._run_step(action, step, ctx)
            name = step.get("as")
            if name:
                ctx[name] = result
                named[name] = result
            ctx["_last"] = result
        return named

    def _run_step(self, action: str, step: Dict[str, Any], ctx: Dict[str, Any]) -> Any:
        if action == "foreach":
            return self._foreach(step, ctx)
        arg = X.evaluate(step[action], ctx)
        params = {k: X.evaluate(v, ctx) for k, v in step.items()
                  if k not in (action, "as", "do", "item", "when", "else")}
        fn: Callable = getattr(self, "a_" + action)
        return fn(arg, params, ctx, step)

    def _foreach(self, step: Dict[str, Any], ctx: Dict[str, Any]) -> Any:
        items = _as_list(X.evaluate(step["foreach"], ctx))
        item_name = step.get("item", "item")
        collect = step.get("collect")
        results = []
        for i, it in enumerate(items):
            sub = dict(ctx)
            sub[item_name] = it
            sub["index"] = i
            named = self.run(step.get("do") or [], sub)
            if collect:
                v = named.get(collect)
                if isinstance(v, list):
                    results.extend(v)
                elif v is not None:
                    results.append(v)
            else:
                results.append(named)
        return results

    # -------------------------------------------------------------- store acts
    def _prep_item(self, it: Any) -> Dict[str, Any]:
        if not isinstance(it, dict):
            # a bare value goes into the first declared str field
            first = next((k for k, t in self.plugin.node.items() if t.rstrip("?") == "str"), "value")
            return {first: it}
        return it

    def a_insert(self, arg, params, ctx, step):
        single = isinstance(arg, dict) or (arg is not None and not isinstance(arg, list))
        out = []
        for it in _as_list(arg):
            node = self.store.insert(self._new_id(), self._prep_item(it), self._seq, self._op_id, self._ts)
            out.append(self._out(node))
        return out[0] if single and out else out

    def _key_match(self, key, it) -> Optional[Dict[str, Any]]:
        keys = _as_list(key)
        want = {k: it.get(k) for k in keys}
        for n in self.store.all():
            if all(n.get(k) == v for k, v in want.items()):
                return n
        return None

    def _similar_match(self, sim: Optional[Dict[str, Any]], it: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Semantic match: nearest node whose vector similarity ≥ min_score (optionally scoped by `where`
        and by equality on `same` fields)."""
        if not sim:
            return None
        field = sim.get("field") or (self.store.vector_fields[0] if self.store.vector_fields else None)
        vec = it.get(field) if field else None
        if vec is None:
            return None
        where = dict(sim.get("where") or {})
        for f in _as_list(sim.get("same")):
            where[f] = it.get(f)
        allowed = self._candidates(where) if where else None
        hits = self.store.vector_search(field, vec, 1, allowed)
        if hits and hits[0][1] >= float(sim.get("min_score", 0.95)):
            return self.store.get(hits[0][0])
        return None

    def _match(self, key, sim, it) -> Optional[Dict[str, Any]]:
        hit = self._key_match(key, it) if key else None
        if hit is None and sim:
            hit = self._similar_match(sim, it)
        return hit

    def a_insert_new(self, arg, params, ctx, step):
        """Insert only items that do not exist yet.  Match by `key` field(s) and/or semantically
        (`similar: {field, min_score, same: [fields]}`).  Matched existing nodes are exposed as
        `existing_as` (each with `matched_by` = the duplicate item) and touched with `on_existing`
        (an update spec such as {inc: {times_derived: 1}})."""
        key, sim = params.get("key"), params.get("similar")
        if not key and not sim:
            raise ViewError("insert_new needs a 'key' and/or 'similar' parameter")
        out, existing = [], []
        seen = set()
        for it in _as_list(arg):
            it = self._prep_item(it)
            if key:
                kv = tuple(_h(it.get(k)) for k in _as_list(key))
                if kv in seen:
                    continue
                seen.add(kv)
            hit = self._match(key, sim, it)
            if hit is not None:
                if params.get("on_existing"):
                    hit = self.store.update(hit["node_id"], self._apply_edit(hit, params["on_existing"]),
                                            self._seq, self._ts)
                existing.append(self._out(hit, matched_by={k: v for k, v in it.items()
                                                           if k not in self.store.vector_fields}))
                continue
            out.append(self._out(self.store.insert(self._new_id(), it, self._seq, self._op_id, self._ts)))
        if params.get("existing_as"):
            ctx[params["existing_as"]] = existing
        return out

    def a_upsert(self, arg, params, ctx, step):
        """Match by `key` (and/or `similar`); update when found, insert otherwise.
        On update: `keep` fields are not overwritten, `union` list fields are merged (unique),
        `inc` fields are incremented."""
        key, sim = params.get("key"), params.get("similar")
        if not key and not sim:
            raise ViewError("upsert needs a 'key' and/or 'similar' parameter")
        single = isinstance(arg, dict)
        keep = set(_as_list(params.get("keep")))
        union = _as_list(params.get("union"))
        inc = params.get("inc") or {}
        out = []
        for it in _as_list(arg):
            it = self._prep_item(it)
            hit = self._match(key, sim, it)
            if hit is not None:
                changes = {k: v for k, v in it.items() if k not in keep}
                for f in union:
                    cur = _as_list(hit.get(f))
                    merged = list(cur)
                    for v in _as_list(it.get(f)):
                        if v not in merged:
                            merged.append(v)
                    changes[f] = merged
                for f, d in inc.items():
                    changes[f] = (hit.get(f) or 0) + (d or 0)
                node = self.store.update(hit["node_id"], changes, self._seq, self._ts)
            else:
                node = self.store.insert(self._new_id(), it, self._seq, self._op_id, self._ts)
            out.append(self._out(node))
        return out[0] if single and out else out

    def a_update(self, arg, params, ctx, step):
        """update: {id|ids, set, inc, append, replace, insert_line, prepend}  (or a list of those)
        or a list of node dicts containing node_id + the fields to set."""
        specs = []
        for a in _as_list(arg):
            if isinstance(a, dict) and any(k in a for k in ("id", "ids", "where")):
                specs.append(a)
            elif isinstance(a, dict) and "node_id" in a:
                specs.append({"id": a["node_id"], "set": {k: v for k, v in a.items() if k != "node_id"}})
        errors, out = [], []
        for spec in specs:
            ids = _ids(spec.get("id")) + _ids(spec.get("ids"))
            if "where" in spec:
                matched = [n["node_id"] for n in self.store.all() if match_where(n, spec["where"])]
                if not matched:
                    errors.append({"node_id": None, "error": f"no node matches {spec['where']}"})
                ids += matched
            for nid in ids:
                node = self.store.get(nid)
                if node is None:
                    errors.append({"node_id": nid, "error": f"node {nid} not found"})
                    continue
                try:
                    changes = self._apply_edit(node, spec)
                except ViewError as e:
                    errors.append({"node_id": nid, "error": str(e)})
                    continue
                out.append(self._out(self.store.update(nid, changes, self._seq, self._ts)))
        if step.get("as"):
            ctx[step["as"] + "_errors"] = errors
        if params.get("strict") and errors:
            raise ViewError("; ".join(e["error"] for e in errors))
        return out

    def _is_list_field(self, f: str) -> bool:
        return self.plugin.node.get(f, "").rstrip("?") == "list"

    def _apply_edit(self, node: Dict[str, Any], spec: Dict[str, Any]) -> Dict[str, Any]:
        changes = dict(spec.get("set") or {})
        for f, d in (spec.get("inc") or {}).items():
            changes[f] = (node.get(f) or 0) + (d or 0)
        for f, s in (spec.get("append") or {}).items():
            cur = node.get(f)
            if isinstance(cur, list) or (cur is None and self._is_list_field(f)):
                cur = cur or []
                changes[f] = cur + _as_list(s)
            else:
                sep = spec.get("sep", "\n")
                changes[f] = (cur + sep + str(s)) if cur else str(s)
        for f, vals in (spec.get("remove") or {}).items():
            rm = _as_list(vals)
            changes[f] = [v for v in _as_list(node.get(f)) if v not in rm]
        for f, s in (spec.get("prepend") or {}).items():
            cur = node.get(f) or ""
            changes[f] = str(s) + spec.get("sep", "\n") + cur if cur else str(s)
        for f, r in (spec.get("replace") or {}).items():
            cur = str(node.get(f) or "")
            old, new = str(r.get("old", "")), str(r.get("new", ""))
            n = cur.count(old) if old else 0
            if n == 0:
                raise ViewError(f"'{old}' not found in {f}")
            if r.get("unique") and n > 1:
                raise ViewError(f"'{old}' occurs {n} times in {f}; it must be unique")
            changes[f] = cur.replace(old, new)
        for f, ins in (spec.get("insert_line") or {}).items():
            lines = str(node.get(f) or "").split("\n") if node.get(f) else []
            at = int(ins.get("line", -1))
            if at == -1:
                at = len(lines)
            if at < 0 or at > len(lines):
                raise ViewError(f"insert_line {at} out of range [0, {len(lines)}]")
            changes[f] = "\n".join(lines[:at] + [str(ins.get("text", ""))] + lines[at:])
        if spec.get("only_if"):
            if not match_where(node, spec["only_if"]):
                raise ViewError("only_if condition not satisfied")
        return changes

    def a_delete(self, arg, params, ctx, step):
        ids = _ids(arg)
        if isinstance(arg, dict) and "where" in arg:
            ids = [n["node_id"] for n in self.store.all() if match_where(n, arg["where"])]
        out = []
        for nid in ids:
            n = self.store.delete(nid)
            if n is not None:
                out.append(self._out(n))
        return out

    def _edge_specs(self, arg) -> List[Dict[str, Any]]:
        specs = []
        for e in _as_list(arg):
            if not isinstance(e, dict):
                continue
            srcs, dsts = _ids(e.get("from")), _ids(e.get("to"))
            for s in srcs:
                for d in dsts:
                    if s == d and not e.get("allow_self"):
                        continue
                    specs.append({"from": s, "to": d, "type": e.get("type", "related"),
                                  "weight": e.get("weight", 1.0), "data": e.get("data") or {},
                                  "bidirectional": bool(e.get("bidirectional"))})
        return specs

    def a_link(self, arg, params, ctx, step):
        if self.plugin.structure != "graph":
            raise ViewError("link is only available on graph views")
        declared = {e.get("type") for e in self.plugin.edges}
        out = []
        for e in self._edge_specs(arg):
            if declared and e["type"] not in declared:
                raise ViewError(f"edge type '{e['type']}' not declared in edges {sorted(declared)}")
            w = e["weight"]
            w = float(w) if w is not None else 1.0
            if self.store.link(e["from"], e["to"], e["type"], w, e["data"], self._seq):
                out.append({"from": e["from"], "to": e["to"], "type": e["type"], "weight": w})
            if e["bidirectional"] and self.store.link(e["to"], e["from"], e["type"], w, e["data"], self._seq):
                out.append({"from": e["to"], "to": e["from"], "type": e["type"], "weight": w})
        return out

    def a_unlink(self, arg, params, ctx, step):
        if self.plugin.structure != "graph":
            raise ViewError("unlink is only available on graph views")
        n = 0
        for e in self._edge_specs(arg):
            n += self.store.unlink(e["from"], e["to"], e["type"] if e["type"] != "related" else None)
        return n

    # ------------------------------------------------------------ extract acts
    def a_let(self, arg, params, ctx, step):
        return arg

    def a_get(self, arg, params, ctx, step):
        wv = bool(params.get("with_vectors"))
        if isinstance(arg, (str, int)) and not isinstance(arg, bool):
            return self._out(self.store.get(str(arg)), wv)
        return [self._out(self.store.get(i), wv) for i in _ids(arg) if self.store.get(i) is not None]

    def _where_of(self, arg, params) -> Optional[Dict[str, Any]]:
        if isinstance(arg, dict) and ("where" in arg or not arg):
            return arg.get("where")
        if isinstance(arg, dict):
            known = {"limit", "order_by", "desc", "with_vectors", "n"}
            if not set(arg) & known:
                return arg
        return params.get("where")

    def a_filter(self, arg, params, ctx, step):
        opts = dict(params)
        if isinstance(arg, dict):
            opts.update({k: v for k, v in arg.items() if k != "where"})
        where = self._where_of(arg, params)
        nodes = [n for n in self.store.all() if match_where(n, where)]
        if opts.get("order_by"):
            f = opts["order_by"]
            nodes.sort(key=lambda n: (n.get(f) is None, n.get(f) if n.get(f) is not None else 0),
                       reverse=bool(opts.get("desc")))
        if opts.get("limit") is not None:
            nodes = nodes[: int(opts["limit"])]
        return [self._out(n, bool(opts.get("with_vectors"))) for n in nodes]

    def a_count(self, arg, params, ctx, step):
        where = arg.get("where") if isinstance(arg, dict) and "where" in arg else (arg if isinstance(arg, dict) else None)
        return sum(1 for n in self.store.all() if match_where(n, where))

    def a_recent(self, arg, params, ctx, step):
        opts = dict(params)
        if isinstance(arg, dict):
            opts.update(arg)
        else:
            opts["n"] = arg
        n = int(opts.get("n", 10) or 0)
        nodes = [x for x in self.store.all() if match_where(x, opts.get("where"))]
        nodes = nodes[-n:] if n > 0 else []
        if opts.get("order") == "desc":
            nodes = list(reversed(nodes))
        return [self._out(x) for x in nodes]

    def a_vector_search(self, arg, params, ctx, step):
        opts = dict(params)
        if isinstance(arg, dict):
            opts.update(arg)
        vec = opts.get("vector")
        if vec is None:
            return []
        field = opts.get("field") or (self.store.vector_fields[0] if self.store.vector_fields else None)
        if not field:
            raise ViewError("vector_search: this view has no vector field")
        k = int(opts.get("k", 10) or 10)
        allowed = self._candidates(opts.get("where"))
        exclude = set(_ids(opts.get("exclude")))
        if exclude:
            allowed = (allowed if allowed is not None else {n["node_id"] for n in self.store.all()}) - exclude
        hits = self.store.vector_search(field, vec, k, allowed)
        ms = opts.get("min_score")
        return [self._out(self.store.get(i), score=round(s, 6)) for i, s in hits
                if ms is None or s >= float(ms)]

    def a_text_search(self, arg, params, ctx, step):
        opts = dict(params)
        if isinstance(arg, dict):
            opts.update(arg)
        else:
            opts["query"] = arg
        k = int(opts.get("k", 10) or 10)
        allowed = self._candidates(opts.get("where"))
        hits = self.store.text_search(X.to_text(opts.get("query")), k, allowed)
        ms = opts.get("min_score")
        return [self._out(self.store.get(i), score=round(s, 6)) for i, s in hits
                if ms is None or s >= float(ms)]

    def a_neighbors(self, arg, params, ctx, step):
        if self.plugin.structure != "graph":
            raise ViewError("neighbors is only available on graph views")
        opts = dict(params)
        if isinstance(arg, dict):
            opts.update(arg)
        else:
            opts["ids"] = arg
        seeds = _ids(opts.get("ids")) + _ids(opts.get("id"))
        types = _as_list(opts.get("types") or opts.get("type")) or None
        direction = opts.get("direction", "both")
        depth = int(opts.get("depth", 1))
        min_w = float(opts.get("min_weight", 0.0) or 0.0)
        limit = opts.get("limit")
        seen = set(seeds)
        frontier = list(seeds)
        out = []
        for d in range(1, depth + 1):
            nxt = []
            for nid in frontier:
                for e in sorted(self.store.edges_of(nid, direction, types), key=lambda e: -e["weight"]):
                    if e["weight"] < min_w or e["other"] in seen:
                        continue
                    seen.add(e["other"])
                    nxt.append(e["other"])
                    node = self.store.get(e["other"])
                    if node is not None and match_where(node, opts.get("where")):
                        out.append(self._out(node, edge={"type": e["type"], "weight": e["weight"], "from": nid,
                                                         "depth": d}))
            frontier = nxt
        if limit is not None:
            out = out[: int(limit)]
        return out

    def a_spread(self, arg, params, ctx, step):
        """Spreading activation over typed, weighted edges (Hindsight-style graph retrieval).

        seeds: list of node ids or nodes with 'score'; types: {edge_type: multiplier} or list;
        decay: per-hop factor; depth: max hops; min_score: stop expanding below this;
        k: number of results; include_seeds: keep seed nodes in the result."""
        if self.plugin.structure != "graph":
            raise ViewError("spread is only available on graph views")
        opts = dict(params)
        if isinstance(arg, dict):
            opts.update(arg)
        seeds = {}
        for s in _as_list(opts.get("seeds")):
            if isinstance(s, dict):
                seeds[str(s.get("node_id"))] = float(s.get("score", 1.0) or 1.0)
            else:
                seeds[str(s)] = 1.0
        types = opts.get("types")
        mult = types if isinstance(types, dict) else ({t: 1.0 for t in _as_list(types)} if types else None)
        decay = float(opts.get("decay", 0.7))
        depth = int(opts.get("depth", 2))
        min_score = float(opts.get("min_score", 0.0))
        direction = opts.get("direction", "both")
        act: Dict[str, float] = dict(seeds)
        frontier = dict(seeds)
        for _ in range(depth):
            nxt: Dict[str, float] = {}
            for nid, score in frontier.items():
                for e in self.store.edges_of(nid, direction, list(mult) if mult else None):
                    m = mult.get(e["type"], 1.0) if mult else 1.0
                    s = score * e["weight"] * m * decay
                    if s <= min_score:
                        continue
                    if s > act.get(e["other"], 0.0):
                        act[e["other"]] = s
                        nxt[e["other"]] = s
            frontier = nxt
            if not frontier:
                break
        items = [(nid, s) for nid, s in act.items()
                 if (opts.get("include_seeds") or nid not in seeds) and self.store.get(nid) is not None
                 and match_where(self.store.get(nid), opts.get("where"))]
        items.sort(key=lambda x: -x[1])
        k = int(opts.get("k", 10) or 10)
        return [self._out(self.store.get(nid), score=round(s, 6)) for nid, s in items[:k]]
