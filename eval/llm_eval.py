#!/usr/bin/env python3
"""Same-LLM answering eval: vector RAG vs supersede graph.

The brief's bar: beat vector RAG on the same text with the same LLM, and
report accuracy, cost and latency per question. Both arms use
gemini-2.5-flash at temperature 0 (src/llm_client.py); every response is
cached in eval/llm_cache.json so reruns are deterministic and free.

GST gold questions (n=140 incl. 3 depends):
  rag_llm    BM25 top-5 passages (notification + stale blog/price-list
             corpus, same text the graph was built from) -> LLM answer
  graph_llm  SelfGraph retrieve(as_of=invoice_date) path + source
             passages -> same LLM answer

Supersede-Bench change-aware questions (test split, n=49):
  rag_llm    BM25 top-5 RFC title/abstract passages -> LLM answer
  graph_llm  same top-5 re-ordered by the REPLACED_BY lineage graph
             (current version promoted, retired version marked replaced)
             -> same LLM answer
  Scoring: token-overlap F1 of the answer against answer_current vs
  answer_stale; correct = closer to current, stale = closer to stale.
  (Deterministic, no LLM judge. Caveat: single-author benchmark,
  title/abstract only, questions LLM-written.)

Extraction precision/recall: LLM-extracted HAS_RATE relations in the
graph (old phase as_of 2025-09-10, new phase as_of 2025-10-01) against
the gold rate table (178 items x 2 phases). The deterministic parser is
reported alongside as an audit comparison only; it is not ingestion.
"""

import csv
import json
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "eval"))

from baseline_gst import BM25 as GSTBM25, load_jsonl  # noqa: E402
from llm_client import GeminiClient, MODEL, PRICE_SOURCE  # noqa: E402
from rateproof import build_graph, parse_notification_passage, parse_rate  # noqa: E402

GST_SYSTEM = ("You answer GST rate questions using only the context "
              "provided. Reply with JSON only: "
              '{"rate": <number or "depends">, "notification": '
              '"<notification that proves it>"}')
RFC_SYSTEM = ("You answer questions about IETF standards using only the "
              "context provided. Reply with JSON only: "
              '{"answer": "<short answer>"}')


def parse_json(text: str) -> dict:
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", text, re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except json.JSONDecodeError:
                pass
    return {}


def arm_stats(rows: list[dict]) -> dict:
    n = len(rows)
    return {
        "n": n,
        "correct": sum(r["correct"] for r in rows),
        "accuracy": round(sum(r["correct"] for r in rows) / n, 4) if n else None,
        "stale_answers": sum(r["stale"] for r in rows),
        "stale_rate": round(sum(r["stale"] for r in rows) / n, 4) if n else None,
        "avg_latency_s_per_question": round(
            sum(r["latency_s"] for r in rows) / n, 3) if n else None,
        "avg_cost_usd_per_question": round(
            sum(r["cost_usd"] for r in rows) / n, 6) if n else None,
        "total_input_tokens": sum(r["usage"]["input_tokens"] for r in rows),
        "total_output_tokens": sum(r["usage"]["output_tokens"] for r in rows),
    }


def gst_rag_arm(llm: GeminiClient, questions: list[dict]) -> dict:
    docs = load_jsonl(ROOT / "data/notification_docs.jsonl") + \
        load_jsonl(ROOT / "data/poisoned_docs.jsonl")
    bm25 = GSTBM25([d["text"] for d in docs])

    def top_k(query: str, k: int = 5) -> list[int]:
        # score every doc with the baseline BM25 implementation
        import math
        from baseline_gst import tokens
        q = tokens(query)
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
        return sorted(range(len(docs)), key=lambda i: -scores[i])[:k]

    def ask(q: dict) -> dict:
        passages = "\n\n".join(docs[i]["text"] for i in top_k(q["question"]))
        user = (f"Invoice date: {q['invoice_date']}\n"
                f"Question: {q['question']}\n\nContext:\n{passages}")
        t0 = time.time()
        out = llm.generate_text(GST_SYSTEM, user)
        latency = out["latency_s"] if out["cached"] else time.time() - t0
        raw_rate = parse_json(out["text"]).get("rate")
        rate = parse_rate(raw_rate)
        if q["change_type"] == "depends":
            correct = str(raw_rate).lower() == "depends"
            stale = False
        else:
            gold = float(q["gold_rate"])
            correct = rate is not None and rate == gold
            stale = rate is not None and rate != gold
        return {"correct": correct, "stale": stale, "latency_s": latency,
                "cost_usd": out["cost_usd"], "usage": out["usage"]}

    with ThreadPoolExecutor(max_workers=3) as pool:
        rows = list(pool.map(ask, questions))
    return arm_stats(rows)


