"""Every SIE call in the project goes through this module.

Three SIE operations are used:

    encode(model, Item|list[Item])            -> dense vectors        [embed, match, memory]
    score(model, query Item, [Item], instr)   -> cross-encoder ranks  [rerank, intent stage 2]
    extract(model, Item, labels=[...])        -> typed entity spans    [extract_entities]

Model ids come from the environment so they can be swapped without a code
change. Confirm any new id exists in the SIE console catalogue first.

Also here: a two-level embedding cache (memory + disk), retry for serverless
cold starts, and per-model call/latency/credit accounting via `stats`.
"""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import time
from dataclasses import dataclass, field
from functools import lru_cache

import numpy as np
from dotenv import load_dotenv

load_dotenv()

ROOT = pathlib.Path(__file__).resolve().parents[1]

# Defaults are all present in the SIE catalogue (client.list_models()).
# Note on the reranker: Qwen3-Reranker-0.6B measured *worse* than no reranker
# at all on this task (9/20 vs 15/20 intent accuracy); the 4B reaches 19/20.
# See tests/eval_intent.py and the Results table in the README.
EMBED_MODEL = os.getenv("SIE_EMBED_MODEL", "BAAI/bge-m3")
RERANK_MODEL = os.getenv("SIE_RERANK_MODEL", "Qwen/Qwen3-Reranker-4B")
NER_MODEL = os.getenv("SIE_NER_MODEL", "urchade/gliner_multi-v2.1")
GUARD_MODEL = os.getenv("SIE_GUARD_MODEL", "fastino/gliguard-LLMGuardrails-300M")
PII_MODEL = os.getenv("SIE_PII_MODEL", "superlinked/pii-redact")
ASR_MODEL = os.getenv("SIE_ASR_MODEL", "openai/whisper-large-v3-turbo")
OCR_MODEL = os.getenv("SIE_OCR_MODEL", "lightonai/LightOnOCR-3-4B")   # keeps table layout; GLM-OCR also works
DOC_MODEL = os.getenv("SIE_DOC_MODEL", "docling")
LLM_MODEL = os.getenv("SIE_LLM_MODEL", "Qwen/Qwen3.8-27B-FP8")

CACHE_DIR = pathlib.Path(os.getenv("SIE_CACHE_DIR", ROOT / ".cache"))
EMBED_BATCH = int(os.getenv("SIE_EMBED_BATCH", "64"))


# --------------------------------------------------------------------- stats
@dataclass
class ModelStat:
    calls: int = 0
    items: int = 0
    credits: float = 0.0
    latencies: list[float] = field(default_factory=list)

    @property
    def total_ms(self) -> float:
        return sum(self.latencies)

    def pct(self, q: float) -> float:
        return float(np.percentile(self.latencies, q)) if self.latencies else 0.0


class Stats:
    """SIE usage accounting. Surfaced in the UI and by tests/eval_*.py so the
    cost and latency of a run are visible rather than guessed at."""

    def __init__(self):
        self.by_model: dict[str, ModelStat] = {}
        self.cache_hits = 0
        self.cache_misses = 0

    def record(self, model: str, ms: float, items: int, credits: float = 0.0) -> None:
        s = self.by_model.setdefault(model, ModelStat())
        s.calls += 1
        s.items += items
        s.credits += credits
        s.latencies.append(ms)

    def reset(self) -> None:
        self.__init__()

    def summary(self) -> dict:
        return {
            "models": {
                m: {"calls": s.calls, "items": s.items, "credits": round(s.credits, 3),
                    "p50_ms": round(s.pct(50)), "p95_ms": round(s.pct(95)),
                    "total_ms": round(s.total_ms)}
                for m, s in self.by_model.items()
            },
            "total_calls": sum(s.calls for s in self.by_model.values()),
            "total_credits": round(sum(s.credits for s in self.by_model.values()), 3),
            "embed_cache": {"hits": self.cache_hits, "misses": self.cache_misses},
        }

    def table(self) -> str:
        rows = [f"{'model':34} {'calls':>6} {'items':>6} {'p50ms':>7} {'p95ms':>7} {'credits':>8}"]
        for m, s in sorted(self.by_model.items()):
            rows.append(f"{m:34} {s.calls:6} {s.items:6} {round(s.pct(50)):7} "
                        f"{round(s.pct(95)):7} {s.credits:8.1f}")
        rows.append(f"embed cache: {self.cache_hits} hits / {self.cache_misses} misses")
        return "\n".join(rows)


