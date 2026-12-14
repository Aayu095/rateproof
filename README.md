# RateProof

**One GST engine. Every bill, every list, every change.**

Your billing software knows the rate. We prove it's still the rate.

GST rates changed on 22 September 2025 — the 12% and 28% slabs were folded
into 5% / 18%, with 40% for de-merit goods (Notification 9/2025-Central Tax
(Rate), superseding 01/2017). The old documents did not go anywhere: old price
lists, blog posts and CA articles still state the retired rates. A plain
vector-RAG tool searching that corpus cannot tell which fact stopped being
true, so it can bill the retired rate with full confidence.

## The system

```
notification text (dated passages, source ids)
  -> SelfGraph insert.text with LLM extraction (gemini-2.5-flash, temp 0)
     strict schema: Item -HAS_RATE(max_count=1)-> Rate,
     contradiction="supersede", ingested in effective-date order
  -> versioned knowledge graph in HydraDB (open-source graph-node run
     locally; embedded Kuzu behind the same SelfGraph API for
     server-free eval reruns - see docs/backend-notes.md)
  -> CSV audit + date-correct answers via retrieve(as_of=invoice_date),
     showing graph path, source notification and source passage
  -> same LLM answers from graph context (product path and eval arm)
```

When a new notification supersedes an old rate, the old rate is retired in
the graph — not deleted, because an invoice dated before 22 September 2025
still needs the old rate. Remove SelfGraph and text never becomes a graph;
the deterministic parser in the repo is an extraction audit only, never the
ingestion path. Non-notification documents (blogs, price lists) are
quarantined by an authority router and can never set a rate.

SelfGraph features the product actually runs on: `insert.text` LLM
extraction under a strict ontology schema (`Item -HAS_RATE(max_count=1)->
Rate`), `contradiction="supersede"` retirement with `invalidated_by`
links, `retrieve(as_of=invoice_date)` with source passages for proof,
`diff()` as the amendment audit trail (what was added, what it retired),
and `check_answerable()` as the unknown-item guard — an item the graph
does not hold returns the graph's own `not_answerable` verdict instead of
a guessed rate. The benchmark arm additionally reads lineage back via
`export_facts()`. Live proof: `make demo` prints the diff audit trail and
the unknown-item verdict (`docs/demo-amendment-output.txt`).

## What it does — one engine, three faces

RateProof is not three tools. It is one system revolving around GST:
a single notification graph (the engine above) with three faces and a
proof layer. Every face reads the same versioned rates, the same
retirements, the same proof — so the answer a consumer sees on a cafe
bill and the answer a CA sees on an item list can never disagree.

**Face 01 — Bill Check (aam aadmi, free).** Cafe/restaurant GST is 5% —
a ₹1,000 bill charged 18% GST means ₹130 extra taken in GST's name.
Enter the bill, get a plain-language verdict: sahi hai, or exactly how
much extra was charged. Covers cafe/restaurant (5%), specified hotel
premises (18%), packaged MRP items (GST already inside MRP), shop items
from the rate graph, and service charge (voluntary by law, CCPA 2022).
Rules verified and sourced in `docs/consumer-gst-rules.md`. This is the
wedge: free, shareable, no GST knowledge needed.

**Face 02 — List Audit (shop / company / CA, paid).** Upload an item
master / price list (CSV). Real masters are messy, so matching handles
shop names ("paneer", "Amul Cheese 500g"), brands, pack sizes, typos,
HSN codes and header aliases; decorated rates ("GST 18%") and Indian
dates (05/10/2025) parse, bad cells are flagged, never crash.
Adversarial master test: 92.3% matched (48/52 realistic rows,
`make matching`). Every mismatch shows the notification that proves it,
and "what rate applies to X on an invoice dated D?" answers with the
rate in force on D, the superseded rate struck through with its
retirement date, and the source passage.

**Face 03 — Rate Watch (business, paid).** Rates will change again.
When a new notification is ingested, the engine's `diff()` audit trail
says exactly which rates moved; Rate Watch checks that diff against
your audited list and alerts on the lines that would bill wrong from
the effective date — before the first wrong bill, not after the notice.
Old invoices keep their old rate. Live demo: `make demo` ingests a
labelled hypothetical amendment (Cheese 5% → 18%, 1 Apr 2027) and the
answer flips for future invoices only; the site's Rate Watch section
shows the same flip against a watched list.

