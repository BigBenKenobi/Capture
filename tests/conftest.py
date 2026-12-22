"""Shared test configuration.

Tests marked ``hardware`` or ``vhs`` cannot run in the cloud. Unless explicitly enabled
they are skipped with a PENDING reason and listed in the terminal summary, so a green run
never reads as hardware or tape verification.
"""

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

PENDING = {
    "hardware": ("--hardware", "PENDING: needs the Fedora workstation and USB-Live2 (run with --hardware)"),
    "vhs": ("--vhs", "PENDING: needs a VHS deck and tape (run with --vhs)"),
}


def pytest_addoption(parser):
    parser.addoption("--hardware", action="store_true", help="run tests that need the USB-Live2")
    parser.addoption("--vhs", action="store_true", help="run tests that need a VHS deck and tape")


def pytest_collection_modifyitems(config, items):
    for item in items:
        for marker, (option, reason) in PENDING.items():
            if marker in item.keywords and not config.getoption(option):
                item.add_marker(pytest.mark.skip(reason=reason))


def pytest_terminal_summary(terminalreporter):
    pending = [
        report
        for report in terminalreporter.stats.get("skipped", [])
        if isinstance(report.longrepr, tuple) and "PENDING:" in report.longrepr[2]
    ]
    if pending:
        terminalreporter.section("pending hardware / VHS verification")
        for report in pending:
            terminalreporter.write_line(f"PENDING  {report.nodeid}")
        terminalreporter.write_line(f"{len(pending)} test(s) NOT run here; passing cloud tests do not verify hardware.")
