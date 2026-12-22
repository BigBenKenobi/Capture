"""The persistent application log, unhandled-exception reports and crash diagnostics.

Files live in the per-user state folder (``~/.local/state/capture`` unless
``XDG_STATE_HOME`` or ``CAPTURE_STATE_DIR`` says otherwise):

* ``logs/capture.log``      rotating application log (5 files of 2 MB)
* ``logs/fault.log``        low-level crash traces from Python's faulthandler
* ``crashes/crash-*.txt``   one report per unhandled exception

Nothing here can stop the application: if the log folder cannot be written, logging falls
back to standard error only.
"""

from __future__ import annotations

import faulthandler
import logging
import logging.handlers
import os
import sys
import threading
import traceback
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from types import TracebackType
from typing import IO, Any

from ..settings.paths import state_dir
from .versions import describe_versions

LOGGER = "capture"
MAX_BYTES = 2_000_000
BACKUPS = 4
FORMAT = "%(asctime)s %(levelname)-7s %(name)s [%(threadName)s] %(message)s"

_fault_file: IO[str] | None = None
_handlers: list[Callable[[str, Path | None], None]] = []
_reporting = threading.local()
_original_thread_hook: Callable[[Any], Any] | None = None


def diagnostics_dir() -> Path:
    override = os.environ.get("CAPTURE_STATE_DIR")
    return Path(override) if override else state_dir()


def log_dir() -> Path:
    return diagnostics_dir() / "logs"


def crash_dir() -> Path:
    return diagnostics_dir() / "crashes"


def log_file() -> Path:
    return log_dir() / "capture.log"


def configure_logging(*, console: bool = False, level: int = logging.INFO) -> Path | None:
    """Start the rotating application log. Safe to call more than once.

    Returns the log file path, or ``None`` when the log folder cannot be written.
    """
    logger = logging.getLogger(LOGGER)
    logger.setLevel(level)
    for handler in list(logger.handlers):
        if getattr(handler, "_capture_handler", False):
            logger.removeHandler(handler)
            handler.close()
    path: Path | None = log_file()
    try:
        log_dir().mkdir(parents=True, exist_ok=True)
        file_handler: logging.Handler = logging.handlers.RotatingFileHandler(
            log_file(), maxBytes=MAX_BYTES, backupCount=BACKUPS, encoding="utf-8", delay=True
        )
    except OSError:
        path, console = None, True
    else:
        file_handler.setFormatter(logging.Formatter(FORMAT))
        file_handler._capture_handler = True  # type: ignore[attr-defined]
        logger.addHandler(file_handler)
    if console:
        stream = logging.StreamHandler(sys.stderr)
        stream.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
        stream._capture_handler = True  # type: ignore[attr-defined]
        logger.addHandler(stream)
    logger.propagate = False
    return path


def log_startup() -> None:
    """Record the application and dependency versions at the top of each run."""
    logger = logging.getLogger(LOGGER)
    logger.info("---- Capture started (pid %s) ----", os.getpid())
    for line in describe_versions().splitlines():
        logger.info("%s", line)


def format_exception_report(
    kind: type[BaseException], value: BaseException, trace: TracebackType | None, *, where: str = "main thread"
) -> str:
    """A complete, plain-text report for one unhandled exception."""
    lines = [
        f"Capture crash report  {datetime.now().astimezone().isoformat(timespec='seconds')}",
        f"Unhandled {kind.__name__} in {where}: {value}",
        "",
        "".join(traceback.format_exception(kind, value, trace)).rstrip(),
        "",
        "Versions",
        "--------",
    ]
    try:
        lines.append(describe_versions())
    except Exception as error:  # noqa: BLE001 - a report must still be produced
        lines.append(f"(versions unavailable: {error})")
    return "\n".join(lines) + "\n"


def write_crash_report(text: str) -> Path | None:
    """Save a crash report; returns its path, or ``None`` if it could not be written."""
    try:
        crash_dir().mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        path = crash_dir() / f"crash-{stamp}.txt"
        path.write_text(text, encoding="utf-8")
        return path
    except OSError:
        return None


def report_exception(
    kind: type[BaseException], value: BaseException, trace: TracebackType | None, *, where: str = "main thread"
) -> None:
    """Log an unhandled exception, save a crash report and tell any registered listener."""
    if issubclass(kind, KeyboardInterrupt):
        sys.__excepthook__(kind, value, trace)
        return
    if getattr(_reporting, "active", False):  # an error inside the reporter itself
        sys.__excepthook__(kind, value, trace)
        return
    _reporting.active = True
    try:
        text = format_exception_report(kind, value, trace, where=where)
        path = write_crash_report(text)
        logging.getLogger(LOGGER).critical(
            "Unhandled %s in %s (report: %s)", kind.__name__, where, path, exc_info=(kind, value, trace)
        )
        print(text, file=sys.stderr)
        for handler in list(_handlers):
            try:
                handler(text, path)
            except Exception:  # noqa: BLE001 - a listener must not hide the original error
                logging.getLogger(LOGGER).exception("Crash listener failed")
    finally:
        _reporting.active = False


def install_exception_hooks(on_error: Callable[[str, Path | None], None] | None = None) -> None:
    """Report unhandled exceptions from every thread, and trace hard crashes.

    ``on_error(report_text, report_path)`` is called after each report; the window uses it
    to show a dialog. It may be called from a worker thread.
    """
    global _fault_file, _original_thread_hook
    if on_error is not None and on_error not in _handlers:
        _handlers.append(on_error)

    def thread_hook(arguments: Any) -> None:
        name = arguments.thread.name if arguments.thread else "a worker thread"
        report_exception(arguments.exc_type, arguments.exc_value, arguments.exc_traceback, where=f"thread {name}")

    sys.excepthook = report_exception
    if _original_thread_hook is None:
        _original_thread_hook = threading.excepthook
    threading.excepthook = thread_hook
    if _fault_file is None:
        try:
            log_dir().mkdir(parents=True, exist_ok=True)
            _fault_file = (log_dir() / "fault.log").open("a", encoding="utf-8")  # noqa: SIM115 - kept open
            faulthandler.enable(_fault_file)
        except (OSError, RuntimeError):
            _fault_file = None


def remove_exception_hooks() -> None:
    """Undo :func:`install_exception_hooks` (used by tests)."""
    global _fault_file, _original_thread_hook
    sys.excepthook = sys.__excepthook__
    if _original_thread_hook is not None:
        threading.excepthook = _original_thread_hook
        _original_thread_hook = None
    _handlers.clear()
    if _fault_file is not None:
        faulthandler.disable()
        _fault_file.close()
        _fault_file = None
