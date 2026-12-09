"""End-to-end runs of every bundled system (offline: mock LLM + hash embeddings)."""
import glob
import json
import os

import pytest

from genmem import Engine, MockLLM, OperationError, load_system
from conftest import ROOT, system_path

ALL_SYSTEMS = sorted(glob.glob(os.path.join(ROOT, "systems", "*", "*.yaml")))


def test_all_systems_found():
    names = {os.path.basename(p) for p in ALL_SYSTEMS}
    assert {"mem0.yaml", "hindsight.yaml", "honcho.yaml", "letta.yaml", "mem0_spec.yaml"} <= names


@pytest.mark.parametrize("path", ALL_SYSTEMS, ids=os.path.basename)
def test_systems_validate(path):
    sysm = load_system(path)
    assert sysm.operations()
    # the only acceptable warnings are bounded cycles and side-branch outputs
    for w in sysm.warnings:
        assert "cycle" in w or "is not needed" in w


def test_spec_example(tmp_path):
    e = Engine(system_path("spec_example", "mem0_spec.yaml"), str(tmp_path), llm="mock")
    added = e.call("add", messages=[{"role": "user", "content": "I moved to Tokyo. My sister Alice lives there."}])
    assert len(added["added"]) == 2
    again = e.call("add", messages=[{"role": "user", "content": "I moved to Tokyo."}])
    assert again["added"] == []          # md5 dedup via insert_new
    hits = e.call("search", query="Alice", k=2)
    assert "Alice" in hits[0]["text"]


# --------------------------------------------------------------------------------------- Mem0
def test_mem0(tmp_path):
    e = Engine(system_path("mem0", "mem0.yaml"), str(tmp_path), llm="mock")
    r = e.call("add", messages=[{"role": "user", "content": "I moved to Tokyo last month. My sister Alice works at Sony."}],
               user_id="u1")
    assert [x["event"] for x in r["results"]] == ["ADD", "ADD"]
    assert e.call("add", messages=[{"role": "user", "content": "I moved to Tokyo last month."}], user_id="u1")["results"] == []
    raw = e.call("add", messages=[{"role": "user", "content": "I love ramen.", "name": "bob"}], user_id="u1", infer=False)
    assert raw["results"][0]["memory"] == "I love ramen."
    # user scoping
    e.call("add", messages=[{"role": "user", "content": "Other user secret fact about Alice."}], user_id="u2")
    res = e.call("search", query="Where does Alice work?", user_id="u1", top_k=3)["results"]
    assert res and res[0]["memory"] == "My sister Alice works at Sony." and all(x["user_id"] == "u1" for x in res)
    mid = res[0]["id"]
    assert e.call("get", memory_id=mid)["memory"] == "My sister Alice works at Sony."
    assert e.call("update", memory_id=mid, text="Alice works at Nintendo.")["message"].startswith("Memory updated")
    assert "error" in e.call("update", memory_id="missing", text="x")
    assert [h["event"] for h in e.call("history", memory_id=mid)] == ["ADD", "UPDATE"]
    assert e.call("delete", memory_id=mid)["message"].startswith("Memory deleted")
    assert "error" in e.call("delete", memory_id=mid)
    assert e.call("get", memory_id=mid) is None
    # entity store: memory ids are linked, deleted memory ids are unlinked
    linked = [i for ent in e.dump_view("entities") for i in ent["linked_memory_ids"]]
    assert linked and mid not in linked
    # messages table keeps at most 10 per scope
    for i in range(12):
        e.call("add", messages=[{"role": "user", "content": f"Note {i}."}], user_id="u1")
    assert len(e.dump_view("messages")) <= 10 + 1   # u1 scope (10) + u2 scope (1)
    proc = e.call("add_procedural", messages=[{"role": "user", "content": "Book a flight."}], agent_id="a1")
    assert proc["results"][0]["event"] == "ADD"
    assert e.waiting() == []


