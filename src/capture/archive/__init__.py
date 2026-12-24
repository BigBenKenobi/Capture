"""Archival integrity: SHA-256 manifests, verification history and verified backups.

These checks answer "has a stored file changed since it was checksummed?".
They are independent of the capture content audit, which answers "does the
master hold exactly what the capture device delivered?".
"""

from ._io import Cancelled, FileChanged
from .backup import (
    BackupConflict,
    BackupError,
    BackupPlan,
    BackupResult,
    InsufficientSpace,
    SourceIntegrityError,
    archive_state,
    backup_session,
    plan_backup,
    refresh_working_file,
    verify_backup,
)
from .manifest import (
    MANIFEST_NAME,
    ManifestError,
    ManifestMissing,
    ManifestResult,
    NoMasters,
    generate_manifest,
    read_manifest,
)
from .reminder import Due, due_sessions
from .verify import (
    FileResult,
    VerifyResult,
    find_sessions,
    last_verification,
    total_bytes,
    verification_due,
    verify_session,
)

__all__ = [
    "MANIFEST_NAME",
    "BackupConflict",
    "BackupError",
    "BackupPlan",
    "BackupResult",
    "Cancelled",
    "Due",
    "FileChanged",
    "FileResult",
    "InsufficientSpace",
    "ManifestError",
    "ManifestMissing",
    "ManifestResult",
    "NoMasters",
    "SourceIntegrityError",
    "VerifyResult",
    "archive_state",
    "backup_session",
    "due_sessions",
    "find_sessions",
    "generate_manifest",
    "last_verification",
    "plan_backup",
    "read_manifest",
    "refresh_working_file",
    "total_bytes",
    "verification_due",
    "verify_backup",
    "verify_session",
]
