"""Exec plugin engines (spec §7.3): llm, embedding, rrf, rerank, transform."""
from __future__ import annotations

from typing import Any, Dict, List

from . import expr as X
from .providers import Providers, ProviderError, check_schema, parse_json_output
from .spec import Plugin, Rule


class ExecError(Exception):
    pass


def _cfg(plugin: Plugin, do: Dict[str, Any]) -> Dict[str, Any]:
    cfg = dict(plugin.config or {})
    cfg.update(do.get("config") or {})
    return cfg


def run_llm(plugin: Plugin, rule: Rule, ctx: Dict[str, Any], providers: Providers) -> Any:
    """One call, or – with ``map: <list>`` – one call per item (the item is bound to ``item``
    or to the name given by ``item:``); ${result} is then the list of parsed outputs."""
    do = rule.do or {}
    if "map" in do:
        items = X.evaluate(do["map"], ctx) or []
        name = str(do.get("item", "item"))
        out = []
        for i, it in enumerate(items if isinstance(items, list) else [items]):
            sub = dict(ctx)
            sub[name] = it
            sub["index"] = i
            out.append(_llm_once(plugin, rule, sub, providers, extra_inputs={name: it}))
        return out
    return _llm_once(plugin, rule, ctx, providers)


def _llm_once(plugin: Plugin, rule: Rule, ctx: Dict[str, Any], providers: Providers,
              extra_inputs: Dict[str, Any] = None) -> Any:
    do = rule.do or {}
    if do.get("vars"):
        ctx = dict(ctx)
        for k, v in do["vars"].items():  # evaluated in order; later vars may use earlier ones
            ctx[k] = X.evaluate(v, ctx)
    prompt = X.render_template(str(do["prompt"]), ctx)
    system = X.render_template(str(do["system"]), ctx) if do.get("system") else None
    cfg = _cfg(plugin, do)
    cfg.setdefault("json", do.get("json", True) is not False)
    schema = do.get("output_schema")
    inputs = {n.alias: ctx.get(n.alias) for n in rule.needs}
    if extra_inputs:
        inputs = dict(extra_inputs, **inputs)
    text = providers.llm(cfg).complete(prompt, system=system, config=cfg, schema=schema, inputs=inputs)
    if do.get("json", True) is False:
        return {"text": text}
    value = parse_json_output(text)
    if schema is not None:
        errs = check_schema(value, schema)
        if errs:
            raise ExecError("output does not match output_schema: " + "; ".join(errs[:5]))
    return value


def run_embedding(plugin: Plugin, rule: Rule, ctx: Dict[str, Any], providers: Providers) -> Any:
    do = X.evaluate(rule.do or {}, ctx)
    texts = do.get("texts")
    cfg = _cfg(plugin, do)
    if texts is None:
        return None
    if isinstance(texts, list):
        if do.get("join"):
            texts = [X.to_text(do.get("sep", "\n")).join(X.to_text(t) for t in texts)]
            return providers.embedding(cfg).embed(texts, cfg)[0]
        if not texts:
            return []
        return providers.embedding(cfg).embed([X.to_text(t) for t in texts], cfg)
    return providers.embedding(cfg).embed([X.to_text(texts)], cfg)[0]


def run_rrf(plugin: Plugin, rule: Rule, ctx: Dict[str, Any], providers: Providers) -> Any:
    """Reciprocal-rank fusion: score(d) = Σ_i w_i / (k + rank_i(d)).
    ``mode: weighted`` instead sums w_i * item.score (score fusion).
    ``mode: formula`` takes named lists and a per-item ``formula`` (see run_formula)."""
    raw = rule.do or {}
    if raw.get("mode") == "formula":
        return run_formula(raw, ctx)
    do = X.evaluate(raw, ctx)
    lists: List[List[Any]] = [l or [] for l in (do.get("lists") or [])]
    k = float(do.get("k", 60))
    key = do.get("key", "node_id")
    weights = do.get("weights") or [1.0] * len(lists)
    mode = do.get("mode", "rrf")
    fused: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []
    for li, items in enumerate(lists):
        w = float(weights[li]) if li < len(weights) else 1.0
        for rank, it in enumerate(items, start=1):
            ident = str(it.get(key)) if isinstance(it, dict) else X.to_text(it)
            if ident not in fused:
                base = dict(it) if isinstance(it, dict) else {"value": it}
                base.pop("score", None)
                fused[ident] = {"item": base, "score": 0.0, "ranks": {}}
                order.append(ident)
            if mode == "weighted":
                s = float(it.get("score", 0.0) or 0.0) if isinstance(it, dict) else 0.0
                fused[ident]["score"] += w * s
            else:
                fused[ident]["score"] += w / (k + rank)
            fused[ident]["ranks"][str(li)] = rank
    ranked = sorted(order, key=lambda i: (-fused[i]["score"], order.index(i)))
    limit = do.get("limit")
    if limit is not None:
        ranked = ranked[: int(limit)]
    out = []
    for i in ranked:
        d = dict(fused[i]["item"])
        d["score"] = round(fused[i]["score"], 6)
        d["ranks"] = fused[i]["ranks"]
        out.append(d)
    return out


