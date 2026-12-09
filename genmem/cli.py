"""Command line interface.

  python -m genmem validate systems/mem0.yaml
  python -m genmem graph    systems/mem0.yaml
  python -m genmem call     systems/mem0.yaml add '{"messages": [{"role": "user", "content": "hi"}]}'
  python -m genmem trace    systems/mem0.yaml <op_id>
  python -m genmem dump     systems/mem0.yaml <view>
  python -m genmem rebuild  systems/mem0.yaml <view>
  python -m genmem stats    systems/mem0.yaml
"""
from __future__ import annotations

import argparse
import json
import sys

from .engine import Engine, GenMemError
from .spec import SpecError, flow_edges, load_system


def _engine(args) -> Engine:
    return Engine(load_system(args.system), args.data, llm=args.llm, embedding=args.embedding)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="genmem")
    ap.add_argument("--data", help="data directory (default ./genmem_data/<system>)")
    ap.add_argument("--llm", help="force an LLM provider (mock|anthropic|openai)")
    ap.add_argument("--embedding", help="force an embedding provider (hash|openai)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("validate", "graph", "stats"):
        s = sub.add_parser(name)
        s.add_argument("system")
    s = sub.add_parser("call")
    s.add_argument("system")
    s.add_argument("op")
    s.add_argument("input", nargs="?", default="{}")
    s.add_argument("--trace", action="store_true")
    s = sub.add_parser("trace")
    s.add_argument("system")
    s.add_argument("op_id")
    s = sub.add_parser("dump")
    s.add_argument("system")
    s.add_argument("view")
    s = sub.add_parser("rebuild")
    s.add_argument("system")
    s.add_argument("view")
    args = ap.parse_args(argv)

    try:
        if args.cmd == "validate":
            sysm = load_system(args.system)
            print(f"OK: {sysm.name}: {len(sysm.plugins)} plugins, operations: {', '.join(sysm.operations())}")
            for w in sysm.warnings:
                print("warning:", w)
            return 0
        if args.cmd == "graph":
            sysm = load_system(args.system)
            for (p, r), consumers in sorted(flow_edges(sysm).items()):
                for cp, cr in sorted(consumers):
                    print(f"{p}.{r} -> {cp}.{cr}")
            return 0
        eng = _engine(args)
        with eng:
            if args.cmd == "call":
                op_id = eng.submit(args.op, json.loads(args.input))
                res = eng.wait(op_id)
                print(json.dumps({"op_id": op_id, "result": res}, ensure_ascii=False, indent=2))
                if args.trace:
                    for m in eng.trace(op_id):
                        print(json.dumps(m, ensure_ascii=False))
            elif args.cmd == "trace":
                for m in eng.trace(args.op_id):
                    print(json.dumps(m, ensure_ascii=False))
            elif args.cmd == "dump":
                print(json.dumps(eng.dump_view(args.view), ensure_ascii=False, indent=2))
            elif args.cmd == "rebuild":
                eng.rebuild_view(args.view)
                print(f"rebuilt {args.view}: {len(eng.view(args.view))} nodes")
            elif args.cmd == "stats":
                print(f"messages: {len(eng.queue)}")
                for v, rt in eng.views.items():
                    print(f"view {v}: {len(rt.store)} nodes, pointer {rt.store.pointer}")
        return 0
    except SpecError as e:
        print("invalid system:\n  " + "\n  ".join(e.errors), file=sys.stderr)
        return 2
    except GenMemError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
