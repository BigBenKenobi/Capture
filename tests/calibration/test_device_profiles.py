import json

import pytest

from capture.calibration import profiles
from capture.calibration.profiles import DeviceProfile, HardwareIdentity, ProfileError, ProfileStore

USB_LIVE2 = HardwareIdentity(usb_vendor="2040", usb_product="c220", driver="em28xx", card="Hauppauge USB-Live2")


def usb_live2(name="USB-Live2 composite"):
    profile = DeviceProfile(
        name=name,
        hardware=HardwareIdentity(**vars(USB_LIVE2)),
        video_standard="PAL",
        video_input="composite",
        audio_input="line",
        capture_settings={
            "width": 720,
            "height": 576,
            "pixel_format": "yuv422p",
            "frame_rate": "25",
            "audio_rate": 48000,
        },
    )
    profile.record_field_order("bff", 0.93, "analysis+manual", {"tff_votes": 2, "bff_votes": 310})
    profile.record_audio(18.5, 3.2, "constant", 0.8, {"pair_count": 14})
    return profile


def test_profile_holds_every_calibration_fact_and_round_trips(tmp_path):
    store = ProfileStore(tmp_path / "profiles")
    path = store.save(usb_live2())
    assert path.name == "usb-live2-composite.json"
    stored = json.loads(path.read_text())
    assert (stored["schema"], stored["schema_version"]) == ("capture.device-profile", 1)
    loaded = store.get("USB-Live2 composite")
    assert loaded.hardware == USB_LIVE2
    assert (loaded.video_standard, loaded.video_input, loaded.audio_input) == ("PAL", "composite", "line")
    assert loaded.capture_settings["pixel_format"] == "yuv422p"
    assert (loaded.field_order.order, loaded.field_order.confidence) == ("bff", 0.93)
    assert (loaded.audio.offset_ms, loaded.audio.drift_ppm, loaded.audio.condition) == (18.5, 3.2, "constant")
    assert loaded.calibration_date == max(loaded.field_order.calibrated_at, loaded.audio.calibrated_at) != ""
    assert loaded.calibration_confidence == 0.8, "the weakest calibration sets the profile's confidence"
    assert [item.name for item in path.parent.iterdir()] == [path.name], "no temporary files left behind"


def test_unknown_field_order_carries_no_confidence():
    profile = DeviceProfile(name="New device")
    assert profile.field_order.order == "unknown"
    assert profile.calibration_confidence is None and profile.calibration_date == ""
    profile.record_field_order("unknown", 0.9, "analysis")
    assert profile.field_order.confidence is None
    with pytest.raises(ProfileError):
        profile.record_field_order("upside-down", 1.0, "manual")


def test_finds_the_profile_for_a_connected_device(tmp_path):
    store = ProfileStore(tmp_path)
    store.save(usb_live2())
    s_video = usb_live2("USB-Live2 S-Video")
    s_video.video_input = "s-video"
    store.save(s_video)
    assert store.find(USB_LIVE2, video_input="composite").name == "USB-Live2 composite"
    assert store.find(USB_LIVE2, video_input="s-video").name == "USB-Live2 S-Video"
    assert store.find(USB_LIVE2, video_input="composite", video_standard="NTSC") is None
    assert store.find(HardwareIdentity(usb_vendor="eb1a", usb_product="2861")) is None
    assert store.find(HardwareIdentity()) is None, "a device with no identity matches nothing"


def test_serial_numbers_tell_two_identical_devices_apart(tmp_path):
    store = ProfileStore(tmp_path)
    for serial in ("A1", "B2"):
        profile = usb_live2(f"Live2 {serial}")
        profile.hardware.serial = serial
        store.save(profile)
    connected = HardwareIdentity(usb_vendor="2040", usb_product="C220", serial="B2", driver="em28xx")
    assert store.find(connected).name == "Live2 B2"
    connected.serial = "C3"
    assert store.find(connected) is None


def test_export_and_import(tmp_path):
    source, target = ProfileStore(tmp_path / "a"), ProfileStore(tmp_path / "b")
    source.save(usb_live2())
    exported = source.export_profile("USB-Live2 composite", tmp_path / "share.json")
    with pytest.raises(ProfileError):
        source.export_profile("USB-Live2 composite", exported)  # Never over an existing file.
    with pytest.raises(ProfileError):
        source.export_profile("No such device", tmp_path / "x.json")
    imported = target.import_profile(exported)
    assert imported.field_order.order == "bff" and target.get(imported.name).audio.offset_ms == 18.5
    with pytest.raises(ProfileError, match="already exists"):
        target.import_profile(exported)
    assert target.import_profile(exported, replace=True).name == imported.name


def test_import_rejects_what_is_not_a_profile(tmp_path):
    store = ProfileStore(tmp_path / "store")
    cases = {
        "broken.json": "{not json",
        "other.json": json.dumps({"schema": "capture.signal-events", "events": []}),
        "newer.json": json.dumps({"schema": "capture.device-profile", "schema_version": 99, "name": "Future"}),
        "nameless.json": json.dumps({"schema": "capture.device-profile", "schema_version": 1, "name": " "}),
        "list.json": "[]",
    }
    for name, content in cases.items():
        (tmp_path / name).write_text(content)
        with pytest.raises(ProfileError):
            store.import_profile(tmp_path / name)
    with pytest.raises(ProfileError):
        store.import_profile(tmp_path / "missing.json")
    assert store.list() == []


