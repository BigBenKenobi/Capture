"""Capture provenance records, using fake sysfs/procfs trees. No hardware needed."""

import json
import stat
import unittest
from argparse import Namespace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from capture import provenance
from capture.provenance import record as record_module

FFMPEG_VERSION = """ffmpeg version 9.0.3 Copyright (c) 2000-2026 the FFmpeg developers
built with gcc 16 (GCC)
configuration: --prefix=/usr --enable-gpl --enable-libx264
libavutil      61.  3.100 / 61.  3.100
libavcodec     63.  1.100 / 63.  1.100
"""

V4L2_ALL = """Driver Info:
\tDriver name      : em28xx
\tCard type        : Hauppauge USB Live 2
\tBus info         : usb-0000:00:14.0-2
\tDriver version   : 6.17.9
Video input : 0 (Composite1: ok)
Video Standard = 0x000000ff
"""

HARDWARE_COMMAND = [
    "ffmpeg",
    "-hide_banner",
    "-copyts",
    "-thread_queue_size",
    "128",
    "-f",
    "v4l2",
    "-timestamps",
    "abs",
    "-standard",
    "PAL",
    "-channel",
    "0",
    "-input_format",
    "yuyv422",
    "-video_size",
    "720x576",
    "-i",
    "/dev/v4l/by-id/usb-live2",
    "-f",
    "alsa",
    "-sample_rate",
    "48000",
    "-ch_layout",
    "stereo",
    "-i",
    "hw:CARD=Live2,DEV=0",
    "-map",
    "[m]",
    "-map",
    "[am]",
    "-c:v",
    "ffv1",
    "-level",
    "3",
    "-pix_fmt",
    "yuv422p",
    "-c:a",
    "pcm_s16le",
    "-ar",
    "48000",
    "-ac",
    "2",
    "master.mkv",
]