stats = Stats()


# -------------------------------------------------------------------- client
@lru_cache(maxsize=1)
def get_client():
    from sie_sdk import SIEClient
    return SIEClient()  # reads SIE_API_KEY


def _credits(res) -> float:
    """Credits for one request. SIE reports them in different places by
    operation: `score` and chat put them in top-level `usage`, while `encode`
    and `extract` only report them under `request`. A batch encode repeats the
    same request block on every item, so reading the first item is correct."""
    if not isinstance(res, dict):
        return 0.0
    usage = res.get("usage") or {}
    if usage.get("credits_charged") is not None:
        return float(usage["credits_charged"])
    req = res.get("request") or {}
    if req.get("credits_debited") is not None:
        return float(req["credits_debited"])
    return float((req.get("usage") or {}).get("credits_charged") or 0)


def _call(model: str, fn, items: int = 1, tries: int = 3, delay: float = 3.0):
    """Single chokepoint for every SIE request: retries cold starts, times it,
    and books the credits."""
    last = None
    for attempt in range(tries):
        t0 = time.perf_counter()
        try:
            res = fn()
        except Exception as e:                                   # noqa: BLE001
            last = e
            if attempt == tries - 1:
                break
            time.sleep(delay * (attempt + 1))
            continue
        ms = (time.perf_counter() - t0) * 1000
        first = res[0] if isinstance(res, list) and res else res
        stats.record(model, ms, items, _credits(first))
        return res
    raise RuntimeError(f"SIE {model} failed after {tries} attempts: {last!r}") from last


# ------------------------------------------------------------------- encode
_mem: dict[str, np.ndarray] = {}


def _disk_path(model: str) -> pathlib.Path:
    slug = model.replace("/", "_")
    return CACHE_DIR / f"embed-{slug}.npz"


def _disk_load(model: str) -> None:
    """Warm the in-memory cache from disk once per process."""
    p = _disk_path(model)
    if not p.exists():
        return
    try:
        z = np.load(p, allow_pickle=False)
        keys = json.loads(str(z["keys"]))
        vecs = z["vecs"]
        for k, v in zip(keys, vecs):
            _mem.setdefault(k, v)
    except Exception:                                            # noqa: BLE001
        p.unlink(missing_ok=True)       # a corrupt cache should never break a run


def save_cache(model: str | None = None) -> pathlib.Path | None:
    """Persist embeddings so prototypes are not re-encoded on the next run.
    Worth calling at the end of a batch; the UI does it automatically."""
    model = model or EMBED_MODEL
    if not _mem:
        return None
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    p = _disk_path(model)
    keys = list(_mem)
    np.savez_compressed(p, keys=json.dumps(keys, ensure_ascii=False),
                        vecs=np.stack([_mem[k] for k in keys]))
    return p


_warmed: set[str] = set()


def embed(texts: list[str], model: str | None = None) -> np.ndarray:
    """Unit-normalised dense embeddings, cached in memory and on disk.

    Normalised on the way in so a dot product is cosine similarity everywhere
    downstream. Encodes in batches of SIE_EMBED_BATCH.
    """
    model = model or EMBED_MODEL
    if model not in _warmed:
        _disk_load(model)
        _warmed.add(model)

    from sie_sdk.types import Item

    want = list(dict.fromkeys(texts))
    missing = [t for t in want if t not in _mem]
    stats.cache_hits += len(want) - len(missing)
    stats.cache_misses += len(missing)

    for i in range(0, len(missing), EMBED_BATCH):
        chunk = missing[i:i + EMBED_BATCH]
        res = _call(model, lambda c=chunk: get_client().encode(model, [Item(text=t) for t in c]),
                    items=len(chunk))
        if isinstance(res, dict):
            res = [res]
        for t, r in zip(chunk, res):
            v = np.asarray(r["dense"], dtype=np.float32)
            _mem[t] = v / (np.linalg.norm(v) or 1.0)

    return np.stack([_mem[t] for t in texts])


