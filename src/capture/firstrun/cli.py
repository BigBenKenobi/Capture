"""``capture setup-check``: the first-run checks from a terminal."""

from __future__ import annotations

import argparse
import json

from ..settings.store import SettingsStore
from . import checks


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="capture setup-check",
        description="Check that this computer is ready to record: FFmpeg, the capture device, "
        "permissions, the recording folder and free space. Nothing on the system is changed.",
    )
    parser.add_argument("--folder", help="recording folder to check (default: the one in Settings)")
    parser.add_argument(
        "--test-recording",
        action="store_true",
        help="also make a 10-second test recording (from the capture device when it is connected, "
        "otherwise of a generated signal); it is removed again when it passes",
    )
    parser.add_argument("--no-hardware", action="store_true", help="use the generated signal for the test recording")
    parser.add_argument("--technical", action="store_true", help="include technical details")
    parser.add_argument("--json", action="store_true", help="print the results as JSON")
    args = parser.parse_args(argv)

    folder = args.folder or SettingsStore.load().capture_folder()
    results = checks.run_checks(folder, with_test_recording=args.test_recording, use_hardware=not args.no_hardware)
    if args.json:
        document = {
            "overall": checks.overall(results),
            "ready_to_record": checks.ready_to_record(results),
            "checks": [result.to_dict() for result in results],
        }
        print(json.dumps(document, indent=2))
    else:
        print(checks.format_text(results, technical=args.technical), end="")
    return 1 if checks.overall(results) == checks.PROBLEM else 0
