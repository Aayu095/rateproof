#!/usr/bin/env python3
"""Graph arm + blended strong baseline, both datasets.

Supersede-Bench (test split, title queries n=1,511 + questions n=49):
  bm25            plain BM25 top-100 (recomputed; matches baseline script)
  blended         BM25 score (max-normalised) + alpha * recency(year),
                  alpha chosen on the DEV title queries, never on test
  graph_promotion BM25 ranking re-ordered by querying the supersede
                  graph in SelfGraph: when a hit has a REPLACED_BY
                  relation, its current version is promoted just above it
                  (stale doc stays below, marked replaced). Lineage edges
                  are benchmark-provided (oracle lineage, as in the
                  benchmark author's own promotion arm) and ingested into
                  SelfGraph; promotion reads relations back out of the
                  store, never from a Python-side copy.

GST (gold questions n=140 incl. 3 depends):
  blended         BM25 over notification+poisoned docs, score blended with
                  document-date recency at the same alpha
  graph           RateProof graph answer via retrieve(as_of=invoice_date)

Retrieval arms only (no LLM answering): cost per question is 0 for these
arms; the same-LLM answering comparison lives in eval/llm_eval.py. The
GST graph itself is built by LLM extraction over notification text. Caveats: Supersede-Bench is single-author,
not peer-reviewed, title/abstract only; GST gold set is held-out questions
from the notification chain, not an official benchmark split.
"""

import contextlib
import csv
import io
import json
import re
import sys
import time
from datetime import date
from pathlib import Path

import numpy as np
from rank_bm25 import BM25Okapi

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

TOKEN_RE = re.compile(r"[a-z0-9]+")
ALPHAS = [round(0.1 * i, 1) for i in range(11)]


def tokenize(text: str) -> list[str]:
    return TOKEN_RE.findall(text.lower())


def load_jsonl(path: Path) -> list[dict]:
    return [json.loads(l) for l in path.read_text().splitlines() if l.strip()]


def top_n(scores: np.ndarray, n: int) -> list[int]:
    order = np.lexsort((np.arange(len(scores)), -scores))
    return order[:n].tolist()


def retrieval_metrics(rankings, queries, doc_ids) -> dict:
    n = len(queries)
    stale = current = other = at5 = 0
    for ranking, q in zip(rankings, queries):
        top1 = doc_ids[ranking[0]]
        if top1 in q["stale"]:
            stale += 1
        elif top1 in q["current"]:
            current += 1
        else:
            other += 1
        if any(doc_ids[i] in q["current"] for i in ranking[:5]):
            at5 += 1
    pct = lambda c: round(100.0 * c / n, 2) if n else None
    return {
        "n": n,
        "stale_first_count": stale, "stale_first_pct": pct(stale),
        "current_first_count": current, "current_first_pct": pct(current),
        "other_first_count": other, "other_first_pct": pct(other),
        "current_at_5_count": at5, "current_at_5_pct": pct(at5),
    }


def score_rows(bm25, queries):
    return [np.asarray(bm25.get_scores(tokenize(q["text"])), dtype=float)
            for q in queries]


def blended_rankings(rows, years_norm, alpha):
    rankings = []
    for scores in rows:
        cand = top_n(scores, 100)
        peak = scores[cand[0]] if cand and scores[cand[0]] > 0 else 1.0
        blended = sorted(
            cand,
            key=lambda i: (-(scores[i] / peak + alpha * years_norm[i]), i),
        )
        rankings.append(blended)
    return rankings


