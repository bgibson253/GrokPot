"""Capture pytest outcome/signature without changing backend tests or xfail rules."""
import json
import os
from pathlib import Path

reports = []


def pytest_runtest_logreport(report):
    if report.failed:
        crash = getattr(report.longrepr, "reprcrash", None)
        reports.append({"nodeid": report.nodeid, "phase": report.when,
                        "message": crash.message if crash else str(report.longrepr)})


def pytest_collectreport(report):
    if report.failed:
        reports.append({"nodeid": report.nodeid, "phase": "collection", "message": str(report.longrepr)})


def pytest_sessionfinish(session, exitstatus):
    Path(os.environ["AGENTDESK_CHECK_REPORT"]).write_text(json.dumps({
        "exitstatus": int(exitstatus), "collected": session.testscollected, "failures": reports,
    }))
