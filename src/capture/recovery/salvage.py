"""Salvage an interrupted recording into a separate file. The master is only ever read.

Each attempt gets its own new folder, ``recovery/attempt-NNN/``, so attempts can
be repeated and compared. The surviving packets are stream-copied (no re-encode)
into ``recovered.mkv``, which rebuilds the duration and seek index. The copy is
then fully decoded with FFV1 slice CRC checking and compared, packet by packet,
with the input audit the recorder flushed to disk while it ran.

A recovered recording is never reported as a clean capture: its recording state
is ``recovered`` and its integrity state is at best ``inconclusive``, because
nothing can prove what the device delivered after the last surviving packet.
"""

import hashlib
import itertools
import shutil
import subprocess
from fractions import Fraction
from pathlib import Path

from ..reliability._io import read_json, utc_now, write_json_atomic
from .marker import marker_status
from .matroska import container_state
from .scan import HISTORY, MASTER, RECOVERY_DIR, evidence_path

TIME_TOLERANCE = Fraction(1, 1000)  # Matroska's millisecond time base, as in the recorder's audit.
HISTORY_SCHEMA = {"schema": "capture.recovery-history", "schema_version": 1}
RECOVERY_MARGIN_BYTES = 200 * 1024 * 1024  # room for the decoded check lists and logs


class RecoveryRefused(RuntimeError):
    """Recovery was not attempted (for example, the session is still recording)."""


def sha256_file(path, chunk=4 * 1024 * 1024):
    digest = hashlib.sha256()
    with open(path, "rb") as source:
        while block := source.read(chunk):
            digest.update(block)
    return digest.hexdigest()


def fingerprint(path, full):
    status = Path(path).stat()
    result = {"bytes": status.st_size, "mtime_ns": status.st_mtime_ns}
    if full:
        result["sha256"] = sha256_file(path)
    return result


def framehash_records(path, stream):
    """Yield ``(pts, dts, duration, size, hash)`` for one track.

    Tolerates a final line cut short by a crash: reading stops there.
    """
    bases = {}
    with open(path, errors="replace") as source:
        for line in source:
            if line.startswith("#tb "):
                try:
                    index, base = line[4:].split(":")
                    bases[int(index)] = Fraction(base.strip())
                except (ValueError, ZeroDivisionError):
                    return
            elif line.strip() and not line.startswith("#"):
                parts = [part.strip() for part in line.split(",")]
                try:
                    if len(parts) != 6 or len(parts[5]) != 64 or not line.endswith("\n"):
                        return
                    if int(parts[0]) == stream:
                        base = bases[stream]
                        yield (
                            int(parts[2]) * base,
                            int(parts[1]) * base,
                            int(parts[3]) * base,
                            int(parts[4]),
                            parts[5],
                        )
                except (ValueError, KeyError):
                    return


def compare_with_audit(audit, decoded):
    """Compare the recovered footage with the surviving input audit, track by track.

    The two files end at different points after a crash, so only the part both
    cover can be checked. What lies beyond it on either side is counted, not hidden.
    """
    result = {}
    for index, track in enumerate(("video", "audio")):
        matched = audit_only = unaudited = 0
        mismatch = None
        maximum_error = Fraction(0)
        first = end = None
        audit_end = None
        for original, stored in itertools.zip_longest(
            framehash_records(audit, index), framehash_records(decoded, index)
        ):
            if original is not None:
                audit_end = original[0] + original[2]
            if stored is not None:
                first = stored[0] if first is None else first
                end = stored[0] + stored[2]
            if original is None:
                unaudited += 1
            elif stored is None:
                audit_only += 1
            elif mismatch is None:
                error = max(abs(original[position] - stored[position]) for position in (0, 1, 2))
                if original[3:] != stored[3:]:
                    mismatch = {"packet": matched, "reason": "content differs from the input audit"}
                elif error > TIME_TOLERANCE:
                    mismatch = {"packet": matched, "reason": f"timing differs by {float(error):.6f}s"}
                else:
                    matched += 1
                    maximum_error = max(maximum_error, error)
        result[track] = {
            "matched_packets": matched,
            "first_mismatch": mismatch,
            "audited_but_not_recovered_packets": audit_only,
            "recovered_but_not_audited_packets": unaudited,
            "maximum_timestamp_error": float(maximum_error),
            "recovered_first_pts": None if first is None else float(first),
            "recovered_end_pts": None if end is None else float(end),
            "audit_end_pts": None if audit_end is None else float(audit_end),
        }
    return result


