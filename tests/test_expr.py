import pytest

from genmem import expr as X


CTX = {
    "req": {"input": {"messages": [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}], "k": 3}},
    "facts": {"items": [{"text": "x", "n": 1}, {"text": "y", "n": 2}]},
    "$op_id": "op-1",
}


def test_paths():
    assert X.evaluate("${req.input.k}", CTX) == 3
    assert X.evaluate("${req.input.messages[1].content}", CTX) == "b"
    assert X.evaluate("${req.input.messages[-1].role}", CTX) == "assistant"
    assert X.evaluate("${req.input.messages[*].content}", CTX) == ["a", "b"]
    assert X.evaluate("${$op_id}", CTX) == "op-1"
    assert X.evaluate("${facts.missing}", CTX) is None


def test_single_ref_keeps_type_and_template_stringifies():
    assert X.evaluate("${facts.items}", CTX) == CTX["facts"]["items"]
    assert X.evaluate("k=${req.input.k}", CTX) == "k=3"
    assert X.evaluate("plain text", CTX) == "plain text"


def test_undefined_alias_raises():
    with pytest.raises(X.ExprError):
        X.evaluate("${nope.x}", CTX)


def test_conditions_and_operators():
    assert X.eval_condition("len(${facts.items}) > 0", CTX)
    assert not X.eval_condition("len(${facts.items}) > 5", CTX)
    assert X.eval_condition("=${req.input.k} == 3 and not false", CTX)
    assert X.eval_condition("'x' in ${facts.items[*].text}", CTX)
    assert X.evaluate("=1 + 2 * 3", {}) == 7
    assert X.evaluate("=-(2) + 5 / 2", {}) == 0.5


def test_spec_zip_md5_example():
    out = X.evaluate("=zip(${facts.items}, embedding=${vecs}, hash=md5(${facts.items[*].text}))",
                     dict(CTX, vecs=[[1.0], [2.0]]))
    assert out[0]["embedding"] == [1.0] and out[1]["text"] == "y"
    assert len(out[0]["hash"]) == 32 and out[0]["hash"] != out[1]["hash"]


def test_collection_builtins():
    items = CTX["facts"]["items"]
    ctx = {"i": items}
    assert X.evaluate("=filter(${i}, text='y')", ctx) == [items[1]]
    assert X.evaluate("=filter(${i}, n=[1, 2])", ctx) == items
    assert X.evaluate("=pluck(${i}, 'n')", ctx) == [1, 2]
    assert X.evaluate("=zip(id=${i[*].n}, kind='k')", ctx) == [{"id": 1, "kind": "k"}, {"id": 2, "kind": "k"}]
    assert X.evaluate("=explode([{a: [1, 2]}], 'a', as='v')", {})[1]["v"] == 2
    assert X.evaluate("=lines(${i}, '{n}: {text}')", ctx) == "1: x\n2: y"
    assert X.evaluate("=fmt(${i}, '<{text}>')", ctx) == ["<x>", "<y>"]
    assert X.evaluate("=lift([{a: 1, e: {b: 2}}], 'e')", {}) == [{"a": 1, "b": 2}]
    assert X.evaluate("=take_tokens(['aaaa', 'bbbb', 'cccc'], 4, null, true)", {}) == ["bbbb", "cccc"]
    assert X.evaluate("=${i}[1].text", ctx) == "y"
    assert X.evaluate("=re_replace('a | When: N/A | b', '\\\\s*\\\\|\\\\s*When:\\\\s*N/A', '')", {}) == "a | b"
    assert X.evaluate("=if(true, 'a', 'b') + coalesce(null, '', 'c')", {}) == "ac"


def test_string_mode_classification():
    assert X.string_mode("${a}") == "ref"
    assert X.string_mode("=1+1") == "expr"
    assert X.string_mode("len(${a}) > 0") == "template"      # only '=' makes an expression
    assert X.looks_like_expression("len(${a}) > 0") and X.looks_like_expression("zip(${a})")
    assert X.string_mode("hello ${a}") == "template"
    assert X.string_mode("lenient text (not a call)") == "literal"


def test_no_general_programming():
    for bad in ("__import__('os')", "=open('x')", "=foo", "=lambda: 1", "=x = 1"):
        with pytest.raises(X.ExprError):
            X.evaluate(bad if bad.startswith("=") else "=" + bad, {"a": 1})
    # field access is data access only – never Python attribute access
    assert X.evaluate("=${a}.__class__", {"a": 1}) is None