def gst_graph_arm(rp, questions: list[dict]) -> dict:
    rows = []
    for q in questions:
        t0 = time.time()
        ans = rp.answer_llm(q["item"], q["invoice_date"])
        latency = ans["latency_s"] if ans["cached"] else time.time() - t0
        raw_rate = ans["rate"]
        rate = parse_rate(raw_rate)
        if q["change_type"] == "depends":
            correct = str(raw_rate).lower() == "depends"
            stale = False
        else:
            gold = float(q["gold_rate"])
            correct = rate is not None and rate == gold
            stale = rate is not None and rate != gold
        rows.append({"correct": correct, "stale": stale,
                     "latency_s": latency, "cost_usd": ans["cost_usd"],
                     "usage": ans["usage"]})
    return arm_stats(rows)


def extraction_pr(rp, slice_rows: list[dict]) -> dict:
    """LLM-extracted HAS_RATE vs gold, both phases."""
    predicted = correct = 0
    per_phase = {}
    for phase, as_of, gold_key in (
            ("old", "2025-09-10", "old_rate_total_pct"),
            ("new", "2025-10-01", "new_rate_total_pct")):
        p = c = 0
        for row in slice_rows:
            ans = rp.answer(row["item"], as_of)
            if not ans.get("answered"):
                continue
            p += 1
            gold = row[gold_key]
            if row["change_type"] == "depends":
                ok = ans.get("depends", False)
            else:
                ok = (not ans.get("depends")
                      and isinstance(ans["rate"], float)
                      and ans["rate"] == float(gold))
            c += ok
        per_phase[phase] = {
            "predicted": p, "gold": len(slice_rows), "correct": c,
            "precision": round(c / p, 4) if p else None,
            "recall": round(c / len(slice_rows), 4),
        }
        predicted += p
        correct += c
    gold_n = 2 * len(slice_rows)
    return {
        "llm_extraction": {
            "per_phase": per_phase,
            "predicted": predicted, "gold": gold_n, "correct": correct,
            "precision": round(correct / predicted, 4) if predicted else None,
            "recall": round(correct / gold_n, 4),
            "ingestion_stats": rp.stats,
        }
    }


def parser_audit(slice_rows: list[dict]) -> dict:
    docs = load_jsonl(ROOT / "data/notification_docs.jsonl")
    gold_new = {r["item"]: r["new_rate_total_pct"] for r in slice_rows}
    for r in slice_rows:
        gold_new.setdefault(
            re.sub(r"\(heading [^)]+\)", "", r["item"]).strip(),
            r["new_rate_total_pct"])
    predicted = correct = 0
    for doc in docs:
        p = parse_notification_passage(doc["text"])
        if p is None:
            continue
        predicted += 1
        gold = gold_new.get(p["item"])
        if gold is not None and str(p["new_rate"]) == str(gold):
            correct += 1
        elif gold is not None:
            try:
                correct += float(gold) == float(p["new_rate"])
            except (TypeError, ValueError):
                pass
    return {
        "deterministic_parser_audit_only": {
            "predicted_new_rate": predicted,
            "gold_new_rate": len(slice_rows),
            "correct": correct,
            "precision": round(correct / predicted, 4) if predicted else None,
            "recall": round(correct / len(slice_rows), 4),
            "note": "audit comparison only; ingestion is LLM extraction "
                    "over notification text via SelfGraph insert.text",
        }
    }


def _f1(answer: str, reference: str) -> float:
    a = set(re.findall(r"[a-z0-9]+", answer.lower()))
    b = set(re.findall(r"[a-z0-9]+", reference.lower()))
    if not a or not b:
        return 0.0
    overlap = len(a & b)
    if not overlap:
        return 0.0
    precision = overlap / len(a)
    recall = overlap / len(b)
    return 2 * precision * recall / (precision + recall)


