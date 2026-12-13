#!/usr/bin/env python3
"""Adversarial item-master test: messy names, decorated rates, Indian
dates, HSN column, depends price boundary, bad cells.

Pass bar: >=90% of realistic rows matched to a catalog item, zero
crashes, bad cells flagged (bad_rate/bad_date), unknown items get a
did-you-mean suggestion where one exists.
"""

import csv
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from rateproof import build_graph  # noqa: E402


def main() -> int:
    rows = list(csv.DictReader(
        (ROOT / "data/adversarial_item_master.csv").open()))
    with build_graph(ROOT) as rp:
        results = rp.audit(rows)
        # Depends boundary probes (apparel Rs 2,500 threshold).
        boundary = {
            "apparel_price_2500": rp.answer(
                "shirt", "2025-10-03", price=2500)["rate"],
            "apparel_price_2501": rp.answer(
                "shirt", "2025-10-03", price=2501)["rate"],
            "apparel_no_price_depends": rp.answer(
                "shirt", "2025-10-03")["depends"],
        }
        # Authority router probe: blog text must quarantine, not set rates.
        blog = rp.ingest_document(
            "Best cheese prices! Cheese GST is only 28% now, says our blog.",
            source_type="blog")
        cheese_after_blog = rp.answer("Cheese", "2025-10-05")["rate"]

    realistic = [r for r in results
                 if r["status"] not in ("bad_rate", "bad_date")]
    matched = [r for r in realistic if r["status"] != "unknown_item"]
    summary = {
        "rows": len(results),
        "realistic_rows": len(realistic),
        "matched": len(matched),
        "match_rate": round(len(matched) / len(realistic), 4),
        "statuses": {s: sum(1 for r in results if r["status"] == s)
                     for s in sorted({r["status"] for r in results})},
        "unmatched": [{"item": r["item"], "suggestion": r.get("suggestion")}
                      for r in realistic if r["status"] == "unknown_item"],
        "depends_boundary": boundary,
        "authority_router": {"blog_status": blog["status"],
                             "cheese_rate_after_blog": cheese_after_blog},
    }
    print(json.dumps(summary, indent=2))
    for r in results:
        print(f"line {r['line']:>2} {r['status']:<14} {r['item']}"
              f" -> {r.get('matched_item', r.get('suggestion') or '-')}"
              f" correct={r.get('correct_rate')}")
    out = ROOT / "eval/results-matching.json"
    out.write_text(json.dumps(summary, indent=2) + "\n")
    ok = summary["match_rate"] >= 0.9 \
        and boundary["apparel_price_2500"] == 5.0 \
        and boundary["apparel_price_2501"] == 18.0 \
        and blog["status"] == "quarantined" \
        and cheese_after_blog == 5.0
    print("PASS" if ok else "FAIL", f"match_rate={summary['match_rate']}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
