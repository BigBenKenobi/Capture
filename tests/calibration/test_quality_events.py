import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from capture.events import EventLog, QualityEvent, Timeline, merge_intervals, timecode


def agreed_document():
    """The format agreed with the live signal-loss detectors."""
    return {
        "schema": "capture.signal-events",
        "schema_version": 1,
        "timebase": "master",
        "events": [
            {
                "id": "a1",
                "kind": "signal_loss",
                "start": 12.5,
                "end": 14.0,
                "severity": "severe",
                "source": "detector",
                "confidence": 0.9,
                "message": "No frames arrived.",
                "detail": {"certainty": "proven"},
            },
            {
                "id": "a2",
                "kind": "blank_video",
                "start": 3.0,
                "end": None,
                "severity": "info",
                "source": "detector",
                "confidence": 0.3,
                "message": "Dark picture.",
                "detail": {"certainty": "suspected"},
            },
            {
                "id": "a3",
                "kind": "audio_clipping",
                "start": 20.0,
                "end": 20.0,
                "severity": "warning",
                "source": "detector",
                "confidence": 1.0,
                "message": "Clipped.",
                "detail": {"certainty": "proven"},
            },
        ],
    }


class EventFormat(unittest.TestCase):
    def test_agreed_format_loads_sorted_and_round_trips(self):
        log = EventLog.from_dict(agreed_document())
        self.assertEqual([event.id for event in log], ["a2", "a1", "a3"])
        self.assertFalse(log.approximate)
        self.assertTrue(log.events[0].ongoing)
        self.assertEqual(log.events[1].duration, 1.5)
        self.assertEqual(log.events[1].certainty, "proven")
        self.assertEqual(log.events[0].certainty, "suspected")
        again = EventLog.from_dict(log.to_dict())
        self.assertEqual([event.to_dict() for event in again], [event.to_dict() for event in log])

    def test_missing_timebase_means_times_are_approximate(self):
        document = agreed_document()
        del document["timebase"]
        self.assertTrue(EventLog.from_dict(document).approximate)

    def test_unknown_kinds_and_fields_survive(self):
        document = agreed_document()
        document["written_by"] = "a newer detector"
        document["events"].append({"id": "n1", "kind": "tracking_wobble", "start": 30, "future_field": [1, 2]})
        log = EventLog.from_dict(document)
        wobble = log.of_kind("tracking_wobble")[0]
        self.assertEqual(wobble.label, "Tracking wobble")
        self.assertEqual(wobble.severity, "info")
        saved = log.to_dict()
        self.assertEqual(saved["written_by"], "a newer detector")
        self.assertEqual(next(e for e in saved["events"] if e["id"] == "n1")["future_field"], [1, 2])

    def test_damaged_entries_are_skipped_and_reported(self):
        log = EventLog.from_dict(
            {
                "events": [
                    {"kind": "signal_loss"},
                    "nonsense",
                    {"kind": "bookmark", "start": "soon"},
                    {"kind": "signal_loss", "start": float("nan")},
                    {"kind": "signal_loss", "start": 5, "end": 2, "severity": "apocalyptic", "confidence": 7},
                ]
            }
        )
        self.assertEqual(len(log), 1)
        self.assertEqual(len(log.problems), 4)
        event = log.events[0]
        self.assertEqual((event.end, event.severity, event.confidence), (5.0, "info", 1.0))

    def test_damaged_and_missing_files_never_raise(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "signal-events.json"
            self.assertEqual(len(EventLog.load(path)), 0)
            self.assertEqual(EventLog.load(path).problems, [])
            path.write_text('{"events": [{"kind": "signal_loss", "start": 1')
            log = EventLog.load(path)
            self.assertEqual(len(log), 0)
            self.assertEqual(len(log.problems), 1)
            path.write_text("[1, 2, 3]")
            self.assertEqual(len(EventLog.load(path).problems), 3)

    def test_newer_schema_is_read_with_a_warning(self):
        document = agreed_document()
        document["schema_version"] = 9
        log = EventLog.from_dict(document)
        self.assertEqual(len(log), 3)
        self.assertIn("newer", log.problems[0])

    def test_save_is_atomic_and_leaves_no_temporary_files(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "evidence" / "signal-events.json"
            EventLog.from_dict(agreed_document()).save(path)
            self.assertEqual(json.loads(path.read_text())["schema"], "capture.signal-events")
            self.assertEqual([item.name for item in path.parent.iterdir()], ["signal-events.json"])


class TimelineBehaviour(unittest.TestCase):
    def session(self, folder, evidence_folder=True):
        session = Path(folder)
        target = session / "evidence" if evidence_folder else session
        target.mkdir(exist_ok=True)
        (target / "signal-events.json").write_text(json.dumps(agreed_document()))
        EventLog(
            [
                QualityEvent(
                    "timestamp_discontinuity", 8.0, 8.12, "severe", "master_scan", 1.0, "Gap.", {"certainty": "proven"}
                )
            ],
            timebase="master",
        ).save(target / "quality-events.json")
        return session

    def test_merges_sources_from_new_and_old_layouts(self):
        for evidence_folder in (True, False):
            with TemporaryDirectory() as folder:
                timeline = Timeline(self.session(folder, evidence_folder))
                self.assertEqual(
                    [event.kind for event in timeline.events()],
                    ["blank_video", "timestamp_discontinuity", "signal_loss", "audio_clipping"],
                )
                self.assertEqual(timeline.summary()["signal_quality"], "severe_problems")
                self.assertEqual(timeline.problems, [])

    def test_recovery_markers_come_from_the_end_of_a_disturbance(self):
        with TemporaryDirectory() as folder:
            markers = Timeline(self.session(folder)).markers()
            recoveries = [marker for marker in markers if marker.recovery]
            self.assertEqual([(marker.time, marker.event.kind) for marker in recoveries], [(14.0, "signal_loss")])
            self.assertEqual([marker.time for marker in markers], sorted(marker.time for marker in markers))

    def test_filters_and_navigation(self):
        with TemporaryDirectory() as folder:
            timeline = Timeline(self.session(folder))
            self.assertEqual(len(timeline.events(minimum_severity="warning")), 3)
            self.assertEqual(len(timeline.events(kinds=["signal_loss"])), 1)
            loss = timeline.next_event(8.0)
            self.assertEqual(loss.kind, "signal_loss")
            self.assertEqual(timeline.seek_time(loss), 10.5)
            self.assertEqual(timeline.previous_event(8.0).kind, "blank_video")
            self.assertIsNone(timeline.next_event(20.0))
            self.assertEqual(timeline.seek_time(timeline.events()[0], preroll=10), 0.0)

    def test_bookmarks_persist_and_never_touch_detector_evidence(self):
        with TemporaryDirectory() as folder:
            session = self.session(folder)
            evidence = (session / "evidence" / "signal-events.json").read_bytes()
            timeline = Timeline(session)
            bookmark = timeline.add_bookmark(9.25, "Grandad waves")
            reopened = Timeline(session)
            self.assertEqual([(b.start, b.message) for b in reopened.bookmarks], [(9.25, "Grandad waves")])
            self.assertIn("bookmark", [event.kind for event in reopened.events(minimum_severity="severe")])
            self.assertTrue(reopened.remove_bookmark(bookmark.id))
            self.assertEqual(len(Timeline(session).bookmarks), 0)
            self.assertEqual((session / "evidence" / "signal-events.json").read_bytes(), evidence)

    def test_quality_is_unknown_until_something_has_looked(self):
        with TemporaryDirectory() as folder:
            timeline = Timeline(folder)
            self.assertEqual(timeline.summary()["signal_quality"], "unknown")
            timeline.add_bookmark(1.0)
            self.assertEqual(Timeline(folder).summary()["signal_quality"], "unknown")
            EventLog(timebase="master").save(Path(folder) / "quality-events.json")
            self.assertEqual(Timeline(folder).summary()["signal_quality"], "clean")

    def test_reports_in_every_format(self):
        with TemporaryDirectory() as folder:
            timeline = Timeline(self.session(folder), duration=60)
            text = timeline.report("text")
            self.assertIn("0:00:12.500 – 0:00:14.000", text)
            self.assertIn("Signal loss [severe, proven]", text)
            self.assertIn("ongoing", text)
            self.assertEqual(len(timeline.report("csv").splitlines()), 5)
            self.assertIn("| 0:00:20.000 |  | Audio clipping |", timeline.report("markdown"))
            report = json.loads(timeline.report("json"))
            self.assertEqual(len(report["events"]), 4)
            self.assertFalse(report["times_approximate"])
            with self.assertRaises(ValueError):
                timeline.report("pdf")

    def test_export_refuses_to_replace_a_report(self):
        with TemporaryDirectory() as folder:
            timeline = Timeline(self.session(folder))
            target = Path(folder) / "events.csv"
            timeline.export(target)
            self.assertTrue(target.read_text().startswith("start,end,"))
            with self.assertRaises(FileExistsError):
                timeline.export(target)

    def test_damaged_evidence_is_reported_not_fatal(self):
        with TemporaryDirectory() as folder:
            session = self.session(folder)
            (session / "evidence" / "signal-events.json").write_text("{broken")
            timeline = Timeline(session)
            self.assertEqual([event.kind for event in timeline.events()], ["timestamp_discontinuity"])
            self.assertEqual(len(timeline.problems), 1)
            self.assertIn("Note:", timeline.report("text"))


class Helpers(unittest.TestCase):
    def test_timecode(self):
        self.assertEqual(timecode(0), "0:00:00.000")
        self.assertEqual(timecode(3725.0406), "1:02:05.041")
        self.assertEqual(timecode(-3), "0:00:00.000")

    def test_merge_intervals(self):
        self.assertEqual(merge_intervals([(5, 6), (0, 1), (1.5, 2), (5.5, 9)], gap=0.5), [(0, 2), (5, 9)])
        self.assertEqual(merge_intervals([]), [])


if __name__ == "__main__":
    unittest.main()