# ---------------------------------------------------------------------------------- Hindsight
def test_hindsight(tmp_path):
    e = Engine(system_path("hindsight", "hindsight.yaml"), str(tmp_path), llm="mock")
    e.call("set_bank", mission="Track Alice.", disposition={"skepticism": 5, "literalism": 1, "empathy": 3})
    text = "Alice started working at Google in Zurich in March 2024. She moved there because of the job. Alice loves hiking."
    r = e.call("retain", content=text, timestamp="2024-03-10T10:00:00+00:00", document_id="d1")
    assert r["units"] == 3
    assert e.call("retain", content=text, document_id="d1")["unchanged"] is True      # delta retain
    e.call("retain", content="Bob visited Zurich in April 2024. Bob is Alice's brother.", timestamp="2024-03-10T20:00:00+00:00")
    e.call("retain", content="Alice loves hiking a lot.", timestamp="2024-05-01T08:00:00+00:00")   # near-duplicate → semantic link
    mem = e.view("memory")
    kinds = {}
    for n in mem.all():
        kinds[n["kind"]] = kinds.get(n["kind"], 0) + 1
    assert kinds["unit"] == 6 and kinds["entity"] >= 3 and kinds["observation"] >= 1   # auto-consolidation ran
    edge_types = {row[0] for row in mem.db.execute("SELECT DISTINCT type FROM edges")}
    assert {"mentions", "semantic", "temporal", "derived_from"} <= edge_types
    assert all(n["consolidated"] for n in mem.all() if n["kind"] == "unit")
    rec = e.call("recall", query="Where does Alice work?", budget="low")["results"]
    assert rec and any("Google" in x["text"] for x in rec)
    assert e.call("recall", query="Bob", start_date="2024-03-10", end_date="2024-03-11")["results"]
    assert e.call("consolidate")["remaining"] == 0
    ref = e.call("reflect", query="What does Alice do?", max_iterations=2)
    assert ref["iterations"] == 2 and ref["text"] and ref["based_on"]
    mm = e.call("create_mental_model", name="alice", source_query="Who is Alice?")
    assert mm["content"]
    assert e.call("list_mental_models")[0]["name"] == "alice"
    assert e.waiting() == []


# ------------------------------------------------------------------------------------- Honcho
def test_honcho(tmp_path):
    e = Engine(system_path("honcho", "honcho.yaml"), str(tmp_path), llm="mock")
    msgs = [{"peer_id": "alice" if i % 2 else "bot", "content": f"Turn {i}: I climb at the gym with my dog Max."}
            for i in range(1, 23)]
    out = e.call("add_messages", session_id="s1", messages=msgs[:12])
    assert [m["seq_in_session"] for m in out] == list(range(1, 13))
    e.call("add_messages", session_id="s1", messages=msgs[12:])
    sums = e.call("get_summaries", session_id="s1")
    assert sums["short_summary"]["message_seq"] == 20 and sums["long_summary"] is None
    obs = e.dump_view("conclusions")
    assert obs and all(o["level"] == "explicit" for o in obs)
    assert {o["observer"] for o in obs} <= {"alice", "bot"}
    # repeated identical content is reinforced, not duplicated
    e.call("add_messages", session_id="s2", messages=[{"peer_id": "alice", "content": "Turn 1: I climb at the gym with my dog Max."}])
    e.call("add_messages", session_id="s2", messages=[{"peer_id": "alice", "content": "Turn 1: I climb at the gym with my dog Max."}])
    assert max(o["times_derived"] for o in e.dump_view("conclusions")) >= 2
    assert e.call("search", query="climb gym", session_id="s1", limit=3)
    e.call("set_peer_card", peer_id="alice", peer_card=["IDENTITY: Name: Alice"])
    d = e.call("dream", observer="alice")
    assert d["deductive_created"] >= 1 and d["inductive_created"] >= 1
    assert e.call("get_peer_card", peer_id="alice")["peer_card"] == ["IDENTITY: Name: Alice"]
    rep = e.call("get_representation", peer_id="alice", search_query="hobbies")["representation"]
    assert "## Explicit" in rep and "## Deductive" in rep
    chat = e.call("chat", peer_id="alice", query="What does alice like?", session_id="s1", reasoning_level="medium")
    assert chat["content"]
    ctx = e.call("get_context", session_id="s1", tokens=2000, peer_target="alice")
    assert ctx["summary"]["summary_type"] == "short" and [m["seq_in_session"] for m in ctx["messages"]] == [21, 22]
    assert ctx["peer_card"] == ["IDENTITY: Name: Alice"]
    assert e.waiting() == []


