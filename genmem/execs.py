"""Exec plugin engines (spec_new §7): llm, embedding, rrf, rerank, transform.

An exec rule's `do` is a step list (see steps.py); the `call` verb invokes the plugin's engine
with the call's parameters.  `do: {<params>}` is shorthand for `do: [{call: {<params>}}]`.
Engines are pure functions  params → result;  they never see the rest of the rule.
"""
from __future__ import annotations

from typing import Any, Dict, List

from . import expr as X
from .providers import Providers, ProviderError, check_schema, parse_json_output
from .spec import Plugin, Rule
from .steps import StepRunner


class ExecError(Exception):
    pass


# parameters an engine receives unevaluated (templates / schemas / per-item formulas)
RAW_CALL_PARAMS = {
    "llm": {"prompt", "system", "output_schema"},
    "rrf": {"formula"},
}


def _cfg(plugin: Plugin, do: Dict[str, Any]) -> Dict[str, Any]:
    cfg = dict(plugin.config or {})
    cfg.update(do.get("config") or {})
    return cfg


class ExecRuntime(StepRunner):
    kind = "exec"
    raw_params = ("call",)

    def __init__(self, plugin: Plugin, rule: Rule, providers: Providers):
        self.plugin, self.rule, self.providers = plugin, rule, providers

    def verb(self, verb, arg, params, ctx, step):
        if not isinstance(arg, dict):
            raise ExecError("call needs a mapping of engine parameters")
        raw = RAW_CALL_PARAMS.get(self.plugin.engine or "", set())
        call = {k: (v if k in raw else X.evaluate(v, ctx)) for k, v in arg.items()}
        fn = ENGINES.get(self.plugin.engine or "")
        if fn is None:
            raise ExecError(f"unknown engine {self.plugin.engine}")
        try:
            return fn(self, call, ctx)
        except (ProviderError, X.ExprError) as e:
            raise ExecError(str(e)) from e

    def model_inputs(self, ctx: Dict[str, Any]) -> Dict[str, Any]:
        """What a (mock) model may look at: enclosing foreach items first, then the rule inputs."""
        out = {n: ctx.get(n) for n in ctx.get("$items", [])}
        for n in self.rule.needs:
            out.setdefault(n.alias, ctx.get(n.alias))
        return out


def run_llm(rt: ExecRuntime, do: Dict[str, Any], ctx: Dict[str, Any]) -> Any:
    if "prompt" not in do:
        raise ExecError("llm call needs a prompt")
    prompt = X.render_template(str(do["prompt"]), ctx)
    system = X.render_template(str(do["system"]), ctx) if do.get("system") else None
    cfg = _cfg(rt.plugin, do)
    as_json = do.get("json", True) is not False
    cfg.setdefault("json", as_json)
    schema = do.get("output_schema")
    text = rt.providers.llm(cfg).complete(prompt, system=system, config=cfg, schema=schema,
                                          inputs=rt.model_inputs(ctx))
    if not as_json:
        return {"text": text}
    value = parse_json_output(text)
    if schema is not None:
        errs = check_schema(value, schema)
        if errs:
            raise ExecError("output does not match output_schema: " + "; ".join(errs[:5]))
    return value


def run_embedding(rt: ExecRuntime, do: Dict[str, Any], ctx: Dict[str, Any]) -> Any:
    texts = do.get("texts")
    cfg = _cfg(rt.plugin, do)
    emb = rt.providers.embedding(cfg)
    if texts is None:
        return None
    if isinstance(texts, list):
        if do.get("join"):
            return emb.embed([X.to_text(do.get("sep", "\n")).join(X.to_text(t) for t in texts)], cfg)[0]
        return emb.embed([X.to_text(t) for t in texts], cfg) if texts else []
    return emb.embed([X.to_text(texts)], cfg)[0]


def run_rrf(rt: ExecRuntime, do: Dict[str, Any], ctx: Dict[str, Any]) -> Any:
    """Reciprocal-rank fusion: score(d) = Σ_i w_i / (k + rank_i(d)).
    ``mode: weighted`` instead sums w_i * item.score (score fusion).
    ``mode: formula`` takes named lists and a per-item ``formula`` (see run_formula)."""
    if do.get("mode") == "formula":
        return run_formula(do, ctx)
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


def run_formula(do: Dict[str, Any], ctx: Dict[str, Any]) -> Any:
    """Score fusion with an explicit formula.

        lists:      {sem: [...], bm25: [...], boost: [...]}   (items keyed by `key`, default node_id)
        candidates: sem          – which list(s) define the candidate set (default: union of all)
        formula:    "(${score.sem} + ${score.bm25}) / 2"
        min:        {sem: 0.1}   – drop candidates whose list score is below the floor
        limit:      10

    Inside `formula`: ${score.<list>} is the item's best score in that list (0 when absent),
    ${any.<list>} is true when that list is non-empty, ${item} is the merged item, and every
    name of the rule context is still visible."""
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


def run_rerank(rt: ExecRuntime, do: Dict[str, Any], ctx: Dict[str, Any]) -> Any:
    cands = list(do.get("candidates") or [])
    field = do.get("field", "text")
    cfg = _cfg(rt.plugin, do)
    docs = [X.to_text(c.get(field)) if isinstance(c, dict) else X.to_text(c) for c in cands]
    scores = rt.providers.reranker(cfg).scores(X.to_text(do.get("query")), docs, cfg)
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


def run_transform(rt: ExecRuntime, do: Dict[str, Any], ctx: Dict[str, Any]) -> Any:
    """No external call: the (evaluated) `value` parameter is the result."""
    return do.get("value")


ENGINES = {
    "llm": run_llm,
    "embedding": run_embedding,
    "rrf": run_rrf,
    "rerank": run_rerank,
    "transform": run_transform,
}
