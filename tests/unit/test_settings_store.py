"""The settings store: defaults, validation, atomic saving, damage handling, import and export."""

import json

import pytest

from capture.settings import cli
from capture.settings.store import SCHEMA, SETTINGS, SettingsError, SettingsStore


@pytest.fixture
def path(tmp_path):
    return tmp_path / "config" / "settings.json"


def test_every_planned_setting_has_a_valid_default():
    for key, definition in SETTINGS.items():
        assert definition.check(definition.default) == definition.default, key
        assert definition.label
    for group in (
        "folders.capture",
        "folders.backup",
        "devices.video",
        "devices.audio",
        "devices.video_input",
        "devices.video_standard",
        "conversion.default_preset",
        "verification.after_recording",
        "notifications.desktop",
        "disk.warning_minutes",
        "background.max_jobs_recording",
        "calibration.default_profile",
        "appearance.theme",
        "window.geometry",
    ):
        assert group in SETTINGS


def test_missing_file_means_defaults_and_nothing_is_written(path):
    store = SettingsStore.load(path)
    assert store.problems == []
    assert store.get("devices.video_standard") == "PAL"
    assert store.get("disk.warning_minutes") == 30.0
    assert not path.exists() and not path.parent.exists()


def test_values_survive_a_restart_and_only_changes_are_stored(path):
    store = SettingsStore.load(path)
    store.set("folders.capture", "/mnt/tapes")
    store.set("notifications.events.signal_loss", False)
    store.set("background.max_jobs_idle", 2)  # the default: not worth storing
    store.save()
    saved = json.loads(path.read_text())
    assert saved["schema"] == SCHEMA and saved["schema_version"] == 1
    assert saved["settings"] == {
        "folders": {"capture": "/mnt/tapes"},
        "notifications": {"events": {"signal_loss": False}},
    }
    again = SettingsStore.load(path)
    assert again.get("folders.capture") == "/mnt/tapes"
    assert again.capture_folder().as_posix() == "/mnt/tapes"
    assert again.get("notifications.events.signal_loss") is False
    assert not list(path.parent.glob("*.tmp"))


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("folders.capture", "relative/folder"),
        ("folders.capture", 7),
        ("devices.video_input", -1),
        ("devices.video_input", 1.5),
        ("devices.video_standard", "NTSC"),
        ("disk.warning_minutes", float("nan")),
        ("disk.reserve_mib", 1),
        ("notifications.desktop", "yes"),
        ("background.max_jobs_idle", True),
        ("window.geometry", "not base64!"),
        ("verification.after_recording", "never"),
        ("no.such.setting", 1),
    ],
)
def test_invalid_values_are_refused_with_a_reason(path, key, value):
    store = SettingsStore.load(path)
    with pytest.raises(SettingsError) as error:
        store.set(key, value)
    assert str(error.value)
    assert store.as_dict() == SettingsStore(path).as_dict()


def test_disk_thresholds_must_make_sense_together(path):
    store = SettingsStore.load(path)
    with pytest.raises(SettingsError):
        store.set("disk.critical_minutes", 60)
    with pytest.raises(SettingsError):
        store.set("disk.warning_minutes", 5)
    store.update({"disk.warning_minutes": 5, "disk.critical_minutes": 2})
    assert store.disk_policy() == {"warning_minutes": 5.0, "critical_minutes": 2.0, "reserve_bytes": 512 * 1024 * 1024}
    store.reset("disk.critical_minutes")  # resetting one half alone would be inconsistent
    assert store.get("disk.warning_minutes") == 30.0 and store.get("disk.critical_minutes") == 10.0


def test_update_is_all_or_nothing(path):
    store = SettingsStore.load(path)
    with pytest.raises(SettingsError):
        store.update({"notifications.sound": True, "devices.video_input": 99})
    assert store.get("notifications.sound") is False


def test_damaged_file_is_set_aside_not_deleted(path):
    path.parent.mkdir()
    path.write_text('{"settings": {"folders": {"capture": "/mnt/ta')
    store = SettingsStore.load(path)
    assert store.get("folders.capture") is None
    assert len(store.problems) == 1 and "damaged" in store.problems[0]
    kept = list(path.parent.glob("settings.json.damaged-*"))
    assert len(kept) == 1 and kept[0].read_text().startswith('{"settings"')
    store.set("notifications.sound", True)
    store.save()
    assert SettingsStore.load(path).get("notifications.sound") is True


def test_one_bad_value_falls_back_without_losing_the_rest(path):
    path.parent.mkdir()
    path.write_text(
        json.dumps(
            {
                "schema": SCHEMA,
                "schema_version": 1,
                "settings": {
                    "devices": {"video_input": "two", "video": "/dev/video0"},
                    "disk": {"warning_minutes": 5, "critical_minutes": 20},
                },
            }
        )
    )
    store = SettingsStore.load(path)
    assert store.get("devices.video_input") == 0
    assert store.get("devices.video") == "/dev/video0"
    assert (store.get("disk.warning_minutes"), store.get("disk.critical_minutes")) == (30.0, 10.0)
    assert len(store.problems) == 2


