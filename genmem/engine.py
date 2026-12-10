"""The GenMem execution engine (spec §9).

Responsibilities: load + validate a system, own the message queue, advance each plugin's
pointer, maintain per-rule wait tables keyed by op_id, fire rules, append their output
messages, hand gate_out results back to callers, and support replay / crash recovery.
"""
from __future__ import annotations

import concurrent.futures as cf
import os
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

from . import expr as X
from .execs import ExecRuntime
from .providers import Providers
from .queue import Message, MessageQueue, now_iso
from .spec import ERROR_SUFFIX, Plugin, Rule, System, load_system
from .storage import NodeStore
from .views import ViewRuntime


class GenMemError(Exception):
    pass


class OperationError(GenMemError):
    def __init__(self, op: str, op_id: str, message: str, detail: Any = None):
        self.op, self.op_id, self.detail = op, op_id, detail
        super().__init__(f"{op} ({op_id}): {message}")


class OperationTimeout(OperationError):
    pass


class OperationStalled(OperationError):
    pass


@dataclass
class PluginState:
    plugin: Plugin
    pointer: int = 0
    # rule name -> op_id -> alias -> FIFO of messages
    waits: Dict[str, Dict[str, Dict[str, Deque[Message]]]] = field(default_factory=dict)


@dataclass
class RuleStats:
    fired: int = 0
    skipped: int = 0
    reused: int = 0
    errors: int = 0
    seconds: float = 0.0


_TYPE_CHECKS = {
    "str": lambda v: isinstance(v, str),
    "int": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "float": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "bool": lambda v: isinstance(v, bool),
    "list": lambda v: isinstance(v, list),
    "dict": lambda v: isinstance(v, dict),
    "any": lambda v: True,
}


