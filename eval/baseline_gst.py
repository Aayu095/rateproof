"""GST baseline kill test: plain BM25 RAG over notification + stale docs.

Corpus: data/notification_docs.jsonl (authority, dated 2025-09-17) plus
data/poisoned_docs.jsonl (labelled synthetic stale blog/price-list fixtures).
Answer rule (retrieval-only, no LLM): the stated_rate of the top-1 document.
Arms:
  plain        - BM25 top-1, dates ignored (what a naive RAG sees)
  date_visible - only documents dated on/before the invoice date are
                 eligible (strong baseline; honest reporting)
Questions: data/gst_questions.csv (gold from notification chain).
"""

import csv
import json
import math
import re
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOK = re.compile(r"[a-z0-9]+")


def tokens(text: str) -> list[str]:
    return TOK.findall(text.lower())


class BM25:
    def __init__(self, docs: list[str], k1: float = 1.5, b: float = 0.75):
        self.docs = [tokens(d) for d in docs]
        self.k1, self.b = k1, b
        self.avgdl = sum(len(d) for d in self.docs) / max(len(self.docs), 1)
        df = Counter()
        for d in self.docs:
            df.update(set(d))
        n = len(self.docs)
        self.idf = {
            t: math.log(1 + (n - c + 0.5) / (c + 0.5)) for t, c in df.items()
        }
        self.tf = [Counter(d) for d in self.docs]

    def top1(self, query: str, eligible: set[int] | None = None) -> int:
        q = tokens(query)
        best, best_score = -1, -1.0
        for i, tf in enumerate(self.tf):
            if eligible is not None and i not in eligible:
                continue
            dl = len(self.docs[i]) or 1
            score = 0.0
            for t in q:
                f = tf.get(t, 0)
                if f:
                    score += self.idf.get(t, 0.0) * f * (self.k1 + 1) / (
                        f + self.k1 * (1 - self.b + self.b * dl / self.avgdl)
                    )
            if score > best_score:
                best, best_score = i, score
        return best


def load_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def main() -> int:
    docs = load_jsonl(ROOT / "data/notification_docs.jsonl") + load_jsonl(
        ROOT / "data/poisoned_docs.jsonl"
    )
    questions = list(csv.DictReader((ROOT / "data/gst_questions.csv").open()))
    bm25 = BM25([d["text"] for d in docs])

    results = {}
    for arm in ("plain", "date_visible"):
        start = time.time()
        correct = stale = wrong_other = depends = 0
        n = 0
        for q in questions:
            if q["change_type"] == "depends":
                depends += 1
                continue
            n += 1
            eligible = None
            if arm == "date_visible":
                eligible = {
                    i for i, d in enumerate(docs) if d["date"] <= q["invoice_date"]
                }
            top = docs[bm25.top1(q["question"], eligible)]
            gold = float(q["gold_rate"])
            if float(top["stated_rate"]) == gold:
                correct += 1
            elif top["source_type"] != "notification":
                stale += 1
            else:
                wrong_other += 1
        elapsed = time.time() - start
        results[arm] = {
            "n": n,
            "correct": correct,
            "accuracy": round(correct / n, 4) if n else None,
            "stale_doc_answers": stale,
            "stale_rate": round(stale / n, 4) if n else None,
            "wrong_other": wrong_other,
            "depends_skipped": depends,
            "latency_s_per_question": round(elapsed / max(n, 1), 4),
            "cost_per_question": 0,
        }
        r = results[arm]
        print(
            f"{arm}: accuracy {r['correct']}/{n} = {r['accuracy']:.1%}, "
            f"stale-doc answers {stale}/{n} = {r['stale_rate']:.1%}, "
            f"wrong-other {wrong_other}, depends skipped {depends}"
        )

    out = ROOT / "eval/results-baseline-gst.json"
    out.write_text(json.dumps(results, indent=2) + "\n")
    print(f"wrote {out.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