def supersede_llm_arms(llm: GeminiClient) -> dict:
    import numpy as np
    from rank_bm25 import BM25Okapi

    data = ROOT / "data/supersede-rfc"
    corpus = load_jsonl(data / "corpus/corpus.jsonl")
    questions = load_jsonl(data / "questions/test.jsonl")
    lineage = load_jsonl(data / "lineage/test.jsonl")
    doc_ids = [d["doc_id"] for d in corpus]
    id_to_idx = {d: i for i, d in enumerate(doc_ids)}
    texts = [d["title"] + (". " + d["abstract"] if d["abstract"] else "")
             for d in corpus]
    bm25 = BM25Okapi([re.findall(r"[a-z0-9]+", t.lower()) for t in texts])
    # Lineage graph in SelfGraph (benchmark-provided oracle edges);
    # promotion queries relations back out of the store.
    import contextlib as _ctx
    import io as _io
    from selfgraph import KuzuStore, SyncSelfGraph
    schema = {"entities": [{"name": "Document"}],
              "relations": [{"type": "REPLACED_BY",
                             "from": {"types": ["Document"], "max_count": 1},
                             "to": {"types": ["Document"]}}]}
    with _ctx.redirect_stderr(_io.StringIO()):
        lineage_graph = SyncSelfGraph(
            store=KuzuStore(":memory:"), schema=schema,
            schema_mode="strict", contradiction="supersede")
        created = set()
        for edge in lineage:
            for doc_id in (edge["old"], edge["new"]):
                if doc_id not in created:
                    created.add(doc_id)
                    lineage_graph.entities.create(doc_id, "Document")
        for i, edge in enumerate(lineage):
            lineage_graph.relations.create(
                f"document:{edge['old'].lower()}", "REPLACED_BY",
                f"document:{edge['new'].lower()}",
                event_time=f"2020-01-01T00:{i // 60 % 60:02d}:{i % 60:02d}Z")
        facts = lineage_graph.export_facts()
        lineage_graph.close()
    replaced_by = {
        rel["from_entity"].removeprefix("document:").upper():
        rel["to_entity"].removeprefix("document:").upper()
        for rel in facts["relations"] if rel["type"] == "REPLACED_BY"}

    def current_of(doc_id: str) -> str:
        seen = set()
        while doc_id in replaced_by and doc_id not in seen:
            seen.add(doc_id)
            doc_id = replaced_by[doc_id]
        return doc_id

    def context_for(q: dict, graph: bool) -> str:
        scores = np.asarray(
            bm25.get_scores(re.findall(r"[a-z0-9]+", q["text"].lower())),
            dtype=float)
        top = np.argsort(-scores)[:5].tolist()
        if not graph:
            return "\n\n".join(f"[{doc_ids[i]}] {texts[i]}" for i in top)
        promoted: list[int] = []
        present = set()
        for idx in top:
            cur = current_of(doc_ids[idx])
            if cur != doc_ids[idx] and cur in id_to_idx \
                    and id_to_idx[cur] not in present:
                promoted.append(id_to_idx[cur])
                present.add(id_to_idx[cur])
            if idx not in present:
                promoted.append(idx)
                present.add(idx)
        lines = []
        for idx in promoted[:5]:
            doc_id = doc_ids[idx]
            cur = current_of(doc_id)
            mark = (f" (REPLACED by {cur}; do not rely on this version)"
                    if cur != doc_id else " (current version)")
            lines.append(f"[{doc_id}]{mark} {texts[idx]}")
        return "\n\n".join(lines)

    def ask(args) -> dict:
        q, graph = args
        user = f"Question: {q['text']}\n\nContext:\n{context_for(q, graph)}"
        t0 = time.time()
        out = llm.generate_text(RFC_SYSTEM, user)
        latency = out["latency_s"] if out["cached"] else time.time() - t0
        answer = str(parse_json(out["text"]).get("answer", ""))
        f1_cur = _f1(answer, q["answer_current"])
        f1_stale = _f1(answer, q["answer_stale"])
        return {"correct": f1_cur > f1_stale, "stale": f1_stale > f1_cur,
                "latency_s": latency, "cost_usd": out["cost_usd"],
                "usage": out["usage"]}

    results = {}
    for arm, graph in (("rag_llm", False), ("graph_llm", True)):
        with ThreadPoolExecutor(max_workers=3) as pool:
            rows = list(pool.map(ask, [(q, graph) for q in questions]))
        results[arm] = arm_stats(rows)
        r = results[arm]
        print(f"[supersede-llm] {arm}: accuracy {r['correct']}/{r['n']} "
              f"= {r['accuracy']:.1%}, stale {r['stale_answers']}/{r['n']} "
              f"= {r['stale_rate']:.1%}, latency "
              f"{r['avg_latency_s_per_question']}s/q, cost "
              f"${r['avg_cost_usd_per_question']}/q")
    return results


