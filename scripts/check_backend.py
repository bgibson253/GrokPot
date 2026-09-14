#!/usr/bin/env python3
"""Run backend tests in a temporary data dir; distinguish baseline from new failures."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


def classify(report, baseline, process_code):
    if process_code not in (0, 1) or report.get("exitstatus") != process_code or not report.get("collected"):
        print("FAIL backend pytest: interrupted, no tests collected, or incomplete report.")
        return 1
    failures = report.get("failures")
    if not isinstance(failures, list) or bool(failures) != (process_code == 1):
        print("FAIL backend pytest: missing or inconsistent failure evidence.")
        return 1
    allowed = {(item["nodeid"], item["phase"], item["message"]) for item in baseline["failures"]}
    known, new = [], []
    for failure in failures:
        key = (failure.get("nodeid"), failure.get("phase"), failure.get("message"))
        (known if key in allowed else new).append(failure)
    for failure in known:
        print(f"KNOWN BASELINE backend pytest: {failure['nodeid']} [{failure['phase']}]")
    for failure in new:
        print(f"NEW/UNCLASSIFIED FAILURE backend pytest: {failure['nodeid']} [{failure['phase']}] (not an exact approved baseline signature)")
    if new:
        return 1
    if known:
        print(f"BASELINE REMAINS: {len(known)} backend failure(s); gate exits 2, never a silent pass.")
        return 2
    if process_code != 0:
        return 1
    print("PASS backend pytest: no failures, including any previously recorded baseline cases.")
    return 0


def main():
    root = Path(__file__).resolve().parent.parent
    baseline_path = root / "scripts/backend-baseline.json"
    try:
        baseline = json.loads(baseline_path.read_text())
        with tempfile.TemporaryDirectory(prefix="agentdesk-check-") as scratch:
            report_path = Path(scratch) / "pytest-report.json"
            env = os.environ.copy()
            # A calling agent may have a skill selected; tests get no inherited tool context.
            env.pop("AGENTDESK_SKILL_DIR", None)
            env.pop("AGENTDESK_SKILLS_DIR", None)
            env.update(AGENTDESK_DATA_DIR=str(Path(scratch) / "data"),
                       AGENTDESK_CHECK_REPORT=str(report_path), PYTHONDONTWRITEBYTECODE="1",
                       PYTHONPATH=str(root / "scripts") + os.pathsep + str(root / "backend"),
                       PYTEST_ADDOPTS="")
            result = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                                     "-p", "check_pytest_plugin"], cwd=root / "backend", env=env)
            report = json.loads(report_path.read_text())
            return classify(report, baseline, result.returncode)
    except (OSError, ValueError, KeyError, TypeError):
        print("FAIL backend pytest: report/baseline unavailable or malformed; inspect the pytest output and scripts/backend-baseline.json.")
        return 1


if __name__ == "__main__":
    sys.exit(main())
