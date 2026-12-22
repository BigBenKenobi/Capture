"""List interrupted recordings in a folder, and optionally salvage them.

python -m capture.recovery ~/Videos/Capture            # report only
python -m capture.recovery ~/Videos/Capture --recover  # salvage into recovery/attempt-NNN/
"""

import argparse
import json
import sys
from pathlib import Path

from . import RecoveryRefused, recover_session, scan_library


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("library", type=Path, help="Folder that holds the recording session folders")
    parser.add_argument("--recover", action="store_true", help="Salvage every session that needs it")
    parser.add_argument(
        "--hash-master", action="store_true", help="Also SHA-256 each master before and after (slow on long tapes)"
    )
    parser.add_argument("--json", action="store_true", help="Print the findings as JSON")
    args = parser.parse_args(argv)
    findings = scan_library(args.library)
    results = []
    for finding in findings:
        entry = finding.as_dict()
        if args.recover and finding.needs_recovery:
            try:
                entry["recovery"] = recover_session(finding.path, hash_master=args.hash_master)
            except RecoveryRefused as error:
                entry["recovery"] = {"outcome": "refused", "problems": [str(error)]}
        results.append(entry)
    if args.json:
        print(json.dumps(results, indent=2))
        return 0
    for entry in results:
        print(f"{Path(entry['path']).name}: {entry['status']} ({entry['recording_state']})")
        for problem in entry["problems"]:
            print(f"    - {problem}")
        recovery = entry.get("recovery")
        if recovery:
            print(
                f"    recovery attempt {recovery.get('attempt')}: {recovery['outcome']}, "
                f"{recovery.get('survived_seconds', 0):.1f}s survived, "
                f"content check {recovery.get('content_check', 'not run')}"
            )
            for line in recovery.get("problems", []) + recovery.get("unverifiable", []):
                print(f"      - {line}")
        elif entry["needs_recovery"]:
            print("    run again with --recover to salvage it; the master is never modified")
    if not results:
        print("No recording sessions found.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
