"""Watch over one recording: the single place the reliability modules meet the recorder.

The recorder already hands its caller three things while it runs: preview frames, meter
audio and a status dictionary twice a second. :class:`RecordingGuard` takes exactly those
(``frame``, ``audio``, ``status``) and does everything else from them, so the capture
engine itself does not change:

* holds the recording marker and the suspend lock for the length of the recording;
* asks for a controlled stop before the disk fills, or when the drive goes away;
* collects proven and suspected signal events and saves them with the session;
* follows the stored packets for the live health numbers;
* notes when the capture device disappears.

Nothing in here may fail a recording. Every callback catches its own errors, counts them
and carries on; the only thing the guard ever asks of the recorder is a graceful stop.
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path

from ..recovery.marker import RecordingMarker
from ..reliability.device import DevicePresence, classify_capture_failure, hardware_identity
from ..reliability.disk import STOP, DiskMonitor, DiskPolicy
from ..reliability.health import HealthTracker
from ..reliability.inhibit import SuspendInhibitor
from ..reliability.signal_events import LevelTracker, SignalConfig, SignalMonitor, analyse_frame

log = logging.getLogger("capture.reliability")

MASTER = "master.mkv"
EVENTS_FILE = Path("evidence") / "signal-events.json"
DISK_STOP_REASON = "disk space low"
STORAGE_STOP_REASON = "storage unavailable"
DEVICE_CHECK_SECONDS = 2.0


class RecordingGuard:
    """Create one per recording, call :meth:`start`, forward the recorder's callbacks, then :meth:`finish`.

    ``stop`` is the recorder's stop request (anything with ``request(reason)`` and a
    ``reason`` attribute). ``on_health`` receives a ``HealthSnapshot`` about twice a second
    and ``on_event`` receives ``(event, "started" | "updated" | "ended")``; both are called
    on the recorder's thread.
    """

    def __init__(
        self,
        session,
        stop,
        *,
        video=None,
        audio=None,
        preview_size=(320, 240),
        disk_policy=None,
        signal_config=None,
        inhibit_suspend=True,
        display_awake=False,
        on_health=None,
        on_event=None,
        disk_monitor=None,
        inhibitor=None,
        device_presence=None,
    ):
        self.session, self.stop = Path(session), stop
        self.preview_size = preview_size
        self.on_health = on_health
        self.marker = RecordingMarker(self.session)
        self.disk = disk_monitor or DiskMonitor(self.session, disk_policy or DiskPolicy())
        self.signal = SignalMonitor(signal_config or SignalConfig(), on_change=on_event)
        self.health = HealthTracker()
        self.levels = LevelTracker()
        self.inhibitor = inhibitor or (SuspendInhibitor(display_awake=display_awake) if inhibit_suspend else None)
        self.presence = device_presence or (DevicePresence(video, audio) if video and audio else None)
        self.identity = hardware_identity(video) if video else None
        self.warnings = []
        self.internal_errors = 0
        self.last_snapshot = None
        self.disk_stop = None
        self._elapsed = 0.0
        self._elapsed_at = time.monotonic()
        self._packets_offset = 0  # how much of packets.jsonl has been read
        self._partial = b""
        self.packet_lines = self.unreadable_packet_lines = 0
        self._next_device_check = 0.0
        self._device_connected = None
        self._device_event = None
        self._writing = False

    # ------------------------------------------------------------ lifecycle

    def start(self):
        """Call after the session folder exists and before FFmpeg starts."""
        try:
            self.marker.create(device=self.identity)
        except OSError as error:
            self._warn(f"The recording marker could not be written ({error}).")
        if self.inhibitor is not None:
            try:
                self.inhibitor.acquire()
                if self.inhibitor.problem:  # also set when only the lid could not be covered
                    self._warn(self.inhibitor.problem)
            except Exception as error:  # noqa: BLE001 - nothing here may stop a recording
                self._warn(f"Could not block suspend ({error}).")
        return self

    def finish(self, report=None):
        """Call when the recorder has returned. Adds a ``reliability`` section to ``report``.

        The marker is cleared here, so call this only after the report has been saved (or
        pass the report and save it afterwards: an interrupted app leaves the marker behind
        either way, which is the point).
        """
        summary = {"warnings": list(self.warnings), "internal_errors": self.internal_errors}
        try:
            if self._device_event is not None:
                self._device_event.detail["ongoing_at_stop"] = True
            events = self.signal.finish(self._elapsed)
            summary["signal_events"] = len(events["events"])
            summary["proven_events"] = sum(
                1 for event in events["events"] if event["detail"].get("certainty") == "proven"
            )
            if events["events"]:
                self.signal.save(self.session / EVENTS_FILE)
                summary["signal_events_file"] = str(EVENTS_FILE)
        except Exception as error:  # noqa: BLE001
            self._problem("saving signal events", error)
        try:
            text = (self.session / "capture.log").read_text(errors="replace")
            summary["failure_causes"] = classify_capture_failure(text)
        except OSError:
            summary["failure_causes"] = []
        if self.disk_stop:
            summary["disk_stop"] = self.disk_stop
        if self.last_snapshot is not None:
            summary["health"] = self.last_snapshot.as_dict()
        if self.identity:
            summary["device"] = self.identity
        summary["packet_lines"] = self.packet_lines
        summary["unreadable_packet_lines"] = self.unreadable_packet_lines
        if self.inhibitor is not None:
            try:
                self.inhibitor.release()
            except Exception as error:  # noqa: BLE001
                self._problem("releasing the suspend lock", error)
        try:
            self.marker.clear()
        except OSError as error:
            self._warn(f"The recording marker could not be removed ({error}).")
        if report is not None:
            report["reliability"] = summary
        return summary

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.finish()
        return False

    # ------------------------------------------------------------ recorder callbacks

    def frame(self, pixels):
        try:
            self.signal.video_frame(self._now(), analyse_frame(pixels, *self.preview_size))
        except Exception as error:  # noqa: BLE001
            self._problem("analysing a preview frame", error)

    def audio(self, samples):
        try:
            if len(samples) < 4:  # An empty block (seen at shutdown) says nothing about the level.
                return
            level = self.levels.feed(samples)
            if level is None:
                return
            # Clipping is judged on the raw samples; silence and the shown level on the sound
            # with the device's constant offset removed (the USB-Live2 adds a large one).
            self.signal.audio_levels(self._now(), level.left_peak, level.right_peak, level=level.loudest_rms)
            self.health.levels(
                level.left_ac_peak,
                level.right_ac_peak,
                raw_peak=max(level.left_peak, level.right_peak),
                level=level.loudest_rms,
            )
        except Exception as error:  # noqa: BLE001
            self._problem("analysing meter audio", error)

    def status(self, values):
        try:
            self._status(values)
        except Exception as error:  # noqa: BLE001
            self._problem("updating recording health", error)

    # ------------------------------------------------------------ internals

    def _now(self):
        """Seconds since the recording started, between the recorder's half-second status calls."""
        return self._elapsed + min(1.0, time.monotonic() - self._elapsed_at)

    def _warn(self, message):
        if message not in self.warnings:
            self.warnings.append(message)
            log.warning("%s", message)

    def _problem(self, doing, error):
        self.internal_errors += 1
        if self.internal_errors <= 5:
            log.exception("Reliability monitoring failed while %s: %s", doing, error)

    def _read_packets(self):
        try:
            with (self.session / "packets.jsonl").open("rb") as source:
                source.seek(self._packets_offset)
                data = source.read()
        except OSError:
            return
        self._packets_offset += len(data)
        *lines, self._partial = (self._partial + data).split(b"\n")
        for line in lines:
            self.packet_lines += 1
            try:
                packet = json.loads(line)
                self.health.packet(
                    int(packet["stream_index"]),
                    float(packet["pts_time"]),
                    float(packet.get("duration_time") or 0),
                    int(packet.get("size") or 0),
                    packet.get("observed_at"),
                )
            except (ValueError, KeyError, TypeError):
                self.unreadable_packet_lines += 1
        for stream, pts, gap in self.health.new_discontinuities:
            self.signal.point_event(
                pts,
                "timestamp_discontinuity",
                detail={"track": ("video", "audio")[stream] if stream in (0, 1) else stream, "gap_seconds": gap},
            )
        self.health.new_discontinuities.clear()

    def _check_device(self, now):
        if self.presence is None or now < self._next_device_check:
            return
        self._next_device_check = now + DEVICE_CHECK_SECONDS
        connected = self.presence.status()["connected"]
        if self._device_connected is not False and not connected:
            self._device_event = self.signal.point_event(
                now, "capture_interruption", severity="severe", detail={"cause": "device_disconnected"}
            )
            self._device_event.end = None
            self._device_event.message = "The capture device is no longer connected."
            self._warn("The capture device was disconnected during the recording.")
        elif self._device_connected is False and connected and self._device_event is not None:
            self._device_event.end, self._device_event = now, None
        self._device_connected = connected

    def _status(self, values):
        now = self._elapsed = float(values.get("elapsed", self._elapsed))
        self._elapsed_at = time.monotonic()
        stopping = bool(values.get("stopping"))
        on_disk = values.get("on_disk") or {}
        try:
            master_bytes = (self.session / MASTER).stat().st_size
        except OSError:
            master_bytes = None
        self._read_packets()
        # Start watching for stalls once both tracks have reached the disk, and stop once a
        # stop was requested: the pauses around start-up and finalisation are not faults.
        self._writing = self._writing or len(on_disk) == 2
        if self._writing and not stopping:
            self.signal.master_progress(now, on_disk.get("video"), on_disk.get("audio"))
        self._check_device(now)
        disk = self.disk.sample(now, master_bytes)
        if disk.level == STOP and not stopping and self.disk_stop is None:
            self.disk_stop = {"at_seconds": now, **disk.as_dict()}
            self._warn(disk.message)
            self.stop.request(DISK_STOP_REASON if disk.storage == "ok" else STORAGE_STOP_REASON)
        self.last_snapshot = self.health.snapshot(
            now, master_bytes, disk=disk, signal=self.signal, device_connected=self._device_connected
        )
        if self.on_health:
            self.on_health(self.last_snapshot)
