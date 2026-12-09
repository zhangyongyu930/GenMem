"""Event-sourcing properties (spec §9.4): restart, replay without model calls, View rebuild."""
from genmem import Engine, MockLLM
from conftest import system_path


def test_restart_rebuild_and_lineage(tmp_path):
    data = str(tmp_path)
    llm = MockLLM()
    e = Engine(system_path("mem0", "mem0.yaml"), data, llm=llm, workers=4)
    for i in range(4):
        e.call("add", messages=[{"role": "user", "content": f"Fact {i}: Bob likes item {i}."}], user_id="u")
    before_search = e.call("search", query="Bob likes", user_id="u", top_k=4)
    n_msgs, mems = len(e.queue), e.dump_view("memories")
    e.close()

    llm2 = MockLLM()
    e2 = Engine(system_path("mem0", "mem0.yaml"), data, llm=llm2, workers=4)
    e2.run_until_idle()
    assert len(e2.queue) == n_msgs and llm2.calls == []        # nothing re-run, nothing re-appended
    assert e2.waiting() == []

    e2.rebuild_view("memories")                                   # clear + replay the queue
    assert e2.dump_view("memories") == mems and llm2.calls == [] and len(e2.queue) == n_msgs
    after = e2.call("search", query="Bob likes", user_id="u", top_k=4)
    assert [r["id"] for r in after["results"]] == [r["id"] for r in before_search["results"]]

    node = mems[0]
    chain = [(m["plugin"], m["rule"]) for m in e2.lineage(node["created_seq"])]
    assert chain[0] == ("gate_in", "add") and ("extractor", "extract") in chain
    e2.close()


def test_crash_between_append_and_commit_is_idempotent(tmp_path):
    """Simulate a View that appended its output but crashed before committing: on restart the
    View re-executes (its storage was rolled back) and the existing output message is reused."""
    data = str(tmp_path)
    e = Engine(system_path("spec_example", "mem0_spec.yaml"), data, llm="mock")
    e.call("add", messages=[{"role": "user", "content": "Carol plays chess."}])
    facts = e.view("fact_store")
    n_msgs, n_nodes = len(e.queue), len(facts)
    # roll the View's pointer and storage back as if the last transaction never committed
    save_seq = max(m.seq for m in e.queue if m.plugin == "fact_store" and m.rule == "save")
    trigger = e.queue.get(save_seq).inputs[0]
    facts.begin()
    for n in list(facts.all()):
        if n["created_seq"] >= trigger:
            facts.delete(n["node_id"])
    facts.pointer = trigger - 1
    facts.commit()
    e.close()

    e2 = Engine(system_path("spec_example", "mem0_spec.yaml"), data, llm="mock")
    e2.run_until_idle()
    assert len(e2.view("fact_store")) == n_nodes and len(e2.queue) == n_msgs
    e2.close()
