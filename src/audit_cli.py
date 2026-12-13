"""CSV audit CLI: flag item-master lines billed at a retired GST rate.

Usage:
  .venv/bin/python src/audit_cli.py data/demo_item_master.csv
  .venv/bin/python src/audit_cli.py items.csv --date 2025-10-01 --json

Input CSV columns: item, rate, invoice_date, hsn, price (all but item/rate
optional; common header aliases like "Item Name", "GST Rate %", "HSN" are
accepted, decorated rates like "GST 18%" and Indian dates like 05/10/2025
are parsed, bad cells are flagged instead of crashing).
Output: every mismatched line with the correct date-correct rate, the
superseded rate struck through with its retirement date, and the
notification that proves it.
"""

import argparse
import csv
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from rateproof import build_graph  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("csv_path")
    ap.add_argument("--date", default=None,
                    help="default invoice date (YYYY-MM-DD) for rows without one")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--explain", action="store_true",
                    help="for flagged lines, also ask the graph+LLM "
                         "answering path (retrieve as_of + Gemini)")
    args = ap.parse_args()

    rows = list(csv.DictReader(Path(args.csv_path).open()))
    with build_graph() as rp:
        results = rp.audit(rows, default_date=args.date)
        if args.explain:
            for r in results:
                if r["status"] in ("mismatch", "depends"):
                    ans = rp.answer_llm(r["item"], r.get("invoice_date"))
                    r["llm_answer"] = {"rate": ans["rate"],
                                       "notification": ans["notification"],
                                       "graph_path": ans["graph_path"]}

    if args.json:
        print(json.dumps(results, indent=2))
        return 0

    flagged = [r for r in results if r["status"] != "ok"]
    print(f"Audited {len(results)} lines: "
          f"{len(results) - len(flagged)} ok, {len(flagged)} flagged\n")
    for r in results:
        if r["status"] == "ok":
            print(f"  line {r['line']:>2}  OK        {r['item']} @ {r['listed_rate']:g}%")
        elif r["status"] == "mismatch":
            struck = ""
            if r.get("superseded_rate") is not None:
                struck = (f"  (superseded ~~{r['superseded_rate']:g}%~~ "
                          f"retired {r['retired_on']})")
            print(f"  line {r['line']:>2}  MISMATCH  {r['item']}: listed "
                  f"{r['listed_rate']:g}%, correct {r['correct_rate']:g}%"
                  f"{struck}")
            print(f"             proof: {r['path']}")
            if r.get("llm_answer"):
                print(f"             graph+LLM: rate {r['llm_answer']['rate']} "
                      f"({r['llm_answer']['notification']})")
        elif r["status"] == "depends":
            print(f"  line {r['line']:>2}  DEPENDS   {r['item']}: {r['correct_rate']}")
            print(f"             proof: {r['path']}")
        elif r["status"] == "bad_rate":
            print(f"  line {r['line']:>2}  BAD_RATE  {r['item']}: "
                  f"rate cell {r.get('raw_rate')!r} is not a number")
        elif r["status"] == "bad_date":
            print(f"  line {r['line']:>2}  BAD_DATE  {r['item']}: "
                  f"date cell {r.get('raw_date')!r} is not a valid date")
        elif r["status"] == "no_graph_answer":
            print(f"  line {r['line']:>2}  NO_ANSWER {r['item']} "
                  f"(matched {r.get('matched_item')}, graph has no rate "
                  f"for that date)")
        else:
            hint = (f" - did you mean {r['suggestion']}?"
                    if r.get("suggestion") else " (not in the audited slice)")
            print(f"  line {r['line']:>2}  UNKNOWN   {r['item']}{hint}")
    print("\nRateProof is an audit aid, not tax advice. Verify against the "
          "current notification and your CA before changing billing.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