def test_settings_from_a_newer_version_are_kept(path):
    path.parent.mkdir()
    newer = {
        "schema": SCHEMA,
        "schema_version": 9,
        "settings": {"future": {"feature": {"level": 3}}, "notifications": {"sound": True, "haptics": "strong"}},
    }
    path.write_text(json.dumps(newer))
    store = SettingsStore.load(path)
    assert any("newer version" in problem for problem in store.problems)
    assert store.get("notifications.sound") is True
    store.set("notifications.desktop", False)
    store.save()
    saved = json.loads(path.read_text())["settings"]
    assert saved["future"] == {"feature": {"level": 3}}
    assert saved["notifications"] == {"desktop": False, "sound": True, "haptics": "strong"}


def test_restore_defaults_for_a_group_and_for_everything(path):
    store = SettingsStore.load(path)
    store.update(
        {"notifications.sound": True, "notifications.events.low_disk_space": False, "appearance.theme": "system"}
    )
    store.reset("notifications")
    assert store.get("notifications.sound") is False and store.get("notifications.events.low_disk_space") is True
    assert store.get("appearance.theme") == "system"
    store.reset()
    assert store.as_dict() == SettingsStore(path).as_dict()


def test_export_and_import_round_trip_without_machine_specific_values(path, tmp_path):
    store = SettingsStore.load(path)
    store.update({"folders.backup": "/mnt/backup", "window.geometry": "QUJD", "disk.warning_minutes": 60})
    exported = store.export_to(tmp_path / "export.json")
    body = json.loads(exported.read_text())["settings"]
    assert body["window"] == {"remember": True} and "setup" not in body
    assert body["devices"]["video_standard"] == "PAL"  # defaults are written out in an export
    with pytest.raises(FileExistsError):
        store.export_to(exported)

    other = SettingsStore.load(tmp_path / "other" / "settings.json")
    result = other.import_from(exported)
    assert result.ok and "folders.backup" in result.applied
    assert other.get("folders.backup") == "/mnt/backup" and other.get("disk.warning_minutes") == 60.0
    assert other.get("window.geometry") is None
    assert not other.path.exists()  # importing does not save by itself


def test_import_skips_bad_values_and_reports_them(path, tmp_path):
    source = tmp_path / "in.json"
    source.write_text(
        json.dumps(
            {
                "schema": SCHEMA,
                "schema_version": 1,
                "settings": {
                    "notifications": {"sound": True},
                    "devices": {"video_input": 400},
                    "disk": {"warning_minutes": 1, "critical_minutes": 50},
                    "window": {"geometry": "QUJD"},
                    "later": {"thing": 1},
                },
            }
        )
    )
    before = source.read_bytes()
    store = SettingsStore.load(path)
    result = store.import_from(source)
    assert result.applied == ("notifications.sound",)
    assert {key for key, _ in result.rejected} == {
        "devices.video_input",
        "disk.warning_minutes",
        "disk.critical_minutes",
    }
    assert result.unknown == ("later.thing",)
    assert store.get("window.geometry") is None and store.get("disk.warning_minutes") == 30.0
    assert source.read_bytes() == before
    assert "1 setting(s) imported" in result.summary()


@pytest.mark.parametrize(
    "content", ["not json", "[]", '{"schema": "something.else", "settings": {}}', '{"schema": "capture.settings"}']
)
def test_import_refuses_files_that_are_not_capture_settings(path, tmp_path, content):
    source = tmp_path / "in.json"
    source.write_text(content)
    with pytest.raises(SettingsError):
        SettingsStore.load(path).import_from(source)


def test_listeners_hear_changes(path):
    store = SettingsStore.load(path)
    heard = []
    store.subscribe(lambda key, value: heard.append((key, value)))
    store.set("notifications.sound", True)
    store.set("notifications.sound", True)
    store.reset("notifications.sound")
    assert heard == [("notifications.sound", True), ("notifications.sound", False)]


def test_shapes_match_the_modules_that_read_them(path):
    store = SettingsStore.load(path)
    from capture.notifications.notifier import Event, NotificationSettings

    store.set("notifications.events.backup_completed", False)
    settings = NotificationSettings.from_dict(store.notification_settings())
    assert settings.desktop is True and not settings.enabled(Event.BACKUP_COMPLETED)
    assert set(store.group("notifications")["events"]) >= {event.value for event in Event}
    assert store.workload_policy() == {"max_jobs_idle": 2, "max_jobs_recording": 1, "load_per_cpu_limit": 0.85}


def test_command_line(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("CAPTURE_CONFIG_DIR", str(tmp_path / "cfg"))
    assert cli.main(["set", "folders.capture", "/mnt/tapes"]) == 0
    assert cli.main(["set", "devices.video_input", "99"]) == 1
    assert cli.main(["export", str(tmp_path / "out.json")]) == 0
    assert cli.main(["reset"]) == 0
    assert SettingsStore.load().get("folders.capture") is None
    assert cli.main(["import", str(tmp_path / "out.json")]) == 0
    assert SettingsStore.load().get("folders.capture") == "/mnt/tapes"
    assert cli.main(["reset", "nonsense"]) == 1
    capsys.readouterr()
    assert cli.main(["show"]) == 0
    assert '* folders.capture = "/mnt/tapes"' in capsys.readouterr().out
