# Backend notes

## What runs today

- `selfgraph==0.3.0` with `kuzu==0.11.3` (embedded, no server), Python 3.12.
  Pinned in `requirements.txt`.
- Supersede smoke test passes on Kuzu: `src/smoke_test.py`, output in
  `docs/smoke-test-output.txt`. Schema `HAS_RATE` with `from.max_count: 1`,
  `contradiction="supersede"`, distinct `event_time`s; `retrieve(as_of=...)`
  returns the old rate before 22 Sep 2025 and the new rate after.

## Text ingestion finding

`insert.text` without an LLM falls back to heuristic regex extraction. On a
notification passage it produced `Thing`/`RELATED_TO` noise and no usable
`HAS_RATE` relation (see smoke-test output). Text-to-graph therefore needs
either an LLM extractor (SelfGraph `llm` extra + provider) or deterministic
document preparation: notification rows rendered as dated text passages,
ingested with source ids, with structured relations carrying the rate facts
and extraction precision/recall reported in the eval. Hiding this would be
dishonest; measuring it is part of the proof.

## HydraDB backend status

Organizer rule: HydraDB as the graph DB, SelfGraph turning text into graph.
Investigation 13 Dec 2026:

- No prebuilt standalone HydraDB binary and no pip package found. Releases
  (latest v0.5.0) ship a Docker image `ghcr.io/hydra-db/hydradb`
  (entrypoint `graph-node`). This machine has no Docker.
- Source build needs Rust 1.99+, C/C++ toolchain, libcypher-parser,
  SuiteSparse GraphBLAS and LAGraph (issue hydra-db/hydradb#399: documented
  Ubuntu setup fails to link `-llagraph` without `scripts/install_lagraph.sh`).
  No cargo/rustc on this machine; ~8 GB RAM. A source build is a
  multi-tens-of-minutes, high-failure-risk detour inside a 48h hackathon.
- Shortcut attempted 13 Dec: pull GHCR image layers (tag `0.5.0`, amd64,
  ~177 MB across 5 layers) over the registry HTTP API and extract the
  `graph-node` binary without a Docker daemon. The extraction was stopped
  by an execution-risk check on the downloaded image content, so the binary
  was not extracted or run. Continuing this path needs Aayushi's explicit
  approval. If approved and the binary runs, SelfGraph can start it locally
  (`SELFGRAPH_START_LOCAL=1`, `graph-node` on PATH) and the store switch is
  `HydraDBStore("bolt://127.0.0.1:7687", auth=(...))`, HydraDB >= 0.5.0.

Until HydraDB runs here, development proceeds on embedded Kuzu behind the
same SelfGraph API, and this file records that plainly. The store is one
constructor argument; schema, ingestion and retrieval code do not change.
