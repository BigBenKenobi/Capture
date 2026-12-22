"""Command-line access to conversion: ``python -m capture.conversion.cli``.

Useful for scripted exports and for checking a computer's FFmpeg without the
window.  Every conversion started here goes through the same runner as the
application: temporary file, validation, then a no-overwrite publish.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from capture.conversion import jobqueue
from capture.conversion.benchmark import benchmark_deinterlacers
from capture.conversion.capabilities import MINIMUM_FFMPEG, Tools
from capture.conversion.command import ConversionError, JobSpec, probe_source
from capture.conversion.profiles import DEFAULT_PROFILE, PROFILES, recipe_for
from capture.conversion.recipe import Recipe, RecipeError, SourceInfo
from capture.conversion.runner import Cancelled, Progress, RunnerSettings, default_history, run_spec


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="capture-convert", description="Convert and restore Capture masters.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("profiles", help="list the built-in export profiles")
    commands.add_parser("capabilities", help="show what the installed FFmpeg and optional tools can do")
    convert = commands.add_parser("convert", help="convert one master")
    convert.add_argument("source", type=Path)
    convert.add_argument("--profile", default=DEFAULT_PROFILE, choices=sorted(PROFILES))
    convert.add_argument("--recipe", type=Path, help="a saved recipe (.json) to use instead of a profile")
    convert.add_argument("--field-order", choices=("tff", "bff"), help="the recording's field order")
    convert.add_argument("--aspect", choices=("4:3", "16:9"), default="4:3")
    convert.add_argument("--name", help="output file name without extension (default: the master's folder name)")
    convert.add_argument("--folder", type=Path, help="output folder (default: derivatives/ beside the master)")
    convert.add_argument("--start", type=float, help="section start in seconds")
    convert.add_argument("--end", type=float, help="section end in seconds")
    convert.add_argument("--threads", type=int)
    bench = commands.add_parser("benchmark", help="time each deinterlacer on a master")
    bench.add_argument("source", type=Path)
    bench.add_argument("--field-order", choices=("tff", "bff"), default="tff")
    bench.add_argument("--seconds", type=float, default=10.0)
    return parser


def _readiness(capabilities, recipe: Recipe):
    recipe, swaps = capabilities.adapt(recipe)
    return capabilities.missing(recipe) or (swaps[0] if swaps else "ready")


def _convert(args) -> int:
    settings = RunnerSettings.detect(threads=args.threads)
    try:
        if args.recipe:
            recipe = Recipe.from_json(args.recipe.read_text(encoding="utf-8"))
            if args.field_order:
                recipe = recipe.with_source(field_order=args.field_order, field_order_evidence="command line")
        else:
            source = SourceInfo(
                field_order=args.field_order or "unknown",
                field_order_evidence="command line" if args.field_order else "",
                display_aspect=args.aspect,
            )
            recipe = recipe_for(args.profile, source)
        recipe, swaps = settings.capabilities.adapt(recipe)
        issues = recipe.problems() + settings.capabilities.missing(recipe, settings.qtgmc_available)
        if issues:
            print("Cannot convert: " + " ".join(issues), file=sys.stderr)
            return 2
        for swap in swaps:
            print(swap, file=sys.stderr)
        probe = probe_source(args.source, settings.tools)
        folder = args.folder or jobqueue.default_output_folder(args.source)
        name = args.name or args.source.resolve().parent.name
        output = jobqueue.allocate_output(folder, name, recipe.container)
        spec = JobSpec(args.source, output, recipe, args.start, args.end)
        size = jobqueue.estimate_bytes(recipe, probe.duration, args.source.stat().st_size, probe.duration)

        def show(progress: Progress) -> None:
            left = f", {progress.remaining_seconds:.0f} s left" if progress.remaining_seconds is not None else ""
            print(f"\r{progress.stage}: {progress.fraction:6.1%} at {progress.speed:.1f}x{left}   ", end="", flush=True)

        record = run_spec(spec, settings, on_progress=show, history=default_history(args.source), estimated_bytes=size)
    except (ConversionError, RecipeError, OSError) as error:
        print(f"\nConversion failed: {error}", file=sys.stderr)
        return 1
    except (Cancelled, KeyboardInterrupt):
        print("\nCancelled.", file=sys.stderr)
        return 130
    print(f"\nWrote {record['output']['path']} ({record['output']['bytes'] / 1e6:.1f} MB).")
    print(f"Validation: {len(record['validation']['checks'])} checks passed. Master unchanged.")
    for note in record["plan"]["notes"]:
        print("Note: " + note)
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "profiles":
        for profile in PROFILES.values():
            print(f"{profile.id:20} {profile.title}\n{'':20} {profile.description}")
        return 0
    if args.command == "capabilities":
        settings = RunnerSettings.detect()
        capabilities = settings.capabilities
        report = {
            "ffmpeg": capabilities.version_text or capabilities.error,
            "meets_minimum": capabilities.version >= MINIMUM_FFMPEG,
            "video_encoders": capabilities.usable_video_encoders(),
            "qtgmc": settings.qtgmc_detail,
            "profiles": {
                profile.id: _readiness(capabilities, recipe_for(profile.id, SourceInfo(field_order="tff")))
                for profile in PROFILES.values()
            },
        }
        print(json.dumps(report, indent=2))
        return 0 if capabilities.available else 1
    if args.command == "benchmark":
        for result in benchmark_deinterlacers(
            args.source, args.field_order, seconds=args.seconds, tools=Tools.from_environment()
        ):
            outcome = result.error or f"{result.frames_per_second:7.1f} frames/s"
            print(f"{result.method:8} {result.rate:7} {outcome}")
        return 0
    return _convert(args)


if __name__ == "__main__":
    raise SystemExit(main())
