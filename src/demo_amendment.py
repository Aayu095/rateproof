"""Live amendment demo: ingest a new amendment, watch the answer change.

Scenario (demo data, labelled as such): a hypothetical future notification
moves Cheese from 5% to 18% effective 2027-04-01. The amendment passage is
ingested as text via SelfGraph insert.text with LLM extraction - no
structured relation is written by hand. Before ingest an invoice after
the amendment date answers 5%; after ingest it answers 18%, while older
invoices still answer their date-correct rate (as_of). The old rate is
retired, not deleted.

Run: .venv/bin/python src/demo_amendment.py
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from rateproof import build_graph  # noqa: E402

PASSAGE = (
    "Notification No. 3/2027-Central Tax (Rate) dated 20 March 2027, "
    "effective 1 April 2027: 0406 Cheese attracts 18% total GST "
    "from 1 April 2027. Before 1 April 2027 it attracted 5% total GST "
    "under Notification No. 9/2025-Central Tax (Rate). "
    "[Demo amendment passage - hypothetical, for demonstration only.]"
)


def show(label: str, ans: dict) -> None:
    print(f"{label}: {ans['item']} -> {ans['rate']:g}% "
          f"(Notification {ans['notification']}, effective {ans['effective_date']})")


def main() -> int:
    with build_graph() as rp:
        print("== before amendment ==")
        show("invoice 2027-05-01", rp.answer("Cheese", "2027-05-01"))
        show("invoice 2025-09-10", rp.answer("Cheese", "2025-09-10"))

        print("\n== ingesting amendment passage (insert.text, LLM extraction) ==")
        print(PASSAGE)
        result = rp.ingest_amendment(
            PASSAGE, "Cheese",
            effective_date="2027-04-01",
            notification="3/2027-Central Tax (Rate) [demo]",
        )
        print("extracted:", result["extracted_relations"])
        print("audit trail (SelfGraph diff):", result["audit_trail"])
        print("unknown item guard (check_answerable):",
              rp.can_answer("rocket fuel"))

        print("\n== after amendment ==")
        show("invoice 2027-05-01", rp.answer("Cheese", "2027-05-01"))
        show("invoice 2026-06-01", rp.answer("Cheese", "2026-06-01"))
        show("invoice 2025-09-10", rp.answer("Cheese", "2025-09-10"))
        print("\nThe retired rate still answers for old invoices; "
              "it never answers for new ones.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
