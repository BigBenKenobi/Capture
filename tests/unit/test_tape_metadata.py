import json

from capture.metadata.tape import SCHEMA_VERSION, TapeMetadata, export_tags, load_tape, save_tape, validate

LEGACY = {"tape": "Xmas 1994", "started": "2026-12-20T10:00:00", "finished": "2026-12-20T13:00:00", "checks": "pass"}


def write(root, document):
    root.mkdir(parents=True, exist_ok=True)
    (root / "tape.json").write_text(document if isinstance(document, str) else json.dumps(document))


def test_legacy_tape_json_loads_and_round_trips_without_losing_keys(tmp_path):
    root = tmp_path / "Xmas-1994"
    write(root, LEGACY)
    meta = load_tape(root)
    assert meta.schema_version == 0 and meta.problem is None
    assert meta.label == "Xmas 1994" and meta.digitisation_date == "2026-12-20T10:00:00"
    assert len(meta.tape_id) == 32

    meta.title, meta.people, meta.tags = "Christmas at Nan's", ["Nan", "Pop"], ["family", "christmas"]
    meta.custom = {"shelf": "B3"}
    save_tape(root, meta)
    saved = json.loads((root / "tape.json").read_text())
    for key, value in LEGACY.items():
        assert saved[key] == value
    assert saved["schema_version"] == SCHEMA_VERSION and saved["tape_id"] == meta.tape_id

    again = load_tape(root)  # as after an application restart
    assert again == meta and again.schema_version == SCHEMA_VERSION
    assert again.custom == {"shelf": "B3"} and again.extra["checks"] == "pass"


def test_label_keeps_legacy_tape_key_in_step(tmp_path):
    root = tmp_path / "t"
    write(root, LEGACY)
    meta = load_tape(root)
    meta.label = "Christmas 1994"
    save_tape(root, meta)
    assert json.loads((root / "tape.json").read_text())["tape"] == "Christmas 1994"


def test_save_keeps_keys_written_by_other_code_after_load(tmp_path):
    root = tmp_path / "t"
    write(root, {"tape": "A", "started": "2026-01-01T00:00:00"})
    meta = load_tape(root)
    on_disk = json.loads((root / "tape.json").read_text())
    on_disk.update(finished="2026-01-01T03:00:00", checks="pass")  # the recorder finishing meanwhile
    write(root, on_disk)
    meta.description = "Edited while recording"
    save_tape(root, meta)
    saved = json.loads((root / "tape.json").read_text())
    assert saved["checks"] == "pass" and saved["finished"] == "2026-01-01T03:00:00"
    assert saved["description"] == "Edited while recording"


def test_missing_and_damaged_files_load_as_defaults_with_a_problem(tmp_path):
    missing = load_tape(tmp_path / "Tape-001")
    assert missing.problem == "tape.json is missing" and missing.label == "Tape-001"

    root = tmp_path / "Tape-002"
    write(root, '{"tape": "half writ')
    damaged = load_tape(root)
    assert "damaged" in damaged.problem and damaged.label == "Tape-002"

    write(tmp_path / "Tape-003", "[1, 2]")
    assert load_tape(tmp_path / "Tape-003").problem


def test_saving_over_a_damaged_file_keeps_a_copy(tmp_path):
    root = tmp_path / "Tape-002"
    write(root, '{"tape": "half writ')
    meta = load_tape(root)
    meta.title = "Recovered title"
    save_tape(root, meta)
    copies = list(root.glob("tape.json.damaged-*"))
    assert len(copies) == 1 and copies[0].read_text() == '{"tape": "half writ'
    assert load_tape(root).title == "Recovered title" and load_tape(root).problem is None
    assert not list(root.glob(".*.tmp"))


def test_odd_values_never_raise(tmp_path):
    root = tmp_path / "t"
    write(
        root,
        {
            "schema_version": 1,
            "tape_id": "abc",
            "people": "Nan",
            "tags": [1, "", "x"],
            "part": "two",
            "title": 7,
            "custom": [],
            "future_key": {"a": 1},
        },
    )
    meta = load_tape(root)
    assert meta.people == ["Nan"] and meta.tags == ["1", "x"] and meta.part is None and meta.title == "7"
    assert meta.extra == {"future_key": {"a": 1}}
    newer = TapeMetadata.from_dict({"schema_version": 9})
    assert "newer" in newer.problem


def test_all_plan_fields_survive_a_restart(tmp_path):
    meta = TapeMetadata(
        label="Tape-007",
        title="Wedding",
        recording_date="1991-03-02",
        approximate_date="early 1991",
        people=["A", "B"],
        location="Geelong",
        description="Ceremony and reception",
        tape_format="VHS",
        tape_condition="Mould on edge",
        recording_mode="LP",
        playback_deck="Panasonic NV-HS1000",
        capture_device="Hauppauge USB-Live2",
        operator_notes="Tracking adjusted at 0:41",
        tags=["wedding"],
        digitisation_date="2026-12-22",
        part=2,
        related_parts=["Tape-007-part-01"],
        custom={"box": 4},
    )
    save_tape(tmp_path / "Tape-007", meta)
    assert load_tape(tmp_path / "Tape-007") == meta
    assert validate(meta) == []


def test_validation_explains_problems():
    meta = TapeMetadata(
        recording_date="23/07/1994", recording_mode="XP", digitisation_date="yesterday", tags=["a", "A"], part=0
    )
    problems = validate(meta)
    assert len(problems) == 5 and any("23/07/1994" in problem for problem in problems)
    assert validate(TapeMetadata(recording_date="1994-07")) == []
    assert validate(TapeMetadata(recording_date="2999-01-01")) == ["Recording date 2999-01-01 is in the future."]


def test_export_tags_only_include_filled_fields():
    assert set(export_tags(TapeMetadata(tape_id="x"))) == {"source_tape_id"}
    tags = export_tags(
        TapeMetadata(
            tape_id="x",
            label="Tape-007",
            title="Wedding",
            recording_date="1991-03-02",
            people=["A", "B"],
            tags=["wedding"],
            description="d",
            part=2,
        )
    )
    assert tags["title"] == "Wedding" and tags["album"] == "Tape-007" and tags["date"] == "1991-03-02"
    assert tags["artist"] == "A, B" and tags["keywords"] == "wedding" and tags["track"] == "2"
    assert all(isinstance(value, str) and value for value in tags.values())
