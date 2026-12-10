"""GenMem expression language (spec §4.4, open question §11.1).

Three ways a YAML string is interpreted (see `evaluate`):

1. ``"${a.b[0].c}"``      – exactly one reference → the raw referenced value.
2. ``"=<expr>"`` or a string that *starts with a builtin call*
   (``"zip(...)"``, ``"len(${x}) > 0"``) → evaluated as an expression.
3. anything else            – a template; each ``${...}`` is replaced by the
   string form of its value (JSON for non-strings).

The expression grammar is deliberately tiny: literals, ``${...}`` references,
whitelisted builtin calls, comparison / boolean / arithmetic operators,
list / dict literals.  There are no assignments, loops, lambdas or attribute
access on Python objects, so the language cannot become general-purpose code.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from typing import Any, Callable, Dict, List, Optional, Tuple

REF_RE = re.compile(r"\$\{([^{}]*)\}")
_SINGLE_REF_RE = re.compile(r"^\$\{([^{}]*)\}$")


class ExprError(Exception):
    pass


class _Missing:
    def __repr__(self) -> str:  # pragma: no cover
        return "<missing>"


MISSING = _Missing()


# ---------------------------------------------------------------------------
# Path resolution:  name(.field | [int] | [*] | ['key'])*
# ---------------------------------------------------------------------------
_PATH_TOKEN_RE = re.compile(
    r"""\s*(?:
        (?P<name>\$?[A-Za-z_][\w\-]*)
      | \[\s*(?P<idx>-?\d+)\s*\]
      | \[\s*(?P<star>\*)\s*\]
      | \[\s*['"](?P<key>[^'"]*)['"]\s*\]
      | (?P<dot>\.)
    )""",
    re.X,
)


@lru_cache(maxsize=4096)
def parse_path(path: str) -> Tuple[Tuple[str, Any], ...]:
    path = path.strip()
    if not path:
        raise ExprError("empty reference ${}")
    pos, out, expect_name = 0, [], True
    while pos < len(path):
        m = _PATH_TOKEN_RE.match(path, pos)
        if not m or m.end() == pos:
            raise ExprError(f"bad reference path: ${{{path}}}")
        pos = m.end()
        if m.group("name") is not None:
            if not expect_name:
                raise ExprError(f"bad reference path (missing '.'): ${{{path}}}")
            out.append(("key", m.group("name")))
            expect_name = False
        elif m.group("dot"):
            expect_name = True
        elif m.group("idx") is not None:
            out.append(("idx", int(m.group("idx"))))
        elif m.group("star"):
            out.append(("star", None))
        else:
            out.append(("key", m.group("key")))
            expect_name = False
    if not out or out[0][0] != "key":
        raise ExprError(f"reference must start with a name: ${{{path}}}")
    return tuple(out)


def ref_root(path: str) -> str:
    return parse_path(path)[0][1]


def _step(value: Any, kind: str, arg: Any) -> Any:
    if value is MISSING or value is None:
        return MISSING
    if kind == "key":
        if isinstance(value, dict):
            return value.get(arg, MISSING)
        return MISSING
    if kind == "idx":
        if isinstance(value, (list, tuple)) and -len(value) <= arg < len(value):
            return value[arg]
        return MISSING
    raise AssertionError(kind)


def resolve_path(ctx: Dict[str, Any], path: str) -> Any:
    toks = parse_path(path)
    root = toks[0][1]
    if root not in ctx:
        raise ExprError(f"undefined reference '{root}' in ${{{path}}}")
    return _walk(ctx[root], toks[1:])


def _walk(value: Any, toks) -> Any:
    for i, (kind, arg) in enumerate(toks):
        if kind == "star":
            if value is MISSING or value is None:
                return []
            if not isinstance(value, (list, tuple)):
                raise ExprError("[*] applied to a non-list value")
            rest = toks[i + 1:]
            return [_none(_walk(v, rest)) for v in value]
        value = _step(value, kind, arg)
    return value


def _none(v: Any) -> Any:
    return None if v is MISSING else v


# ---------------------------------------------------------------------------
# Builtins.  Scalar string helpers broadcast over lists.
# ---------------------------------------------------------------------------
def _broadcast(fn: Callable[[Any], Any]) -> Callable[[Any], Any]:
    def wrapped(x, *a, **kw):
        if isinstance(x, list):
            return [fn(v, *a, **kw) for v in x]
        return fn(x, *a, **kw)

    wrapped.__name__ = fn.__name__
    return wrapped


def _to_text(v: Any) -> str:
    if v is None or v is MISSING:
        return ""
    if isinstance(v, str):
        return v
    return json.dumps(v, ensure_ascii=False, sort_keys=True)


def _zip(*lists, **named):
    """zip(list_of_dicts, field=list, ...) → per-index merged dicts.
    zip(a, b) with plain lists → list of [a_i, b_i]."""
    if lists and all(isinstance(x, list) for x in lists) and lists and all(
        isinstance(i, dict) for i in lists[0]
    ) and len(lists) == 1:
        base = lists[0]
        out = []
        for i, item in enumerate(base):
            d = dict(item)
            for k, vals in named.items():
                d[k] = (vals[i] if i < len(vals) else None) if isinstance(vals, list) else vals
            out.append(d)
        return out
    if named and not lists:
        keys = list(named)
        n = max((len(v) for v in named.values() if isinstance(v, list)), default=0)
        return [
            {k: ((named[k][i] if i < len(named[k]) else None) if isinstance(named[k], list) else named[k])
             for k in keys}
            for i in range(n)
        ]
    return [list(t) for t in zip(*lists)]


def _filter(items, **conds):
    """filter(list, field=value, ...) keeps dict items whose fields equal value.
    A value given as a list means "field in list"."""
    if not items:
        return []
    out = []
    for it in items:
        ok = True
        for k, v in conds.items():
            cur = it.get(k) if isinstance(it, dict) else None
            if isinstance(v, list):
                ok = cur in v
            else:
                ok = cur == v
            if not ok:
                break
        if ok:
            out.append(it)
    return out


def _exclude(items, **conds):
    keep = _filter(items, **conds)
    return [i for i in (items or []) if i not in keep]


def _pluck(items, field):
    return [i.get(field) if isinstance(i, dict) else None for i in (items or [])]


def _pick(obj, *fields):
    if isinstance(obj, list):
        return [_pick(o, *fields) for o in obj]
    return {f: obj.get(f) for f in fields if isinstance(obj, dict) and f in obj}


def _omit(obj, *fields):
    if isinstance(obj, list):
        return [_omit(o, *fields) for o in obj]
    return {k: v for k, v in (obj or {}).items() if k not in fields}


def _merge(*dicts, **extra):
    out: Dict[str, Any] = {}
    for d in dicts:
        if isinstance(d, dict):
            out.update(d)
    out.update(extra)
    return out


def _set(items, **fields):
    """set(list_of_dicts, field=value_or_list) – add/overwrite fields."""
    if isinstance(items, dict):
        return _merge(items, **fields)
    return _zip(items or [], **fields)


def _flatten(lists):
    out = []
    for x in lists or []:
        if isinstance(x, list):
            out.extend(x)
        elif x is not None:
            out.append(x)
    return out


def _unique(items, key=None):
    seen, out = set(), []
    for it in items or []:
        k = it.get(key) if (key and isinstance(it, dict)) else json.dumps(it, sort_keys=True, ensure_ascii=False)
        if k in seen:
            continue
        seen.add(k)
        out.append(it)
    return out


def _sort_by(items, field, desc=False):
    def k(it):
        v = it.get(field) if isinstance(it, dict) else it
        return (v is None, v if v is not None else 0)

    return sorted(items or [], key=k, reverse=bool(desc))


def _join(items, sep="\n"):
    return sep.join(_to_text(i) for i in (items or []) if i is not None)


_ITEM_TMPL_RE = re.compile(r"\{([A-Za-z_][\w]*(?:(?:\.[A-Za-z_][\w]*)|(?:\[-?\d+\]))*)\}")


def _render_item(it, template):
    ctx = it if isinstance(it, dict) else {"item": it}
    return _ITEM_TMPL_RE.sub(lambda m: _to_text(_none(_walk_root(ctx, m.group(1)))), template)


def _format_lines(items, template="{text}", sep="\n"):
    """lines(list, "{role}: {content}") – render each item with a {field} template and join."""
    return sep.join(_render_item(it, template) for it in (items or []))


def _walk_root(ctx, path):
    toks = parse_path(path)
    if toks[0][1] not in ctx:
        return MISSING
    return _walk(ctx[toks[0][1]], toks[1:])


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _date_add(iso: str, days=0, hours=0, minutes=0, seconds=0):
    try:
        d = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return iso
    return (d + timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)).isoformat()


def _enumerate(items, field="idx", start=0):
    out = []
    for i, it in enumerate(items or []):
        d = dict(it) if isinstance(it, dict) else {"value": it}
        d[field] = str(i + start)
        out.append(d)
    return out


def _lookup(items, key_field, keys, value_field=None):
    """lookup(items, 'idx', ['0','2'], 'node_id') – map keys → field via key_field."""
    table = {str(i.get(key_field)): i for i in (items or []) if isinstance(i, dict)}
    single = not isinstance(keys, list)
    ks = [keys] if single else (keys or [])
    out = []
    for k in ks:
        it = table.get(str(k))
        if it is None:
            out.append(None)
        else:
            out.append(it.get(value_field) if value_field else it)
    return out[0] if single else [o for o in out if o is not None]


def _tokens(text):
    return re.findall(r"[\w]+", str(text or "").lower())


def _truncate(s, n):
    if isinstance(s, list):
        return [_truncate(x, n) for x in s]
    s = _to_text(s)
    return s if len(s) <= int(n) else s[: int(n)]


def _if(cond, a, b=None):
    return a if cond else b


def _coalesce(*vals):
    for v in vals:
        if v is not None and v is not MISSING and v != "" and v != []:
            return v
    return None


def _count(items, **conds):
    return len(_filter(items, **conds)) if conds else len(items or [])


def _sum(items, field=None):
    vals = _pluck(items, field) if field else (items or [])
    return sum(float(v) for v in vals if v is not None)


def _max(*a, field=None):
    vals = a[0] if len(a) == 1 and isinstance(a[0], list) else list(a)
    if field:
        vals = _pluck(vals, field)
    vals = [v for v in vals if v is not None]
    return max(vals) if vals else None


def _min(*a, field=None):
    vals = a[0] if len(a) == 1 and isinstance(a[0], list) else list(a)
    if field:
        vals = _pluck(vals, field)
    vals = [v for v in vals if v is not None]
    return min(vals) if vals else None


def _take(items, n):
    return list(items or [])[: int(n)]


def _skip(items, n):
    return list(items or [])[int(n):]


def _range(n):
    return list(range(int(n)))


def _contains(haystack, needle):
    if haystack is None:
        return False
    if isinstance(haystack, str):
        return str(needle).lower() in haystack.lower()
    return needle in haystack


def _concat(*lists):
    out = []
    for l in lists:
        if isinstance(l, list):
            out.extend(l)
        elif l is not None:
            out.append(l)
    return out


def _sigmoid(x, steepness=1.0, midpoint=0.0):
    return 1.0 / (1.0 + math.exp(-steepness * (float(x) - midpoint)))


def _chunk_text(text, size=2000, overlap=0):
    text = _to_text(text)
    size = int(size)
    if size <= 0 or len(text) <= size:
        return [text] if text else []
    out, i, step = [], 0, max(1, size - int(overlap))
    while i < len(text):
        out.append(text[i:i + size])
        i += step
    return out


def _sentences(text):
    parts = re.split(r"(?<=[.!?。！？])\s*", _to_text(text))
    return [p.strip() for p in parts if p.strip()]


def _explode(items, field, as_=None, **kw):
    """explode(items, 'entities', as='entity') – one copy of each item per element of item[field].
    Each copy gets `as` (default: field) set to the element and `fanout` = len(item[field])."""
    name = kw.get("as", as_) or field
    out = []
    for it in items or []:
        if not isinstance(it, dict):
            continue
        vals = it.get(field) or []
        if not isinstance(vals, list):
            vals = [vals]
        for pos, v in enumerate(vals):
            d = dict(it)
            d[name] = v
            d["fanout"] = len(vals)
            d["pos"] = pos
            out.append(d)
    return out


def _fmt(items, template):
    """fmt(items, "{role}: {content}") – render each item with a {field} template → list of strings.
    fmt(obj, template) on a single dict → one string.  Missing fields render as ''."""
    if isinstance(items, list):
        return [_render_item(i, template) for i in items]
    return _render_item(items, template)


def _parse_dt(v):
    if v is None or v == "":
        return None
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d


def _hours_between(a, b):
    da, db = _parse_dt(a), _parse_dt(b)
    if da is None or db is None:
        return None
    return abs((da - db).total_seconds()) / 3600.0


def _approx_tokens(v):
    return int(len(_to_text(v)) / 4) + 1 if v not in (None, "") else 0


def _take_tokens(items, budget, field=None, from_end=False):
    """Keep items (in order) until the approximate token budget is used up.
    from_end=true keeps the most recent items (still returned in chronological order)."""
    items = list(items or [])
    seq = list(reversed(items)) if from_end else items
    out, used = [], 0
    for it in seq:
        t = _approx_tokens(it.get(field) if (field and isinstance(it, dict)) else it)
        if used + t > int(budget):
            break
        used += t
        out.append(it)
    return list(reversed(out)) if from_end else out


def _get(obj, key, default=None):
    if isinstance(obj, dict):
        return obj.get(key, default)
    if isinstance(obj, list) and isinstance(key, int) and -len(obj) <= key < len(obj):
        return obj[key]
    return default


def _index_of(items, key_field, value):
    for i, it in enumerate(items or []):
        if isinstance(it, dict) and it.get(key_field) == value:
            return i
    return -1


def _lift(items, field):
    """lift(items, 'e') – merge each item's dict-valued `field` into the item itself."""
    out = []
    for it in items or []:
        if isinstance(it, dict):
            d = {k: v for k, v in it.items() if k != field}
            sub = it.get(field)
            if isinstance(sub, dict):
                d.update(sub)
            out.append(d)
    return out