def track_spans(decoded):
    spans = {}
    for index, track in enumerate(("video", "audio")):
        count, first, end = 0, None, None
        for pts, _, duration, _, _ in framehash_records(decoded, index):
            first = pts if first is None else first
            end = pts + duration
            count += 1
        spans[track] = {
            "packets": count,
            "first_pts": None if first is None else float(first),
            "end_pts": None if end is None else float(end),
            "seconds": float(end - first) if count else 0.0,
        }
    return spans


def _new_attempt_folder(session):
    root = Path(session) / RECOVERY_DIR
    root.mkdir(exist_ok=True)
    for number in itertools.count(1):
        folder = root / f"attempt-{number:03d}"
        try:
            folder.mkdir()  # Fails if it exists: an earlier attempt is never reused or overwritten.
            return number, folder
        except FileExistsError:
            continue


def _tool_version(tool):
    try:
        output = subprocess.run([tool, "-version"], capture_output=True, text=True, timeout=10).stdout
        return output.splitlines()[0] if output else None
    except (OSError, subprocess.SubprocessError):
        return None


def _record(session, entry):
    path = Path(session) / HISTORY
    history, problem = read_json(path)
    if problem and problem != "missing":
        # Keep the damaged history beside the new one rather than discarding evidence.
        for number in itertools.count(1):
            aside = path.with_name(f"{path.name}.damaged-{number}")
            if not aside.exists():
                shutil.copy2(path, aside)
                break
    if not isinstance(history, dict) or not isinstance(history.get("attempts"), list):
        history = {**HISTORY_SCHEMA, "attempts": []}
    history["attempts"].append(entry)
    write_json_atomic(path, history)


def recover_session(session, *, ffmpeg="ffmpeg", hash_master=False, timeout=None):
    """Attempt one recovery of ``session`` and return the attempt's report.

    ``hash_master`` also takes a SHA-256 of the master before and after, proving
    byte-for-byte that it was not changed. Size and modification time are always
    compared. Raises :class:`RecoveryRefused` only when nothing was attempted.
    """
    session = Path(session)
    master = session / MASTER
    if marker_status(session)[0] == "live":
        raise RecoveryRefused("This session is still being recorded.")
    state = container_state(master)
    if state["state"] not in ("missing", "empty"):
        # The recovered copy is as large as the master. Refuse before writing anything, so a
        # full disk is not left with a useless partial copy beside the recording.
        needed = master.stat().st_size + RECOVERY_MARGIN_BYTES
        free = shutil.disk_usage(session).free
        if free < needed:
            raise RecoveryRefused(
                f"Not enough free space to recover this recording: {free / 1e9:.1f} GB free, about "
                f"{needed / 1e9:.1f} GB needed. Free some space on this disk and try again; the recording "
                "itself has not been changed."
            )
    number, folder = _new_attempt_folder(session)
    entry = {
        "attempt": number,
        "started": utc_now(),
        "folder": str(folder.relative_to(session)),
        "ffmpeg": _tool_version(ffmpeg),
        "master_state": state["state"],
        "outcome": "failed",
        "recording_state": "interrupted",
        "integrity_state": "failed",
        "clean_uninterrupted_capture": False,
        "problems": [],
        "unverifiable": [],
    }
    try:
        if state["state"] in ("missing", "empty"):
            entry["problems"].append("There is no master data to recover.")
            return entry
        before = fingerprint(master, hash_master)
        entry["master_before"] = before
        _salvage(session, master, folder, entry, ffmpeg, timeout)
        after = fingerprint(master, hash_master)
        entry["master_after"] = after
        entry["master_unchanged"] = before == after
        if not entry["master_unchanged"]:
            entry["outcome"], entry["integrity_state"] = "failed", "failed"
            entry["problems"].append("The master file changed during recovery; do not trust this attempt.")
        return entry
    except (OSError, subprocess.SubprocessError) as error:
        entry["problems"].append(f"Recovery could not finish: {error}")
        return entry
    finally:
        entry["finished"] = utc_now()
        try:
            write_json_atomic(folder / "recovery.json", entry)
            _record(session, entry)
        except OSError as error:  # e.g. the disk that failed is still full or read-only
            entry["problems"].append(f"The recovery record could not be saved: {error}")


