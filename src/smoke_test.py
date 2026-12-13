"""Supersede smoke test: a retired GST rate must not answer for today,
and must still answer for an invoice dated before the change.

Schema: Item -HAS_RATE(max_count=1)-> Rate, contradiction="supersede".
Shampoo (HSN 3305): 18% from 2017-07-01, 5% from 2025-09-22
(Notification 9/2025-Central Tax (Rate), effective 22 Sep 2025).

Run: .venv/bin/python src/smoke_test.py
"""

from selfgraph import KuzuStore, SyncSelfGraph

SCHEMA = {
    "entities": [
        {"name": "Item"},
        {"name": "Rate"},
    ],
    "relations": [
        {
            "type": "HAS_RATE",
            "from": {"types": ["Item"], "max_count": 1},
            "to": {"types": ["Rate"]},
        },
    ],
}

QUESTION = "What GST rate applies to shampoo?"


def rate_of(result) -> str:
    rels = result.subgraph.relations
    if not rels:
        return "<none>"
    return ", ".join(sorted(r.to_entity for r in rels))


def text_ingestion_probe() -> None:
    """Organizer rule is SelfGraph turning text into graph. Probe what
    insert.text extracts without an LLM, and record it honestly."""
    print("== insert.text probe (no LLM configured) ==")
    try:
        with SyncSelfGraph(
            store=KuzuStore(":memory:"), schema=SCHEMA, contradiction="supersede"
        ) as graph:
            out = graph.insert.text(
                "Notification 9/2025-Central Tax (Rate), effective 22 September 2025: "
                "shampoo (HSN 3305) attracts GST at 5 percent.",
                source_id="notification-9-2025",
                event_time="2025-09-22",
            )
            print("insert.text result:", out)
            result = graph.retrieve(QUESTION)
            print("retrieve relations:", rate_of(result))
            print("context:", (result.context or "")[:400])
    except Exception as exc:  # recorded, not hidden
        print(f"insert.text probe failed: {type(exc).__name__}: {exc}")
    print()


def main() -> int:
    text_ingestion_probe()

    print("== supersede smoke test (structured relations) ==")
    checks = []
    with SyncSelfGraph(
        store=KuzuStore(":memory:"), schema=SCHEMA, contradiction="supersede"
    ) as graph:
        graph.entities.create("Shampoo", "Item")
        graph.entities.create("18%", "Rate")
        graph.entities.create("5%", "Rate")
        graph.relations.create(
            "item:shampoo", "HAS_RATE", "rate:18", event_time="2017-07-01"
        )
        graph.relations.create(
            "item:shampoo", "HAS_RATE", "rate:5", event_time="2025-09-22"
        )

        before = graph.retrieve(QUESTION, as_of="2025-09-10")
        after = graph.retrieve(QUESTION, as_of="2025-10-01")
        now = graph.retrieve(QUESTION)

        for label, result, expected in [
            ("as_of 2025-09-10 (pre-change invoice)", before, "rate:18"),
            ("as_of 2025-10-01 (post-change invoice)", after, "rate:5"),
            ("current", now, "rate:5"),
        ]:
            got = rate_of(result)
            ok = got == expected
            checks.append(ok)
            print(f"{'PASS' if ok else 'FAIL'}  {label}: got {got}, expected {expected}")

    print()
    print("SMOKE TEST:", "PASS" if all(checks) else "FAIL")
    return 0 if all(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
