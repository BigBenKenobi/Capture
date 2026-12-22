"""``capture settings``: show, export, import and reset settings from a terminal."""

from __future__ import annotations

import argparse
import json
import sys

from .store import SETTINGS, SettingsError, SettingsStore


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="capture settings", description="Show or change Capture's settings.")
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("show", help="print every setting and its value (the default)")
    commands.add_parser("path", help="print where the settings file is kept")
    setter = commands.add_parser("set", help="change one setting, for example: set disk.warning_minutes 45")
    setter.add_argument("key", choices=sorted(SETTINGS), metavar="KEY")
    setter.add_argument("value", help="the new value; use null to clear it")
    export = commands.add_parser("export", help="save the settings to a file for another computer")
    export.add_argument("file")
    importer = commands.add_parser("import", help="apply settings from an exported file")
    importer.add_argument("file")
    reset = commands.add_parser("reset", help="restore defaults for everything, one group or one setting")
    reset.add_argument("key", nargs="?", help="for example disk or disk.warning_minutes; omit for everything")
    args = parser.parse_args(argv)

    store = SettingsStore.load()
    for problem in store.problems:
        print(problem, file=sys.stderr)
    try:
        if args.command in (None, "show"):
            for key in sorted(SETTINGS):
                marker = " " if store.is_default(key) else "*"
                print(f"{marker} {key} = {json.dumps(store.get(key))}")
            print("\n* changed from the default")
        elif args.command == "path":
            print(store.path)
        elif args.command == "set":
            try:
                value = json.loads(args.value)
            except ValueError:
                value = args.value  # plain text such as a folder
            store.set(args.key, value)
            store.save()
            print(f"{args.key} = {json.dumps(store.get(args.key))}")
        elif args.command == "export":
            print(f"Settings saved to {store.export_to(args.file)}")
        elif args.command == "import":
            result = store.import_from(args.file)
            store.save()
            print(result.summary())
            for key, reason in result.rejected:
                print(f"  {key}: {reason}", file=sys.stderr)
            return 0 if result.ok else 1
        elif args.command == "reset":
            if args.key and args.key not in SETTINGS and not any(name.startswith(args.key + ".") for name in SETTINGS):
                raise SettingsError(f"Unknown setting or group: {args.key}")
            store.reset(args.key)
            store.save()
            print("Defaults restored." if not args.key else f"Defaults restored for {args.key}.")
    except (SettingsError, FileExistsError) as error:
        print(error, file=sys.stderr)
        return 1
    return 0