class Engine:
    def __init__(self, system: System | str, data_dir: Optional[str] = None, *, in_memory: bool = False,
                 llm: Any = None, embedding: Any = None, rerank: Any = None, workers: int = 0,
                 default_timeout: float = 300.0):
        if isinstance(system, str):
            system = load_system(system)
        self.system = system
        self.in_memory = in_memory
        self.data_dir = data_dir or os.path.join(os.getcwd(), "genmem_data", system.name)
        if not in_memory:
            os.makedirs(self.data_dir, exist_ok=True)
        self.providers = Providers(llm=llm, embedding=embedding, rerank=rerank)
        self.default_timeout = default_timeout
        self.queue = MessageQueue(":memory:" if in_memory else os.path.join(self.data_dir, "queue.db"))
        self._lock = threading.RLock()
        self._pool = cf.ThreadPoolExecutor(max_workers=workers) if workers and workers > 0 else None
        self._pending: List[Tuple[cf.Future, PluginState, Rule, str, List[int], str]] = []
        self._replaying = False

        self.states: Dict[str, PluginState] = {}
        self.views: Dict[str, ViewRuntime] = {}
        for p in system.plugins:
            if p.kind == "gate_in":
                continue
            self.states[p.name] = PluginState(p)
            if p.kind == "view":
                self.views[p.name] = ViewRuntime(p, self._open_store(p))

        # routing table: (plugin, rule) -> [(consumer plugin, rule, alias)]
        self.routes: Dict[Tuple[str, str], List[Tuple[str, Rule, str]]] = {}
        for p in system.plugins:
            for r in p.rules:
                for n in r.needs:
                    for src in n.sources:
                        self.routes.setdefault(src, []).append((p.name, r, n.alias))

        self.op_names: Dict[str, str] = {}
        self.results: Dict[str, Tuple[str, Any]] = {}
        self.stats: Dict[str, RuleStats] = {}
        self._recover()

    # ------------------------------------------------------------------ setup
    def _store_path(self, p: Plugin) -> str:
        if self.in_memory:
            return ":memory:"
        nodes = (p.storage or {}).get("nodes") or {}
        backend = nodes.get("backend", "sqlite")
        if backend == "memory":
            return ":memory:"
        if backend != "sqlite":
            raise GenMemError(f"{p.name}: unsupported node backend '{backend}' (supported: sqlite, memory)")
        path = nodes.get("path") or f"{p.name}.db"
        return path if os.path.isabs(path) else os.path.join(self.data_dir, path)

    def _open_store(self, p: Plugin) -> NodeStore:
        st = p.storage or {}
        text_cfg = st.get("text") or {}
        if text_cfg and text_cfg.get("backend", "fts5") != "fts5":
            raise GenMemError(f"{p.name}: unsupported text backend '{text_cfg.get('backend')}' (supported: fts5)")
        vec_cfg = st.get("vector") or {}
        if vec_cfg and vec_cfg.get("backend", "flat") not in ("flat", "sqlite-vec", "memory"):
            raise GenMemError(f"{p.name}: unsupported vector backend '{vec_cfg.get('backend')}'")
        fields = text_cfg.get("fields") or ([text_cfg["field"]] if text_cfg.get("field") else [])
        return NodeStore(self._store_path(p), p.node, fields, graph=(p.structure == "graph"))

    def _recover(self) -> None:
        """Restore pointers and wait tables after a restart (spec §4.3, §9.4)."""
        for m in self.queue:
            g = self.system.plugin(m.plugin)
            if g is not None and g.kind == "gate_in":
                self.op_names[m.op_id] = m.rule
            elif g is not None and g.kind == "gate_out":
                r = g.rule(m.rule)
                if r and m.op_id not in self.results:
                    self.results[m.op_id] = ("ok", m.data)
        for name, st in self.states.items():
            if st.plugin.kind == "view":
                ptr = self.views[name].store.pointer
                # rebuild wait tables by replaying the fill/consume bookkeeping (no actions run)
                for seq in range(1, ptr + 1):
                    self._fill(st, self.queue.get(seq), simulate=True)
                st.pointer = ptr
            else:
                st.pointer = 0  # stateless: re-scan; outputs already in the queue are reused

    # ------------------------------------------------------------- public API
    def operations(self) -> List[str]:
        return list(self.system.operations())

    def submit(self, op: str, input: Optional[Dict[str, Any]] = None) -> str:
        ops = self.system.operations()
        if op not in ops:
            raise GenMemError(f"unknown operation '{op}' (available: {sorted(ops)})")
        gate, spec = ops[op]
        data = self._check_input(op, spec.input, dict(input or {}))
        op_id = "op-" + uuid.uuid4().hex[:12]
        with self._lock:
            self.op_names[op_id] = op
            self.queue.append(gate.name, op, op_id, {"op": op, "input": data}, [])
        return op_id

    def call(self, op: str, input: Optional[Dict[str, Any]] = None, *, timeout: Optional[float] = None,
             wait_all: bool = True, **kwargs) -> Any:
        """Run one operation to completion and return the gate_out value."""
        payload = dict(input or {})
        payload.update(kwargs)
        op_id = self.submit(op, payload)
        return self.wait(op_id, timeout=timeout, wait_all=wait_all)

    def wait(self, op_id: str, *, timeout: Optional[float] = None, wait_all: bool = True) -> Any:
        op = self.op_names.get(op_id, "?")
        timeout = timeout if timeout is not None else self._op_timeout(op)
        deadline = time.monotonic() + timeout
        while True:
            with self._lock:
                progressed = self._pump()
                if op_id in self.results:
                    break
                err = self._unhandled_error(op_id)
                if err is not None:
                    raise OperationError(op, op_id, f"{err.plugin}.{err.rule}: {err.data.get('message')}", err.data)
                if not progressed and not self._pending:
                    raise OperationStalled(op, op_id, "no rule can fire any more; waiting rules: "
                                           + "; ".join(self.waiting(op_id)) or "none")
            if time.monotonic() > deadline:
                raise OperationTimeout(op, op_id, f"timed out after {timeout}s")
            if not progressed:
                self._wait_pending(0.05)
        if wait_all:
            self.run_until_idle()
        status, value = self.results[op_id]
        return value

    def run_until_idle(self, timeout: float = 600.0) -> None:
        deadline = time.monotonic() + timeout
        while True:
            with self._lock:
                progressed = self._pump()
                if not progressed and not self._pending:
                    return
            if time.monotonic() > deadline:
                raise GenMemError("run_until_idle timed out")
            if not progressed:
                self._wait_pending(0.05)

    def tick(self, now: Optional[float] = None) -> List[str]:
        """Submit scheduled background operations that are due (gate_in `schedule: {every: secs}`)."""
        now = now if now is not None else time.time()
        started = []
        for op, (gate, spec) in self.system.operations().items():
            if not spec.schedule:
                continue
            every = float(spec.schedule.get("every", 0) or 0)
            last = float(self.queue.kv_get(f"schedule:{op}") or 0)
            if every > 0 and now - last >= every:
                self.queue.kv_set(f"schedule:{op}", str(now))
                started.append(self.submit(op, dict(spec.schedule.get("input") or {})))
        if started:
            self.run_until_idle()
        return started

    # -------------------------------------------------------- introspection
    def trace(self, op_id: str) -> List[Dict[str, Any]]:
        return [m.to_dict() for m in self.queue.by_op(op_id)]

    def lineage(self, seq: int) -> List[Dict[str, Any]]:
        return [m.to_dict() for m in self.queue.lineage(seq)]

    def waiting(self, op_id: Optional[str] = None) -> List[str]:
        out = []
        for name, st in self.states.items():
            for rule, rows in st.waits.items():
                for oid, cells in rows.items():
                    if op_id and oid != op_id:
                        continue
                    have = [a for a, q in cells.items() if q]
                    missing = [a for a, q in cells.items() if not q]
                    out.append(f"{name}.{rule}[{oid}] has {have} missing {missing}")
        return out

    def view(self, name: str) -> NodeStore:
        return self.views[name].store

    def dump_view(self, name: str, with_vectors: bool = False) -> List[Dict[str, Any]]:
        rt = self.views[name]
        return [rt._out(n, with_vectors) for n in rt.store.all()]

    def rebuild_view(self, name: str) -> None:
        """Clear a View's storage and replay the whole queue into it (spec §9.4).
        Messages it emitted originally are reused, never re-appended."""
        with self._lock:
            st, rt = self.states[name], self.views[name]
            rt.store.clear()
            st.waits.clear()
            st.pointer = 0
            self._replaying = True
            try:
                while st.pointer < self.queue.last_seq:
                    self._deliver(st, self.queue.get(st.pointer + 1))
            finally:
                self._replaying = False

    def close(self) -> None:
        if self._pool:
            self._pool.shutdown(wait=True)
        for rt in self.views.values():
            rt.store.close()
        self.queue.close()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()

    # ------------------------------------------------------------- internals
    def _op_timeout(self, op: str) -> float:
        best = None
        for g in self.system.gate_out:
            for r in g.rules:
                if (r.returns_for or r.name) == op and r.timeout:
                    best = max(best or 0, r.timeout)
        return best or self.default_timeout

    def _check_input(self, op: str, decl: Dict[str, Dict[str, Any]], data: Dict[str, Any]) -> Dict[str, Any]:
        for k, d in decl.items():
            if k not in data or data[k] is None:
                if "default" in d:
                    data[k] = d["default"]
                    continue
                if d.get("optional"):
                    data[k] = None
                    continue
                raise GenMemError(f"{op}: missing input '{k}'")
            chk = _TYPE_CHECKS.get(d["type"])
            if chk and not chk(data[k]):
                raise GenMemError(f"{op}: input '{k}' must be {d['type']}, got {type(data[k]).__name__}")
        return data

    def _unhandled_error(self, op_id: str) -> Optional[Message]:
        for m in self.queue.by_op(op_id):
            if m.rule.endswith(ERROR_SUFFIX) and not self.routes.get(m.source):
                return m
        return None

    def _pump(self) -> bool:
        progressed = self._collect(block=False)
        for name, st in self.states.items():
            while st.pointer < self.queue.last_seq:
                self._deliver(st, self.queue.get(st.pointer + 1))
                progressed = True
        return progressed

    def _wait_pending(self, timeout: float) -> None:
        if self._pending:
            cf.wait([p[0] for p in self._pending], timeout=timeout, return_when=cf.FIRST_COMPLETED)
            with self._lock:
                self._collect(block=False)
        else:
            time.sleep(timeout)

    def _collect(self, block: bool) -> bool:
        done, keep = [], []
        for item in self._pending:
            (done if item[0].done() else keep).append(item)
        self._pending = keep
        for fut, st, rule, op_id, inputs, ts in done:
            status, payload = fut.result()
            self._emit(st, rule, op_id, inputs, payload, error=(status == "error"))
        return bool(done)

    def _fill(self, st: PluginState, msg: Message, simulate: bool = False) -> List[Tuple[Rule, Dict[str, Message]]]:
        """Put `msg` into every matching wait-table cell of this plugin; return ready rows."""
        ready: List[Tuple[Rule, Dict[str, Message]]] = []
        for pname, rule, alias in self.routes.get(msg.source, ()):
            if pname != st.plugin.name:
                continue
            rows = st.waits.setdefault(rule.name, {})
            cells = rows.get(msg.op_id)
            if cells is None:
                cells = {n.alias: deque() for n in rule.needs}
                rows[msg.op_id] = cells
            # same source needed under several aliases → fill the emptiest cell
            same = [n.alias for n in rule.needs if msg.source in n.sources]
            target = min(same, key=lambda a: len(cells[a])) if len(same) > 1 else alias
            if len(same) > 1 and alias != same[0]:
                continue  # handled once for this rule
            cells[target].append(msg)
            while all(cells[a] for a in cells):
                ready.append((rule, {a: cells[a].popleft() for a in cells}))
            if not any(cells.values()):
                del rows[msg.op_id]
        return ready

    def _deliver(self, st: PluginState, msg: Message) -> None:
        p = st.plugin
        ready = self._fill(st, msg)
        if p.kind == "view":
            rt = self.views[p.name]
            store = rt.store
            store.begin()
            try:
                rt.begin_message(msg.seq, msg.op_id, msg.ts)
                for i, (rule, inputs) in enumerate(ready):
                    self._fire_view(st, rt, rule, inputs, i)
                store.pointer = msg.seq
                store.commit()
            except BaseException:
                store.rollback()
                raise
        else:
            for rule, inputs in ready:
                self._fire(st, rule, inputs)
        st.pointer = msg.seq

    def _context(self, st: PluginState, rule: Rule, inputs: Dict[str, Message]) -> Tuple[Dict[str, Any], str, List[int], str]:
        msgs = [inputs[n.alias] for n in rule.needs]
        op_id = msgs[0].op_id
        ts = max(m.ts for m in msgs)
        ctx: Dict[str, Any] = {a: m.data for a, m in inputs.items()}
        ctx.update({"$op_id": op_id, "$now": ts, "$plugin": st.plugin.name, "$rule": rule.name,
                    "$seq": max(m.seq for m in msgs)})
        return ctx, op_id, [m.seq for m in msgs], ts

    def _stat(self, st: PluginState, rule: Rule) -> RuleStats:
        return self.stats.setdefault(f"{st.plugin.name}.{rule.name}", RuleStats())

    def _check_when(self, st: PluginState, rule: Rule, ctx: Dict[str, Any]) -> Tuple[bool, Any]:
        """Returns (run, else_output).  run=False and else_output=None → emit nothing."""
        if rule.when is None:
            return True, None
        if X.eval_condition(rule.when, ctx):
            return True, None
        return False, (X.evaluate(rule.else_, ctx) if rule.has_else else None)

    def _fire_view(self, st: PluginState, rt: ViewRuntime, rule: Rule, inputs: Dict[str, Message], i: int) -> None:
        ctx, op_id, seqs, ts = self._context(st, rule, inputs)
        stat = self._stat(st, rule)
        existing = self.queue.find_origin(st.plugin.name, rule.name, op_id, seqs)
        sp = f"r{i}"
        t0 = time.perf_counter()
        rt.store.savepoint(sp)
        try:
            run, else_out = self._check_when(st, rule, ctx)
            if not run:
                rt.store.release(sp)
                stat.skipped += 1
                if rule.has_else and not existing:
                    self._emit(st, rule, op_id, seqs, else_out)
                return
            last = rt.run(rule.steps, ctx)
            out = _output(rule, ctx, last)
            rt.store.release(sp)
            stat.fired += 1
            if existing:
                stat.reused += 1
            else:
                self._emit(st, rule, op_id, seqs, out)
        except Exception as e:  # noqa: BLE001 – turn into a #error message
            rt.store.rollback_to(sp)
            stat.errors += 1
            if not existing:
                self._emit(st, rule, op_id, seqs, _err(st, rule, e), error=True)
        finally:
            stat.seconds += time.perf_counter() - t0

    def _fire(self, st: PluginState, rule: Rule, inputs: Dict[str, Message]) -> None:
        ctx, op_id, seqs, ts = self._context(st, rule, inputs)
        p = st.plugin
        stat = self._stat(st, rule)
        if p.kind == "gate_out" and self.op_names.get(op_id) != (rule.returns_for or rule.name):
            stat.skipped += 1  # a gate_out rule only answers its own operation
            return
        existing = self.queue.find_origin(p.name, rule.name, op_id, seqs)
        if existing is not None:
            # replay / recovery: never re-run a model call whose output is already in the queue
            stat.reused += 1
            if p.kind == "gate_out":
                self._resolve(rule, existing)
            return
        try:
            run, else_out = self._check_when(st, rule, ctx)
        except Exception as e:  # noqa: BLE001
            self._emit(st, rule, op_id, seqs, _err(st, rule, e), error=True)
            return
        if not run:
            stat.skipped += 1
            if rule.has_else:
                self._emit(st, rule, op_id, seqs, else_out)
            return
        if p.kind == "gate_out":
            try:
                default = ctx[rule.needs[0].alias] if len(rule.needs) == 1 else {a: ctx[a] for a in inputs}
                out = _output(rule, ctx, default)
            except Exception as e:  # noqa: BLE001 – same contract as every other rule
                stat.errors += 1
                self._emit(st, rule, op_id, seqs, _err(st, rule, e), error=True)
                return
            stat.fired += 1
            m = self._emit(st, rule, op_id, seqs, out)
            if m is not None:
                self._resolve(rule, m)
            return
        # exec plugin
        if self._pool is not None and not self._replaying:
            fut = self._pool.submit(self._run_exec, st, rule, ctx)
            self._pending.append((fut, st, rule, op_id, seqs, ts))
        else:
            status, payload = self._run_exec(st, rule, ctx)
            self._emit(st, rule, op_id, seqs, payload, error=(status == "error"))

    def _run_exec(self, st: PluginState, rule: Rule, ctx: Dict[str, Any]) -> Tuple[str, Any]:
        stat = self._stat(st, rule)
        last: Optional[BaseException] = None
        t0 = time.perf_counter()
        try:
            for attempt in range(rule.retry + 1):
                try:
                    c2 = dict(ctx)          # each attempt starts from the rule inputs
                    last = ExecRuntime(st.plugin, rule, self.providers).run(rule.steps, c2)
                    out = _output(rule, c2, last)
                    stat.fired += 1
                    return "ok", out
                except Exception as e:  # noqa: BLE001
                    last = e
            stat.errors += 1
            return "error", _err(st, rule, last, attempts=rule.retry + 1)
        finally:
            stat.seconds += time.perf_counter() - t0

    def _emit(self, st: PluginState, rule: Rule, op_id: str, inputs: List[int], content: Any,
              error: bool = False) -> Optional[Message]:
        if self._replaying:
            return None
        name = rule.name + (ERROR_SUFFIX if error else "")
        return self.queue.append(st.plugin.name, name, op_id, content, inputs, now_iso())

    def _resolve(self, rule: Rule, msg: Message) -> None:
        target = rule.returns_for or rule.name
        if self.op_names.get(msg.op_id) == target and msg.op_id not in self.results:
            self.results[msg.op_id] = ("ok", msg.data)


def _output(rule: Rule, ctx: Dict[str, Any], last: Any) -> Any:
    """`output` template, or – when omitted – the result of the last step (spec_new §4.5)."""
    return X.evaluate(rule.output, ctx) if rule.has_output else last


def _err(st: PluginState, rule: Rule, e: Optional[BaseException], attempts: int = 1) -> Dict[str, Any]:
    return {"message": str(e), "type": type(e).__name__ if e else "Error", "plugin": st.plugin.name,
            "rule": rule.name, "attempts": attempts}


def open_system(path: str, data_dir: Optional[str] = None, **kw) -> Engine:
    return Engine(load_system(path), data_dir, **kw)
