"""Private storage for View plugins (spec §6.2, §6.3, §9.4).

One SQLite database per View holds:
  * ``nodes``   – node data (JSON) + engine-maintained metadata
  * ``vectors`` – float32 blobs for every ``vector``-typed node field (flat cosine search;
                  ``sqlite-vec`` / ``flat`` / ``memory`` backends all map to this adapter)
  * ``fts``     – FTS5 index over the configured text field(s) (BM25 ranking)
  * ``edges``   – typed, weighted edges (graph structure)
  * ``meta``    – the View's queue pointer, committed atomically with data changes
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np

META_FIELDS = ("node_id", "created_seq", "updated_seq", "op_id", "version", "created_at", "updated_at")


def _tokenize_query(q: str) -> List[str]:
    toks = re.findall(r"\w+", (q or "").lower(), flags=re.UNICODE)
    return [t for t in toks if t]


class NodeStore:
    def __init__(self, path: str, node_schema: Dict[str, str], text_fields: Sequence[str] = (),
                 graph: bool = False):
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.path = path
        self.schema = dict(node_schema)
        self.vector_fields = [k for k, t in self.schema.items() if t.rstrip("?") == "vector"]
        self.text_fields = list(text_fields)
        self.graph = graph
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL" if path != ":memory:" else "PRAGMA journal_mode=MEMORY")
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS nodes(
              ord INTEGER PRIMARY KEY AUTOINCREMENT,
              node_id TEXT UNIQUE NOT NULL, data TEXT NOT NULL,
              created_seq INTEGER, updated_seq INTEGER, op_id TEXT, version INTEGER,
              created_at TEXT, updated_at TEXT);
            CREATE TABLE IF NOT EXISTS vectors(node_id TEXT, field TEXT, vec BLOB, PRIMARY KEY(node_id, field));
            CREATE TABLE IF NOT EXISTS edges(
              src TEXT, dst TEXT, type TEXT, weight REAL, data TEXT, created_seq INTEGER,
              PRIMARY KEY(src, dst, type));
            CREATE INDEX IF NOT EXISTS edges_dst ON edges(dst);
            CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
            """
        )
        if self.text_fields:
            self.db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(node_id UNINDEXED, body)")
        self._in_tx = False
        self._load_cache()

    # ------------------------------------------------------------------ cache
    def _load_cache(self) -> None:
        self._nodes: Dict[str, Dict[str, Any]] = {}
        self._order: List[str] = []
        for row in self.db.execute(
            "SELECT node_id, data, created_seq, updated_seq, op_id, version, created_at, updated_at FROM nodes ORDER BY ord"
        ):
            self._nodes[row[0]] = self._row_to_node(row)
            self._order.append(row[0])
        self._vec_cache: Dict[str, Tuple[List[str], np.ndarray]] = {}

    @staticmethod
    def _row_to_node(row) -> Dict[str, Any]:
        d = json.loads(row[1])
        d.update(node_id=row[0], created_seq=row[2], updated_seq=row[3], op_id=row[4], version=row[5],
                 created_at=row[6], updated_at=row[7])
        return d

    # ------------------------------------------------------------ transactions
    def begin(self) -> None:
        if not self._in_tx:
            self.db.execute("BEGIN")
            self._in_tx = True

    def commit(self) -> None:
        if self._in_tx:
            self.db.execute("COMMIT")
            self._in_tx = False

    def rollback(self) -> None:
        if self._in_tx:
            self.db.execute("ROLLBACK")
            self._in_tx = False
            self._load_cache()

    def savepoint(self, name: str) -> None:
        self.db.execute(f"SAVEPOINT {name}")

    def release(self, name: str) -> None:
        self.db.execute(f"RELEASE {name}")

    def rollback_to(self, name: str) -> None:
        self.db.execute(f"ROLLBACK TO {name}")
        self.db.execute(f"RELEASE {name}")
        self._load_cache()

    # ---------------------------------------------------------------- pointer
    def get_meta(self, key: str, default: Optional[str] = None) -> Optional[str]:
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    def set_meta(self, key: str, value: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?,?)", (key, value))

    @property
    def pointer(self) -> int:
        return int(self.get_meta("pointer", "0"))

    @pointer.setter
    def pointer(self, v: int) -> None:
        self.set_meta("pointer", str(int(v)))

    # ------------------------------------------------------------------ write
    def _split(self, data: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        plain, vecs = {}, {}
        for k, v in data.items():
            if k in META_FIELDS or k in ("score", "edge"):
                continue
            if self.schema and k not in self.schema:
                continue  # only declared node fields are stored
            if k in self.vector_fields:
                if v is not None:
                    vecs[k] = v
            else:
                plain[k] = v
        return plain, vecs

    def _write_vectors(self, node_id: str, vecs: Dict[str, Any]) -> None:
        for f, v in vecs.items():
            arr = np.asarray(v, dtype=np.float32)
            self.db.execute("INSERT OR REPLACE INTO vectors(node_id, field, vec) VALUES (?,?,?)",
                            (node_id, f, arr.tobytes()))
            self._vec_cache.pop(f, None)

    def _write_fts(self, node_id: str, data: Dict[str, Any]) -> None:
        if not self.text_fields:
            return
        self.db.execute("DELETE FROM fts WHERE node_id=?", (node_id,))
        body = " ".join(_text(data.get(f)) for f in self.text_fields)
        if body.strip():
            self.db.execute("INSERT INTO fts(node_id, body) VALUES (?,?)", (node_id, body))

    def insert(self, node_id: str, data: Dict[str, Any], seq: int, op_id: str, ts: str) -> Dict[str, Any]:
        if node_id in self._nodes:
            raise ValueError(f"node {node_id} already exists")
        plain, vecs = self._split(data)
        self.db.execute(
            "INSERT INTO nodes(node_id, data, created_seq, updated_seq, op_id, version, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (node_id, json.dumps(plain, ensure_ascii=False), seq, seq, op_id, 1, ts, ts),
        )
        self._write_vectors(node_id, vecs)
        node = dict(plain)
        node.update(node_id=node_id, created_seq=seq, updated_seq=seq, op_id=op_id, version=1,
                    created_at=ts, updated_at=ts)
        self._nodes[node_id] = node
        self._order.append(node_id)
        self._write_fts(node_id, node)
        return node

    def update(self, node_id: str, changes: Dict[str, Any], seq: int, ts: str) -> Optional[Dict[str, Any]]:
        node = self._nodes.get(node_id)
        if node is None:
            return None
        plain, vecs = self._split(changes)
        new = {k: v for k, v in node.items() if k not in META_FIELDS}
        new.update(plain)
        version = node["version"] + 1
        self.db.execute(
            "UPDATE nodes SET data=?, updated_seq=?, version=?, updated_at=? WHERE node_id=?",
            (json.dumps(new, ensure_ascii=False), seq, version, ts, node_id),
        )
        self._write_vectors(node_id, vecs)
        node.update(plain)
        node.update(updated_seq=seq, version=version, updated_at=ts)
        self._write_fts(node_id, node)
        return node

    def delete(self, node_id: str) -> Optional[Dict[str, Any]]:
        node = self._nodes.pop(node_id, None)
        if node is None:
            return None
        self._order.remove(node_id)
        self.db.execute("DELETE FROM nodes WHERE node_id=?", (node_id,))
        self.db.execute("DELETE FROM vectors WHERE node_id=?", (node_id,))
        self.db.execute("DELETE FROM edges WHERE src=? OR dst=?", (node_id, node_id))
        if self.text_fields:
            self.db.execute("DELETE FROM fts WHERE node_id=?", (node_id,))
        self._vec_cache.clear()
        return node

    def clear(self) -> None:
        for t in ("nodes", "vectors", "edges", "meta"):
            self.db.execute(f"DELETE FROM {t}")
        if self.text_fields:
            self.db.execute("DELETE FROM fts")
        self.db.execute("DELETE FROM sqlite_sequence WHERE name='nodes'")
        self._load_cache()

    # ------------------------------------------------------------------- read
    def get(self, node_id: str) -> Optional[Dict[str, Any]]:
        return self._nodes.get(node_id)

    def all(self) -> List[Dict[str, Any]]:
        return [self._nodes[i] for i in self._order]

    def __len__(self) -> int:
        return len(self._nodes)

    def vector(self, node_id: str, field: str) -> Optional[List[float]]:
        row = self.db.execute("SELECT vec FROM vectors WHERE node_id=? AND field=?", (node_id, field)).fetchone()
        return np.frombuffer(row[0], dtype=np.float32).tolist() if row else None

    def _matrix(self, field: str) -> Tuple[List[str], np.ndarray]:
        if field not in self._vec_cache:
            ids, vecs = [], []
            for nid, blob in self.db.execute("SELECT node_id, vec FROM vectors WHERE field=?", (field,)):
                ids.append(nid)
                vecs.append(np.frombuffer(blob, dtype=np.float32))
            if vecs:
                dims = {v.shape[0] for v in vecs}
                if len(dims) > 1:
                    raise ValueError(f"vectors in field '{field}' have mixed dimensions {sorted(dims)}")
                m = np.vstack(vecs).astype(np.float64)
                norms = np.linalg.norm(m, axis=1, keepdims=True)
                norms[norms == 0] = 1.0
                m = m / norms
            else:
                m = np.zeros((0, 0), dtype=np.float32)
            self._vec_cache[field] = (ids, m)
        return self._vec_cache[field]

    def vector_search(self, field: str, query: Sequence[float], k: int,
                      allowed: Optional[set] = None) -> List[Tuple[str, float]]:
        ids, m = self._matrix(field)
        if not ids or query is None:
            return []
        q = np.asarray(query, dtype=np.float64)
        if q.shape[0] != m.shape[1]:
            raise ValueError(f"query vector dim {q.shape[0]} != stored dim {m.shape[1]} for '{field}'")
        n = np.linalg.norm(q)
        q = q / (n if n else 1.0)
        with np.errstate(all="ignore"):
            sims = np.nan_to_num(m @ q)
        order = np.argsort(-sims, kind="stable")
        out = []
        for i in order:
            nid = ids[i]
            if allowed is not None and nid not in allowed:
                continue
            out.append((nid, float(sims[i])))
            if len(out) >= k:
                break
        return out

    def text_search(self, query: str, k: int, allowed: Optional[set] = None) -> List[Tuple[str, float]]:
        if not self.text_fields:
            raise ValueError("this view has no text index (storage.text)")
        toks = _tokenize_query(query)
        if not toks:
            return []
        match = " OR ".join('"' + t.replace('"', '""') + '"' for t in toks)
        limit = k if allowed is None else max(k * 10, 200)
        rows = self.db.execute(
            "SELECT node_id, bm25(fts) AS s FROM fts WHERE fts MATCH ? ORDER BY s LIMIT ?", (match, limit)
        ).fetchall()
        out = []
        for nid, s in rows:
            if allowed is not None and nid not in allowed:
                continue
            out.append((nid, float(-s)))
            if len(out) >= k:
                break
        return out

    # ------------------------------------------------------------------ graph
    def link(self, src: str, dst: str, type_: str, weight: float, data: Dict[str, Any], seq: int) -> bool:
        if src not in self._nodes or dst not in self._nodes:
            return False
        self.db.execute(
            "INSERT OR REPLACE INTO edges(src, dst, type, weight, data, created_seq) VALUES (?,?,?,?,?,?)",
            (src, dst, type_, float(weight), json.dumps(data or {}, ensure_ascii=False), seq),
        )
        return True

    def unlink(self, src: str, dst: str, type_: Optional[str]) -> int:
        if type_:
            cur = self.db.execute("DELETE FROM edges WHERE src=? AND dst=? AND type=?", (src, dst, type_))
        else:
            cur = self.db.execute("DELETE FROM edges WHERE src=? AND dst=?", (src, dst))
        return cur.rowcount

    def edges_of(self, node_id: str, direction: str = "out", types: Optional[Iterable[str]] = None
                 ) -> List[Dict[str, Any]]:
        q, args = [], []
        if direction in ("out", "both"):
            q.append("SELECT src, dst, type, weight, data FROM edges WHERE src=?")
            args.append(node_id)
        if direction in ("in", "both"):
            q.append("SELECT src, dst, type, weight, data FROM edges WHERE dst=?")
            args.append(node_id)
        rows = self.db.execute(" UNION ALL ".join(q), args).fetchall()
        types = set(types) if types else None
        out = []
        for src, dst, t, w, data in rows:
            if types and t not in types:
                continue
            other = dst if src == node_id else src
            out.append({"src": src, "dst": dst, "type": t, "weight": w, "data": json.loads(data), "other": other})
        return out

    def edge_count(self) -> int:
        return self.db.execute("SELECT COUNT(*) FROM edges").fetchone()[0]

    def close(self) -> None:
        self.db.close()


def _text(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, str):
        return v
    if isinstance(v, list):
        return " ".join(_text(x) for x in v)
    return json.dumps(v, ensure_ascii=False)
