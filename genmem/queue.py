"""Append-only message queue (spec §2, §9.1).  Backed by SQLite so it survives restarts."""
from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Iterator, List, Optional, Tuple


@dataclass
class Message:
    seq: int
    plugin: str
    rule: str
    op_id: str
    content: str  # JSON string
    inputs: List[int] = field(default_factory=list)
    ts: str = ""

    _parsed: Any = field(default=None, repr=False, compare=False)

    @property
    def data(self) -> Any:
        if self._parsed is None:
            self._parsed = json.loads(self.content)
        return self._parsed

    @property
    def source(self) -> Tuple[str, str]:
        return (self.plugin, self.rule)

    def to_dict(self, parse: bool = True) -> Dict[str, Any]:
        return {
            "seq": self.seq,
            "plugin": self.plugin,
            "rule": self.rule,
            "op_id": self.op_id,
            "content": self.data if parse else self.content,
            "inputs": list(self.inputs),
            "ts": self.ts,
        }


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class MessageQueue:
    """Seq numbers start at 1.  All messages are cached in memory for fast pointer reads."""

    def __init__(self, path: str = ":memory:"):
        self.path = path
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL" if path != ":memory:" else "PRAGMA journal_mode=MEMORY")
        self._db.execute(
            """CREATE TABLE IF NOT EXISTS messages(
                 seq INTEGER PRIMARY KEY,
                 plugin TEXT NOT NULL, rule TEXT NOT NULL, op_id TEXT NOT NULL,
                 content TEXT NOT NULL, inputs TEXT NOT NULL, ts TEXT NOT NULL)"""
        )
        self._db.execute("CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT)")
        self._msgs: List[Message] = []
        for row in self._db.execute("SELECT seq, plugin, rule, op_id, content, inputs, ts FROM messages ORDER BY seq"):
            self._msgs.append(Message(row[0], row[1], row[2], row[3], row[4], json.loads(row[5]), row[6]))
        # dedup index used by replay / recovery (spec §9.4)
        self._by_origin: Dict[Tuple[str, str, str, Tuple[int, ...]], int] = {}
        for m in self._msgs:
            self._index(m)

    def _index(self, m: Message) -> None:
        if m.inputs:
            base_rule = m.rule[:-6] if m.rule.endswith("#error") else m.rule
            self._by_origin[(m.plugin, base_rule, m.op_id, tuple(m.inputs))] = m.seq

    # ------------------------------------------------------------------
    def append(self, plugin: str, rule: str, op_id: str, content: Any, inputs: Optional[List[int]] = None,
               ts: Optional[str] = None) -> Message:
        text = json.dumps(content, ensure_ascii=False)
        with self._lock:
            seq = len(self._msgs) + 1
            m = Message(seq, plugin, rule, op_id, text, list(inputs or []), ts or now_iso())
            self._db.execute(
                "INSERT INTO messages(seq, plugin, rule, op_id, content, inputs, ts) VALUES (?,?,?,?,?,?,?)",
                (m.seq, m.plugin, m.rule, m.op_id, m.content, json.dumps(m.inputs), m.ts),
            )
            self._msgs.append(m)
            self._index(m)
            return m

    def get(self, seq: int) -> Message:
        return self._msgs[seq - 1]

    @property
    def last_seq(self) -> int:
        return len(self._msgs)

    def __len__(self) -> int:
        return len(self._msgs)

    def __iter__(self) -> Iterator[Message]:
        return iter(list(self._msgs))

    def find_origin(self, plugin: str, rule: str, op_id: str, inputs: List[int]) -> Optional[Message]:
        seq = self._by_origin.get((plugin, rule, op_id, tuple(inputs)))
        return self.get(seq) if seq else None

    def by_op(self, op_id: str) -> List[Message]:
        return [m for m in self._msgs if m.op_id == op_id]

    def lineage(self, seq: int) -> List[Message]:
        """All ancestor messages of `seq` (via `inputs`), oldest first."""
        seen, stack = set(), [seq]
        while stack:
            s = stack.pop()
            if s in seen:
                continue
            seen.add(s)
            stack.extend(self.get(s).inputs)
        return [self.get(s) for s in sorted(seen)]

    def kv_get(self, key: str) -> Optional[str]:
        row = self._db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def kv_set(self, key: str, value: str) -> None:
        self._db.execute("INSERT OR REPLACE INTO kv(key, value) VALUES (?,?)", (key, value))

    def close(self) -> None:
        self._db.close()


def _is_json(s: str) -> bool:
    try:
        json.loads(s)
        return True
    except (ValueError, TypeError):
        return False
