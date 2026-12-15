"""Run omp-eval's conformance checks and fuzz suite against the vault store."""

from __future__ import annotations

import json
import sys
from pathlib import Path

here = Path(__file__).resolve().parent
sys.path.insert(0, str(here))
sys.path.insert(0, sys.argv[1])

from omp_eval.conformance import run_conformance_suite, run_fuzz_suite  # noqa: E402
from omp_eval_vault import VaultForOmpEval  # noqa: E402

report = run_conformance_suite(VaultForOmpEval, store_name="VaultStore").to_dict()
fuzz = run_fuzz_suite(VaultForOmpEval, seed=1337, bundle_count=250)
out = {"conformance": report, "fuzz": fuzz}
dest = Path(sys.argv[2]) if len(sys.argv) > 2 else here / "omp-eval-results.json"
dest.write_text(json.dumps(out, indent=2, default=str), encoding="utf-8")
for check in report["checks"]:
    print(f"{check['status']:5} {check["check_id"]:8} {check['name']}: {check['detail'][:150]}")
print(json.dumps(report.get("summary_by_profile"), indent=1))
print(json.dumps({k: v for k, v in fuzz.items() if k != "cases"}, indent=1, default=str)[:2000])
