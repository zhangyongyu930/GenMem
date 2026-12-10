"""spec_new §5: one step model for every rule."""
import pytest

from genmem import GenMemError, MockLLM, OperationError, load_yaml_text, parse_system

EXEC_STEPS = """
plugins:
  - name: gin
    kind: gate_in
    operations: {go: {input: {xs: list}}}
  - name: llm
    kind: exec
    engine: llm
    rules:
      - name: each
        needs: [{from: gin.go, as: r}]
        do:
          - {let: "=len(${r.input.xs})", as: n}
          - foreach: ${r.input.xs}
            item: x
            collect: answers
            do:
              - {let: "item ${index} of ${n}", as: label}
              - call: {prompt: "${label}: ${x}", output_schema: {answer: str}}
              - {let: "${result.answer}", as: answers}
  - name: gout
    kind: gate_out
    rules: [{name: go, needs: [{from: llm.each, as: a}]}]
"""


def test_exec_steps_foreach_call_and_default_output(make_engine):
    seen = []

    def responder(prompt, schema, inputs, config):
        seen.append(prompt)
        return {"answer": inputs["x"].upper()}          # the foreach item is a model input

    e = make_engine(EXEC_STEPS, llm=MockLLM(responder))
    assert e.call("go", xs=["a", "b"]) == ["A", "B"]     # no `output`: the last step's value
    assert seen == ["item 0 of 2: a", "item 1 of 2: b"]


SKIP = """
plugins:
  - name: gin
    kind: gate_in
    operations: {go: {input: {flag: bool}}}
  - name: t
    kind: exec
    engine: transform
    rules:
      - name: s
        needs: [{from: gin.go, as: r}]
        do:
          - {call: {value: 1}, as: a, when: "${r.input.flag}"}
          - {call: {value: 2}, as: b, when: "${r.input.flag}", else: 0}
        output: {a: "${a}", b: "${b}"}
  - name: gout
    kind: gate_out
    rules: [{name: go, needs: [{from: t.s, as: s}]}]
"""


def test_skipped_steps_prebound_null_or_else(make_engine):
    e = make_engine(SKIP)
    assert e.call("go", flag=True) == {"a": 1, "b": 2}
    assert e.call("go", flag=False) == {"a": None, "b": 0}


def test_gate_out_output_error_becomes_error_message(make_engine):
    sysm = """
plugins:
  - {name: gin, kind: gate_in, operations: {go: {input: {x: int}}}}
  - {name: t, kind: exec, engine: transform, rules: [{name: s, needs: [{from: gin.go, as: r}], do: {value: "${r.input.x}"}}]}
  - name: gout
    kind: gate_out
    rules:
      - {name: go, needs: [{from: t.s, as: s}], output: "=${s} / undefined_fn(1)"}
"""
    with pytest.raises(Exception):
        make_engine(sysm)                                   # unknown function: static error
    ok = sysm.replace("undefined_fn(1)", "int('x')")
    e = make_engine(ok)
    with pytest.raises(OperationError):
        e.call("go", x=1)
    assert any(m.rule == "go#error" for m in e.queue)


def test_missing_equals_is_reported():
    s = parse_system(load_yaml_text("""
plugins:
  - {name: gin, kind: gate_in, operations: {go: {input: {x: list}}}}
  - {name: t, kind: exec, engine: transform, rules: [{name: s, needs: [{from: gin.go, as: r}], output: "len(${r.input.x})"}]}
  - {name: gout, kind: gate_out, rules: [{name: go, needs: [{from: t.s, as: s}]}]}
"""))
    assert any("prefix it with '='" in w for w in s.warnings)


def test_inputs_are_not_coerced(make_engine):
    e = make_engine(SKIP)
    with pytest.raises(GenMemError):
        e.call("go", flag="yes")


def test_step_verbs_are_checked_per_kind():
    from genmem import SpecError
    with pytest.raises(SpecError) as ei:
        parse_system(load_yaml_text("""
plugins:
  - {name: gin, kind: gate_in, operations: {go: {input: {}}}}
  - {name: t, kind: exec, engine: transform, rules: [{name: s, needs: [{from: gin.go, as: r}], do: [{insert: {a: 1}}]}]}
  - {name: gout, kind: gate_out, rules: [{name: go, needs: [{from: t.s, as: s}]}]}
"""))
    assert "exactly one verb" in str(ei.value)