def supersede_arms() -> dict:
    data = ROOT / "data/supersede-rfc"
    corpus = load_jsonl(data / "corpus/corpus.jsonl")
    doc_ids = [d["doc_id"] for d in corpus]
    id_to_idx = {d: i for i, d in enumerate(doc_ids)}
    years = np.array([d["year"] for d in corpus], dtype=float)
    years_norm = (years - years.min()) / max(years.max() - years.min(), 1)
    texts = [d["title"] + (". " + d["abstract"] if d["abstract"] else "")
             for d in corpus]
    bm25 = BM25Okapi([tokenize(t) for t in texts])

    dev_queries = load_jsonl(data / "queries/dev.jsonl")
    test_queries = load_jsonl(data / "queries/test.jsonl")
    test_questions = load_jsonl(data / "questions/test.jsonl")

    # Alpha chosen on dev only: maximise current_first (tie: fewer stale, smaller alpha).
    dev_rows = score_rows(bm25, dev_queries)
    sweep = {}
    for alpha in ALPHAS:
        m = retrieval_metrics(
            blended_rankings(dev_rows, years_norm, alpha),
            dev_queries, doc_ids)
        sweep[str(alpha)] = m
    alpha = max(ALPHAS, key=lambda a: (
        sweep[str(a)]["current_first_count"],
        -sweep[str(a)]["stale_first_count"], -a))
    print(f"blended alpha chosen on dev (n={len(dev_queries)}): {alpha}")

    # Graph arm: ingest test lineage into SelfGraph as REPLACED_BY relations.
    from selfgraph import KuzuStore, SyncSelfGraph

    lineage = load_jsonl(data / "lineage/test.jsonl")
    schema = {
        "entities": [{"name": "Document"}],
        "relations": [{
            "type": "REPLACED_BY",
            "from": {"types": ["Document"], "max_count": 1},
            "to": {"types": ["Document"]},
        }],
    }
    t0 = time.time()
    with contextlib.redirect_stderr(io.StringIO()):
        graph = SyncSelfGraph(store=KuzuStore(":memory:"), schema=schema,
                              schema_mode="strict", contradiction="supersede")
        created = set()
        for edge in lineage:
            for doc_id in (edge["old"], edge["new"]):
                if doc_id not in created:
                    created.add(doc_id)
                    graph.entities.create(doc_id, "Document")
        for i, edge in enumerate(lineage):
            year = int(years[id_to_idx[edge["new"]]])
            graph.relations.create(
                f"document:{edge['old'].lower()}", "REPLACED_BY",
                f"document:{edge['new'].lower()}",
                event_time=f"{year}-01-01T00:{i // 60 % 60:02d}:{i % 60:02d}Z",
            )
        # Promotion reads REPLACED_BY relations back out of SelfGraph.
        # The lineage edges themselves are benchmark-provided (oracle
        # lineage); what is measured is graph-ordered retrieval.
        facts = graph.export_facts()
        graph.close()
    replaced_by = {}
    for rel in facts["relations"]:
        if rel["type"] == "REPLACED_BY":
            replaced_by[rel["from_entity"].removeprefix("document:").upper()] = \
                rel["to_entity"].removeprefix("document:").upper()
    graph_build_s = round(time.time() - t0, 2)

    def current_of(doc_id: str) -> str:
        seen = set()
        while doc_id in replaced_by and doc_id not in seen:
            seen.add(doc_id)
            doc_id = replaced_by[doc_id]
        return doc_id

    def promote(rankings):
        out = []
        for ranking in rankings:
            promoted: list[int] = []
            present = set()
            for idx in ranking:
                cur = current_of(doc_ids[idx])
                if cur != doc_ids[idx] and cur in id_to_idx:
                    cur_idx = id_to_idx[cur]
                    if cur_idx not in present:
                        promoted.append(cur_idx)
                        present.add(cur_idx)
                if idx not in present:
                    promoted.append(idx)
                    present.add(idx)
            out.append(promoted)
        return out

    results = {"alpha": alpha, "alpha_sweep_dev": sweep,
               "graph_build_s": graph_build_s,
               "lineage_edges_ingested": len(lineage),
               "lineage_source": "benchmark-provided edges (oracle lineage), "
               "queried back from SelfGraph export_facts"}
    for name, queries in (("title_queries_test", test_queries),
                          ("change_aware_questions_test", test_questions)):
        t0 = time.time()
        rows = score_rows(bm25, queries)
        bm25_rankings = [top_n(s, 100) for s in rows]
        bm25_latency = (time.time() - t0) / len(queries)
        t0 = time.time()
        blended = blended_rankings(rows, years_norm, alpha)
        blended_latency = bm25_latency + (time.time() - t0) / len(queries)
        t0 = time.time()
        graph_rankings = promote(bm25_rankings)
        graph_latency = (time.time() - t0) / len(queries) + bm25_latency
        arms = {}
        for arm, rankings, latency in (
            ("bm25", bm25_rankings, bm25_latency),
            ("blended_relevance_recency", blended, blended_latency),
            ("graph_promotion", graph_rankings, graph_latency),
        ):
            m = retrieval_metrics(rankings, queries, doc_ids)
            m["latency_s_per_question"] = round(latency, 4)
            m["cost_per_question"] = 0
            arms[arm] = m
            print(f"[supersede {name}] {arm:28s} n={m['n']} "
                  f"stale@1={m['stale_first_pct']}% ({m['stale_first_count']}) "
                  f"current@1={m['current_first_pct']}% ({m['current_first_count']}) "
                  f"other@1={m['other_first_pct']}% current@5={m['current_at_5_pct']}%")
        results[name] = arms
    return results


