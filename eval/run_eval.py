"""make eval entry point: reruns every reported number.

Currently reruns the Supersede-Bench baseline arms. GST arm and graph arm
are added here as they land; nothing is reported that this script cannot
reproduce.
"""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def run(script: str) -> int:
    path = ROOT / script
    if not path.exists():
        print(f"SKIP {script} (not present yet)")
        return 0
    print(f"== {script} ==")
    return subprocess.call([sys.executable, str(path)], cwd=ROOT)


def main() -> int:
    code = run("eval/baseline_supersede.py")
    code |= run("eval/baseline_gst.py")
    code |= run("eval/graph_eval.py")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
