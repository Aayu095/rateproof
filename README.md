# RateProof

**Your billing software knows the rate. We prove it's still the rate.**

GST rates changed on 22 September 2025 — the 12% and 28% slabs were folded
into 5% / 18%, with 40% for de-merit goods (Notification 9/2025-Central Tax
(Rate), superseding 01/2017). The old documents did not go anywhere: old price
lists, blog posts and CA articles still state the retired rates. A plain
vector-RAG tool searching that corpus cannot tell which fact stopped being
true, so it can bill the retired rate with full confidence.

RateProof ingests the notification documents into a versioned knowledge graph
built with SelfGraph. The graph store is configurable: HydraDB is the target
backend, and the same SelfGraph code runs against an embedded store for local
evaluation (see `docs/backend-notes.md`). When a new notification supersedes an old rate, the old
rate is retired in the graph — not deleted, because an invoice dated before
22 September 2025 still needs the old rate. Every answer is date-correct and
shows its path and its source notification.

## What it does

- Upload an item master / price list (CSV). RateProof flags every line whose
  GST rate does not match the notified rate for that item and date, with the
  notification that proves it.
- Ask "what rate applies to X on an invoice dated D?" and get the rate that
  was in force on D, the superseded rate struck through with its retirement
  date, and the source passage.

## Proof, not claims

`make eval` reruns every number in this README:

- **Public benchmark arm:** Supersede-Bench test split
  (`hatoum/supersede-rfc`, RFC documents with official dev/test lineages) —
  stale-first retrieval rate for vector RAG vs the supersede graph, same
  corpus, same queries.
- **GST arm:** held-out gold questions built from the notification chain,
  including rate falls, rises, unchanged controls, before/after invoice
  dates, and conditional ("depends") cases. The corpus deliberately includes
  stale blog / price-list passages; the notification is the only authority.
- Reported for both arms: accuracy, stale-answer rate, cost per question,
  latency per question. Denominators always shown.

> Caveats: Supersede-Bench is a single-author benchmark (Nov 2026, not
> peer-reviewed, title/abstract only). GST slice covers 100–200 items, not
> the full HSN schedule. RateProof is an audit aid, not tax advice — verify
> against the current notification and your CA before changing billing.

## Results (rerun with `make eval`)

Headline: **plain hybrid RAG puts the retired version first in 69.2% of
1,511 benchmark queries; the supersede graph puts it first in 0%.**

Supersede-Bench test split — title queries (n=1,511), stale-first /
current-first:

| Arm | Stale first | Current first | Latency/q | Cost/q |
|---|---:|---:|---:|---:|
| Hybrid RAG (BM25 + dense, RRF) | 69.2% (1,046) | 23.8% (359) | — | 0 |
| BM25 RAG | 59.6% (901) | 26.6% (402) | 0.018s | 0 |
| Blended relevance+recency (alpha=0.7, chosen on dev) | 33.6% (507) | 42.7% (645) | 0.019s | 0 |
| Recency re-rank (newest first) | 1.7% (26) | 20.4% (308) | — | 0 |
| **Supersede graph promotion** | **0.0% (0)** | **86.2% (1,302)** | 0.018s | 0 |

Change-aware questions (n=49): BM25 stale-first 46.9% (23), blended
16.3% (8), graph **0.0% (0)** with current-first 85.7% (42).

GST gold questions (n=140 incl. 3 depends; baselines n=137 excl. depends):

| Arm | Accuracy | Stale answers | Latency/q | Cost/q |
|---|---:|---:|---:|---:|
| Plain BM25 RAG | 51.1% (70/137) | 25.6% (35/137) | 0.001s | 0 |
| Date-visible BM25 | 54.7% (75/137) | 42.3% (58/137) | 0.001s | 0 |
| Blended relevance+recency | 51.1% (70/137) | 21.2% (29/137) | 0.001s | 0 |
| **RateProof graph** | **100% (140/140)** | **0% (0/140)** | 0.71s | 0 |

Extraction, honestly: the deterministic notification parser scores
precision/recall 1.0 on the prepared passages (not raw CBIC PDFs);
SelfGraph's no-LLM regex `insert.text` extracts 0 HAS_RATE relations
(recall 0/345) — passages are stored with source ids, rate facts come
from the parser, and non-notification passages are quarantined so they
can never set a rate. No LLM in any arm, so cost per question is 0;
latency is local wall time. Graph build: ~45s (GST) / ~19s (lineage).

## Run

```bash
make setup   # create venv, install pinned deps
make smoke   # supersede smoke test: old rate before, new rate after
make eval    # rerun baseline + blended + graph numbers
make audit   # CSV audit demo (data/demo_item_master.csv, demo data)
make demo    # live amendment ingest demo (hypothetical amendment)
```

## Layout

- `src/` — ingestion, graph schema, audit tool
- `eval/` — baseline and graph evaluation, `make eval` entry point
- `data/` — GST slice, gold questions, benchmark data, source notes
- `docs/` — backend notes, smoke-test output