# -------------------------------------------------------------------- rerank
def rerank(query: str, candidates: list[dict], *, text_key: str = "text",
           id_key: str = "id", instruction: str | None = None,
           model: str | None = None) -> list[dict]:
    """Cross-encoder reranking. Returns candidates best-first with a `rerank_score`.

    Ids are passed to SIE explicitly and matched back by id, so the result
    cannot be silently misaligned with the input order.
    """
    model = model or RERANK_MODEL
    if not candidates:
        return []
    from sie_sdk.types import Item

    by_id = {str(c[id_key]): c for c in candidates}
    if len(by_id) != len(candidates):
        raise ValueError("rerank candidates have duplicate ids")

    items = [Item(id=str(c[id_key]), text=c[text_key]) for c in candidates]
    res = _call(model, lambda: get_client().score(model, Item(text=query), items,
                                                 **({"instruction": instruction} if instruction else {})),
                items=len(items))

    out = []
    for s in res["scores"]:
        c = by_id.get(str(s["item_id"]))
        if c is None:
            raise ValueError(f"SIE returned unknown item_id {s['item_id']!r}")
        out.append({**c, "rerank_score": float(s["score"]), "rank": int(s["rank"])})
    if len(out) != len(candidates):
        raise ValueError(f"SIE scored {len(out)} of {len(candidates)} candidates")
    return sorted(out, key=lambda x: x["rank"])


# --------------------------------------------------------------------- match
def match(query: str, candidates: list[dict], *, text_key: str = "text",
          threshold: float = 0.50, margin: float = 0.04, top_k: int = 3,
          use_rerank: bool = False, embed_fn=embed) -> dict:
    """Match a messy reference to a catalogue entry. Never forces a pick:

        matched    - one clear winner
        ambiguous  - top two too close, ask the sender
        no_match   - best score below threshold, say so

    With use_rerank=True the embedding shortlist is re-ordered by the
    cross-encoder before the thresholds are applied.
    Tune threshold/margin per intent in data/policy.yaml.
    """
    if not candidates:
        return {"status": "no_match", "id": None, "confidence": 0.0, "candidates": [], "stage": "none"}

    q = embed_fn([query])[0]
    c = embed_fn([x[text_key] for x in candidates])
    sims = c @ q
    order = np.argsort(-sims)[:top_k]
    ranked = [{"id": candidates[i]["id"], "score": round(float(sims[i]), 4)} for i in order]
    stage = "embed"

    if use_rerank and len(ranked) > 1:
        try:
            shortlist = [candidates[i] for i in order]
            rr = rerank(query, shortlist, text_key=text_key)
            emb = {r["id"]: r["score"] for r in ranked}
            ranked = [{"id": r["id"], "score": emb[r["id"]],
                       "rerank_score": round(r["rerank_score"], 4)} for r in rr]
            stage = "embed+rerank"
        except Exception:                                        # noqa: BLE001
            pass        # reranker unavailable: the embedding order still stands

    best = ranked[0]
    if best["score"] < threshold:
        status = "no_match"
    elif len(ranked) > 1 and best["score"] - ranked[1]["score"] < margin:
        status = "ambiguous"
    else:
        status = "matched"
    return {"status": status, "id": best["id"] if status == "matched" else None,
            "confidence": best["score"], "candidates": ranked, "stage": stage}


# ------------------------------------------------------------------- extract
def extract_entities(text: str, labels: list[str], min_score: float = 0.4,
                     model: str | None = None) -> list[dict]:
    """Zero-shot entity extraction (GLiNER). Pair with agent.normalize to turn
    the returned spans into typed values."""
    model = model or NER_MODEL
    from sie_sdk.types import Item
    res = _call(model, lambda: get_client().extract(model, Item(text=text), labels=labels))
    if isinstance(res, list):
        res = res[0] if res else {}
    return [e for e in res.get("entities", []) if e.get("score", 0) >= min_score]


# ----------------------------------------------------------------------- pii
PII_RISK = {
    "phone number": "contains_phone",
    "email address": "contains_upi_id",   # UPI handles look like dev@okaxis
    "credit card number": "mentions_credential",
    "bank account number": "mentions_credential",
}