def gst_eval(alpha: float) -> dict:
    sys.path.insert(0, str(ROOT / "eval"))
    from baseline_gst import BM25 as GSTBM25
    from rateproof import build_graph, parse_notification_passage

    docs = load_jsonl(ROOT / "data/notification_docs.jsonl") + \
        load_jsonl(ROOT / "data/poisoned_docs.jsonl")
    questions = list(csv.DictReader((ROOT / "data/gst_questions.csv").open()))
    slice_rows = list(csv.DictReader((ROOT / "data/gst_slice.csv").open()))

    # Blended baseline on GST docs.
    bm25 = GSTBM25([d["text"] for d in docs])
    epoch = date(2024, 1, 1)
    span = max((date(2025, 9, 22) - epoch).days, 1)

    def doc_recency(d):
        return min(max((date.fromisoformat(d["date"]) - epoch).days / span, 0), 1)

    def blended_top1(query: str) -> int:
        q = tokenize(query)
        scores = []
        for i, tf in enumerate(bm25.tf):
            dl = len(bm25.docs[i]) or 1
            score = 0.0
            for t in q:
                f = tf.get(t, 0)
                if f:
                    score += bm25.idf.get(t, 0.0) * f * (bm25.k1 + 1) / (
                        f + bm25.k1 * (1 - bm25.b + bm25.b * dl / bm25.avgdl))
            scores.append(score)
        peak = max(scores) or 1.0
        return max(range(len(docs)),
                   key=lambda i: (scores[i] / peak + alpha * doc_recency(docs[i]), -i))

    results = {}
    for arm in ("blended_relevance_recency",):
        t0 = time.time()
        correct = stale = wrong = depends = n = 0
        for q in questions:
            if q["change_type"] == "depends":
                depends += 1
                continue
            n += 1
            top = docs[blended_top1(q["question"])]
            if float(top["stated_rate"]) == float(q["gold_rate"]):
                correct += 1
            elif top["source_type"] != "notification":
                stale += 1
            else:
                wrong += 1
        latency = (time.time() - t0) / max(n, 1)
        results[arm] = {
            "n": n, "correct": correct, "accuracy": round(correct / n, 4),
            "stale_doc_answers": stale, "stale_rate": round(stale / n, 4),
            "wrong_other": wrong, "depends_skipped": depends,
            "latency_s_per_question": round(latency, 4), "cost_per_question": 0,
        }
        print(f"[gst] {arm}: accuracy {correct}/{n} = {correct/n:.1%}, "
              f"stale {stale}/{n} = {stale/n:.1%}, wrong-other {wrong}")

    # Graph arm.
    t0 = time.time()
    rp = build_graph(ROOT)
    build_s = round(time.time() - t0, 2)
    t0 = time.time()
    correct = stale = wrong = depends_correct = 0
    for q in questions:
        ans = rp.answer(q["item"], q["invoice_date"])
        if q["change_type"] == "depends":
            if ans.get("depends") and ans["rate"] == q["gold_rate"]:
                depends_correct += 1
                correct += 1
            else:
                wrong += 1
            continue
        gold = float(q["gold_rate"])
        if ans.get("answered") and ans["rate"] == gold:
            correct += 1
        elif ans.get("answered"):
            stale += 1  # answered with the other period's rate
        else:
            wrong += 1
    latency = (time.time() - t0) / len(questions)
    n = len(questions)
    results["graph"] = {
        "n": n, "correct": correct, "accuracy": round(correct / n, 4),
        "stale_answers": stale, "stale_rate": round(stale / n, 4),
        "wrong_other": wrong, "depends_correct": depends_correct,
        "depends_n": 3,
        "latency_s_per_question": round(latency, 4), "cost_per_question": 0,
        "graph_build_s": build_s,
    }
    print(f"[gst] graph: accuracy {correct}/{n} = {correct/n:.1%}, "
          f"stale {stale}/{n}, depends {depends_correct}/3, build {build_s}s")

    # Extraction precision/recall: LLM-extracted HAS_RATE vs gold table.
    # (Full both-phase measurement + parser audit: eval/llm_eval.py.)
    predicted = correct_pred = 0
    for row in slice_rows:
        ans = rp.answer(row["item"], "2025-10-01")
        if not ans.get("answered"):
            continue
        predicted += 1
        if row["change_type"] == "depends":
            correct_pred += bool(ans.get("depends"))
        else:
            correct_pred += (not ans.get("depends")
                             and ans["rate"] == float(row["new_rate_total_pct"]))
    gold_n = len(slice_rows)
    results["extraction"] = {
        "llm_extraction_new_phase": {
            "predicted_new_rate_relations": predicted,
            "gold_new_rate_relations": gold_n,
            "correct": correct_pred,
            "precision": round(correct_pred / predicted, 4) if predicted else None,
            "recall": round(correct_pred / gold_n, 4),
        },
        "ingestion": rp.stats,
        "note": "ingestion is SelfGraph insert.text with LLM extraction "
                "over notification passages; deterministic parser is an "
                "audit comparison in eval/llm_eval.py only",
    }
    print(f"[gst] LLM extraction new-phase P="
          f"{results['extraction']['llm_extraction_new_phase']['precision']} "
          f"R={results['extraction']['llm_extraction_new_phase']['recall']}")
    rp.close()
    return results


def _is_float(v) -> bool:
    try:
        float(v)
        return True
    except (TypeError, ValueError):
        return False


def main() -> int:
    results = {"supersede": supersede_arms()}
    results["gst"] = gst_eval(results["supersede"]["alpha"])
    results["caveats"] = [
        "Supersede-Bench: single-author, not peer-reviewed, title/abstract only",
        "GST gold questions are held out from the notification chain, "
        "not an official benchmark split",
        "Retrieval arms: no LLM answering, cost per question 0; "
        "same-LLM answering arms in eval/results-llm.json",
        "Graph backend is embedded Kuzu behind the SelfGraph API; "
        "HydraDB backend status in docs/backend-notes.md",
    ]
    out = ROOT / "eval/results-graph.json"
    out.write_text(json.dumps(results, indent=2) + "\n")
    print(f"wrote {out.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
