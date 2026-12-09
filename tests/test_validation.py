import pytest

from genmem import SpecError, load_yaml_text, parse_system


def parse(text):
    return parse_system(load_yaml_text(text))


GOOD_HEAD = """
plugins:
  - {name: gin, kind: gate_in, operations: {go: {input: {q: "str?"}}}}
"""


def errors_of(text):
    with pytest.raises(SpecError) as ei:
        parse(text)
    return "\n".join(ei.value.errors)


def test_unknown_reference():
    err = errors_of(GOOD_HEAD + """
  - {name: t, kind: exec, engine: transform, rules: [{name: a, needs: [{from: nope.x, as: r}]}]}
  - {name: gout, kind: gate_out, rules: [{name: go, needs: [{from: t.a, as: r}]}]}
""")
    assert "unknown message 'nope.x'" in err


def test_unreachable_operation():
    err = errors_of(GOOD_HEAD + """
  - {name: t, kind: exec, engine: transform, rules: [{name: a, needs: [{from: gin.go, as: r}]}]}
  - {name: gout, kind: gate_out, rules: []}
""")
    assert "cannot reach a gate_out rule" in err


def test_undefined_alias_and_bad_expression():
    err = errors_of(GOOD_HEAD + """
  - name: t
    kind: exec
    engine: transform
    rules: [{name: a, needs: [{from: gin.go, as: r}], output: {x: "${nope.y}"}, when: "len(${r} >"}]
  - {name: gout, kind: gate_out, rules: [{name: go, needs: [{from: t.a, as: r}]}]}
""")
    assert "undefined name 'nope'" in err and "bad 'when' expression" in err


def test_unknown_kind_engine_and_reserved_field():
    err = errors_of(GOOD_HEAD + """
  - {name: v, kind: view, node: {node_id: str}, rules: []}
  - {name: x, kind: exec, engine: magic, rules: []}
  - {name: y, kind: weird}
""")
    assert "reserved" in err and "unknown engine" in err and "unknown kind" in err


def test_warnings_for_unused_outputs_and_cycles():
    s = parse(GOOD_HEAD + """
  - name: t
    kind: exec
    engine: transform
    rules:
      - {name: a, needs: [{from: [gin.go, t.a], as: r}], when: "false"}
      - {name: dangling, needs: [{from: gin.go, as: r}]}
  - {name: gout, kind: gate_out, rules: [{name: go, needs: [{from: t.a, as: r}]}]}
""")
    assert any("t.dangling is not needed" in w for w in s.warnings)
    assert any("cycle" in w for w in s.warnings)


def test_yaml_flow_map_optional_types_are_accepted():
    s = parse("""
plugins:
  - {name: gin, kind: gate_in, operations: {go: {input: {a: str?, b: int?}}}}
  - {name: t, kind: exec, engine: transform, rules: [{name: a, needs: [{from: gin.go, as: r}]}]}
  - {name: gout, kind: gate_out, rules: [{name: go, needs: [{from: t.a, as: r}]}]}
""")
    assert s.operations()["go"][1].input["a"]["optional"]
