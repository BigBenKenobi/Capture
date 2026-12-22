import pytest

from capture.metadata import schema


def test_documents_without_a_version_are_legacy_version_zero():
    assert schema.version_of({"tape": "x"}) == 0
    assert schema.version_of({"schema_version": 1}) == 1


@pytest.mark.parametrize(
    "bad", [[], "text", None, {"schema_version": "1"}, {"schema_version": -1}, {"schema_version": True}]
)
def test_uninterpretable_documents_raise_schema_error(bad):
    with pytest.raises(schema.SchemaError):
        schema.version_of(bad)


def test_stamp_puts_the_version_first_and_keeps_everything_else():
    stamped = schema.stamp(schema.TAPE, {"tape": "Wedding", "schema_version": 0, "custom": {"a": 1}})
    assert list(stamped) == ["schema_version", "tape", "custom"]
    assert stamped["schema_version"] == schema.CURRENT[schema.TAPE]


def test_upgrade_never_modifies_its_input_and_keeps_unknown_keys():
    original = {"tape": "Wedding", "unknown_future_key": [1, 2, 3]}
    upgraded, notes = schema.upgrade(schema.TAPE, original)
    assert original == {"tape": "Wedding", "unknown_future_key": [1, 2, 3]}
    assert upgraded["unknown_future_key"] == [1, 2, 3]
    assert upgraded["schema_version"] == 1
    assert notes and "file is unchanged" in notes[0]


def test_migrations_run_in_order(monkeypatch):
    monkeypatch.setitem(schema.CURRENT, schema.TAPE, 3)
    monkeypatch.setitem(schema.MIGRATIONS, schema.TAPE, {})

    @schema.migration(schema.TAPE, 1)
    def rename(document):
        document["label"] = document.pop("tape")
        return document

    @schema.migration(schema.TAPE, 2)
    def add_tags(document):
        document.setdefault("tags", [])
        return document

    upgraded, _ = schema.upgrade(schema.TAPE, {"tape": "Wedding"})
    assert upgraded == {"label": "Wedding", "tags": [], "schema_version": 3}
    already, notes = schema.upgrade(schema.TAPE, {"schema_version": 3, "label": "x"})
    assert already == {"schema_version": 3, "label": "x"}
    assert notes == []


def test_newer_documents_are_returned_untouched_with_a_note():
    document = {"schema_version": 42, "anything": True}
    upgraded, notes = schema.upgrade(schema.SESSION, document)
    assert upgraded == document
    assert "newer version" in notes[0]