# -------------------------------------------------------------------------------------- Letta
def _letta_responder(prompt, schema, inputs, config):
    s = inputs.get("s") or {}
    if "thinking" in json.dumps(schema or {}):
        if "Alice" in s.get("message", ""):
            if s["step"] == 0:
                return {"thinking": "save", "tool_calls": [
                    {"name": "core_memory_append", "args": {"label": "human", "content": "Name: Alice"}},
                    {"name": "memory_replace", "args": {"label": "human", "old_string": "zzz", "new_string": "x"}},
                    {"name": "core_memory_append", "args": {"label": "policy", "content": "hack"}},
                    {"name": "archival_memory_insert", "args": {"content": "Alice has a cat named Miso.", "tags": ["pets"]}}]}
            if s["step"] == 1:
                return {"thinking": "look", "tool_calls": [
                    {"name": "archival_memory_search", "args": {"query": "cat Miso"}},
                    {"name": "conversation_search", "args": {"query": "Alice"}}]}
            return {"thinking": "done", "tool_calls": [{"name": "send_message", "args": {"message": "Hi Alice!"}}]}
        return {"thinking": "chat", "message": "ok: " + s.get("message", "")}
    if "edits" in json.dumps(schema or {}):
        return {"edits": [{"name": "memory_insert", "args": {"label": "human", "new_string": "Talks a lot."}}]}
    return None


def test_letta(tmp_path):
    e = Engine(system_path("letta", "letta.yaml"), str(tmp_path), llm=MockLLM(_letta_responder))
    e.call("create_block", label="persona", value="I am Sam.", description="persona")
    e.call("create_block", label="human", value="", description="the human")
    e.call("create_block", label="policy", value="Be kind.", read_only=True)
    r = e.call("send_message", message="Hi, I am Alice and I have a cat.")
    assert r["reply"] == "Hi Alice!" and r["steps"] == 3
    tool_msgs = [json.loads(m["content"]) for m in e.dump_view("messages") if m["role"] == "tool"]
    first = {t["tool"]: t for t in tool_msgs[0][:3]}
    assert first["memory_replace"]["ok"] is False
    blocks = {b["label"]: b["value"] for b in e.call("get_blocks")}
    assert blocks["human"] == "Name: Alice" and blocks["policy"] == "Be kind."   # read-only respected
    search_result = next(t for t in tool_msgs[1] if t["tool"] == "archival_memory_search")
    assert search_result["result"][0]["content"] == "Alice has a cat named Miso."
    assert e.call("search_archival", query="cat", tags=["pets"])[0]["tags"] == ["pets"]
    assert e.call("search_archival", query="cat", tags=["work"]) == []
    for i in range(19):
        assert e.call("send_message", message=f"weather {i}")["reply"] == f"ok: weather {i}"
    blocks = {b["label"]: b["value"] for b in e.call("get_blocks")}
    assert blocks["human"].count("Talks a lot.") == 4          # sleeptime every 5 turns
    msgs = e.dump_view("messages")
    assert any(m["role"] == "summary" and m["in_context"] for m in msgs)
    assert sum(1 for m in msgs if m["in_context"] and m["role"] in ("user", "assistant")) <= 31
    assert len(e.call("list_messages", limit=5)) == 5
    assert e.waiting() == []