**Proof layer — billing software.** Every verdict is machine-readable
(item, listed, correct, verdict, notification, retirement date), so a
billing platform can check the slab at bill time and stop a wrong rate
at the counter. `make audit` is the CLI surface today.

## Proof, not claims

`make eval` reruns every number in this README:

- **Public benchmark arm:** Supersede-Bench official test split
  (`hatoum/supersede-rfc`, RFC documents with official dev/test lineages) —
  stale-first retrieval rate for vector RAG vs the supersede graph, same
  corpus, same queries. The test split is held sacred: the one tuned
  parameter (blend alpha) was chosen on dev, never on test.
- **GST arm:** our own held-out gold questions (labelled as such, not an
  official split) built from the notification chain,
  including rate falls, rises, unchanged controls, before/after invoice
  dates, and conditional ("depends") cases. The corpus deliberately includes
  stale blog / price-list passages; the notification is the only authority.
- **Same-LLM answering arm:** both RAG and graph answer with
  gemini-2.5-flash at temperature 0 on the same text; accuracy,
  stale-answer rate, cost and latency per question reported, denominators
  always shown. LLM responses are cached in `eval/llm_cache.json`
  (committed) so reruns are deterministic; set `GEMINI_API_KEY` to make
  fresh calls on a clean machine.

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
| **RateProof graph** | **95.0% (133/140)** | **0% (0/140)** | 0.71s | 0 |

Same-LLM answering (gemini-2.5-flash, temperature 0, same corpus text):

| Arm | Accuracy | Stale | Latency/q | Cost/q |
|---|---:|---:|---:|---:|
| Supersede questions RAG+LLM (n=49) | 69.4% (34/49) | 26.5% (13/49) | 3.13s | $0.000275 |
| Supersede questions graph+LLM (n=49) | **83.7% (41/49)** | **14.3% (7/49)** | 3.35s | $0.000291 |
| GST questions RAG+LLM (n=140) | 96.4% (135/140) | 0.7% (1/140) | 4.87s | $0.000262 |
| GST questions graph+LLM (n=140) | **97.9% (137/140)** | 2.1% (3/140) | 8.90s | $0.001459 |

Honest read: on GST passages that state both rates with dates, a strong
LLM reading RAG passages already answers well (135/140); graph+LLM edges
it on accuracy (137/140) but with more stale answers (3 vs 1) and higher
latency/cost per question, because the graph context is larger. The
graph's edge there is the audit path, proof metadata and date-correct
retrieval, not raw answer accuracy. On the benchmark questions, where the stale document competes
with its replacement, graph ordering is where the gain shows. Cost uses
Google's published gemini-2.5-flash prices ($0.30/$2.50 per 1M input/output
tokens, checked December 2026).

Extraction, honestly: LLM extraction over notification text scores
precision 0.997 / recall 0.947 against the gold rate table (337/356
relations, both phases). Passages are prepared from notification
schedules (alias item names, "GST 5%" rate names — SelfGraph drops longer
names and bare quantities as noise, documented in `src/rateproof.py`);
raw schedule-row extraction (CGST half-rate column) is measured
separately in `eval/raw_schedule_eval.py`, and raw PDF OCR is roadmap.
The deterministic parser (precision/recall 1.0 on prepared passages) is an
audit comparison only. Lineage edges in the benchmark graph arm are
benchmark-provided (oracle lineage, as in the author's own promotion
arm), ingested into SelfGraph and queried back from the store.

## Run

```bash
make setup   # create venv, install pinned deps
make data    # download Supersede-Bench at pinned revision, verify counts
make smoke   # supersede smoke test: old rate before, new rate after
make eval    # rerun baseline + graph + same-LLM + raw-schedule + matching
make audit   # CSV audit demo with graph+LLM explanations (demo data)
make demo    # live amendment ingest demo (hypothetical amendment)
make matching # adversarial item-master test
```

## Layout

- `src/` — ingestion, graph schema, audit tool
- `eval/` — baseline and graph evaluation, `make eval` entry point
- `data/` — GST slice, gold questions, benchmark data, source notes
- `docs/` — backend notes, smoke-test output