class ProvenanceCase(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="capture-provenance-test-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def fake_ffmpeg(self):
        script = self.root / "ffmpeg"
        script.write_text("#!/bin/sh\ncat <<'END'\n" + FFMPEG_VERSION + "END\n")
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
        return str(script)

    def fake_hardware(self):
        """A USB-Live2 as sysfs, /dev and /proc present it."""
        sysfs, dev, proc = self.root / "sys", self.root / "dev", self.root / "proc"
        usb = sysfs / "devices" / "pci0000:00" / "usb1" / "1-2"
        interface = usb / "1-2:1.0"
        (interface / "video4linux" / "video2").mkdir(parents=True)
        (interface / "video4linux" / "video2" / "name").write_text("Hauppauge USB Live 2\n")
        (interface / "video4linux" / "video2" / "device").symlink_to(interface)
        for name, value in (
            ("idVendor", "2040"),
            ("idProduct", "c220"),
            ("bcdDevice", "0100"),
            ("manufacturer", "Hauppauge"),
            ("product", "USB Live 2"),
            ("serial", "0011223344"),
            ("busnum", "1"),
            ("devpath", "2"),
            ("speed", "480"),
        ):
            (usb / name).write_text(value + "\n")
        (sysfs / "bus" / "usb" / "drivers" / "em28xx").mkdir(parents=True)
        (interface / "driver").symlink_to(sysfs / "bus" / "usb" / "drivers" / "em28xx")
        (sysfs / "class" / "video4linux").mkdir(parents=True)
        (sysfs / "class" / "video4linux" / "video2").symlink_to(interface / "video4linux" / "video2")
        (sysfs / "module" / "em28xx").mkdir(parents=True)
        (sysfs / "module" / "em28xx" / "version").write_text("0.2.2\n")
        (dev / "v4l" / "by-id").mkdir(parents=True)
        (dev / "video2").write_text("")
        (dev / "v4l" / "by-id" / "usb-Hauppauge_USB_Live_2-video-index0").symlink_to(dev / "video2")
        (proc / "asound" / "card3").mkdir(parents=True)
        (proc / "asound" / "card3" / "usbid").write_text("2040:c220\n")
        (proc / "asound" / "card3" / "id").write_text("Live2\n")
        (proc / "asound" / "Live2").symlink_to(proc / "asound" / "card3")
        (proc / "asound" / "cards").write_text(
            " 0 [PCH            ]: HDA-Intel - HDA Intel PCH\n"
            "                      HDA Intel PCH at 0xf7f10000 irq 33\n"
            " 3 [Live2          ]: USB-Audio - Hauppauge USB Live 2\n"
        )
        return sysfs, dev, proc


class DeviceTests(ProvenanceCase):
    def test_video_device_identifiers_and_driver(self):
        sysfs, dev, _ = self.fake_hardware()
        link = dev / "v4l" / "by-id" / "usb-Hauppauge_USB_Live_2-video-index0"
        info = provenance.video_device_info(link, sysfs=sysfs, dev=dev, v4l2_ctl=None)
        self.assertEqual(info["name"], "Hauppauge USB Live 2")
        self.assertEqual(info["node"], str((dev / "video2").resolve()))
        self.assertEqual(info["stable_paths"], [str(link)])
        self.assertEqual(
            (info["usb"]["vendor_id"], info["usb"]["product_id"], info["usb"]["serial"]), ("2040", "c220", "0011223344")
        )
        self.assertEqual((info["driver"]["name"], info["driver"]["module_version"]), ("em28xx", "0.2.2"))

    def test_unknown_video_device_yields_nulls_not_errors(self):
        info = provenance.video_device_info(
            "/dev/video99", sysfs=self.root / "none", dev=self.root / "none", v4l2_ctl=None
        )
        self.assertEqual((info["name"], info["usb"], info["driver"]), (None, None, None))

    def test_audio_device_identity(self):
        _, _, proc = self.fake_hardware()
        info = provenance.audio_device_info("hw:CARD=Live2,DEV=0", proc=proc)
        self.assertEqual(
            info,
            {
                "device": "hw:CARD=Live2,DEV=0",
                "card": "Live2",
                "card_number": 3,
                "name": "USB-Audio - Hauppauge USB Live 2",
                "usb_id": "2040:c220",
                "pcm_device": 0,
            },
        )
        self.assertEqual(provenance.audio_device_info("hw:3,0", proc=proc)["usb_id"], "2040:c220")
        self.assertIsNone(provenance.audio_device_info("default", proc=proc)["card"])

    def test_v4l2_identifying_lines(self):
        parsed = provenance.parse_v4l2_all(V4L2_ALL)
        self.assertEqual(
            (parsed["driver"], parsed["card"], parsed["driver_version"], parsed["input"]),
            ("em28xx", "Hauppauge USB Live 2", "6.17.9", "0 (Composite1: ok)"),
        )


class EnvironmentTests(ProvenanceCase):
    def test_ffmpeg_version_and_build_configuration(self):
        info = provenance.ffmpeg_info(self.fake_ffmpeg())
        self.assertEqual(info["version"], "9.0.3")
        self.assertEqual(info["configuration"], "--prefix=/usr --enable-gpl --enable-libx264")
        self.assertEqual(info["libraries"], {"libavutil": "61.3.100", "libavcodec": "63.1.100"})

    def test_missing_ffmpeg_is_recorded_not_raised(self):
        info = provenance.ffmpeg_info(str(self.root / "no-ffmpeg"))
        self.assertIsNone(info["version"])
        self.assertIn("error", info)

    def test_operating_system(self):
        info = provenance.os_info()
        self.assertEqual(info["system"], "Linux")
        self.assertTrue(info["kernel"])


class RecordTests(ProvenanceCase):
    def test_settings_come_from_the_command(self):
        settings = provenance.settings_from_command(HARDWARE_COMMAND)
        self.assertEqual(
            settings,
            {
                "video_standard": "PAL",
                "video_input": 0,
                "resolution": "720x576",
                "frame_rate": "25",
                "pixel_format": {"device": "yuyv422", "master": "yuv422p"},
                "audio_sample_rate": {"device": 48000, "master": 48000},
                "audio_channels": 2,
                "video_codec": "ffv1",
                "audio_codec": "pcm_s16le",
            },
        )
        self.assertIsNone(provenance.settings_from_command(["ffmpeg"])["video_standard"])

    def test_full_record_round_trip(self):
        sysfs, dev, proc = self.fake_hardware()
        video = dev / "v4l" / "by-id" / "usb-Hauppauge_USB_Live_2-video-index0"
        real_video, real_audio = record_module.video_device_info, record_module.audio_device_info
        with (
            patch.object(
                record_module,
                "video_device_info",
                lambda device: real_video(device, sysfs=sysfs, dev=dev, v4l2_ctl=None),
            ),
            patch.object(record_module, "audio_device_info", lambda device: real_audio(device, proc=proc)),
        ):
            record = provenance.begin_provenance(
                HARDWARE_COMMAND,
                video_device=video,
                audio_device="hw:CARD=Live2,DEV=0",
                started_at=1797900000.25,
                ffmpeg=self.fake_ffmpeg(),
                calibration_profile={"id": "usb-live2-pal", "field_order": "bff"},
                extra_settings={"field_order": "bff"},
            )
        self.assertEqual(record["started_at"], "2026-12-22T00:40:00.250+00:00")
        self.assertIsNone(record["ended_at"])
        session = self.root / "Tape-001"
        session.mkdir()
        provenance.write_provenance(session, record)  # Saved at the start, so a crash still leaves it.
        finished = provenance.finish_provenance(
            record,
            ended_at=1797900060.25,
            warnings=["Audio clipped at 00:00:12"],
            verification={"automatic_checks": "pass", "errors": []},
        )
        provenance.write_provenance(session, finished)
        stored = provenance.read_provenance(session)
        self.assertEqual(stored, json.loads(json.dumps(finished)))
        self.assertEqual(stored["schema_version"], 1)
        self.assertEqual(stored["origin"], "recorded")
        self.assertEqual(stored["ffmpeg"]["version"], "9.0.3")
        self.assertEqual(stored["capture_device"]["video"]["driver"]["name"], "em28xx")
        self.assertEqual(stored["capture_device"]["audio"]["usb_id"], "2040:c220")
        self.assertEqual(stored["settings"]["audio_input"], "hw:CARD=Live2,DEV=0")
        self.assertEqual(stored["command"], HARDWARE_COMMAND)
        self.assertEqual(stored["ended_at"], "2026-12-22T00:41:00.250+00:00")
        self.assertEqual(stored["warnings"], ["Audio clipped at 00:00:12"])
        self.assertEqual(stored["calibration_profile"]["id"], "usb-live2-pal")
        self.assertEqual([p.name for p in session.iterdir()], ["provenance.json"])
        for key in ("application", "operating_system", "verification"):
            self.assertIn(key, stored)

    def test_synthetic_capture_claims_no_hardware(self):
        record = provenance.begin_provenance(
            ["ffmpeg", "-f", "lavfi", "-i", "testsrc"], synthetic=True, ffmpeg=self.fake_ffmpeg()
        )
        self.assertEqual(record["capture_device"], {"synthetic": True, "video": None, "audio": None})

    def test_damaged_record_reads_as_missing(self):
        (self.root / "provenance.json").write_text("{ truncated")
        self.assertIsNone(provenance.read_provenance(self.root))
        self.assertIsNone(provenance.read_provenance(self.root / "absent"))


class ExistingSessionTests(ProvenanceCase):
    def legacy_session(self):
        session = self.root / "Tape-000"
        session.mkdir()
        (session / "session.json").write_text(
            json.dumps(
                {
                    "arguments": {
                        "video": "/dev/v4l/by-id/usb-live2",
                        "audio": "hw:CARD=Live2,DEV=0",
                        "input": 0,
                        "field_order": "bff",
                        "duration": 60.0,
                        "output": str(session),
                    },
                    "wallclock_origin": 1797900000.0,
                    "command": HARDWARE_COMMAND,
                    "synthetic": False,
                    "hardware_verified": False,
                    "devices": {
                        "video": [
                            {
                                "device": "/dev/video2",
                                "name": "Hauppauge USB Live 2",
                                "stable_paths": ["/dev/v4l/by-id/usb-live2"],
                            }
                        ],
                        "alsa_cards": " 3 [Live2 ]: USB-Audio - Hauppauge USB Live 2\n",
                        "--all": V4L2_ALL,
                    },
                }
            )
        )
        (session / "report.json").write_text(
            json.dumps(
                {
                    "automatic_checks": "pass",
                    "errors": [],
                    "clean_exit": True,
                    "duration_completed": True,
                    "capture_seconds": 60.0,
                    "elapsed_seconds": 61.5,
                    "hardware_verified": False,
                    "capture_warnings": ["[alsa] xrun"],
                }
            )
        )
        (session / "master-metadata.json").write_text(
            json.dumps(
                {
                    "streams": [
                        {
                            "codec_type": "video",
                            "codec_name": "ffv1",
                            "width": 720,
                            "height": 576,
                            "pix_fmt": "yuv422p",
                            "r_frame_rate": "25/1",
                            "disposition": {},
                        },
                        {"codec_type": "audio", "codec_name": "pcm_s16le", "sample_rate": "48000", "channels": 2},
                    ]
                }
            )
        )
        return session

    def test_reconstructs_only_what_the_session_saved(self):
        session = self.legacy_session()
        before = {path.name: path.read_bytes() for path in session.iterdir()}
        record = provenance.reconstruct_provenance(session)
        self.assertEqual(record["origin"], "reconstructed")
        self.assertIsNone(record["ffmpeg"]["version"])  # Never today's version.
        self.assertIsNone(record["application"]["version"])
        self.assertIsNone(record["operating_system"])
        self.assertEqual(record["capture_device"]["video"]["name"], "Hauppauge USB Live 2")
        self.assertEqual(record["capture_device"]["video"]["v4l2"]["driver"], "em28xx")
        self.assertEqual(record["settings"]["video_standard"], "PAL")
        self.assertEqual(record["settings"]["audio_input"], "hw:CARD=Live2,DEV=0")
        self.assertEqual(record["started_at"], "2026-12-22T00:40:00.000+00:00")
        self.assertEqual(record["ended_at"], "2026-12-22T00:41:01.500+00:00")
        self.assertEqual(record["warnings"], ["[alsa] xrun"])
        self.assertEqual(record["verification"]["automatic_checks"], "pass")
        self.assertEqual(record["master_streams"][0]["r_frame_rate"], "25/1")
        self.assertEqual(record["extra_settings"], {"field_order": "bff", "duration": 60.0})
        self.assertEqual({path.name: path.read_bytes() for path in session.iterdir()}, before)

    def test_session_without_metadata_reconstructs_nothing(self):
        self.assertIsNone(provenance.reconstruct_provenance(self.root))
        (self.root / "session.json").write_text("{ damaged")
        self.assertIsNone(provenance.reconstruct_provenance(self.root))

    def test_reads_the_real_engine_command(self):
        """The settings parser must keep working against the actual capture command."""
        from capture.engine import hardware_capture

        arguments = Namespace(
            output=Path("/tmp/x"),
            synthetic=False,
            video="/dev/video2",
            audio="hw:CARD=Live2,DEV=0",
            input=1,
            field_order="bff",
            meter=False,
        )
        settings = provenance.settings_from_command(hardware_capture.capture_command(arguments, 1797900000.0))
        self.assertEqual(
            (
                settings["video_standard"],
                settings["video_input"],
                settings["resolution"],
                settings["frame_rate"],
                settings["pixel_format"],
                settings["audio_sample_rate"],
                settings["video_codec"],
                settings["audio_codec"],
            ),
            (
                "PAL",
                1,
                "720x576",
                "25",
                {"device": "yuyv422", "master": "yuv422p"},
                {"device": 48000, "master": 48000},
                "ffv1",
                "pcm_s16le",
            ),
        )


if __name__ == "__main__":
    unittest.main()
