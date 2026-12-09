import pytest

from genmem import GenMemError, MockLLM, OperationError, OperationStalled

BASIC = """
name: basic
plugins:
  - name: gate_in
    kind: gate_in
    operations:
      add: {input: {text: str, tags: list?}}
      find: {input: {query: str, k: {type: int, default: 3}}}
  - name: store
    kind: view
    node: {text: str, embedding: vector}
    storage:
      vector: {backend: flat, field: embedding}
      text: {backend: fts5, field: text}
    rules:
      - name: save
        needs: [{from: emb.one, as: e}]
        do:
          - {insert: {text: "${e.text}", embedding: "${e.vector}"}, as: node}
          - {count: {}, as: n}
        output: {id: "${node.node_id}", total: "${n}"}
      - name: vec
        needs: [{from: emb.query, as: q}]
        do:
          - {vector_search: {vector: "${q.vector}", k: "${q.k}"}, as: hits}
        output: {items: "${hits}"}
      - name: txt
        needs: [{from: gate_in.find, as: req}]
        do:
          - {text_search: {query: "${req.input.query}", k: "${req.input.k}"}, as: hits}
        output: {items: "${hits}"}
  - name: emb
    kind: exec
    engine: embedding
    rules:
      - name: one
        needs: [{from: gate_in.add, as: req}]
        do: {texts: "${req.input.text}"}
        output: {vector: "${result}", text: "${req.input.text}"}
      - name: query
        needs: [{from: gate_in.find, as: req}]
        do: {texts: "${req.input.query}"}
        output: {vector: "${result}", k: "${req.input.k}"}
  - name: fuse
    kind: exec
    engine: rrf
    rules:
      - name: rrf
        needs: [{from: store.vec, as: v}, {from: store.txt, as: t}]
        do: {lists: ["${v.items}", "${t.items}"], k: 60}
        output: {items: "${result}"}
  - name: gate_out
    kind: gate_out
    rules:
      - {name: add, needs: [{from: store.save, as: s}], output: "${s}"}
      - {name: find, needs: [{from: fuse.rrf, as: r}], output: "${r.items[*].text}"}
"""


def test_roundtrip_and_message_fields(make_engine):
    e = make_engine(BASIC)
    r = e.call("add", text="the cat sat on the mat")
    assert r["total"] == 1
    e.call("add", text="dogs bark loudly")
    hits = e.call("find", query="cat mat")
    assert hits[0] == "the cat sat on the mat"
    op_msgs = e.queue.by_op(e.queue.get(1).op_id)
    first = op_msgs[0]
    assert (first.plugin, first.rule, first.inputs) == ("gate_in", "add", [])
    assert first.data == {"op": "add", "input": {"text": "the cat sat on the mat", "tags": None}}
    # every later message inherits op_id and records its input seqs
    for m in op_msgs[1:]:
        assert m.inputs and all(e.queue.get(s).op_id == m.op_id for s in m.inputs)
    assert [m.plugin for m in op_msgs][-1] == "gate_out"


def test_input_validation(make_engine):
    e = make_engine(BASIC)
    with pytest.raises(GenMemError):
        e.call("add", text=3)
    with pytest.raises(GenMemError):
        e.call("nope")
    with pytest.raises(GenMemError):
        e.call("add")


def test_wait_table_fifo_pairs_in_order(make_engine):
    sysm = """
plugins:
  - name: gin
    kind: gate_in
    operations: {go: {input: {n: int}}}
  - name: a
    kind: exec
    engine: transform
    rules:
      - {name: x, needs: [{from: gin.go, as: r}], output: {v: "=${r.input.n} * 10"}}
      - {name: y, needs: [{from: gin.go, as: r}], output: {v: "=${r.input.n} + 1"}}
  - name: j
    kind: exec
    engine: transform
    rules:
      - {name: join, needs: [{from: a.x, as: x}, {from: a.y, as: y}], output: {sum: "=${x.v} + ${y.v}"}}
  - name: gout
    kind: gate_out
    rules:
      - {name: go, needs: [{from: j.join, as: s}], output: "${s.sum}"}
"""
    e = make_engine(sysm)
    assert e.call("go", n=2) == 23
    ids = [e.submit("go", {"n": i}) for i in range(5)]
    assert [e.wait(i) for i in ids] == [i * 10 + i + 1 for i in range(5)]
    assert e.waiting() == []


