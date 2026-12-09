import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import pytest  # noqa: E402

from genmem import Engine, load_yaml_text, parse_system  # noqa: E402


def system_path(*parts):
    return os.path.join(ROOT, "systems", *parts)


@pytest.fixture
def make_engine(tmp_path):
    engines = []

    def _make(yaml_text_or_path, **kw):
        if "\n" in yaml_text_or_path:
            sysm = parse_system(load_yaml_text(yaml_text_or_path), str(tmp_path))
        else:
            sysm = yaml_text_or_path
        kw.setdefault("llm", "mock")
        e = Engine(sysm, str(tmp_path / f"data{len(engines)}"), **kw)
        engines.append(e)
        return e

    yield _make
    for e in engines:
        try:
            e.close()
        except Exception:
            pass
