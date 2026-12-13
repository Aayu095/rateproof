#!/usr/bin/env python3
"""Download Supersede-Bench at the pinned revision (make data).

Fresh clone -> `make data` -> `make eval` works without manual steps.
Files land in data/supersede-rfc/ (gitignored, ~18 MB). Row counts are
verified against data/README.md after download.
"""

import json
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REVISION = "14672b69b16f0a166d4f754572fe816004e5f159"
BASE = ("https://huggingface.co/datasets/hatoum/supersede-rfc/resolve/"
        f"{REVISION}")
FILES = {
    "corpus/corpus.jsonl": 9852,
    "lineage/dev.jsonl": 504,
    "lineage/test.jsonl": 1039,
    "queries/dev.jsonl": 735,
    "queries/test.jsonl": 1511,
    "questions/dev.jsonl": 20,
    "questions/test.jsonl": 49,
    "pairs/dev.jsonl": 36459,
    "pairs/test.jsonl": 83931,
}


def main() -> int:
    dest = ROOT / "data" / "supersede-rfc"
    for rel, expected in FILES.items():
        path = dest / rel
        if path.exists():
            rows = sum(1 for l in path.read_text().splitlines() if l.strip())
            if rows == expected:
                print(f"ok (cached) {rel}: {rows} rows")
                continue
        path.parent.mkdir(parents=True, exist_ok=True)
        url = f"{BASE}/{rel}"
        print(f"downloading {rel} ...")
        with urllib.request.urlopen(url, timeout=300) as resp:
            path.write_bytes(resp.read())
        rows = sum(1 for l in path.read_text().splitlines() if l.strip())
        status = "ok" if rows == expected else f"MISMATCH expected {expected}"
        print(f"{status} {rel}: {rows} rows")
        if rows != expected:
            return 1
    print("dataset ready at pinned revision", REVISION)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
