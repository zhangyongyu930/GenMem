"""Model providers used by exec plugins.

* LLM:        ``mock`` (deterministic, schema-driven, offline – the default),
              ``anthropic`` and ``openai`` (OpenAI-compatible, e.g. DeepSeek) over HTTP.
* Embedding:  ``hash`` (deterministic feature hashing, offline – the default),
              ``openai`` (OpenAI-compatible /embeddings).
* Rerank:     ``lexical`` (token-overlap/BM25-like, offline – the default).

Provider choice: ``config.provider`` in YAML > env ``GENMEM_LLM`` / ``GENMEM_EMBEDDING`` > default.
An Engine can force every exec plugin onto a provider (``Engine(..., llm='mock')``), which is
what the test-suite does.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
from typing import Any, Callable, Dict, List, Optional, Sequence

import numpy as np

from .expr import to_text


class ProviderError(Exception):
    pass


# ---------------------------------------------------------------------------
# JSON extraction from model text
# ---------------------------------------------------------------------------
def parse_json_output(text: str) -> Any:
    t = (text or "").strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t, flags=re.S).strip()
    try:
        return json.loads(t)
    except ValueError:
        pass
    for open_c, close_c in (("{", "}"), ("[", "]")):
        start = t.find(open_c)
        end = t.rfind(close_c)
        if start != -1 and end > start:
            try:
                return json.loads(t[start:end + 1])
            except ValueError:
                continue
    raise ProviderError(f"model output is not JSON: {t[:200]!r}")


# ---------------------------------------------------------------------------
# Compact schema notation  (output_schema in YAML)
#   {facts: [{text: str, kind: "enum(a,b)"}], n: int, ok: bool, answer: str?}
# ---------------------------------------------------------------------------
_ENUM_RE = re.compile(r"^enum\((.*)\)$")


def check_schema(value: Any, schema: Any, path: str = "$") -> List[str]:
    errs: List[str] = []
    if isinstance(schema, dict):
        if not isinstance(value, dict):
            return [f"{path}: expected object"]
        for k, sub in schema.items():
            optional = (isinstance(sub, str) and sub.endswith("?")) or k.endswith("?")
            k = k.rstrip("?")
            if k not in value or value[k] is None:
                if not optional:
                    errs.append(f"{path}.{k}: missing")
                continue
            errs.extend(check_schema(value[k], sub, f"{path}.{k}"))
        return errs
    if isinstance(schema, list):
        if not isinstance(value, list):
            return [f"{path}: expected array"]
        if schema:
            for i, v in enumerate(value):
                errs.extend(check_schema(v, schema[0], f"{path}[{i}]"))
        return errs
    t = str(schema).rstrip("?")
    m = _ENUM_RE.match(t)
    if m:
        allowed = [x.strip() for x in m.group(1).split(",")]
        return [] if str(value) in allowed else [f"{path}: {value!r} not in {allowed}"]
    checks = {
        "str": lambda v: isinstance(v, str),
        "int": lambda v: isinstance(v, int) and not isinstance(v, bool),
        "float": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
        "bool": lambda v: isinstance(v, bool),
        "list": lambda v: isinstance(v, list),
        "dict": lambda v: isinstance(v, dict),
        "any": lambda v: True,
    }
    fn = checks.get(t)
    if fn and not fn(value):
        return [f"{path}: expected {t}"]
    return errs


# ---------------------------------------------------------------------------
# LLM providers
# ---------------------------------------------------------------------------
class LLMProvider:
    name = "base"

    def complete(self, prompt: str, *, system: Optional[str] = None, config: Dict[str, Any],
                 schema: Any = None, inputs: Optional[Dict[str, Any]] = None) -> str:
        raise NotImplementedError


_SENT_SPLIT = re.compile(r"(?<=[.!?。！？])\s+|\n+")
_SOURCE_KEYS = ("content", "query", "text", "message", "what")


def _collect_strings(obj: Any, keys: Sequence[str], out: List[str], depth: int = 0) -> None:
    if depth > 8:
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in keys and isinstance(v, str) and v.strip():
                out.append(v.strip())
            else:
                _collect_strings(v, keys, out, depth + 1)
    elif isinstance(obj, list):
        for v in obj:
            _collect_strings(v, keys, out, depth + 1)


def _collect_leaves(obj: Any, out: List[str], key: str = "", depth: int = 0) -> None:
    if depth > 8:
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            _collect_leaves(v, out, k, depth + 1)
    elif isinstance(obj, list):
        for v in obj:
            _collect_leaves(v, out, key, depth + 1)
    elif isinstance(obj, str) and key not in ("op", "node_id", "op_id") and len(obj.strip()) > 2:
        out.append(obj.strip())


class MockLLM(LLMProvider):
    """Deterministic offline LLM.

    It synthesises a JSON value that satisfies the rule's ``output_schema`` using sentences
    taken from the rule's *input messages* (fields named content / query / text …):
      * arrays of objects → one item per source sentence (max 6)
      * the first string field of an item gets the sentence; ``enum(...)`` gets its first value
      * ``[str]`` fields named like entities/tags/keywords → capitalised words of the sentence
      * numbers → 0 / 0.5, booleans → false, top-level strings → the joined sentences
    Without a schema it returns ``{"text": <joined sentences>}``.
    A custom responder ``fn(prompt, schema, inputs) -> dict|str`` can replace this behaviour.
    """

    name = "mock"

    def __init__(self, responder: Optional[Callable[..., Any]] = None, max_items: int = 6):
        self.responder = responder
        self.max_items = max_items
        self.calls: List[Dict[str, Any]] = []

    def complete(self, prompt, *, system=None, config, schema=None, inputs=None):
        self.calls.append({"prompt": prompt, "system": system, "schema": schema, "inputs": inputs})
        if self.responder is not None:
            r = self.responder(prompt=prompt, schema=schema, inputs=inputs or {}, config=config)
            if r is not None:
                return r if isinstance(r, str) else json.dumps(r, ensure_ascii=False)
        sentences = self._sentences(inputs or {})
        if not config.get("json", True):
            return " ".join(sentences)
        if schema is None:
            return json.dumps({"text": " ".join(sentences)}, ensure_ascii=False)
        return json.dumps(self._gen(schema, sentences, top=True), ensure_ascii=False)

    def _sentences(self, inputs: Dict[str, Any]) -> List[str]:
        # prefer the "freshest" sources: content/query first, then text
        found: List[str] = []
        for keys in (("content", "query", "message"), ("text", "what")):
            _collect_strings(inputs, keys, found)
            if found:
                break
        if not found:  # fall back to every string leaf (except operation names)
            _collect_leaves(inputs, found)
        out, seen = [], set()
        for s in found:
            for part in _SENT_SPLIT.split(s):
                part = part.strip()
                if len(part) > 2 and part not in seen:
                    seen.add(part)
                    out.append(part)
        return out

    def _gen(self, schema, sentences, top=False, sentence: Optional[str] = None, key: str = ""):
        if isinstance(schema, dict):
            obj, first_str = {}, True
            for k, sub in schema.items():
                if k.endswith("?") or (isinstance(sub, str) and sub.endswith("?") and not first_str):
                    continue  # optional fields are omitted by the mock
                k = k.rstrip("?")
                if isinstance(sub, str) and sub.rstrip("?") == "str" and first_str and sentence is not None:
                    obj[k] = sentence
                    first_str = False
                else:
                    obj[k] = self._gen(sub, sentences, sentence=sentence, key=k)
            return obj
        if isinstance(schema, list):
            item = schema[0] if schema else "str"
            if isinstance(item, dict):
                srcs = sentences[: self.max_items] if sentence is None else [sentence]
                return [self._gen(item, sentences, sentence=s) for s in srcs]
            if isinstance(item, str) and item.rstrip("?") == "str":
                if any(w in key.lower() for w in ("entit", "tag", "keyword", "name", "who", "topic")):
                    src = sentence if sentence is not None else " ".join(sentences)
                    words = re.findall(r"\b[A-Z][\w\-]+", src)
                    return list(dict.fromkeys(words))[:5]
                return [sentence] if sentence else sentences[: self.max_items]
            return []
        t = str(schema).rstrip("?")
        m = _ENUM_RE.match(t)
        if m:
            return m.group(1).split(",")[0].strip()
        if t == "str":
            if sentence is not None:
                return sentence
            return " ".join(sentences) if top or key else ""
        if t == "int":
            return 0
        if t == "float":
            return 0.5
        if t == "bool":
            return False
        if t == "list":
            return []
        if t == "dict":
            return {}
        return None


class AnthropicLLM(LLMProvider):
    name = "anthropic"

    def complete(self, prompt, *, system=None, config, schema=None, inputs=None):
        import httpx

        base = config.get("base_url") or os.environ.get("ANTHROPIC_BASE_URL", "https://api.anthropic.com")
        key = os.environ.get(config.get("api_key_env", "ANTHROPIC_API_KEY")) or os.environ.get("ANTHROPIC_AUTH_TOKEN")
        if not key:
            raise ProviderError("no Anthropic API key in environment")
        body = {
            "model": config.get("model", "claude-haiku-5-5"),
            "max_tokens": int(config.get("max_tokens", 2048)),
            "temperature": config.get("temperature", 0),
            "messages": [{"role": "user", "content": prompt}],
        }
        sys_txt = (system or "") + ("\n\nRespond with a single JSON value only." if config.get("json", True) else "")
        if sys_txt.strip():
            body["system"] = sys_txt.strip()
        r = httpx.post(base.rstrip("/") + "/v1/messages", json=body, timeout=float(config.get("timeout", 120)),
                       headers={"x-api-key": key, "authorization": f"Bearer {key}",
                                "anthropic-version": "2023-06-01"})
        if r.status_code >= 400:
            raise ProviderError(f"anthropic HTTP {r.status_code}: {r.text[:300]}")
        return "".join(b.get("text", "") for b in r.json().get("content", []) if b.get("type") == "text")


class OpenAICompatLLM(LLMProvider):
    name = "openai"

    def complete(self, prompt, *, system=None, config, schema=None, inputs=None):
        import httpx

        base = config.get("base_url") or os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1")
        key = os.environ.get(config.get("api_key_env", "OPENAI_API_KEY"))
        if not key:
            raise ProviderError(f"missing API key env {config.get('api_key_env', 'OPENAI_API_KEY')}")
        msgs = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}]
        body = {"model": config.get("model", "gpt-4o-mini"), "messages": msgs,
                "temperature": config.get("temperature", 0)}
        if config.get("json", True):
            body["response_format"] = {"type": "json_object"}
        r = httpx.post(base.rstrip("/") + "/chat/completions", json=body, timeout=float(config.get("timeout", 120)),
                       headers={"authorization": f"Bearer {key}"})
        if r.status_code >= 400:
            raise ProviderError(f"openai HTTP {r.status_code}: {r.text[:300]}")
        return r.json()["choices"][0]["message"]["content"]


# ---------------------------------------------------------------------------
# Embedding providers
# ---------------------------------------------------------------------------
class EmbeddingProvider:
    name = "base"

    def embed(self, texts: List[str], config: Dict[str, Any]) -> List[List[float]]:
        raise NotImplementedError


def _features(text: str) -> List[str]:
    t = (text or "").lower()
    words = re.findall(r"[a-z0-9]+", t)
    feats = list(words)
    stems = [w[:5] for w in words if len(w) > 5]
    feats.extend("s:" + s for s in stems)
    cjk = re.findall(r"[一-鿿]", t)
    feats.extend(cjk)
    feats.extend(a + b for a, b in zip(cjk, cjk[1:]))
    return feats


class HashEmbedding(EmbeddingProvider):
    """Deterministic bag-of-words feature hashing (signed), L2-normalised."""

    name = "hash"

    def embed(self, texts, config):
        dim = int(config.get("dim", 256))
        out = []
        for t in texts:
            v = np.zeros(dim, dtype=np.float32)
            for f in _features(t):
                h = int(hashlib.md5(f.encode()).hexdigest(), 16)
                v[h % dim] += 1.0 if (h >> 64) & 1 else -1.0
            n = np.linalg.norm(v)
            out.append((v / n if n else v).round(6).tolist())
        return out


class OpenAICompatEmbedding(EmbeddingProvider):
    name = "openai"

    def embed(self, texts, config):
        import httpx

        base = config.get("base_url") or os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1")
        key = os.environ.get(config.get("api_key_env", "OPENAI_API_KEY"))
        if not key:
            raise ProviderError("missing embedding API key")
        r = httpx.post(base.rstrip("/") + "/embeddings", timeout=60,
                       json={"model": config.get("model", "text-embedding-3-small"), "input": texts},
                       headers={"authorization": f"Bearer {key}"})
        if r.status_code >= 400:
            raise ProviderError(f"embedding HTTP {r.status_code}: {r.text[:300]}")
        return [d["embedding"] for d in sorted(r.json()["data"], key=lambda d: d["index"])]


# ---------------------------------------------------------------------------
# Rerankers
# ---------------------------------------------------------------------------
class LexicalReranker:
    name = "lexical"

    def scores(self, query: str, docs: List[str], config: Dict[str, Any]) -> List[float]:
        q = set(re.findall(r"\w+", (query or "").lower()))
        out = []
        for d in docs:
            toks = re.findall(r"\w+", (d or "").lower())
            if not toks or not q:
                out.append(0.0)
                continue
            overlap = sum(1 for t in toks if t in q)
            out.append(overlap / math.sqrt(len(toks)) / math.sqrt(len(q)))
        return out


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------
class Providers:
    def __init__(self, llm: Any = None, embedding: Any = None, rerank: Any = None):
        self.llm_force = llm
        self.embedding_force = embedding
        self.rerank_force = rerank
        self._llm_cache: Dict[str, LLMProvider] = {}
        self._mock = llm if isinstance(llm, MockLLM) else MockLLM()

    def llm(self, config: Dict[str, Any]) -> LLMProvider:
        if isinstance(self.llm_force, LLMProvider):
            return self.llm_force
        name = self.llm_force or config.get("provider") or os.environ.get("GENMEM_LLM") or "mock"
        if name == "mock":
            return self._mock
        if name not in self._llm_cache:
            cls = {"anthropic": AnthropicLLM, "openai": OpenAICompatLLM, "deepseek": OpenAICompatLLM}.get(name)
            if cls is None:
                raise ProviderError(f"unknown llm provider '{name}'")
            self._llm_cache[name] = cls()
        return self._llm_cache[name]

    def embedding(self, config: Dict[str, Any]) -> EmbeddingProvider:
        if isinstance(self.embedding_force, EmbeddingProvider):
            return self.embedding_force
        name = self.embedding_force or config.get("provider") or os.environ.get("GENMEM_EMBEDDING") or "hash"
        if name == "hash":
            return HashEmbedding()
        if name == "openai":
            return OpenAICompatEmbedding()
        raise ProviderError(f"unknown embedding provider '{name}'")

    def reranker(self, config: Dict[str, Any]) -> LexicalReranker:
        if self.rerank_force is not None and not isinstance(self.rerank_force, str):
            return self.rerank_force
        return LexicalReranker()
