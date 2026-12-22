"""The ``capture`` launch command.

``capture``                 opens the desktop app.
``capture --version``       prints the application version.
``capture record ...``      runs the command-line recorder (``capture record --help``).
``capture preview-check``   runs the synthetic live-preview verification.
``capture check-ffmpeg``    checks that FFmpeg and ffprobe have every required feature.
``capture archive checksum|verify|backup|status ...``    archival checksums and verified
                            backups (``capture archive --help``).
``capture setup-check``     checks that this computer is ready to record
                            (``capture setup-check --help``).
``capture settings ...``    shows, exports, imports or resets the settings
                            (``capture settings --help``).
``capture diagnostics [SESSION_FOLDER]``                 prints technical details.
``capture diagnostics --export REPORT.zip [SESSION...]`` saves a diagnostic report.
"""

import subprocess
import sys

from . import __version__

USAGE = __doc__.split("\n\n", 1)[1]


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] in (["--version"], ["-V"]):
        print(f"capture {__version__}")
        return 0
    if argv[:1] in (["--help"], ["-h"]):
        print(USAGE)
        return 0
    try:
        if argv[:1] == ["record"]:
            from .diagnostics import logs
            from .engine import hardware_capture

            logs.configure_logging()
            logs.log_startup()
            logs.install_exception_hooks()
            return hardware_capture.main(argv[1:])
        if argv[:1] == ["archive"]:
            from .archive import cli
            from .diagnostics import logs

            logs.configure_logging()
            return cli.main(argv[1:])
        if argv[:1] == ["setup-check"]:
            from .firstrun import cli as setup_cli

            return setup_cli.main(argv[1:])
        if argv[:1] == ["settings"]:
            from .settings import cli as settings_cli

            return settings_cli.main(argv[1:])
        if argv[:1] == ["diagnostics"]:
            from .diagnostics.report import export_diagnostic_report, technical_details

            if len(argv) >= 3 and argv[1] == "--export":
                print(export_diagnostic_report(argv[2], argv[3:]))
            else:
                print(technical_details(argv[1] if len(argv) > 1 else None), end="")
            return 0
        if argv[:1] == ["preview-check"]:
            from .engine import preview_check

            preview_check.main()
            return 0
        if argv[:1] == ["check-ffmpeg"]:
            from .engine import preview_check

            # Feature checks, not a version number: -readrate_catchup alone implies FFmpeg 7.1+.
            preview_check.check_capabilities(hardware="--hardware" in argv, analysis=True)
            print("FFmpeg and ffprobe provide every required capability.")
            return 0
        try:
            from .ui import main_window
        except ImportError as error:
            raise RuntimeError(
                f"The Capture window needs PySide6 ({error}). On Fedora: sudo dnf install python3-pyside6"
            ) from error
        return main_window.main()
    except (RuntimeError, OSError, subprocess.SubprocessError) as error:
        print(error, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
