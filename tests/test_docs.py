"""The language example in README.md must stay valid and runnable."""
import os
import re

from genmem import Engine, load_yaml_text, parse_system
from conftest import ROOT


def test_readme_example_runs(tmp_path):
    text = open(os.path.join(ROOT, "README.md"), encoding="utf-8").read()
    yaml_src = re.search(r"```yaml\n(name: my_memory.*?)```", text, re.S).group(1)
    e = Engine(parse_system(load_yaml_text(yaml_src)), str(tmp_path), llm="mock")
    first = e.call("add", text="Alice likes tea. Bob likes coffee.")
    again = e.call("add", text="Alice likes tea. Bob likes coffee.")
    assert first["added"] == 1 and again["added"] == 0 and len(first["facts"]) == 2
    assert e.dump_view("store")[0]["n"] == 1          # insert_new → on_existing inc
