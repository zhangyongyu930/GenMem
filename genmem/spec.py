"""Loading a GenMem YAML system into typed specs, plus static validation (spec §3, §4, §9.3)."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple

import yaml

from . import expr as X

PLUGIN_KINDS = ("gate_in", "gate_out", "view", "exec")
NODE_TYPES = ("str", "int", "float", "bool", "vector", "list", "dict", "any", "datetime")
RESERVED_NODE_FIELDS = {
    "node_id", "created_seq", "updated_seq", "op_id", "version", "created_at", "updated_at",
    "score", "edge",
}
VIEW_ACTIONS = (
    "insert", "update", "upsert", "insert_new", "delete", "link", "unlink",
    "get", "filter", "recent", "vector_search", "text_search", "neighbors", "spread",
    "count", "foreach", "let",
)
STORE_ACTIONS = {"insert", "update", "upsert", "insert_new", "delete", "link", "unlink"}
EXEC_ENGINES = ("llm", "embedding", "rrf", "rerank", "transform")
ERROR_SUFFIX = "#error"


class SpecError(Exception):
    """A fatal static error in a system declaration."""

    def __init__(self, errors: List[str]):
        self.errors = errors
        super().__init__("\n".join(errors))


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------
@dataclass
class Need:
    plugin: str
    rule: str
    alias: str
    alternatives: List[Tuple[str, str]] = field(default_factory=list)  # OR-sources (incl. the first)

    @property
    def source(self) -> Tuple[str, str]:
        return (self.plugin, self.rule)

    @property
    def sources(self) -> List[Tuple[str, str]]:
        return self.alternatives or [(self.plugin, self.rule)]


@dataclass
class Rule:
    name: str
    needs: List[Need]
    do: Any = None
    output: Any = None
    has_output: bool = False
    when: Any = None
    else_: Any = None
    has_else: bool = False
    retry: int = 0
    timeout: Optional[float] = None
    returns_for: Optional[str] = None
    raw: Dict[str, Any] = field(default_factory=dict)


@dataclass
class Operation:
    name: str
    input: Dict[str, Dict[str, Any]]  # param -> {type, optional, default}
    schedule: Optional[Dict[str, Any]] = None


@dataclass
class Plugin:
    name: str
    kind: str
    rules: List[Rule] = field(default_factory=list)
    operations: Dict[str, Operation] = field(default_factory=dict)  # gate_in
    structure: str = "list"  # view
    node: Dict[str, str] = field(default_factory=dict)  # view
    edges: List[Dict[str, Any]] = field(default_factory=list)  # view graph
    storage: Dict[str, Any] = field(default_factory=dict)  # view
    engine: Optional[str] = None  # exec
    config: Dict[str, Any] = field(default_factory=dict)  # exec
    raw: Dict[str, Any] = field(default_factory=dict)

    def rule(self, name: str) -> Optional[Rule]:
        for r in self.rules:
            if r.name == name:
                return r
        return None


@dataclass
class System:
    name: str
    plugins: List[Plugin]
    base_dir: str
    description: str = ""
    warnings: List[str] = field(default_factory=list)

    def plugin(self, name: str) -> Optional[Plugin]:
        for p in self.plugins:
            if p.name == name:
                return p
        return None

    @property
    def gate_in(self) -> List[Plugin]:
        return [p for p in self.plugins if p.kind == "gate_in"]

    @property
    def gate_out(self) -> List[Plugin]:
        return [p for p in self.plugins if p.kind == "gate_out"]

    def operations(self) -> Dict[str, Tuple[Plugin, Operation]]:
        out = {}
        for g in self.gate_in:
            for name, op in g.operations.items():
                out[name] = (g, op)
        return out


# ---------------------------------------------------------------------------
# YAML loading with ${...} protection
# ---------------------------------------------------------------------------
_TOKEN_RE = re.compile(r"__GMREF(\d+)__")


def _protect_refs(text: str) -> Tuple[str, List[str]]:
    table: List[str] = []

    def sub(m):
        table.append(m.group(0))
        return f"__GMREF{len(table) - 1}__"

    return X.REF_RE.sub(sub, text), table


def _restore(obj: Any, table: List[str]) -> Any:
    if isinstance(obj, str):
        return _TOKEN_RE.sub(lambda m: table[int(m.group(1))], obj)
    if isinstance(obj, dict):
        return {_restore(k, table): _restore(v, table) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_restore(v, table) for v in obj]
    return obj


_OPT_TYPE_RE = re.compile(r"(:[ \t]*)(str|int|float|bool|list|dict|vector|any|datetime)\?(?=[ \t]*[,}\]])")


def load_yaml_text(text: str) -> Any:
    # `{k: str?}` is a YAML syntax error ('?' is a flow indicator) – quote such optional types
    text = _OPT_TYPE_RE.sub(lambda m: f'{m.group(1)}"{m.group(2)}?"', text)
    protected, table = _protect_refs(text)
    try:
        return _restore(yaml.safe_load(protected), table)
    except yaml.YAMLError as e:
        raise SpecError([f"YAML syntax error: {_restore(str(e), table)}"
                         + ("  (hint: quote values like \"str?\" inside {…} flow maps)" if "'?'" in str(e) else "")])


def _maybe_file(value: Any, base_dir: str) -> Any:
    """`prompt: prompts/x.md` → file contents (relative to the YAML file)."""
    if isinstance(value, str) and "\n" not in value and re.search(r"\.(md|txt|prompt|j2)$", value.strip()):
        path = os.path.join(base_dir, value.strip())
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                return f.read()
        raise SpecError([f"prompt file not found: {path}"])
    return value


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------
def _parse_need(item: Any, where: str, errors: List[str]) -> Optional[Need]:
    if isinstance(item, str):
        item = {"from": item}
    if not isinstance(item, dict) or "from" not in item:
        errors.append(f"{where}: each need must be {{from: <plugin>.<rule>, as: <alias>}}")
        return None
    srcs = item["from"] if isinstance(item["from"], list) else [item["from"]]
    pairs = []
    for src in srcs:
        src = str(src)
        if "." not in src:
            errors.append(f"{where}: bad message reference '{src}' (expected <plugin>.<rule>)")
            return None
        pairs.append(tuple(src.split(".", 1)))
    if not pairs:
        errors.append(f"{where}: empty 'from'")
        return None
    plugin, rule = pairs[0]
    alias = item.get("as") or rule.replace(ERROR_SUFFIX, "_error")
    return Need(plugin, rule, str(alias), pairs if len(pairs) > 1 else [])


def _parse_rule(raw: Any, where: str, base_dir: str, errors: List[str]) -> Optional[Rule]:
    if not isinstance(raw, dict) or "name" not in raw:
        errors.append(f"{where}: rule must be a mapping with a 'name'")
        return None
    name = str(raw["name"])
    w = f"{where}.{name}"
    needs_raw = raw.get("needs") or []
    if not isinstance(needs_raw, list):
        needs_raw = [needs_raw]
    needs = [n for n in (_parse_need(x, w, errors) for x in needs_raw) if n]
    aliases = [n.alias for n in needs]
    if len(set(aliases)) != len(aliases):
        errors.append(f"{w}: duplicate alias in needs: {aliases}")
    do = raw.get("do")
    if isinstance(do, dict):
        do = dict(do)
        for k in ("prompt", "system"):
            if k in do:
                do[k] = _maybe_file(do[k], base_dir)
        if isinstance(do.get("vars"), dict):
            do["vars"] = {k: _maybe_file(v, base_dir) for k, v in do["vars"].items()}
    return Rule(
        name=name,
        needs=needs,
        do=do,
        output=raw.get("output"),
        has_output="output" in raw,
        when=raw.get("when"),
        else_=raw.get("else"),
        has_else="else" in raw,
        retry=int(raw.get("retry", 0) or 0),
        timeout=float(raw["timeout"]) if raw.get("timeout") is not None else None,
        returns_for=raw.get("returns_for"),
        raw=raw,
    )


def _parse_param(spec: Any) -> Dict[str, Any]:
    if isinstance(spec, dict):
        t = str(spec.get("type", "any"))
        d = {"type": t.rstrip("?"), "optional": t.endswith("?") or "default" in spec or bool(spec.get("optional"))}
        if "default" in spec:
            d["default"] = spec["default"]
        return d
    t = str(spec or "any")
    return {"type": t.rstrip("?"), "optional": t.endswith("?")}


def parse_system(data: Dict[str, Any], base_dir: str = ".", name: str = "system") -> System:
    errors: List[str] = []
    if not isinstance(data, dict) or not isinstance(data.get("plugins"), list):
        raise SpecError(["top level must be a mapping with a 'plugins' list"])
    plugins: List[Plugin] = []
    for i, raw in enumerate(data["plugins"]):
        if not isinstance(raw, dict) or "name" not in raw or "kind" not in raw:
            errors.append(f"plugins[{i}]: needs 'name' and 'kind'")
            continue
        p = Plugin(name=str(raw["name"]), kind=str(raw["kind"]), raw=raw)
        if p.kind not in PLUGIN_KINDS:
            errors.append(f"{p.name}: unknown kind '{p.kind}' (expected one of {PLUGIN_KINDS})")
            continue
        if "." in p.name or "#" in p.name:
            errors.append(f"{p.name}: plugin names may not contain '.' or '#'")
        if p.kind == "gate_in":
            for op_name, op_raw in (raw.get("operations") or {}).items():
                op_raw = op_raw or {}
                inp = {k: _parse_param(v) for k, v in (op_raw.get("input") or {}).items()}
                p.operations[str(op_name)] = Operation(str(op_name), inp, op_raw.get("schedule"))
            if raw.get("rules"):
                errors.append(f"{p.name}: gate_in plugins have no rules")
        else:
            for r in raw.get("rules") or []:
                rule = _parse_rule(r, p.name, base_dir, errors)
                if rule:
                    if p.rule(rule.name):
                        errors.append(f"{p.name}: duplicate rule name '{rule.name}'")
                    p.rules.append(rule)
        if p.kind == "view":
            p.structure = str(raw.get("structure", "list"))
            if p.structure not in ("list", "graph"):
                errors.append(f"{p.name}: structure must be list or graph")
            p.node = {str(k): str(v) for k, v in (raw.get("node") or {}).items()}
            for k, v in p.node.items():
                if k in RESERVED_NODE_FIELDS:
                    errors.append(f"{p.name}: node field '{k}' is reserved metadata")
                if v.rstrip("?") not in NODE_TYPES:
                    errors.append(f"{p.name}: node field '{k}' has unknown type '{v}'")
            p.edges = [e if isinstance(e, dict) else {"type": str(e)} for e in (raw.get("edges") or [])]
            if p.edges and p.structure != "graph":
                errors.append(f"{p.name}: 'edges' is only valid for structure: graph")
            p.storage = raw.get("storage") or {}
        if p.kind == "exec":
            p.engine = raw.get("engine")
            if p.engine not in EXEC_ENGINES:
                errors.append(f"{p.name}: unknown engine '{p.engine}' (expected one of {EXEC_ENGINES})")
            p.config = raw.get("config") or {}
        plugins.append(p)
    names = [p.name for p in plugins]
    dups = {n for n in names if names.count(n) > 1}
    if dups:
        errors.append(f"duplicate plugin names: {sorted(dups)}")
    if errors:
        raise SpecError(errors)
    system = System(name=str(data.get("name", name)), plugins=plugins, base_dir=base_dir,
                    description=str(data.get("description", "")))
    validate(system)
    return system


def load_system(path: str) -> System:
    with open(path, encoding="utf-8") as f:
        text = f.read()
    data = load_yaml_text(text)
    base = os.path.dirname(os.path.abspath(path))
    default_name = os.path.splitext(os.path.basename(path))[0]
    return parse_system(data, base, default_name)


# ---------------------------------------------------------------------------
# Static validation (spec §9.3)
# ---------------------------------------------------------------------------
def _rule_sources(system: System) -> Set[Tuple[str, str]]:
    out: Set[Tuple[str, str]] = set()
    for p in system.plugins:
        if p.kind == "gate_in":
            for op in p.operations:
                out.add((p.name, op))
        else:
            for r in p.rules:
                out.add((p.name, r.name))
                out.add((p.name, r.name + ERROR_SUFFIX))
    return out


def flow_edges(system: System) -> Dict[Tuple[str, str], Set[Tuple[str, str]]]:
    """(plugin, rule) message source → set of (plugin, rule) that consume it."""
    g: Dict[Tuple[str, str], Set[Tuple[str, str]]] = {}
    for p in system.plugins:
        for r in p.rules:
            for n in r.needs:
                for src in n.sources:
                    g.setdefault(src, set()).add((p.name, r.name))
    return g


def _defined_names_in_do(do: Any) -> List[str]:
    names = []
    if isinstance(do, list):
        for a in do:
            if isinstance(a, dict):
                if "as" in a:
                    names.append(str(a["as"]))
                if "foreach" in a:
                    names.append(str(a.get("item", "item")))
                    names.append("index")
                    names.extend(_defined_names_in_do(a.get("do")))
                if "existing_as" in a:
                    names.append(str(a["existing_as"]))
                if "update" in a and "as" in a:
                    names.append(str(a["as"]) + "_errors")
    return names


def validate(system: System) -> None:
    errors: List[str] = []
    warnings: List[str] = []
    sources = _rule_sources(system)
    plugins = {p.name: p for p in system.plugins}
    ops = system.operations()
    if not system.gate_in:
        errors.append("system has no gate_in plugin")
    if not system.gate_out:
        errors.append("system has no gate_out plugin")
    if len(ops) != sum(len(g.operations) for g in system.gate_in):
        errors.append("operation names must be unique across gate_in plugins")

    for p in system.plugins:
        for r in p.rules:
            where = f"{p.name}.{r.name}"
            for n in r.needs:
                for sp, sr in n.sources:
                    if (sp, sr) not in sources:
                        errors.append(f"{where}: needs unknown message '{sp}.{sr}'")
            if p.kind != "gate_in" and not r.needs:
                errors.append(f"{where}: rule has no needs")
            # alias / reference check
            defined = {n.alias for n in r.needs} | {"$op_id", "$now", "$plugin", "$rule", "$seq"}
            if p.kind == "view":
                defined |= set(_defined_names_in_do(r.do))
                for a in (r.do or []) if isinstance(r.do, list) else []:
                    if isinstance(a, dict):
                        acts = [k for k in a if k in VIEW_ACTIONS]
                        if len(acts) != 1:
                            errors.append(f"{where}: each do-step needs exactly one action of {VIEW_ACTIONS}, got {list(a)}")
                if r.do is not None and not isinstance(r.do, list):
                    errors.append(f"{where}: view 'do' must be a list of actions")
            if p.kind == "exec":
                defined.add("result")
                if p.engine == "rrf":
                    defined |= {"score", "any", "item"}
                if isinstance(r.do, dict) and isinstance(r.do.get("vars"), dict):
                    defined |= set(r.do["vars"])
                if isinstance(r.do, dict) and "map" in r.do:
                    defined |= {str(r.do.get("item", "item")), "index"}
            refs = X.collect_refs([r.do, r.output, r.else_]) + X.collect_refs(r.when)
            for ref in refs:
                try:
                    root = X.ref_root(ref)
                except X.ExprError as e:
                    errors.append(f"{where}: {e}")
                    continue
                if root not in defined and not (p.kind == "view" and root == "item"):
                    errors.append(f"{where}: reference ${{{ref}}} uses undefined name '{root}'")
            for s in _strings(r.when) + _strings(r.output) + _strings(r.do) + _strings(r.else_):
                mode = X.string_mode(s)
                if mode == "expr" and s.startswith("="):
                    try:
                        X.compile_expr(s[1:])
                    except X.ExprError as e:
                        errors.append(f"{where}: bad expression {s!r}: {e}")
            if isinstance(r.when, str):
                try:
                    X.compile_expr(r.when[1:] if r.when.startswith("=") else r.when)
                except X.ExprError as e:
                    errors.append(f"{where}: bad 'when' expression {r.when!r}: {e}")
            if p.kind == "gate_out":
                target = r.returns_for or r.name
                if target not in ops:
                    errors.append(f"{where}: gate_out rule returns for unknown operation '{target}'")
            if p.kind == "exec" and p.engine == "llm":
                if not isinstance(r.do, dict) or "prompt" not in r.do:
                    errors.append(f"{where}: llm rules need do.prompt")

    # reachability: every op must reach a gate_out rule that returns for it
    g = flow_edges(system)
    for op_name, (gin, op) in ops.items():
        start = (gin.name, op_name)
        seen, stack = {start}, [start]
        while stack:
            cur = stack.pop()
            for nxt in g.get(cur, ()):  # consumers
                if nxt not in seen:
                    seen.add(nxt)
                    stack.append(nxt)
                    # errors produced by a rule flow too
                    err = (nxt[0], nxt[1] + ERROR_SUFFIX)
                    if err not in seen:
                        seen.add(err)
                        stack.append(err)
        ok = False
        for go in system.gate_out:
            for r in go.rules:
                if (r.returns_for or r.name) == op_name and (go.name, r.name) in seen:
                    ok = True
        if not ok:
            errors.append(f"operation '{op_name}' cannot reach a gate_out rule returning for it")

    # unused outputs (warning)
    consumed = set(g)
    for p in system.plugins:
        if p.kind in ("view", "exec"):
            for r in p.rules:
                if (p.name, r.name) not in consumed:
                    warnings.append(f"output of {p.name}.{r.name} is not needed by any rule")

    # cycles (warning)
    for cyc in _find_cycles(g):
        warnings.append("message flow cycle (make sure a 'when' bounds it): " + " → ".join(f"{a}.{b}" for a, b in cyc))

    system.warnings = warnings
    if errors:
        raise SpecError(errors)


def _strings(v: Any) -> List[str]:
    if isinstance(v, str):
        return [v]
    if isinstance(v, dict):
        return [s for x in v.values() for s in _strings(x)]
    if isinstance(v, list):
        return [s for x in v for s in _strings(x)]
    return []


def _find_cycles(g: Dict[Tuple[str, str], Set[Tuple[str, str]]]) -> List[List[Tuple[str, str]]]:
    color: Dict[Tuple[str, str], int] = {}
    cycles: List[List[Tuple[str, str]]] = []
    path: List[Tuple[str, str]] = []

    def dfs(u):
        color[u] = 1
        path.append(u)
        for v in sorted(g.get(u, ())):
            if color.get(v, 0) == 0:
                dfs(v)
            elif color.get(v) == 1:
                cycles.append(path[path.index(v):] + [v])
        path.pop()
        color[u] = 2

    for u in sorted(g):
        if color.get(u, 0) == 0:
            dfs(u)
    return cycles
