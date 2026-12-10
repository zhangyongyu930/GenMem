"""Steps: the single execution model shared by every rule's `do` (spec_new §5).

A rule's `do` is a list of steps.  Each step is a mapping with exactly one *verb* key; the other
keys are parameters.  Parameters common to every step:

    as:        name bound to the step's result
    when:      condition (expression); a false condition skips the step
    else:      value bound to `as` when the step is skipped
    *_as:      auxiliary results some verbs expose (errors_as, existing_as)

Verbs common to all plugin kinds:  let, foreach.
View plugins add the storage verbs (insert … spread); exec plugins add `call` (invoke the
plugin's engine).  Every name a step list can bind is pre-bound to null when the list starts,
so a skipped step without `else` leaves the name null (or at its earlier value).
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Set

from . import expr as X

COMMON_VERBS = ("let", "foreach")
VIEW_VERBS = (
    "insert", "update", "upsert", "insert_new", "delete", "link", "unlink",
    "get", "filter", "recent", "count", "vector_search", "text_search", "neighbors", "spread",
)
EXEC_VERBS = ("call",)
STEP_KEYS = ("as", "when", "else", "do", "item", "collect")
AUX_NAME_PARAMS = ("errors_as", "existing_as")


def verbs_for(kind: str) -> tuple:
    if kind == "view":
        return COMMON_VERBS + VIEW_VERBS
    if kind == "exec":
        return COMMON_VERBS + EXEC_VERBS
    return ()


def step_verb(step: Dict[str, Any], kind: str) -> Optional[str]:
    vs = [k for k in step if k in verbs_for(kind)]
    return vs[0] if len(vs) == 1 else None


def bound_names(steps: Iterable[Any]) -> List[str]:
    """Names bound directly by this step list (not by nested foreach bodies)."""
    out: List[str] = []
    for s in steps or []:
        if not isinstance(s, dict):
            continue
        if s.get("as"):
            out.append(str(s["as"]))
        elif "call" in s:
            out.append("result")
        for k in AUX_NAME_PARAMS:
            if s.get(k):
                out.append(str(s[k]))
    return out


def all_names(steps: Iterable[Any]) -> Set[str]:
    """Every name bound anywhere in a step list, including foreach items and bodies."""
    names: Set[str] = set(bound_names(steps))
    for s in steps or []:
        if isinstance(s, dict) and "foreach" in s:
            names.add(str(s.get("item", "item")))
            names.add("index")
            names |= all_names(s.get("do") or [])
    return names


def walk(steps: Iterable[Any]):
    """Yield every step, depth first (foreach bodies included)."""
    for s in steps or []:
        if isinstance(s, dict):
            yield s
            if "foreach" in s:
                yield from walk(s.get("do") or [])


class StepRunner:
    kind = "base"
    raw_params: tuple = ()  # parameters passed through without evaluation

    def run(self, steps: List[Dict[str, Any]], ctx: Dict[str, Any]) -> Any:
        """Run a step list in `ctx` (mutated: names are bound into it). Returns the last result."""
        for n in bound_names(steps):
            ctx.setdefault(n, None)
        last = None
        for step in steps or []:
            verb = step_verb(step, self.kind)
            if verb is None:
                raise X.ExprError(f"step must have exactly one verb of {verbs_for(self.kind)}: {list(step)}")
            name = step.get("as") or ("result" if verb == "call" else None)
            if "when" in step and not X.eval_condition(step["when"], ctx):
                if name and "else" in step:
                    ctx[name] = last = X.evaluate(step["else"], ctx)
                continue
            last = self._dispatch(verb, step, ctx)
            if name:
                ctx[name] = last
        return last

    def _dispatch(self, verb: str, step: Dict[str, Any], ctx: Dict[str, Any]) -> Any:
        if verb == "foreach":
            return self._foreach(step, ctx)
        if verb == "let":
            return X.evaluate(step["let"], ctx)
        arg = step[verb] if verb in self.raw_params else X.evaluate(step[verb], ctx)
        params = {k: (v if k in self.raw_params else X.evaluate(v, ctx))
                  for k, v in step.items() if k != verb and k not in STEP_KEYS}
        return self.verb(verb, arg, params, ctx, step)

    def verb(self, verb: str, arg: Any, params: Dict[str, Any], ctx: Dict[str, Any], step: Dict[str, Any]) -> Any:
        raise NotImplementedError(verb)

    def _foreach(self, step: Dict[str, Any], ctx: Dict[str, Any]) -> List[Any]:
        """foreach: <list>, item: <name>, do: [...], collect: <name>?
        Without `collect` the result is the list of each iteration's last value; with `collect` it
        is the list of that name's values (list values are concatenated)."""
        items = X.evaluate(step["foreach"], ctx)
        items = [] if items is None else (items if isinstance(items, list) else [items])
        item_name = str(step.get("item", "item"))
        collect = step.get("collect")
        results: List[Any] = []
        for i, it in enumerate(items):
            sub = dict(ctx)
            sub[item_name] = it
            sub["index"] = i
            sub["$items"] = [item_name] + [n for n in ctx.get("$items", []) if n != item_name]
            last = self.run(step.get("do") or [], sub)
            v = sub.get(collect) if collect else last
            if collect and isinstance(v, list):
                results.extend(v)
            elif v is not None or not collect:
                results.append(v)
        return results