def test_damaged_profile_files_are_reported_and_left_alone(tmp_path):
    store = ProfileStore(tmp_path)
    store.save(usb_live2())
    (tmp_path / "damaged.json").write_text("{oops")
    assert [profile.name for profile in store.list()] == ["USB-Live2 composite"]
    assert len(store.problems) == 1 and store.problems[0].startswith("damaged.json")
    assert (tmp_path / "damaged.json").read_text() == "{oops"


def test_two_names_cannot_share_one_file(tmp_path):
    store = ProfileStore(tmp_path)
    store.save(usb_live2("USB Live2"))
    with pytest.raises(ProfileError, match="already uses"):
        store.save(usb_live2("usb-live2"))
    assert store.delete("USB Live2") and not store.delete("USB Live2")


def test_fields_from_a_newer_version_are_kept(tmp_path):
    store = ProfileStore(tmp_path)
    document = usb_live2().to_dict()
    document["tbc_model"] = "future field"
    document["field_order"]["order"] = "sideways"  # An unreadable claim must not become a calibration.
    (tmp_path / "usb-live2-composite.json").write_text(json.dumps(document))
    loaded = store.get("USB-Live2 composite")
    assert loaded.field_order.order == "unknown"
    store.save(loaded)
    assert json.loads((tmp_path / "usb-live2-composite.json").read_text())["tbc_model"] == "future field"


def test_default_folder_follows_xdg(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert ProfileStore().folder == tmp_path / "capture" / "device-profiles"


# Per-session overrides and evidence ---------------------------------------------------------


def test_overrides_round_trip_and_default_to_none(tmp_path):
    assert profiles.load_overrides(tmp_path) == profiles.SessionOverrides()
    overrides = profiles.SessionOverrides(field_order="tff", audio_offset_ms=42.0, note="Camcorder tape")
    path = profiles.save_overrides(tmp_path, overrides)
    assert path == tmp_path / "calibration" / "overrides.json"
    loaded = profiles.load_overrides(tmp_path)
    assert (loaded.field_order, loaded.audio_offset_ms, loaded.audio_rate_ppm) == ("tff", 42.0, None)
    assert loaded.note == "Camcorder tape" and loaded.updated_at
    loaded.field_order = None  # Back to automatic.
    profiles.save_overrides(tmp_path, loaded)
    assert profiles.load_overrides(tmp_path).field_order is None
    with pytest.raises(ProfileError):
        profiles.save_overrides(tmp_path, profiles.SessionOverrides(field_order="unknown"))


def test_damaged_overrides_mean_no_override(tmp_path):
    folder = tmp_path / "calibration"
    folder.mkdir()
    for content in ("{broken", "[]", json.dumps({"field_order": "sideways", "audio_offset_ms": "lots"})):
        (folder / "overrides.json").write_text(content)
        loaded = profiles.load_overrides(tmp_path)
        assert (loaded.field_order, loaded.audio_offset_ms) == (None, None)


def test_evidence_accumulates_and_the_latest_is_found(tmp_path):
    assert profiles.latest_evidence(tmp_path, "audio-sync") is None
    saved = [profiles.save_evidence(tmp_path, "audio-sync", {"run": run}) for run in (1, 2, 3)]
    assert len({path.name for path in saved}) == 3, "each save is a new file"
    assert all(path.exists() for path in saved)
    assert profiles.latest_evidence(tmp_path, "audio-sync") == {"run": 3}
    assert profiles.latest_evidence(tmp_path, "field-order") is None
    saved[-1].write_text("{damaged")
    assert profiles.latest_evidence(tmp_path, "audio-sync") == {"run": 2}
    with pytest.raises(ValueError):
        profiles.save_evidence(tmp_path, "notes", {})


def test_device_details_come_from_the_provenance_record(tmp_path):
    empty = profiles.describe_capture(tmp_path)
    assert empty["hardware"] == HardwareIdentity() and empty["video_input"] == ""
    record = {
        "capture_device": {
            "video": {
                "name": "Hauppauge USB Live 2",
                "driver": "em28xx",
                "stable_paths": ["/dev/v4l/by-path/pci-0000", "/dev/v4l/by-id/usb-Hauppauge-video-index0"],
                "usb": {"vendor_id": "2040", "product_id": "c220", "serial": "0012345"},
            },
            "audio": {"device": "hw:CARD=Live2,DEV=0"},
        },
        "settings": {"video_standard": "pal", "video_input": 0, "audio_input": "hw:CARD=Live2,DEV=0", "width": 720},
    }
    (tmp_path / "provenance.json").write_text(json.dumps(record))
    found = profiles.describe_capture(tmp_path)
    assert found["hardware"] == HardwareIdentity(
        "2040", "c220", "0012345", "em28xx", "Hauppauge USB Live 2",
        "/dev/v4l/by-id/usb-Hauppauge-video-index0", "hw:CARD=Live2,DEV=0",
    )  # fmt: skip
    assert (found["video_standard"], found["video_input"]) == ("PAL", "0")
    assert found["capture_settings"] == {"width": 720}
    for damaged in ("{broken", "[]", json.dumps({"capture_device": "none", "settings": []})):
        (tmp_path / "provenance.json").write_text(damaged)
        assert profiles.describe_capture(tmp_path)["hardware"] == HardwareIdentity()
