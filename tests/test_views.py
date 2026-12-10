from genmem import load_yaml_text, parse_system
from genmem.storage import NodeStore
from genmem.views import ViewRuntime

GRAPH = """
plugins:
  - {name: gin, kind: gate_in, operations: {x: {input: {}}}}
  - name: g
    kind: view
    structure: graph
    node: {kind: str, text: str, tags: "list?", n: "int?", embedding: "vector?"}
    edges: [{type: rel}, {type: other}]
    storage: {text: {backend: fts5, field: text}}
    rules: [{name: r, needs: [{from: gin.x, as: q}], do: [{count: {}, as: c}]}]
  - {name: gout, kind: gate_out, rules: [{name: x, needs: [{from: g.r, as: r}]}]}
"""


def runtime(tmp_path):
    sysm = parse_system(load_yaml_text(GRAPH), str(tmp_path))
    p = sysm.plugin("g")
    store = NodeStore(":memory:", p.node, ["text"], graph=True)
    rt = ViewRuntime(p, store)
    rt.begin_message(1, "op", "2026-01-01T00:00:00+00:00")
    return rt


def run(rt, steps, ctx=None):
    ctx = {} if ctx is None else ctx
    rt.run(steps, ctx)
    return ctx


def test_store_actions(tmp_path):
    rt = runtime(tmp_path)
    out = run(rt, [
        {"insert": [{"kind": "a", "text": "alpha", "tags": ["x"]}, {"kind": "a", "text": "beta"}], "as": "ins"},
        {"insert_new": [{"kind": "a", "text": "alpha"}, {"kind": "b", "text": "gamma"}], "key": "text", "as": "new",
         "existing_as": "dups"},
        {"upsert": {"kind": "c", "text": "beta", "n": 1}, "key": "text", "inc": {"n": 1}, "as": "up"},
        {"update": {"where": {"text": "alpha"}, "append": {"tags": "y"}, "set": {"n": 5}}, "as": "u"},
        {"update": {"where": {"text": "alpha"}, "replace": {"text": {"old": "zzz", "new": "q"}}}, "as": "bad", "errors_as": "bad_errors"},
        {"filter": {"where": {"n": {"gte": 2}}}, "as": "f"},
    ])
    assert [n["text"] for n in out["new"]] == ["gamma"]
    assert [d["text"] for d in out["dups"]] == ["alpha"]
    assert out["up"]["kind"] == "c" and out["up"]["n"] == 1 and out["up"]["version"] == 2
    assert out["u"][0]["tags"] == ["x", "y"] and out["u"][0]["n"] == 5
    assert out["bad"] == [] and "not found" in out["bad_errors"][0]["error"]
    assert {n["text"] for n in out["f"]} == {"alpha"}


def test_graph_actions(tmp_path):
    rt = runtime(tmp_path)
    out = run(rt, [
        {"insert": [{"kind": "u", "text": t} for t in ("a", "b", "c", "d")], "as": "n"},
        {"link": "=zip(from=[${n[0].node_id}, ${n[1].node_id}, ${n[2].node_id}], to=[${n[1].node_id}, ${n[2].node_id}, ${n[3].node_id}], type='rel', weight=0.9)"},
        {"neighbors": {"ids": "${n[0].node_id}", "depth": 2}, "as": "nb"},
        {"spread": {"seeds": ["${n[0].node_id}"], "decay": 0.5, "depth": 3, "k": 5}, "as": "sp"},
        {"unlink": {"from": "${n[0].node_id}", "to": "${n[1].node_id}", "type": "rel"}, "as": "cut"},
        {"neighbors": {"ids": "${n[0].node_id}"}, "as": "nb2"},
    ])
    assert [x["text"] for x in out["nb"]] == ["b", "c"]
    assert [x["text"] for x in out["sp"]] == ["b", "c", "d"]
    assert out["sp"][0]["score"] > out["sp"][1]["score"] > out["sp"][2]["score"]
    assert out["cut"] == 1 and out["nb2"] == []


def test_text_search_and_foreach_and_when(tmp_path):
    rt = runtime(tmp_path)
    out = run(rt, [
        {"insert": [{"kind": "u", "text": "red apples are sweet"}, {"kind": "u", "text": "green pears"}]},
        {"text_search": {"query": "sweet apples", "k": 5}, "as": "hits"},
        {"foreach": ["a", "b"], "item": "w", "collect": "x", "as": "xs",
         "do": [{"let": "=${w} + '!'", "as": "x"}]},
        {"count": {}, "as": "c", "when": "false", "else": -1},
    ])
    assert out["hits"][0]["text"] == "red apples are sweet"
    assert out["xs"] == ["a!", "b!"] and out["c"] == -1
