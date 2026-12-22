"""Command-line calibration tools: ``python -m capture.calibration <command>``.

Every command reads recordings only. ``--save`` adds evidence files beside a session;
nothing ever writes to a master.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path

from ..events import Timeline
from . import audio_sync, field_order, media, profiles, scan, synthetic
from . import session as calibration_session


def _locate(target: str) -> tuple[Path, Path]:
    """``(recording, session folder)`` for a session folder or a recording file."""
    path = Path(target)
    if path.is_dir():
        if not (path / "master.mkv").exists():
            raise media.MediaError(f"{path} has no master.mkv.")
        return path / "master.mkv", path
    if not path.exists():
        raise media.MediaError(f"{path} does not exist.")
    return path, path.parent


def _progress(label):
    def show(done, total):
        print(f"\r{label}: {done}/{total}", end="" if done < total else "\n", file=sys.stderr, flush=True)

    return show


def command_field_order(args) -> int:
    recording, session = _locate(args.recording)
    analysis = field_order.analyse_file(recording, args.windows, args.window_seconds, progress=_progress("Analysing"))
    overrides = profiles.load_overrides(session)
    decision = field_order.decide(analysis, overrides.field_order)
    if args.json:
        print(json.dumps({"analysis": analysis.to_dict(), "decision": decision.to_dict()}, indent=2))
    else:
        print(f"Measured field order: {analysis.order.upper()} (confidence: {analysis.confidence_label})")
        print(f"  {analysis.reason}")
        print(f"  Container flag: {analysis.container_tag} (a claim by the driver, not evidence)")
        print(
            f"Decision: {decision.order.upper()} from {decision.source.replace('_', ' ')}"
            f"{' — needs review' if decision.needs_review else ''}"
        )
        print(f"  {decision.explanation}")
    if args.save:
        saved = profiles.save_evidence(session, "field-order", {**analysis.to_dict(), "recording": recording.name})
        print(f"Evidence saved to {saved}", file=sys.stderr)
    return 0 if analysis.conclusive else 2


def command_set_field_order(args) -> int:
    _, session = _locate(args.recording)
    overrides = profiles.load_overrides(session)
    overrides.field_order = None if args.order == "auto" else args.order
    if args.note:
        overrides.note = args.note
    print(f"Saved to {profiles.save_overrides(session, overrides)}")
    return 0


def command_sync(args) -> int:
    recording, session = _locate(args.recording)
    tolerance = audio_sync.SyncTolerance(
        args.early_ms, args.late_ms, "EBU R37 default" if (args.early_ms, args.late_ms) == (40.0, 60.0) else "custom"
    )
    if args.pair:
        pairs = []
        for item in args.pair:
            try:
                video, audio = (float(part) for part in item.split(","))
            except ValueError:
                raise media.MediaError(f"--pair needs VIDEO_SECONDS,AUDIO_SECONDS, not “{item}”.") from None
            pairs.append((video, audio))
        info = media.probe(recording)
        measurement = audio_sync.measure_manual(pairs, info.duration, tolerance, float(1000 / info.fps))
    else:
        measurement = audio_sync.measure_file(
            recording,
            0 if args.whole else args.windows,
            args.window_seconds,
            args.field_order,
            tolerance,
            progress=_progress("Measuring"),
        )
    if args.json:
        print(json.dumps(measurement.to_dict(), indent=2))
    else:
        print(
            f"Sync: {measurement.verdict.replace('_', ' ')} ({measurement.condition}, "
            f"confidence: {measurement.confidence_label}, {measurement.pair_count} cue pairs)"
        )
        print(f"  {measurement.explanation}")
        if measurement.offset_ms is not None:
            print(
                f"  Offset at start: {measurement.offset_ms:+.1f} ms ± {measurement.offset_uncertainty_ms:.1f} "
                "(audio minus video; positive is late audio)"
            )
        if measurement.drift_ppm is not None:
            print(
                f"  Drift: {measurement.drift_ppm:+.2f} ppm = {measurement.drift_ms_per_hour:+.1f} ms per hour "
                f"(± {measurement.drift_uncertainty_ms:.1f} ms over the recording)"
            )
        for window in measurement.windows:
            print(f"  {window['window']}: {window['median_offset_ms']:+.1f} ms from {window['pairs']} pairs")
        if measurement.condition in ("constant", "drift") and measurement.verdict == "correction_required":
            correction = audio_sync.SyncCorrection.from_measurement(measurement)
            print(f"  {correction.describe()} Filters: {','.join(correction.audio_filters())}")
    if args.save:
        saved = calibration_session.record_sync(session, measurement, recording.name)
        print(f"Evidence saved to {saved}", file=sys.stderr)
    return {"verified": 0, "correction_required": 1}.get(measurement.verdict, 2)


def command_scan(args) -> int:
    _, session = _locate(args.session)
    last = {}

    def progress(stage, fraction):
        percent = int(fraction * 100)
        if last.get(stage) != percent and percent % 5 == 0:
            last[stage] = percent
            print(f"\rScanning {stage}: {percent}%", end="", file=sys.stderr, flush=True)

    log = scan.scan_session(session, picture=not args.no_picture, progress=progress)
    calibration_session.record_signal_quality(session)
    print(file=sys.stderr)
    print(Timeline(session).report("text"), end="")
    return 0 if not log.problems else 2


def command_events(args) -> int:
    _, session = _locate(args.session)
    timeline = Timeline(session)
    if args.output:
        print(f"Report written to {timeline.export(args.output, args.format)}")
    else:
        print(timeline.report(args.format or "text"), end="")
    return 0


def command_bookmark(args) -> int:
    _, session = _locate(args.session)
    bookmark = Timeline(session).add_bookmark(args.seconds, args.note)
    print(f"Bookmark {bookmark.id} added at {args.seconds:.3f} s.")
    return 0


def command_review_clips(args) -> int:
    recording, session = _locate(args.recording)
    folder = Path(args.output) if args.output else profiles.calibration_folder(session) / "review"
    folder.mkdir(parents=True, exist_ok=True)
    for order in field_order.ORDERS:
        target = folder / f"{recording.stem}-{int(args.start)}s-{order}.mkv"
        if target.exists():
            print(f"{target} already exists; left as it is.")
            continue
        subprocess.run(
            field_order.review_clip_command(recording, target, order, args.start, args.seconds, args.slow_motion),
            check=True,
        )
        print(f"Wrote {target}")
    print("Play both clips. The one whose motion is smooth has the correct field order.")
    return 0


def command_test_clip(args) -> int:
    if args.kind == "flash-click":
        path = synthetic.flash_click_clip(args.output, args.seconds, offset_ms=args.offset_ms, drift_ppm=args.drift_ppm)
    else:
        path = synthetic.interlaced_clip(args.output, args.kind, args.seconds)
    print(f"Wrote {path}")
    return 0


def command_profile(args) -> int:
    store = profiles.ProfileStore(args.folder)
    if args.action == "list":
        for profile in store.list():
            order = profile.field_order.order.upper()
            offset = "unmeasured" if profile.audio.offset_ms is None else f"{profile.audio.offset_ms:+.1f} ms"
            print(
                f"{profile.name}: {profile.video_standard} {profile.video_input or 'any input'}, "
                f"field order {order}, audio {offset}, calibrated {profile.calibration_date or 'never'}"
            )
        for problem in store.problems:
            print(f"Unreadable profile {problem}", file=sys.stderr)
        return 0
    if args.action == "show":
        profile = store.get(args.name)
        if profile is None:
            raise profiles.ProfileError(f"There is no profile named “{args.name}”.")
        print(json.dumps(profile.to_dict(), indent=2))
    elif args.action == "export":
        print(f"Exported to {store.export_profile(args.name, args.file)}")
    elif args.action == "import":
        print(f"Imported “{store.import_profile(args.file, args.replace).name}”.")
    return 0


def command_self_test(args) -> int:
    """Check the tools against generated clips with known answers, on this machine's FFmpeg."""
    failures = 0

    def check(label, passed, detail):
        nonlocal failures
        failures += not passed
        print(f"{'PASS' if passed else 'FAIL'}  {label}: {detail}")

    with tempfile.TemporaryDirectory(prefix="capture-calibration-") as folder:
        folder = Path(folder)
        for order, expected in (("tff", "tff"), ("bff", "bff"), ("progressive", "unknown"), ("static", "unknown")):
            result = field_order.analyse_file(synthetic.interlaced_clip(folder / f"{order}.mkv", order, 4))
            check(f"field order, {order} clip", result.order == expected, f"measured {result.order}")
        for label, settings, offset, drift in (
            ("in sync", {}, 0.0, 0.0),
            ("120 ms late", {"offset_ms": 120}, 120.0, 0.0),
            ("80 ms early", {"offset_ms": -80}, -80.0, 0.0),
            ("drifting 500 ppm", {"offset_ms": 20, "drift_ppm": 500, "seconds": 60}, 20.0, 500.0),
        ):
            clip = synthetic.flash_click_clip(
                folder / f"sync-{label.replace(' ', '-')}.mkv", **{"seconds": 20, "size": (360, 288), **settings}
            )
            result = audio_sync.measure_file(clip, windows=0)
            passed = (
                result.offset_ms is not None
                and abs(result.offset_ms - offset) <= 1.0
                and abs((result.drift_ppm or 0.0) - drift) <= 25.0
            )
            check(f"audio sync, {label}", passed, f"offset {result.offset_ms} ms, drift {result.drift_ppm} ppm")
        clip = synthetic.flash_click_clip(folder / "jump.mkv", seconds=40, jump_ms=80, jump_at=20.5, size=(360, 288))
        result = audio_sync.measure_file(clip, windows=0)
        check("audio sync, 80 ms jump", result.condition == "discontinuous", f"condition {result.condition}")
    print("These checks use generated clips. They verify the tools, not a capture device or a tape.")
    return 1 if failures else 0


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="python -m capture.calibration", description=__doc__)
    commands = root.add_subparsers(dest="command", required=True)

    sub = commands.add_parser("field-order", help="Measure field order from the picture")
    sub.add_argument("recording", help="Session folder or recording file")
    sub.add_argument("--windows", type=int, default=5)
    sub.add_argument("--window-seconds", type=float, default=20.0)
    sub.add_argument("--save", action="store_true", help="Add the result to the session's calibration evidence")
    sub.add_argument("--json", action="store_true")
    sub.set_defaults(run=command_field_order)

    sub = commands.add_parser("set-field-order", help="Override field order for one tape (or return to auto)")
    sub.add_argument("recording")
    sub.add_argument("order", choices=("tff", "bff", "auto"))
    sub.add_argument("--note", default="")
    sub.set_defaults(run=command_set_field_order)

    sub = commands.add_parser("sync", help="Measure audio offset, drift and timing jumps from flash/clap cues")
    sub.add_argument("recording")
    sub.add_argument("--windows", type=int, default=3, help="Stretches to analyse (beginning, middle, end)")
    sub.add_argument("--window-seconds", type=float, default=60.0)
    sub.add_argument("--whole", action="store_true", help="Analyse the whole recording")
    sub.add_argument(
        "--pair",
        action="append",
        metavar="VIDEO,AUDIO",
        help="A hand-picked cue pair in seconds; repeat for more. Replaces automatic detection.",
    )
    sub.add_argument("--field-order", choices=("tff", "bff"), help="Time flashes per field (finer)")
    sub.add_argument("--early-ms", type=float, default=40.0, help="Tolerance for early audio")
    sub.add_argument("--late-ms", type=float, default=60.0, help="Tolerance for late audio")
    sub.add_argument("--save", action="store_true")
    sub.add_argument("--json", action="store_true")
    sub.set_defaults(run=command_sync)

    sub = commands.add_parser("scan", help="Scan a finished master for quality events")
    sub.add_argument("session")
    sub.add_argument("--no-picture", action="store_true", help="Skip the full picture decode")
    sub.set_defaults(run=command_scan)

    sub = commands.add_parser("events", help="Show or export a session's quality events")
    sub.add_argument("session")
    sub.add_argument("--format", choices=("text", "markdown", "csv", "json"))
    sub.add_argument("--output", help="Write the report to a new file")
    sub.set_defaults(run=command_events)

    sub = commands.add_parser("bookmark", help="Add a bookmark to a session's timeline")
    sub.add_argument("session")
    sub.add_argument("seconds", type=float)
    sub.add_argument("note", nargs="?", default="")
    sub.set_defaults(run=command_bookmark)

    sub = commands.add_parser("review-clips", help="Write TFF and BFF review clips to compare by eye")
    sub.add_argument("recording")
    sub.add_argument("--start", type=float, default=0.0)
    sub.add_argument("--seconds", type=float, default=5.0)
    sub.add_argument("--slow-motion", type=float, default=1.0, help="4 plays four times slower (no sound)")
    sub.add_argument("--output", help="Folder for the clips (default: the session's calibration/review)")
    sub.set_defaults(run=command_review_clips)

    sub = commands.add_parser("test-clip", help="Generate a test clip with a known answer")
    sub.add_argument("kind", choices=("flash-click", "tff", "bff", "progressive", "static"))
    sub.add_argument("output")
    sub.add_argument("--seconds", type=float, default=60.0)
    sub.add_argument("--offset-ms", type=float, default=0.0)
    sub.add_argument("--drift-ppm", type=float, default=0.0)
    sub.set_defaults(run=command_test_clip)

    sub = commands.add_parser("profile", help="List, show, export or import device profiles")
    sub.add_argument("action", choices=("list", "show", "export", "import"))
    sub.add_argument("name", nargs="?")
    sub.add_argument("file", nargs="?")
    sub.add_argument("--folder", help="Profile folder (default: the user configuration folder)")
    sub.add_argument("--replace", action="store_true", help="Let an import replace a profile of the same name")
    sub.set_defaults(run=command_profile)

    sub = commands.add_parser("self-test", help="Check the tools against generated clips with known answers")
    sub.set_defaults(run=command_self_test)
    return root


def main(argv=None) -> int:
    args = parser().parse_args(argv)
    if args.command == "profile":
        if args.action == "import" and args.file is None:
            args.file, args.name = args.name, None  # "profile import FILE"
        needed = {"show": ("name",), "export": ("name", "file"), "import": ("file",)}.get(args.action, ())
        if any(getattr(args, item) is None for item in needed):
            print(f"profile {args.action} needs: {' '.join(needed)}", file=sys.stderr)
            return 64
    try:
        return args.run(args)
    except (media.MediaError, profiles.ProfileError, FileExistsError, subprocess.CalledProcessError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 70


if __name__ == "__main__":
    sys.exit(main())