WHEN = """
plugins:
  - name: gin
    kind: gate_in
    operations: {go: {input: {xs: list}}}
  - name: t
    kind: exec
    engine: transform
    rules:
      - name: nonempty
        needs: [{from: gin.go, as: r}]
        when: len(${r.input.xs}) > 0
        output: {n: "=len(${r.input.xs})"}
        __ELSE__
  - name: gout
    kind: gate_out
    rules:
      - {name: go, needs: [{from: t.nonempty, as: s}], output: "${s.n}"}
"""


def test_when_else_emits_and_missing_else_stalls(make_engine):
    e = make_engine(WHEN.replace("__ELSE__", "else: {n: 0}"))
    assert e.call("go", xs=[1, 2]) == 2
    assert e.call("go", xs=[]) == 0
    e2 = make_engine(WHEN.replace("__ELSE__", ""))
    with pytest.raises(OperationStalled):
        e2.call("go", xs=[])


ERR = """
plugins:
  - name: gin
    kind: gate_in
    operations: {go: {input: {q: str}}}
  - name: llm
    kind: exec
    engine: llm
    rules:
      - name: ask
        needs: [{from: gin.go, as: r}]
        retry: 2
        do: {prompt: "answer ${r.input.q}", output_schema: {answer: str}}
  - name: gout
    kind: gate_out
    rules:
      - {name: go, needs: [{from: llm.ask, as: a}], output: "${a.answer}"}
      __FAILED__
"""


def test_error_message_retry_and_subscription(make_engine):
    attempts = []

    def bad(prompt, schema, inputs, config):
        attempts.append(1)
        return "not json at all"

    failed = """- {name: failed, returns_for: go, needs: [{from: llm.ask#error, as: err}], output: {error: "${err.message}", attempts: "${err.attempts}"}}"""
    e = make_engine(ERR.replace("__FAILED__", failed), llm=MockLLM(bad))
    out = e.call("go", q="?")
    assert out["attempts"] == 3 and len(attempts) == 3 and "not JSON" in out["error"]
    assert any(m.rule == "ask#error" for m in e.queue)
    # without a subscriber the caller gets an OperationError immediately
    e2 = make_engine(ERR.replace("__FAILED__", ""), llm=MockLLM(bad))
    with pytest.raises(OperationError):
        e2.call("go", q="?")


def test_schema_validation_and_mock(make_engine):
    e = make_engine(ERR.replace("__FAILED__", ""))
    assert e.call("go", q="What is up?") == "What is up?"
    e2 = make_engine(ERR.replace("__FAILED__", ""), llm=MockLLM(lambda **k: {"answer": 5}))
    with pytest.raises(OperationError):
        e2.call("go", q="x")


LOOP = """
plugins:
  - name: gin
    kind: gate_in
    operations: {count: {input: {to: int}}}
  - name: step
    kind: exec
    engine: transform
    rules:
      - name: inc
        needs: [{from: [gin.count, step.inc], as: s}]
        when: coalesce(${s.i}, 0) < coalesce(${s.to}, ${s.input.to})
        output: {i: "=coalesce(${s.i}, 0) + 1", to: "=coalesce(${s.to}, ${s.input.to})"}
  - name: gout
    kind: gate_out
    rules:
      - {name: count, needs: [{from: step.inc, as: s}], when: "${s.i} == ${s.to}", output: "${s.i}"}
"""


def test_or_sources_and_bounded_cycle(make_engine):
    e = make_engine(LOOP)
    assert any("cycle" in w for w in e.system.warnings)
    assert e.call("count", to=4) == 4
    assert len([m for m in e.queue if m.rule == "inc"]) == 4


def test_gate_out_only_answers_its_operation(make_engine):
    e = make_engine(BASIC)
    e.call("add", text="a")
    assert all(not (m.plugin == "gate_out" and m.rule == "find") for m in e.queue)


def test_concurrent_exec_workers(make_engine):
    e = make_engine(BASIC, workers=4)
    for i in range(10):
        e.call("add", text=f"item number {i}")
    assert e.call("find", query="item number 7", k=10)[0] == "item number 7"


def test_scheduled_operation(make_engine):
    sysm = """
plugins:
  - name: gin
    kind: gate_in
    operations:
      tick: {input: {}, schedule: {every: 60}}
  - name: t
    kind: exec
    engine: transform
    rules: [{name: ok, needs: [{from: gin.tick, as: r}], output: {ok: true}}]
  - name: gout
    kind: gate_out
    rules: [{name: tick, needs: [{from: t.ok, as: s}], output: "${s.ok}"}]
"""
    e = make_engine(sysm)
    assert len(e.tick(now=1000.0)) == 1
    assert e.tick(now=1030.0) == []
    assert len(e.tick(now=1061.0)) == 1
