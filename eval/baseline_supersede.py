#!/usr/bin/env python3
"""Supersede-Bench (RFC) plain-RAG baseline: does retrieval return the stale version?

Arms (all over the full 9,852-doc corpus, text = title + abstract only;
year/status/lineage fields are NOT in the indexed text):
  bm25            rank_bm25 BM25Okapi (k1=1.5, b=0.75), regex [a-z0-9]+ tokens
  dense           all-MiniLM-L6-v2 via fastembed ONNX (Qdrant/all-MiniLM-L6-v2-onnx),
                  cosine similarity. ONNX runtime instead of sentence-transformers/torch
                  because torch does not fit this machine's RAM/tmp; same model weights.
  hybrid_rrf      Reciprocal Rank Fusion (k=60) over the top-100 of bm25 and dense
  bm25_recency    date-visible strong baseline: bm25 top-10 re-sorted newest-year-first
                  (ties keep bm25 rank)
  hybrid_recency  same recency re-rank applied to hybrid_rrf top-10

Primary query set: queries/test.jsonl title queries (old_title + new_title).
Secondary set (for direct comparison with the author's published numbers,
which are on change-aware questions, NOT title queries): questions/test.jsonl.

Metric per query: top-1 doc in `stale` / `current` / neither ("other"),
plus current@5 (any current doc in top 5). No LLM anywhere. Deterministic:
score ties break toward the lower corpus index.

Pinned versions (see eval/requirements-eval.txt):
  python 3.12, rank-bm25==0.2.2, fastembed==0.9.1, onnxruntime==1.32.0,
  tokenizers==0.23.3, numpy==2.5.5

Usage:
  python eval/baseline_supersede.py [--data-dir data/supersede-rfc]
      [--out eval/results-baseline-supersede.json] [--skip-dense]
"""
import argparse
import json
import os
import re
import time
from pathlib import Path

import numpy as np
from rank_bm25 import BM25Okapi

TOKEN_RE = re.compile(r"[a-z0-9]+")
RRF_K = 60
FUSION_DEPTH = 100
RECENCY_DEPTH = 10


def tokenize(text: str) -> list[str]:
    return TOKEN_RE.findall(text.lower())


def load_jsonl(path: Path) -> list[dict]:
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def top_n(scores: np.ndarray, n: int) -> list[int]:
    """Indices of the n highest scores; ties -> lower corpus index first."""
    order = np.lexsort((np.arange(len(scores)), -scores))
    return order[:n].tolist()


def metrics(rankings: list[list[int]], queries: list[dict], doc_ids: list[str]) -> dict:
    n = len(queries)
    stale_first = current_first = other_first = current_at_5 = 0
    for ranking, q in zip(rankings, queries):
        top1 = doc_ids[ranking[0]]
        if top1 in q["stale"]:
            stale_first += 1
        elif top1 in q["current"]:
            current_first += 1
        else:
            other_first += 1
        if any(doc_ids[i] in q["current"] for i in ranking[:5]):
            current_at_5 += 1
    pct = lambda c: round(100.0 * c / n, 2) if n else None
    return {
        "n": n,
        "stale_first_count": stale_first,
        "stale_first_pct": pct(stale_first),
        "current_first_count": current_first,
        "current_first_pct": pct(current_first),
        "other_first_count": other_first,
        "other_first_pct": pct(other_first),
        "current_at_5_count": current_at_5,
        "current_at_5_pct": pct(current_at_5),
    }


def recency_rerank(rankings: list[list[int]], years: list[int]) -> list[list[int]]:
    """Newest-year-first within the top-RECENCY_DEPTH; ties keep original rank."""
    out = []
    for ranking in rankings:
        head = ranking[:RECENCY_DEPTH]
        head = sorted(range(len(head)), key=lambda r: (-years[head[r]], r))
        out.append([ranking[r] for r in head] + ranking[RECENCY_DEPTH:])
    return out


def rrf_fuse(a: list[list[int]], b: list[list[int]]) -> list[list[int]]:
    out = []
    for ra, rb in zip(a, b):
        scores: dict[int, float] = {}
        for rank, idx in enumerate(ra[:FUSION_DEPTH]):
            scores[idx] = scores.get(idx, 0.0) + 1.0 / (RRF_K + rank + 1)
        for rank, idx in enumerate(rb[:FUSION_DEPTH]):
            scores[idx] = scores.get(idx, 0.0) + 1.0 / (RRF_K + rank + 1)
        out.append(sorted(scores, key=lambda i: (-scores[i], i)))
    return out


def sanitize_no_proxy() -> None:
    # httpx (used by huggingface_hub/fastembed) rejects bracketed IPv6 entries
    # like [::1] in NO_PROXY with InvalidURL; drop those entries only.
    for key in ("NO_PROXY", "no_proxy"):
        if key in os.environ:
            os.environ[key] = ",".join(
                p for p in os.environ[key].split(",") if "[" not in p
            )


_DENSE_CACHE = {}


def dense_rankings(corpus_texts, query_texts, cache_dir):
    sanitize_no_proxy()
    from fastembed import TextEmbedding

    if "model" not in _DENSE_CACHE:
        model = TextEmbedding(
            model_name="sentence-transformers/all-MiniLM-L6-v2",
            cache_dir=cache_dir,
            threads=2,
        )
        doc_emb = np.asarray(
            list(model.embed(corpus_texts, batch_size=64)), dtype=np.float32
        )
        doc_emb /= np.linalg.norm(doc_emb, axis=1, keepdims=True) + 1e-12
        _DENSE_CACHE["model"] = model
        _DENSE_CACHE["doc_emb"] = doc_emb
    model = _DENSE_CACHE["model"]
    doc_emb = _DENSE_CACHE["doc_emb"]
    rankings = []
    q_emb = np.asarray(
        list(model.embed(query_texts, batch_size=64)), dtype=np.float32
    )
    q_emb /= np.linalg.norm(q_emb, axis=1, keepdims=True) + 1e-12
    for i in range(len(query_texts)):
        rankings.append(top_n(doc_emb @ q_emb[i], FUSION_DEPTH))
    return rankings


