"""Command line for archival checksums, verification and verified backups.

    python -m capture.archive checksum SESSION...
    python -m capture.archive verify SESSION... [--backup DIR] [--older-than DAYS]
    python -m capture.archive backup SESSION... --to DIR [--repair]
    python -m capture.archive status SESSION...

Use ``--library DIR`` in place of session paths to act on every session in a
recordings folder. Exit status: 0 everything passed, 1 an integrity problem
was found, 2 the operation could not be carried out.
"""

import argparse
import sys
from pathlib import Path

from . import history
from .backup import (
    BackupError,
    SourceIntegrityError,
    archive_state,
    backup_session,
    refresh_working_file,
    verify_backup,
)
from .manifest import MANIFEST_NAME, ManifestError, ManifestMissing, NoMasters, generate_manifest
from .verify import find_sessions, last_verification, verification_due, verify_session

OK, INTEGRITY, OPERATIONAL = 0, 1, 2


def _parser():
    parser = argparse.ArgumentParser(
        prog="python -m capture.archive", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    commands = parser.add_subparsers(dest="command", required=True)

    def command(name, text):
        sub = commands.add_parser(name, help=text)
        sub.add_argument("sessions", nargs="*", type=Path, help="Session folders")
        sub.add_argument("--library", type=Path, help="Act on every session in this recordings folder")
        return sub

    command("checksum", "Create SHA-256 checksums for completed masters (existing entries never change)")
    verify = command("verify", "Check masters against their recorded checksums")
    verify.add_argument(
        "--backup",
        type=Path,
        metavar="DIR",
        help="Check the backup copies in DIR against each session's checksums instead",
    )
    verify.add_argument(
        "--older-than",
        type=float,
        metavar="DAYS",
        help="Only check sessions with no passing check in the last DAYS days",
    )
    backup = command("backup", "Copy sessions to backup storage and verify the copies")
    backup.add_argument("--to", type=Path, required=True, metavar="DIR", help="Backup folder (must exist)")
    backup.add_argument(
        "--repair", action="store_true", help="Replace damaged backup files; the damaged copies are kept alongside"
    )
    backup.add_argument(
        "--include-derivatives",
        action="store_true",
        help="Also copy derivatives/ and previews/, which can be regenerated",
    )
    command("status", "Show checksum, verification and backup state")
    return parser


def _checksum(session, args):
    result = generate_manifest(session)
    if result.added:
        print(f"{session}: checksummed {', '.join(result.added)}")
    else:
        print(f"{session}: checksums already recorded for all {len(result.existing)} files")
    return OK


def _verify(session, args):
    if args.older_than is not None and not args.backup and not verification_due(session, args.older_than):
        print(f"{session}: checked within the last {args.older_than:g} days, skipped")
        return OK
    result = verify_backup(session, args.backup) if args.backup else verify_session(session)
    print(f"{result.location}: {result.result.upper()}. {result.summary()}")
    if not result.history_recorded:
        print(f"{session}: warning: this result could not be saved to the verification history", file=sys.stderr)
    return OK if result.passed else INTEGRITY


def _backup(session, args):
    created = generate_manifest(session).added
    if created:
        print(f"{session}: no checksums existed for {', '.join(created)}; created them now")
    result = backup_session(session, args.to, repair=args.repair, include_reproducible=args.include_derivatives)
    print(
        f"{session} -> {result.destination}: {result.result.upper()}. "
        f"{len(result.copied)} copied ({result.bytes_copied:,} bytes), "
        f"{len(result.already_present)} already present. {result.verification.summary()}"
    )
    for item in result.repaired:
        print(f"  repaired {item['path']}; damaged copy kept as {item['damaged_copy_kept_as']}")
    return OK if result.passed else INTEGRITY


def _store_state(session, args):
    """Keep session.json's archive state, and the backup's copy of it, in step with the history."""
    from ..recording import preservation  # Imported late: the recorder side imports this package.

    warning = preservation.sync_archive_state(session)
    try:
        if warning is None and args.command == "backup":
            refresh_working_file(session, args.to)
    except (BackupError, ManifestError, OSError) as error:
        warning = f"Could not refresh session.json in the backup ({error})."
    if warning:
        print(f"{session}: warning: {warning}", file=sys.stderr)


def _status(session, args):
    own = last_verification(session)
    generated = history.events(session, "generate")
    print(f"{session}:")
    if generated:
        checksums = f"recorded {generated[0]['at']}"
    else:
        checksums = "recorded" if (session / MANIFEST_NAME).is_file() else "none"
    print(f"  checksums: {checksums}")
    print(f"  last check: {own['at'] + ' ' + own['result'] if own else 'never'}")
    print(f"  archive state: {archive_state(session)}")
    return OK


def main(argv=None):
    args = _parser().parse_args(argv)
    sessions = list(args.sessions)
    try:
        if args.library:
            sessions += find_sessions(args.library)
    except OSError as error:
        print(f"error: {error}", file=sys.stderr)
        return OPERATIONAL
    if not sessions:
        print("error: no sessions given or found", file=sys.stderr)
        return OPERATIONAL
    action = {"checksum": _checksum, "verify": _verify, "backup": _backup, "status": _status}[args.command]
    worst = OK
    for session in sessions:
        try:
            code = action(session, args)
        except SourceIntegrityError as error:
            print(f"{session}: FAILED. {error}", file=sys.stderr)
            code = INTEGRITY
        except ManifestMissing:
            print(f"{session}: no checksums recorded yet; run the checksum command first", file=sys.stderr)
            code = OPERATIONAL
        except (BackupError, ManifestError, NoMasters, OSError) as error:
            print(f"{session}: error: {error}", file=sys.stderr)
            code = OPERATIONAL
        except KeyboardInterrupt:
            print("Interrupted; existing files were left as they were.", file=sys.stderr)
            return OPERATIONAL
        if args.command == "backup" or getattr(args, "backup", None):
            _store_state(session, args)
        worst = max(worst, code) if INTEGRITY not in (worst, code) else INTEGRITY
    return worst