def run_formula(raw: Dict[str, Any], ctx: Dict[str, Any]) -> Any:
    """Score fusion with an explicit formula.

        lists:      {sem: [...], bm25: [...], boost: [...]}   (items keyed by `key`, default node_id)
        candidates: sem          – which list(s) define the candidate set (default: union of all)
        formula:    "(${score.sem} + ${score.bm25}) / 2"
        min:        {sem: 0.1}   – drop candidates whose list score is below the floor
        limit:      10

    Inside `formula`: ${score.<list>} is the item's best score in that list (0 when absent),
    ${any.<list>} is true when that list is non-empty, ${item} is the merged item, and every
    name of the rule context is still visible."""
    do = {k: (X.evaluate(v, ctx) if k != "formula" else v) for k, v in raw.items()}
    lists: Dict[str, List[Any]] = {k: (v or []) for k, v in (do.get("lists") or {}).items()}
    key = do.get("key", "node_id")
    cands = do.get("candidates")
    cand_lists = [cands] if isinstance(cands, str) else (cands or list(lists))
    best: Dict[str, Dict[str, float]] = {name: {} for name in lists}
    items: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []
    for name, lst in lists.items():
        for it in lst:
            if not isinstance(it, dict):
                continue
            ident = str(it.get(key))
            sc = float(it.get("score", 0.0) or 0.0)
            if sc > best[name].get(ident, float("-inf")):
                best[name][ident] = sc
            if name in cand_lists and ident not in items:
                d = dict(it)
                d.pop("score", None)
                items[ident] = d
                order.append(ident)
    floors = do.get("min") or {}
    anyf = {name: bool(lst) for name, lst in lists.items()}
    formula = str(do.get("formula", "0"))
    expr_src = formula[1:] if formula.startswith("=") else formula
    out = []
    for ident in order:
        scores = {name: best[name].get(ident, 0.0) for name in lists}
        if any(scores.get(n, 0.0) < float(f) for n, f in floors.items()):
            continue
        sub = dict(ctx)
        sub.update(score=scores, any=anyf, item=items[ident])
        val = X.eval_expr(expr_src, sub)
        d = dict(items[ident])
        d["score"] = round(float(val or 0.0), 6)
        d["score_details"] = {k: round(v, 6) for k, v in scores.items()}
        out.append(d)
    out.sort(key=lambda d: -d["score"])
    if do.get("limit") is not None:
        out = out[: int(do["limit"])]
    return out


def run_rerank(plugin: Plugin, rule: Rule, ctx: Dict[str, Any], providers: Providers) -> Any:
    do = X.evaluate(rule.do or {}, ctx)
    cands = list(do.get("candidates") or [])
    field = do.get("field", "text")
    cfg = _cfg(plugin, do)
    docs = [X.to_text(c.get(field)) if isinstance(c, dict) else X.to_text(c) for c in cands]
    scores = providers.reranker(cfg).scores(X.to_text(do.get("query")), docs, cfg)
    out = []
    for c, s in zip(cands, scores):
        d = dict(c) if isinstance(c, dict) else {"value": c}
        d["rerank_score"] = round(float(s), 6)
        out.append(d)
    out.sort(key=lambda d: -d["rerank_score"])
    ms = do.get("min_score")
    if ms is not None:
        out = [d for d in out if d["rerank_score"] >= float(ms)]
    if do.get("top_k") is not None:
        out = out[: int(do["top_k"])]
    return out


def run_transform(plugin: Plugin, rule: Rule, ctx: Dict[str, Any], providers: Providers) -> Any:
    """No external call: ``do`` (if any) is evaluated and becomes ${result}."""
    return X.evaluate(rule.do, ctx) if rule.do is not None else None


ENGINES = {
    "llm": run_llm,
    "embedding": run_embedding,
    "rrf": run_rrf,
    "rerank": run_rerank,
    "transform": run_transform,
}


def run_exec(plugin: Plugin, rule: Rule, ctx: Dict[str, Any], providers: Providers) -> Any:
    fn = ENGINES.get(plugin.engine or "")
    if fn is None:
        raise ExecError(f"unknown engine {plugin.engine}")
    try:
        return fn(plugin, rule, ctx, providers)
    except (ProviderError, X.ExprError) as e:
        raise ExecError(str(e)) from e
