"""Schema versions and migrations for Capture's metadata documents.

Every metadata document carries a top-level integer ``schema_version``. A document without
one was written before versioning and is treated as version 0. Loading always goes through
:func:`upgrade`, which applies migrations in memory only: files on disk are rewritten only
when the application next saves that document, and never just because it was opened.

A document written by a NEWER version of Capture is loaded as-is and flagged, so an older
copy of the application shows what it understands and does not rewrite the rest.
"""

from __future__ import annotations

import copy
from collections.abc import Callable
from typing import Any

SCHEMA_KEY = "schema_version"

# Document kinds and their current schema version.
SESSION = "session"  # session.json: how the recording was made, and its states
TAPE = "tape"  # tape.json: what is on the tape (owned by capture.metadata.tape)
REPORT = "report"  # report.json: verification report
RECIPE = "recipe"  # <name>.convert.json: conversion record (recipe, commands, validation)

CURRENT: dict[str, int] = {SESSION: 1, TAPE: 1, REPORT: 1, RECIPE: 2}

Migration = Callable[[dict[str, Any]], dict[str, Any]]

# MIGRATIONS[kind][n] turns a version n document into version n + 1. A migration receives a
# private copy, must not lose information (unknown keys are carried over), and must work on
# incomplete documents.
MIGRATIONS: dict[str, dict[int, Migration]] = {kind: {} for kind in CURRENT}


class SchemaError(ValueError):
    """A document that cannot be interpreted at all (for example, not a JSON object)."""


def migration(kind: str, from_version: int) -> Callable[[Migration], Migration]:
    """Register a migration from ``from_version`` to the next version."""

    def register(function: Migration) -> Migration:
        MIGRATIONS[kind][from_version] = function
        return function

    return register


def version_of(document: Any) -> int:
    """The schema version of a document; 0 for one written before versioning."""
    if not isinstance(document, dict):
        raise SchemaError("Metadata document is not a JSON object.")
    value = document.get(SCHEMA_KEY, 0)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise SchemaError(f"Invalid {SCHEMA_KEY}: {value!r}")
    return value


def stamp(kind: str, document: dict[str, Any]) -> dict[str, Any]:
    """Return ``document`` marked with the current schema version (first key, for readability)."""
    return {SCHEMA_KEY: CURRENT[kind], **{key: value for key, value in document.items() if key != SCHEMA_KEY}}


def upgrade(kind: str, document: Any) -> tuple[dict[str, Any], list[str]]:
    """Return ``(document at the current version, notes)`` without touching the input.

    ``notes`` explains anything the caller may want to show: migrations applied, or that the
    document comes from a newer version of Capture.
    """
    version = version_of(document)
    current = CURRENT[kind]
    notes: list[str] = []
    result: dict[str, Any] = copy.deepcopy(document)
    if version > current:
        notes.append(
            f"Written by a newer version of Capture ({kind} schema {version}; this version understands {current})."
        )
        return result, notes
    while version < current:
        step = MIGRATIONS[kind].get(version)
        if step is not None:
            result = step(result)
        version += 1
        result[SCHEMA_KEY] = version
    if version_of(document) != current:
        notes.append(f"Read as {kind} schema {current} (stored as {version_of(document)}); the file is unchanged.")
    return result, notes
