# RateProof

**Your billing software knows the rate. We prove it's still the rate.**

GST rates changed on 22 September 2025 — the 12% and 28% slabs were folded
into 5% / 18%, with 40% for de-merit goods (Notification 9/2025-Central Tax
(Rate), superseding 01/2017). The old documents did not go anywhere: old price
lists, blog posts and CA articles still state the retired rates. A plain
vector-RAG tool searching that corpus cannot tell which fact stopped being
true, so it can bill the retired rate with full confidence.

RateProof ingests the notification documents into a versioned knowledge graph
(SelfGraph on HydraDB). When a new notification supersedes an old rate, the old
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

## Run

```bash
make setup   # create venv, install pinned deps
make smoke   # supersede smoke test: old rate before, new rate after
make eval    # rerun baseline + graph numbers
```

## Layout

- `src/` — ingestion, graph schema, audit tool
- `eval/` — baseline and graph evaluation, `make eval` entry point
- `data/` — GST slice, gold questions, benchmark data, source notes
- `docs/` — backend notes, smoke-test output
