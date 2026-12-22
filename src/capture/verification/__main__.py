"""``python -m capture.verification <session folder>``"""

import argparse
import subprocess
import sys
from pathlib import Path

from .session import CannotVerify, verify_session


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m capture.verification", description=__doc__)
    parser.add_argument("session", type=Path, help="Recording session folder")
    args = parser.parse_args(argv)
    try:
        report = verify_session(args.session)
    except CannotVerify as error:
        print(error, file=sys.stderr)
        return 1
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"The check could not run: {error}", file=sys.stderr)
        return 1
    print(f"Automatic checks: {str(report.get('automatic_checks', 'unknown')).upper()}")
    for error in report.get("errors", []):
        print(f"  - {error}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