def find_pii(text: str, min_score: float = 0.5, model: str | None = None) -> list[dict]:
    """PII spans in a draft, via SIE. Half of the model layer in agent/guard.py.

    Measured: phone numbers at 0.99, UPI handles tagged as email at 1.0. It does
    NOT tag money; the guard uses GLiNER (extract_entities) for that.
    """
    model = model or PII_MODEL
    from sie_sdk.types import Item
    res = _call(model, lambda: get_client().extract(model, Item(text=text)))
    if isinstance(res, list):
        res = res[0] if res else {}
    return [e for e in res.get("entities", []) if e.get("score", 0) >= min_score]


# ------------------------------------------------------- speech / image text
# All three go through `extract`. Verified against real files:
#   whisper   OGG/Opus voice note (WhatsApp's own format) and WAV -> data.text
#   OCR       PNG payment screenshot -> entities[label=markdown].text
#   docling   text PDF -> data.text; scanned PDF needs options={"ocr": True}

def _first(res):
    if isinstance(res, list):
        return res[0] if res else {}
    return res or {}


def transcribe(path: str | pathlib.Path, model: str | None = None) -> dict:
    """Voice note -> {text, duration_ms}. Accepts WhatsApp's OGG/Opus as-is,
    so no ffmpeg step is needed."""
    model = model or ASR_MODEL
    from sie_sdk.types import Item
    p = pathlib.Path(path)
    res = _first(_call(model, lambda: get_client().extract(model, Item(audio=p))))
    data = res.get("data") or {}
    return {"text": (data.get("text") or "").strip(), "duration_ms": data.get("duration_ms")}


def ocr(path: str | pathlib.Path, model: str | None = None) -> str:
    """Image (payment screenshot, photo of a bill) -> text. The model returns
    markdown, sometimes with HTML tables; agent/ingest.py flattens that."""
    model = model or OCR_MODEL
    from sie_sdk.types import Item
    p = pathlib.Path(path)
    res = _first(_call(model, lambda: get_client().extract(model, Item(images=[p]))))
    parts = [e.get("text", "") for e in res.get("entities") or []
             if e.get("label") in ("markdown", "text")]
    return "\n".join(x for x in parts if x).strip()


def read_document(path: str | pathlib.Path, model: str | None = None) -> str:
    """PDF -> text, in one call with OCR on. Measured: a text PDF comes back
    identical with or without OCR at the same 40 credits, while a scanned PDF
    returns nothing without it. A text-first-then-OCR fallback would only
    double the cost of scanned PDFs."""
    model = model or DOC_MODEL
    from sie_sdk.types import Item
    p = pathlib.Path(path)
    res = _first(_call(model, lambda: get_client().extract(
        model, Item(document=p), options={"ocr": True})))
    return ((res.get("data") or {}).get("text") or "").strip()


# ----------------------------------------------------------------------- llm
def chat(messages: list[dict], tools: list[dict] | None = None, *,
         model: str | None = None, max_tokens: int = 512,
         temperature: float = 0.0) -> dict:
    """The reasoning engine, served by SIE.

    Returns the raw assistant message, including any `tool_calls`. The agent
    loop in agent/loop.py drives this; the loop, not the model, is what decides
    whether a tool call is permitted (see agent/tools.py).

    temperature defaults to 0 because this sits in an approval path and the same
    message should route the same way twice.
    """
    model = model or LLM_MODEL
    res = _call(model, lambda: get_client().chat_completions(
        model=model, messages=messages, max_tokens=max_tokens,
        temperature=temperature,
        **({"tools": tools, "tool_choice": "auto"} if tools else {})))
    choice = (res.get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    return {"content": msg.get("content") or "", "tool_calls": msg.get("tool_calls") or [],
            "finish_reason": choice.get("finish_reason"), "model": model}


def llm_available() -> bool:
    """Whether the generative path can be used. The agent works without it."""
    try:
        chat([{"role": "user", "content": "ok"}], max_tokens=4)
        return True
    except Exception:                                            # noqa: BLE001
        return False
