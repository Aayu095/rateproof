#!/usr/bin/env python3
"""Raw notification schedule-row extraction test.

Prepared passages state both rates in prose ("attracts 5% total GST...
before that date it attracted 12%"). Real notification schedules do not:
they are table rows with HSN, description, and the CGST half-rate only
(total GST = double). This test ingests 24 items rendered as raw
schedule rows from Notification 9/2025 (and the superseded 01/2017 rows
for the old phase) through the same SelfGraph insert.text LLM extraction,
and reports precision/recall separately - honestly, even if it drops.

Rows are rendered from the slice's verified rates in schedule format;
they are not OCR of the CBIC PDF. That caveat travels with the number.
"""

import contextlib
import csv
import io
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from llm_client import GeminiClient  # noqa: E402
from rateproof import (ENTITY_INSTRUCTIONS, RATE_VOCABULARY, SCHEMA,  # noqa: E402
                       _rate_from_entity_id, _slug, item_aliases,
                       relation_instructions)
from selfgraph import KuzuStore, SyncSelfGraph  # noqa: E402

N_ITEMS = 24


def schedule_row(row: dict, alias: str, phase: str) -> str:
    """One raw schedule row: serial, heading, description, CGST rate."""
    if row["change_type"] == "depends":
        condition = row["new_rate_total_pct"] if phase == "new" \
            else row["old_rate_total_pct"]
        return (f"{row['hsn']} | {alias} | {condition} | "
                f"Notification {'9/2025' if phase == 'new' else '01/2017'}"
                f"-Central Tax (Rate) schedule")
    total = float(row["new_rate_total_pct"] if phase == "new"
                  else row["old_rate_total_pct"])
    cgst = total / 2
    if total == 0:
        rate_text = "Nil"
    else:
        rate_text = f"{cgst:g}"
    return (f"{row['hsn']} | {alias} | {rate_text} | "
            f"Notification {'9/2025' if phase == 'new' else '01/2017'}"
            f"-Central Tax (Rate) schedule, CGST rate column")


def main() -> int:
    rows = list(csv.DictReader((ROOT / "data/gst_slice.csv").open()))
    # Spread across falls, rises, unchanged, depends.
    picked = []
    for change in ("fall", "rise", "unchanged", "depends"):
        picked += [r for r in rows if r["change_type"] == change][:6]
    picked = picked[:N_ITEMS]
    aliases = item_aliases(rows)

    llm = GeminiClient()
    graph = SyncSelfGraph(
        store=KuzuStore(":memory:"), schema=SCHEMA, schema_mode="strict",
        contradiction="supersede", llm=llm,
        llm_tasks={"preferences": {"enabled": False},
                   "decisions": {"enabled": False}})
    header = ("Schedule to Notification No. {n}-Central Tax (Rate). "
              "Columns: Heading | Description of goods | CGST rate (%) | "
              "Source. The CGST rate is half the total GST rate; total GST "
              "is double the CGST rate. Nil means exempt, 0% total GST.\n")
    instructions = {
        "entities": ENTITY_INSTRUCTIONS,
        "relations": (
            "Each row is a GST schedule entry. The rate column is the "
            "CGST half-rate: total GST is double it (CGST 2.5 means GST "
            "5%; Nil means GST 0%). Extract one HAS_RATE relation per "
            "Item to its TOTAL GST rate. to_entity MUST be exactly like "
            "'GST 5%', or 'GST conditional' if the rate depends on a "
            "condition. from_entity MUST be the exact description as "
            "written, including its code."),
    }
    extracted = {"old": {}, "new": {}}
    with contextlib.redirect_stderr(io.StringIO()):
        for rate_name in RATE_VOCABULARY:
            graph.entities.create(rate_name, "Rate")
        for phase, base, notif in (("old", "2017-07-01", "01/2017"),
                                   ("new", "2025-09-22", "9/2025")):
            for start in range(0, len(picked), 4):
                group = picked[start:start + 4]
                text = header.format(n=notif) + "\n".join(
                    schedule_row(r, aliases[r["item"]], phase)
                    for r in group)
                out = graph.insert.text(
                    text, source_id=f"raw-schedule:{phase}:{start // 4}",
                    event_time=f"{base}T00:00:{start:02d}Z",
                    instructions=instructions)
                for rel in out.relations:
                    if rel.type == "HAS_RATE":
                        extracted[phase][rel.from_entity] = \
                            _rate_from_entity_id(rel.to_entity)
        graph.close()

    per_phase = {}
    for phase, gold_key in (("old", "old_rate_total_pct"),
                            ("new", "new_rate_total_pct")):
        predicted = correct = 0
        misses = []
        for row in picked:
            entity_id = f"item:{_slug(aliases[row['item']])}"
            got = extracted[phase].get(entity_id)
            if got is None:
                misses.append({"item": row["item"], "got": None,
                               "gold": row[gold_key]})
                continue
            predicted += 1
            if row["change_type"] == "depends":
                ok = got == "conditional"
            else:
                ok = isinstance(got, float) and got == float(row[gold_key])
            correct += ok
            if not ok:
                misses.append({"item": row["item"], "got": got,
                               "gold": row[gold_key]})
        per_phase[phase] = {
            "predicted": predicted, "gold": len(picked), "correct": correct,
            "precision": round(correct / predicted, 4) if predicted else None,
            "recall": round(correct / len(picked), 4),
            "misses": misses,
        }
        print(f"[raw-schedule {phase}] P={per_phase[phase]['precision']} "
              f"R={per_phase[phase]['recall']} "
              f"({correct}/{len(picked)}), misses={misses}")

    results = {
        "items": len(picked),
        "per_phase": per_phase,
        "caveat": "rows rendered from verified slice rates in raw schedule "
                  "format (CGST half-rate column), not OCR of the CBIC "
                  "PDF; prepared-passage extraction is reported in "
                  "results-llm.json",
        "llm_calls_made": llm.calls_made,
        "llm_calls_cached": llm.calls_cached,
    }
    out = ROOT / "eval/results-raw-schedule.json"
    out.write_text(json.dumps(results, indent=2) + "\n")
    print(f"wrote {out.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
