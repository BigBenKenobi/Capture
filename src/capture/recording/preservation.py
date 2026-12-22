"""Record provenance and archival checksums around a capture.

The engine and the app window call these beside the lifecycle calls: once when the
session folder exists and the capture command is known, and once after the post-capture
check. Like the lifecycle, nothing here may stop or fail a recording: every problem comes
back as a warning string and is also written to the application log.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

from .. import archive, provenance
from ..metadata.session import load_session, update_state
from ..metadata.states import ArchiveState, RecordingState

PathLike = str | os.PathLike[str]
log = logging.getLogger("capture.archive")


def capture_started(folder: PathLike, command: list[str], args: Any, origin: float) -> str | None:
    """Save provenance before recording begins, so an interrupted capture still has it."""
    try:
        synthetic = bool(getattr(args, "synthetic", False))
        record = provenance.begin_provenance(
            command,
            video_device=getattr(args, "video", None),
            audio_device=getattr(args, "audio", None),
            video_input=None if synthetic else getattr(args, "input", None),
            started_at=origin,
            synthetic=synthetic,
            calibration_profile=getattr(args, "calibration_profile", None),
            extra_settings={
                name: getattr(args, name)
                for name in ("field_order", "duration", "stall_after", "stall_every", "meter")
                if hasattr(args, name)
            },
        )
        provenance.write_provenance(folder, record)
    except Exception as error:  # Provenance must never cost a recording.
        log.exception("Could not save capture provenance for %s", folder)
        return f"Could not save capture provenance ({error})."
    return None


def _complete_provenance(folder: PathLike, report: dict[str, Any], origin: float | None) -> None:
    record = provenance.read_provenance(folder)
    if record is None:
        raise ValueError("provenance.json is missing or damaged; it was not rewritten")
    seconds = report.get("elapsed_seconds", report.get("capture_seconds"))
    ended = origin + seconds if origin is not None and isinstance(seconds, int | float) else None
    warnings = [str(item) for item in report.get("capture_warnings", [])]
    finished = provenance.finish_provenance(
        record, ended_at=ended, warnings=warnings, verification=provenance.verification_summary(report)
    )
    provenance.write_provenance(folder, finished)


def capture_checked(folder: PathLike, report: dict[str, Any], origin: float | None = None) -> list[str]:
    """After the post-capture check: complete provenance and checksum the master.

    The checksum is made whatever the check concluded, so that a master is protected
    from later change even when its capture audit failed. A recording still marked as
    in progress is not checksummed. Returns warnings; an empty list means all was saved.
    """
    warnings: list[str] = []
    try:
        _complete_provenance(folder, report, origin)
    except Exception as error:
        log.exception("Could not complete capture provenance for %s", folder)
        warnings.append(f"Could not complete capture provenance ({error}).")
    try:
        if load_session(folder, live=True).state.recording is RecordingState.RECORDING:
            warnings.append("Checksums were not created because the recording is not marked as finished.")
        else:
            created = archive.generate_manifest(folder).added
            if created:
                log.info("Checksummed %s in %s", ", ".join(created), folder)
    except archive.NoMasters:
        warnings.append("No master file was saved, so there is nothing to checksum.")
    except Exception as error:
        log.exception("Could not create checksums for %s", folder)
        warnings.append(f"Could not create archival checksums ({error}).")
    return warnings


def sync_archive_state(folder: PathLike) -> str | None:
    """Store the archive state shown by the verification history in session.json."""
    try:
        if not (Path(folder) / "session.json").is_file():
            return None  # A bare folder of masters: there is no session record to update.
        state = ArchiveState(archive.archive_state(folder))
        update_state(folder, reason="archive history", live=False, archive=state)
    except Exception as error:
        log.exception("Could not update the archive state of %s", folder)
        return f"Could not update the archive state ({error})."
    return None