BUILTINS: Dict[str, Callable[..., Any]] = {
    "lift": _lift,
    "lengths": lambda xs: [0 if x is None else len(x) for x in (xs or [])],
    "equals": _broadcast(lambda x, v: x == v),
    "grep": lambda items, pat: [x for x in (items or []) if isinstance(x, str) and re.search(pat, x)],
    "minus": lambda a, b: [x for x in (a or []) if x not in (b or [])],
    "explode": _explode,
    "wrap": lambda x: [[v] for v in x] if isinstance(x, list) else [x],
    "fmt": _fmt,
    "hours_between": _hours_between,
    "approx_tokens": _approx_tokens,
    "take_tokens": _take_tokens,
    "get": _get,
    "index_of": _index_of,
    "floor": lambda x: int(math.floor(float(x or 0))),
    "div": lambda a, b: int(a // b) if b else 0,
    "mod": lambda a, b: (a % b) if b else 0,
    "len": lambda x: 0 if x is None or x is MISSING else len(x),
    "zip": _zip,
    "md5": _broadcast(lambda s: hashlib.md5(_to_text(s).encode("utf-8")).hexdigest()),
    "lower": _broadcast(lambda s: _to_text(s).lower()),
    "upper": _broadcast(lambda s: _to_text(s).upper()),
    "strip": _broadcast(lambda s: _to_text(s).strip()),
    "str": _broadcast(_to_text),
    "json": lambda x: json.dumps(x, ensure_ascii=False),
    "int": lambda x: int(float(x)) if x not in (None, "") else 0,
    "float": lambda x: float(x) if x not in (None, "") else 0.0,
    "bool": lambda x: bool(x),
    "round": lambda x, n=0: round(float(x), int(n)),
    "abs": lambda x: abs(x),
    "min": _min,
    "max": _max,
    "sum": _sum,
    "count": _count,
    "filter": _filter,
    "exclude": _exclude,
    "pluck": _pluck,
    "pick": _pick,
    "omit": _omit,
    "merge": _merge,
    "set": _set,
    "flatten": _flatten,
    "concat": _concat,
    "unique": _unique,
    "sort_by": _sort_by,
    "join": _join,
    "lines": _format_lines,
    "take": _take,
    "skip": _skip,
    "first": lambda l: (l[0] if l else None),
    "last": lambda l: (l[-1] if l else None),
    "range": _range,
    "enumerate": _enumerate,
    "lookup": _lookup,
    "keys": lambda d: list((d or {}).keys()),
    "values": lambda d: list((d or {}).values()),
    "contains": _contains,
    "truncate": _truncate,
    "tokens": _tokens,
    "sentences": _sentences,
    "chunk": _chunk_text,
    "if": _if,
    "coalesce": _coalesce,
    "default": _coalesce,
    "now": _now_iso,
    "date_add": _date_add,
    "sigmoid": _sigmoid,
    "split": lambda s, sep=None: _to_text(s).split(sep),
    "replace": _broadcast(lambda s, a, b: _to_text(s).replace(a, b)),
    "re_replace": _broadcast(lambda s, pat, repl="": re.sub(pat, repl, _to_text(s))),
    "startswith": lambda s, p: _to_text(s).startswith(p),
    "list": lambda *a: list(a),
}


# ---------------------------------------------------------------------------
# Tokenizer / Pratt parser for expressions
# ---------------------------------------------------------------------------
_TOK_RE = re.compile(
    r"""\s*(?:
        (?P<ref>\$\{[^{}]*\})
      | (?P<num>\d+\.\d*|\.\d+|\d+)
      | (?P<str>"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')
      | (?P<op>==|!=|<=|>=|\*\*|[<>+\-*/%(),\[\]{}:=.])
      | (?P<name>[A-Za-z_]\w*)
    )""",
    re.X,
)


_ESC = {"n": "\n", "t": "\t", "r": "\r", "\\": "\\", "'": "'", '"': '"', "0": "\0"}


def _unescape(body: str) -> str:
    out, i = [], 0
    while i < len(body):
        c = body[i]
        if c == "\\" and i + 1 < len(body):
            nxt = body[i + 1]
            out.append(_ESC[nxt] if nxt in _ESC else "\\" + nxt)  # unknown escapes (\s, \d …) are kept
            i += 2
        else:
            out.append(c)
            i += 1
    return "".join(out)


def _tokenize(src: str):
    pos, out = 0, []
    while pos < len(src):
        if src[pos:].strip() == "":
            break
        m = _TOK_RE.match(src, pos)
        if not m or m.end() == pos:
            raise ExprError(f"cannot parse expression near: {src[pos:pos+20]!r}")
        pos = m.end()
        kind = m.lastgroup
        val = m.group(kind)
        if kind == "str":
            val = _unescape(val[1:-1])
        elif kind == "num":
            val = float(val) if "." in val else int(val)
        elif kind == "ref":
            val = val[2:-1]
        out.append((kind, val))
    out.append(("end", None))
    return out


class _Parser:
    def __init__(self, src: str):
        self.toks = _tokenize(src)
        self.i = 0

    def peek(self, k=0):
        return self.toks[self.i + k]

    def next(self):
        t = self.toks[self.i]
        self.i += 1
        return t

    def accept(self, kind, val=None):
        t = self.peek()
        if t[0] == kind and (val is None or t[1] == val):
            self.i += 1
            return t
        return None

    def expect(self, kind, val=None):
        t = self.accept(kind, val)
        if not t:
            raise ExprError(f"expected {val or kind}, got {self.peek()[1]!r}")
        return t

    def parse(self):
        node = self.or_()
        if self.peek()[0] != "end":
            raise ExprError(f"unexpected token {self.peek()[1]!r}")
        return node

    def or_(self):
        n = self.and_()
        while self.accept("name", "or"):
            n = ("or", n, self.and_())
        return n

    def and_(self):
        n = self.not_()
        while self.accept("name", "and"):
            n = ("and", n, self.not_())
        return n

    def not_(self):
        if self.accept("name", "not"):
            return ("not", self.not_())
        return self.cmp()

    def cmp(self):
        n = self.add()
        t = self.peek()
        if t[0] == "op" and t[1] in ("==", "!=", "<", "<=", ">", ">="):
            self.next()
            return ("cmp", t[1], n, self.add())
        if t == ("name", "in"):
            self.next()
            return ("cmp", "in", n, self.add())
        if t == ("name", "not") and self.peek(1) == ("name", "in"):
            self.next(); self.next()
            return ("cmp", "not in", n, self.add())
        return n

    def add(self):
        n = self.mul()
        while True:
            t = self.peek()
            if t[0] == "op" and t[1] in ("+", "-"):
                self.next()
                n = ("bin", t[1], n, self.mul())
            else:
                return n

    def mul(self):
        n = self.unary()
        while True:
            t = self.peek()
            if t[0] == "op" and t[1] in ("*", "/", "%"):
                self.next()
                n = ("bin", t[1], n, self.unary())
            else:
                return n

    def unary(self):
        if self.accept("op", "-"):
            return ("neg", self.unary())
        return self.postfix()

    def postfix(self):
        n = self.primary()
        while True:
            if self.accept("op", "."):
                name = self.expect("name")[1]
                n = ("get", n, ("lit", name))
            elif self.accept("op", "["):
                idx = self.or_()
                self.expect("op", "]")
                n = ("get", n, idx)
            else:
                return n

    def primary(self):
        t = self.next()
        kind, val = t
        if kind == "num" or kind == "str":
            return ("lit", val)
        if kind == "ref":
            parse_path(val)
            return ("ref", val)
        if kind == "name":
            if val in ("true", "True"):
                return ("lit", True)
            if val in ("false", "False"):
                return ("lit", False)
            if val in ("null", "None"):
                return ("lit", None)
            if self.accept("op", "("):
                if val not in BUILTINS:
                    raise ExprError(f"unknown function '{val}'")
                args, kwargs = [], []
                if not self.accept("op", ")"):
                    while True:
                        if self.peek()[0] == "name" and self.peek(1) == ("op", "="):
                            k = self.next()[1]
                            self.next()
                            kwargs.append((k, self.or_()))
                        else:
                            args.append(self.or_())
                        if self.accept("op", ")"):
                            break
                        self.expect("op", ",")
                return ("call", val, tuple(args), tuple(kwargs))
            raise ExprError(f"bare name '{val}' is not allowed; use ${{{val}}} or a quoted string")
        if kind == "op" and val == "(":
            n = self.or_()
            self.expect("op", ")")
            return n
        if kind == "op" and val == "[":
            items = []
            if not self.accept("op", "]"):
                while True:
                    items.append(self.or_())
                    if self.accept("op", "]"):
                        break
                    self.expect("op", ",")
            return ("list", tuple(items))
        if kind == "op" and val == "{":
            pairs = []
            if not self.accept("op", "}"):
                while True:
                    kt = self.next()
                    if kt[0] not in ("name", "str"):
                        raise ExprError("dict keys must be names or strings")
                    self.expect("op", ":")
                    pairs.append((kt[1], self.or_()))
                    if self.accept("op", "}"):
                        break
                    self.expect("op", ",")
            return ("dict", tuple(pairs))
        raise ExprError(f"unexpected token {val!r}")


@lru_cache(maxsize=4096)
def compile_expr(src: str):
    try:
        return _Parser(src).parse()
    except ExprError:
        raise
    except Exception as e:  # noqa: BLE001
        raise ExprError(f"cannot parse expression {src!r}: {e}") from e


def _eval(node, ctx):
    kind = node[0]
    if kind == "lit":
        return node[1]
    if kind == "ref":
        return _none(resolve_path(ctx, node[1]))
    if kind == "call":
        fn = BUILTINS[node[1]]
        args = [_eval(a, ctx) for a in node[2]]
        kwargs = {k: _eval(v, ctx) for k, v in node[3]}
        try:
            return fn(*args, **kwargs)
        except ExprError:
            raise
        except Exception as e:  # noqa: BLE001
            raise ExprError(f"{node[1]}(): {e}") from e
    if kind == "or":
        return _eval(node[1], ctx) or _eval(node[2], ctx)
    if kind == "and":
        return _eval(node[1], ctx) and _eval(node[2], ctx)
    if kind == "not":
        return not _eval(node[1], ctx)
    if kind == "neg":
        return -_eval(node[1], ctx)
    if kind == "get":
        base = _eval(node[1], ctx)
        key = _eval(node[2], ctx)
        if isinstance(base, dict):
            return base.get(key)
        if isinstance(base, list) and isinstance(key, int) and -len(base) <= key < len(base):
            return base[key]
        return None
    if kind == "list":
        return [_eval(x, ctx) for x in node[1]]
    if kind == "dict":
        return {k: _eval(v, ctx) for k, v in node[1]}
    if kind == "cmp":
        op, a, b = node[1], _eval(node[2], ctx), _eval(node[3], ctx)
        try:
            if op == "==":
                return a == b
            if op == "!=":
                return a != b
            if op == "in":
                return a in (b or [])
            if op == "not in":
                return a not in (b or [])
            if a is None or b is None:
                return False
            return {"<": a < b, "<=": a <= b, ">": a > b, ">=": a >= b}[op]
        except TypeError as e:
            raise ExprError(f"cannot compare {a!r} {op} {b!r}") from e
    if kind == "bin":
        op, a, b = node[1], _eval(node[2], ctx), _eval(node[3], ctx)
        try:
            if op == "+":
                if isinstance(a, str) or isinstance(b, str):
                    return _to_text(a) + _to_text(b)
                return (a or 0) + (b or 0) if not isinstance(a, list) else a + (b or [])
            if op == "-":
                return (a or 0) - (b or 0)
            if op == "*":
                return (a or 0) * (b or 0)
            if op == "/":
                return (a or 0) / b if b else 0.0
            if op == "%":
                return (a or 0) % b if b else 0
        except TypeError as e:
            raise ExprError(f"bad operands for {op}: {a!r}, {b!r}") from e
    raise AssertionError(node)


def eval_expr(src: str, ctx: Dict[str, Any]) -> Any:
    return _eval(compile_expr(src), ctx)


def refs_in_expr(src: str) -> List[str]:
    return [m.group(1) for m in REF_RE.finditer(src)]


_CALL_START_RE = re.compile(r"^\s*([A-Za-z_]\w*)\s*\(")


def string_mode(s: str) -> str:
    """Classify a YAML value string (spec_new §4):
      'ref'      – exactly one ${...}: the referenced value, type preserved
      'expr'     – starts with '=': an expression
      'template' – contains ${...}: rendered to text
      'literal'  – anything else"""
    if s.startswith("="):
        return "expr"
    if _SINGLE_REF_RE.match(s):
        return "ref"
    if REF_RE.search(s):
        return "template"
    return "literal"


def looks_like_expression(s: str) -> bool:
    """A non-'=' string that parses as a builtin call / comparison – probably a forgotten '='."""
    m = _CALL_START_RE.match(s)
    if not (m and m.group(1) in BUILTINS) and not (REF_RE.search(s) and re.search(r"\s(==|!=|<=|>=|<|>|and|or)\s", s)):
        return False
    try:
        compile_expr(s)
        return True
    except ExprError:
        return False


def render_template(s: str, ctx: Dict[str, Any]) -> str:
    return REF_RE.sub(lambda m: _to_text(_none(resolve_path(ctx, m.group(1)))), s)


def evaluate(value: Any, ctx: Dict[str, Any]) -> Any:
    """Evaluate a YAML value (recursively) against a context."""
    if isinstance(value, str):
        mode = string_mode(value)
        if mode == "ref":
            return _none(resolve_path(ctx, value[2:-1]))
        if mode == "expr":
            return eval_expr(value[1:] if value.startswith("=") else value, ctx)
        if mode == "template":
            return render_template(value, ctx)
        return value
    if isinstance(value, dict):
        return {k: evaluate(v, ctx) for k, v in value.items()}
    if isinstance(value, list):
        return [evaluate(v, ctx) for v in value]
    return value


def eval_condition(src: Any, ctx: Dict[str, Any]) -> bool:
    if isinstance(src, bool):
        return src
    if not isinstance(src, str):
        return bool(src)
    s = src[1:] if src.startswith("=") else src
    return bool(eval_expr(s, ctx))


def collect_refs(value: Any) -> List[str]:
    """All ${...} paths that appear anywhere inside a YAML value."""
    out: List[str] = []
    if isinstance(value, str):
        out.extend(m.group(1) for m in REF_RE.finditer(value))
    elif isinstance(value, dict):
        for v in value.values():
            out.extend(collect_refs(v))
    elif isinstance(value, list):
        for v in value:
            out.extend(collect_refs(v))
    return out


def to_text(v: Any) -> str:
    return _to_text(v)
