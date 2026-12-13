"""Supersede smoke test against a real HydraDB node.

Same schema and checks as src/smoke_test.py, but the store is
HydraDBStore over Bolt instead of embedded Kuzu. Start a local
open-source HydraDB graph-node first (see docs/backend-notes.md), then:

    GRAPH_AUTH_TOKEN_FILE=/path/to/auth-token \
        .venv/bin/python src/hydradb_smoke_test.py

HYDRADB_URI overrides bolt://127.0.0.1:7687; SELFGRAPH_AUTH may carry
the token directly instead of a token file. Each run uses a fresh
namespace so reruns do not collide with earlier data.
"""

import os
import time
from pathlib import Path

from selfgraph import HydraDBStore, SyncSelfGraph

from smoke_test import QUESTION, SCHEMA, rate_of


def main() -> int:
    token = os.environ.get("SELFGRAPH_AUTH", "")
    token_file = os.environ.get("GRAPH_AUTH_TOKEN_FILE", "")
    if not token and token_file:
        token = Path(token_file).read_text().strip()
    uri = os.environ.get("HYDRADB_URI", "bolt://127.0.0.1:7687")
    namespace = "smoke-" + time.strftime("%Y%m%d%H%M%S")
    print(f"== supersede smoke test on HydraDB ({uri}, namespace {namespace}) ==")
    checks = []
    store = HydraDBStore(uri, auth=token or None)
    with SyncSelfGraph(
        store=store, namespace=namespace, schema=SCHEMA,
        contradiction="supersede",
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
        for label, result, expected in [
            ("as_of 2025-09-10 (pre-change invoice)",
             graph.retrieve(QUESTION, as_of="2025-09-10"), "rate:18"),
            ("as_of 2025-10-01 (post-change invoice)",
             graph.retrieve(QUESTION, as_of="2025-10-01"), "rate:5"),
            ("current", graph.retrieve(QUESTION), "rate:5"),
        ]:
            got = rate_of(result)
            ok = got == expected
            checks.append(ok)
            print(f"{'PASS' if ok else 'FAIL'}  {label}: got {got}, "
                  f"expected {expected}")
    print()
    print("HYDRADB SMOKE TEST:", "PASS" if all(checks) else "FAIL")
    return 0 if all(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