def _salvage(session, master, folder, entry, ffmpeg, timeout):
    recovered = folder / "recovered.mkv"
    decoded = folder / "recovered.framehash"
    # -n: never overwrite. -c copy: the surviving FFV1 and PCM packets, bit for bit.
    remux = [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-nostats",
        "-loglevel",
        "info",
        "-n",
        "-copyts",
        "-err_detect",
        "ignore_err",
        "-i",
        str(master),
        "-map",
        "0",
        "-c",
        "copy",
        "-avoid_negative_ts",
        "disabled",
        str(recovered),
    ]
    entry["remux_command"] = remux
    with (folder / "remux.log").open("wb") as log:
        code = subprocess.run(remux, stdout=subprocess.DEVNULL, stderr=log, timeout=timeout).returncode
    if container_state(recovered)["state"] != "finalized":
        entry["problems"].append(f"FFmpeg could not rebuild a readable file (exit status {code}).")
        return
    if code:
        entry["problems"].append(f"FFmpeg reported errors while copying (exit status {code}); see remux.log.")

    def decode(strict, target, log_name):
        command = [
            ffmpeg,
            "-hide_banner",
            "-nostdin",
            "-nostats",
            "-loglevel",
            "info",
            "-n",
            "-copyts",
            *(["-xerror", "-err_detect", "crccheck+explode"] if strict else ["-err_detect", "crccheck"]),
            "-i",
            str(recovered),
            "-map",
            "0:v:0",
            "-map",
            "0:a:0",
            "-c:v",
            "rawvideo",
            "-threads:v",
            "1",
            "-pix_fmt",
            "yuv422p",
            "-fps_mode",
            "passthrough",
            "-enc_time_base:v",
            "1:1000000",
            "-c:a",
            "pcm_s16le",
            "-avoid_negative_ts",
            "disabled",
            "-f",
            "framehash",
            "-hash",
            "sha256",
            str(target),
        ]
        with (folder / log_name).open("wb") as log:
            return subprocess.run(command, stdout=subprocess.DEVNULL, stderr=log, timeout=timeout).returncode

    decode_clean = decode(True, decoded, "decode.log") == 0
    if not decode_clean:
        # Keep going past damage so the report can still say how much is readable.
        decoded = folder / "recovered-lenient.framehash"
        decode(False, decoded, "decode-lenient.log")
        entry["problems"].append("Parts of the recovered file failed FFV1 CRC or decoding; see decode.log.")
    entry["decode_clean"] = decode_clean
    entry["recovered_file"] = str(recovered.relative_to(session))
    entry["recovered_bytes"] = recovered.stat().st_size
    entry["recovered_sha256"] = sha256_file(recovered)
    spans = track_spans(decoded) if decoded.exists() else {}
    entry["survived"] = spans
    entry["survived_seconds"] = min((span["seconds"] for span in spans.values()), default=0.0)
    if not spans or not spans["video"]["packets"]:
        entry["problems"].append("No complete video frame survived.")
        return
    entry["outcome"], entry["recording_state"] = "recovered", "recovered"

    audit = evidence_path(session, "source.framehash")
    if not audit.exists():
        entry["audit"] = None
        entry["content_check"] = "no_audit_evidence"
        entry["unverifiable"].append(
            "The input audit (source.framehash) is missing, so the recovered "
            "picture and sound cannot be compared with what was captured."
        )
    else:
        comparison = entry["audit"] = compare_with_audit(audit, decoded)
        mismatches = [track for track, value in comparison.items() if value["first_mismatch"]]
        matched = sum(value["matched_packets"] for value in comparison.values())
        entry["content_check"] = "mismatch" if mismatches else "matches_input_audit" if matched else "no_audit_evidence"
        for track, value in comparison.items():
            if value["first_mismatch"]:
                entry["problems"].append(
                    f"Recovered {track} stops matching the input audit at packet "
                    f"{value['first_mismatch']['packet']}: {value['first_mismatch']['reason']}."
                )
            if value["audited_but_not_recovered_packets"]:
                lost = (value["audit_end_pts"] or 0) - (value["recovered_end_pts"] or 0)
                entry["unverifiable"].append(
                    f"{value['audited_but_not_recovered_packets']} {track} packets (about {max(lost, 0):.2f}s) "
                    "reached the recorder but not the master file."
                )
            if value["recovered_but_not_audited_packets"]:
                entry["unverifiable"].append(
                    f"The last {value['recovered_but_not_audited_packets']} recovered {track} packets are "
                    "newer than the surviving input audit and cannot be compared with it."
                )
    for name, meaning in (
        ("report.json", "there is no shutdown or stop-time evidence"),
        ("packets.jsonl", "stored packet timing was not observed to the end"),
        ("audio-clock.txt", "the audio device clock cannot be checked"),
    ):
        if not evidence_path(session, name).exists():
            entry["unverifiable"].append(f"{name} is missing: {meaning}.")
    entry["unverifiable"].append(
        "Nothing recorded after the last surviving packet can be recovered or "
        "accounted for; the recording is incomplete."
    )
    entry["integrity_state"] = "failed" if entry["content_check"] == "mismatch" or not decode_clean else "inconclusive"