def main() -> int:
    llm = GeminiClient()
    questions = list(csv.DictReader((ROOT / "data/gst_questions.csv").open()))
    slice_rows = list(csv.DictReader((ROOT / "data/gst_slice.csv").open()))

    print("building graph by LLM extraction over notification text...")
    t0 = time.time()
    rp = build_graph(ROOT, llm=llm)
    build_s = round(time.time() - t0, 1)
    print(f"graph built in {build_s}s; stats {rp.stats}")

    results = {
        "model": MODEL,
        "temperature": 0,
        "price_source": PRICE_SOURCE,
        "graph_build_s": build_s,
        "extraction": {**extraction_pr(rp, slice_rows),
                       **parser_audit(slice_rows)},
        "gst": {},
        "supersede_questions": supersede_llm_arms(llm),
    }
    ext = results["extraction"]["llm_extraction"]
    print(f"[extraction] LLM HAS_RATE precision {ext['precision']} "
          f"recall {ext['recall']} ({ext['correct']}/{ext['gold']})")

    results["gst"]["rag_llm"] = gst_rag_arm(llm, questions)
    r = results["gst"]["rag_llm"]
    print(f"[gst-llm] rag_llm: accuracy {r['correct']}/{r['n']} "
          f"= {r['accuracy']:.1%}, stale {r['stale_answers']}/{r['n']} "
          f"= {r['stale_rate']:.1%}, latency "
          f"{r['avg_latency_s_per_question']}s/q, cost "
          f"${r['avg_cost_usd_per_question']}/q")

    results["gst"]["graph_llm"] = gst_graph_arm(rp, questions)
    r = results["gst"]["graph_llm"]
    print(f"[gst-llm] graph_llm: accuracy {r['correct']}/{r['n']} "
          f"= {r['accuracy']:.1%}, stale {r['stale_answers']}/{r['n']} "
          f"= {r['stale_rate']:.1%}, latency "
          f"{r['avg_latency_s_per_question']}s/q, cost "
          f"${r['avg_cost_usd_per_question']}/q")
    rp.close()

    results["caveats"] = [
        "Same LLM (gemini-2.5-flash, temperature 0) and same corpus text "
        "in both arms; responses cached in eval/llm_cache.json",
        "Supersede-Bench: single-author, not peer-reviewed, "
        "title/abstract only; answer scoring by token-overlap F1 against "
        "current vs stale gold answers, no LLM judge",
        "Supersede lineage edges are benchmark-provided (oracle lineage, "
        "as in the author's promotion arm), ingested into SelfGraph and "
        "queried back from the store",
        "GST gold questions held out from the notification chain, not an "
        "official benchmark split; extraction measured on prepared "
        "notification passages, not raw CBIC PDFs",
        "Eval reruns use embedded Kuzu behind the SelfGraph API so no "
        "server is needed; the identical code runs on a local HydraDB "
        "node (RATEPROOF_STORE=hydradb) with identical GST numbers — "
        "see docs/backend-notes.md",
    ]
    out = ROOT / "eval/results-llm.json"
    out.write_text(json.dumps(results, indent=2) + "\n")
    print(f"wrote {out.relative_to(ROOT)}; llm calls made "
          f"{llm.calls_made}, cached {llm.calls_cached}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
