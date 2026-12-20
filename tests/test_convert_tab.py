import json
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "examples"))
import convert_tab as convert  # noqa: E402


class ConvertCommands(unittest.TestCase):
    def test_default_preset_deinterlaces_to_50p_and_crops_bottom_noise(self):
        command = convert.build_command(convert.Settings(), "in/master.mkv", "out/Tape.mp4")
        graph = command[command.index("-vf") + 1]
        self.assertEqual(graph, "crop=iw-0:ih-8:0:0,bwdif=mode=send_field:parity=bff:deint=all,"
                                "setsar=16/15,format=yuv420p")
        self.assertEqual(command[command.index("-c:v") + 1:command.index("-c:v") + 5],
                         ["libx265", "-crf", "20", "-preset"])
        self.assertIn("hvc1", command)
        self.assertEqual(command[-1], "out/Tape.mp4")
        self.assertIn("-n", command)  # Never overwrite.

    def test_keeping_fields_flags_them_and_needs_x264(self):
        settings = convert.Settings(encoder="H.264 (x264)", deinterlace="Off (keep interlaced)")
        self.assertEqual(convert.problems(settings), [])
        command = convert.build_command(settings, "m.mkv", "o.mp4")
        self.assertIn("setfield=bff", command[command.index("-vf") + 1])
        self.assertIn("+ildct+ilme", command)
        self.assertTrue(convert.problems(replace(settings, encoder="H.265 (x265)")))

    def test_invalid_combinations_are_reported(self):
        self.assertTrue(convert.problems(convert.Settings(audio="FLAC (lossless)")))
        self.assertTrue(convert.problems(convert.Settings(crop_bottom=7)))
        self.assertEqual(convert.problems(convert.Settings(audio="FLAC (lossless)", container="MKV")), [])
        for preset in convert.PRESETS.values():
            self.assertEqual(convert.problems(preset), [])

    def test_output_never_replaces_an_existing_file(self):
        with TemporaryDirectory() as directory:
            source = Path(directory) / "master.mkv"
            first = convert.output_path(source, "Wedding/1994", convert.Settings())
            self.assertEqual(first.name, "Wedding1994.mp4")
            first.touch()
            self.assertEqual(convert.output_path(source, "Wedding/1994", convert.Settings()).name,
                             "Wedding1994 (2).mp4")

    def test_settings_round_trip_and_ignore_unknown_keys(self):
        settings = convert.Settings(encoder="AV1 (SVT-AV1)", quality=30)
        self.assertEqual(convert.Settings.from_json(settings.to_json()), settings)
        self.assertEqual(convert.Settings.from_json('{"quality": 25, "old": 1}').quality, 25)
        self.assertEqual(convert.Settings.from_json("not json"), convert.Settings())

    def test_field_order_comes_from_a_clear_idet_result_only(self):
        with TemporaryDirectory() as directory:
            report = Path(directory) / "report.json"
            self.assertIsNone(convert.detected_field_order(directory))
            for counts, expected in (({"tff": 0, "bff": 1476}, "bff"), ({"tff": 804, "bff": 0}, "tff"),
                                     ({"tff": 400, "bff": 500}, None), ({"tff": 0, "bff": 3}, None)):
                report.write_text(json.dumps({"master": {"field_order": {"idet_counts": counts}}}))
                self.assertEqual(convert.detected_field_order(directory), expected)


if __name__ == "__main__":
    unittest.main()
