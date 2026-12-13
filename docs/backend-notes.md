# Backend notes

## What runs today

- `selfgraph==0.3.0`, Python 3.12, pinned in `requirements.txt`. Two stores
  behind the same SelfGraph API, selected by one constructor argument
  (`src/rateproof.py: make_store`):
  - **HydraDB** (the product backend): `RATEPROOF_STORE=hydradb` connects
    `HydraDBStore("bolt://127.0.0.1:7687", auth=...)` to a local
    open-source HydraDB graph-node. Verified 13 Dec 2026 — see below and
    `docs/hydradb-smoke-output.txt`.
  - **Embedded Kuzu** (`kuzu==0.11.3`, no server): the default, so a clean
    checkout reruns `make eval` with no server. Numbers are identical on
    both stores (GST graph retrieval 133/140, stale 0, depends 3/3).
- Supersede smoke test passes on both stores: `src/smoke_test.py` (Kuzu,
  output in `docs/smoke-test-output.txt`) and `src/hydradb_smoke_test.py`
  (HydraDB). Schema `HAS_RATE` with `from.max_count: 1`,
  `contradiction="supersede"`, distinct `event_time`s; `retrieve(as_of=...)`
  returns the old rate before 22 Sep 2025 and the new rate after.

## Text ingestion

Ingestion is SelfGraph `insert.text` with an LLM extractor
(gemini-2.5-flash, temperature 0, strict schema `HAS_RATE`
`from.max_count: 1`, `contradiction="supersede"`), in effective-date
order: pre-22-Sep-2025 rates first (event_time 2017), then current rates
(event_time 2025), so supersede retires the old rate and
`retrieve(as_of=...)` answers for old invoices. Responses are cached in
`eval/llm_cache.json` for deterministic reruns.

Findings that shaped the document preparation, measured not hidden:
- `insert.text` without an LLM (regex fallback) extracts 0 `HAS_RATE`
  relations. The LLM extractor is therefore load-bearing, not optional.
- The extractor drops entity names longer than six words and bare
  quantities like "5%" as noise. Item names are shortened to a canonical
  alias ("0406 Cheese") in passages and Rate entities are named
  "GST 5%"; the catalog maps alias to full item name.
- Authority filter: only notification passages enter the rate graph.
  Stale blog / price-list passages stay in the retrieval corpus and can
  never set a rate.
- Extraction precision/recall against the gold rate table is reported in
  `eval/results-llm.json`; the deterministic parser remains only as an
  audit comparison.

## HydraDB backend status — running locally (13 Dec 2026)

Organizer rule: HydraDB as the graph DB, SelfGraph turning text into graph.
This machine has no Docker and HydraDB ships no standalone binary or pip
package, so the binary was taken from the official image:

- Image `ghcr.io/hydra-db/hydradb:0.5.0`, linux/amd64 manifest
  `sha256:9d946e9ff1cbd77bba85a1927a724afb7d4e52a605cd3dc23ac3b39e189a920d`;
  all 5 layer digests verified against the registry on download.
- `/usr/local/bin/graph-node` (v0.5.0, commit
  `58390740c6d7f0b2f572b5c0c0170ef59da4a3c5`) extracted with the image's own
  libraries and run directly (`LD_LIBRARY_PATH` at the image's
  `usr/lib/x86_64-linux-gnu`, which carries `libgraphblas.so.7`).
- Start (loopback, local storage, plaintext Bolt on loopback only):

  ```
  CLOUD_PROVIDER=local LOCAL_PATH=<data dir> GRAPH_ALLOW_PLAINTEXT=true \
  GRAPH_BOLT_ADDR=127.0.0.1:7687 GRAPH_HTTP_ADDR=127.0.0.1:9090 \
  GRAPH_ADMIN_ADDR=127.0.0.1:9091 GRAPH_AUTH_TOKEN_FILE=<token file> \
  GRAPH_USAGE_REPORT_ENABLED=false graph-node
  ```

  `CLOUD_PROVIDER=local` + `LOCAL_PATH` selects on-disk storage;
  `GRAPH_AUTH_TOKEN_FILE` holds the Bolt auth token SelfGraph presents
  (`SELFGRAPH_AUTH` or the same token file). Ports: Bolt 7687, HTTP 9090,
  admin 9091, all loopback.
- Proof (`docs/hydradb-smoke-output.txt`): supersede smoke test PASS on
  HydraDB (`as_of` 2025-09-10 -> 18%, 2025-10-01 -> 5%, current -> 5%);
  full GST graph built on HydraDB in 28.4s from cached extraction
  responses (0 new LLM calls), retrieval 133/140 = 95.0%, stale 0,
  depends 3/3 — identical to the embedded store. Retrieval latency is
  higher on the local node (1.86s/q vs ~0.7s/q embedded); reported, not
  hidden.
- Scope, plainly: this is a single local open-source HydraDB node, not
  HydraDB cloud. The eval harness defaults to embedded Kuzu so judges can
  rerun numbers with no server; `RATEPROOF_STORE=hydradb` runs the
  identical code against HydraDB.
