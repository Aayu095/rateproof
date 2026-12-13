# SelfGraph OSS notes (for the $50 contribution surface)

Bugs and friction found while building RateProof on `selfgraph==0.3.0`
(embedded Kuzu). No PR opened yet — pick one, write a failing test first.

## 1. Duplicate entity/relation create raises instead of being idempotent

`entities.create("5%", "Rate")` a second time raises
`ConflictError: Entity 'rate:5' already exists`. Same for relations:
creating the same `(from, type, to)` relation again raises
`ConflictError: Relation ... already exists` even with a different
`event_time`. Ingestion code that re-runs over the same corpus (the normal
hackathon/demo case) must track every id itself or catch conflicts.
An `exist_ok=True` option, or returning the existing entity/relation,
would make re-ingestion safe. Repro: create the same entity twice in one
graph.

## 2. Supersede warning per relation floods stderr

Every superseded relation prints a `schema warning [relation_superseded]`
line to stderr. Ingesting 178 items produced 178 lines; a real corpus
would produce thousands. There is no verbosity flag on `SyncSelfGraph`
to silence or aggregate these. A `warnings="summary"` / quiet option, or
returning warnings on the insert result instead of printing, would help.

## 3. No-LLM `insert.text` extraction yields no typed relations

Without an LLM, `insert.text` falls back to heuristic regex and produces
`Thing`/`RELATED_TO` entities only — zero relations matching a declared
schema type (measured: 0 HAS_RATE relations from 178 notification
passages). The `basic_extraction` warning says this, which is good, but
under `schema_mode="strict"` every extracted entity is then dropped as
off-schema, so the passage contributes nothing to the graph unless the
schema also declares `Thing`/`RELATED_TO`. Documenting that interaction
(strict mode + no LLM = passages stored, graph empty) in the README
would save the next builder an hour.

## 4. Equal-time supersede tie-break (already filed upstream as #996)

Known issue, not ours to re-file: `max_count` supersede with equal
`event_time` breaks ties by relation id, not write order. We worked
around it with distinct second-offset event times per fact. If a fix
lands, our workaround stays harmless.

## Candidate PR, smallest first

Docs PR for (3) plus a test for (1) is the realistic in-window shot;
(2) needs a design decision from maintainers. Whatever we send should
include the repro from this repo's smoke test.