def run_query_set(name, queries, corpus_texts, doc_ids, years, bm25, args):
    timings = {}
    t0 = time.time()
    bm25_rankings = [
        top_n(np.asarray(bm25.get_scores(tokenize(q["text"]))), FUSION_DEPTH)
        for q in queries
    ]
    timings["bm25_s"] = round(time.time() - t0, 2)

    arms = {"bm25": bm25_rankings}
    if not args.skip_dense:
        t0 = time.time()
        dense = dense_rankings(corpus_texts, [q["text"] for q in queries], args.cache_dir)
        timings["dense_s"] = round(time.time() - t0, 2)
        arms["dense"] = dense
        arms["hybrid_rrf"] = rrf_fuse(bm25_rankings, dense)
        arms["hybrid_recency"] = recency_rerank(arms["hybrid_rrf"], years)
    arms["bm25_recency"] = recency_rerank(bm25_rankings, years)

    result = {"query_set": name, "n": len(queries), "timings_s": timings, "arms": {}}
    for arm, rankings in arms.items():
        entry = {"overall": metrics(rankings, queries, doc_ids)}
        variants = sorted({q["variant"] for q in queries})
        if len(variants) > 1:
            entry["by_variant"] = {}
            for v in variants:
                idx = [i for i, q in enumerate(queries) if q["variant"] == v]
                entry["by_variant"][v] = metrics(
                    [rankings[i] for i in idx], [queries[i] for i in idx], doc_ids
                )
        result["arms"][arm] = entry
        m = entry["overall"]
        print(
            f"[{name}] {arm:15s} n={m['n']} stale@1={m['stale_first_pct']}% "
            f"({m['stale_first_count']}) current@1={m['current_first_pct']}% "
            f"({m['current_first_count']}) other@1={m['other_first_pct']}% "
            f"({m['other_first_count']}) current@5={m['current_at_5_pct']}% "
            f"({m['current_at_5_count']})"
        )
    return result


def main():
    ap = argparse.ArgumentParser()
    root = Path(__file__).resolve().parent.parent
    ap.add_argument("--data-dir", default=str(root / "data" / "supersede-rfc"))
    ap.add_argument("--out", default=str(root / "eval" / "results-baseline-supersede.json"))
    ap.add_argument("--skip-dense", action="store_true")
    ap.add_argument(
        "--cache-dir",
        default=os.environ.get(
            "FASTEMBED_CACHE", str(Path.home() / ".cache" / "fastembed")
        ),
    )
    args = ap.parse_args()
    data = Path(args.data_dir)
    t_start = time.time()

    corpus = load_jsonl(data / "corpus" / "corpus.jsonl")
    doc_ids = [d["doc_id"] for d in corpus]
    years = [d["year"] for d in corpus]
    corpus_texts = [
        d["title"] + (". " + d["abstract"] if d["abstract"] else "") for d in corpus
    ]

    t0 = time.time()
    bm25 = BM25Okapi([tokenize(t) for t in corpus_texts])
    bm25_build_s = round(time.time() - t0, 2)

    title_queries = load_jsonl(data / "queries" / "test.jsonl")
    questions = load_jsonl(data / "questions" / "test.jsonl")

    results = {
        "dataset": "hatoum/supersede-rfc",
        "dataset_revision": "14672b69b16f0a166d4f754572fe816004e5f159",
        "corpus_docs": len(corpus),
        "corpus_text": "title + abstract only (no year/status/lineage in indexed text)",
        "config": {
            "bm25": "rank_bm25 BM25Okapi k1=1.5 b=0.75, tokens=[a-z0-9]+ lowercase",
            "dense": "all-MiniLM-L6-v2 via fastembed ONNX (Qdrant/all-MiniLM-L6-v2-onnx), cosine",
            "hybrid_rrf": f"RRF k={RRF_K} over top-{FUSION_DEPTH} of bm25 and dense",
            "recency": f"top-{RECENCY_DEPTH} re-sorted newest-year-first, ties keep original rank",
            "tie_break": "lower corpus index first",
        },
        "bm25_index_build_s": bm25_build_s,
        "query_sets": {},
    }
    results["query_sets"]["title_queries_test"] = run_query_set(
        "title_queries_test", title_queries, corpus_texts, doc_ids, years, bm25, args
    )
    results["query_sets"]["change_aware_questions_test"] = run_query_set(
        "change_aware_questions_test", questions, corpus_texts, doc_ids, years, bm25, args
    )
    results["author_published_for_comparison"] = {
        "source": "Carl Hatoum, 'Your RAG Is Citing the Obsolete Version', "
        "carlhatoum.github.io, published 2026-11-07, updated 2026-11-09",
        "query_set": "change-aware questions (NOT title queries; denominator not stated "
        "on the page for the 65% figure; dataset ships 69 questions total, 49 test)",
        "hybrid_obsolete_first_pct": 65,
        "bm25_obsolete_first_pct": 57,
        "dense_obsolete_first_pct": 55,
        "note": "Single-author, not peer-reviewed. Do not conflate with title-query numbers.",
    }
    results["total_runtime_s"] = round(time.time() - t_start, 2)

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {out} in {results['total_runtime_s']}s")


if __name__ == "__main__":
    main()
