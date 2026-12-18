#!/usr/bin/env python3
"""Move saved captures to where the current capture_destinations.json would put them.

  .venv/bin/python capture_relocate.py --dry-run   # show the moves only
  .venv/bin/python capture_relocate.py             # move, and record the new places in the ledger

Uses capture/ledger.jsonl. A file is moved only if it is still where it was saved and unchanged
(same sha256); anything else is reported and left alone.
"""

import argparse
from hashlib import sha256
import os
from pathlib import Path
import re
import sys

from capture_destinations import PATIENT_HANDLERS, ConfigError, Destinations, render, unique
from capture_store import Store


def plan(store, destinations):
    """[(entry, source, target)] for every file whose templated place has changed."""
    latest = {}
    for entry in store.entries():
        latest[(entry["id"], entry["photo"])] = entry
    moves, problems = [], []
    for entry in latest.values():
        destination = destinations.get(entry["destination"])
        if destination is None or destination["handler"] in PATIENT_HANDLERS:
            continue
        values = dict(entry["values"])
        values["folder"] = destination["categories"].get(values["category"], values["folder"])
        source = Path(entry["path"])
        try:
            target = render(destination, values, source.suffix)
        except ConfigError as exc:
            problems.append(f"{source}: {exc}")
            continue
        target = target.with_name(target.stem + entry.get("variant", "") + target.suffix)
        # unique() may have added _2, _3 …: such a file is already in the right place.
        if source.parent == target.parent and re.fullmatch(re.escape(target.stem) + r"(_\d+)?", source.stem):
            continue
        if not source.is_file() or sha256(source.read_bytes()).hexdigest() != entry["sha256"]:
            problems.append(f"{source}: 見つからないか、保存後に変更されています")
            continue
        moves.append((entry, source, target, values))
    return moves, problems


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    root = Path(__file__).resolve().parent
    store = Store(Path(os.environ.get("CAPTURE_DIR", root / "capture")).expanduser())
    destinations, _ = Destinations(os.environ.get("CAPTURE_DESTINATIONS",
                                                  root / "capture_destinations.json")).get()
    moves, problems = plan(store, destinations)
    for entry, source, target, values in moves:
        if args.dry_run:
            print(f"{source}\n  → {target}")
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target = unique(target)
        source.replace(target)
        store.record(dict(entry, values=values, path=str(target), moved_from=str(source)))
        print(f"移動: {source} → {target}")
    for problem in problems:
        print("確認: " + problem, file=sys.stderr)
    print(f"{'移動予定' if args.dry_run else '移動'} {len(moves)}件、要確認 {len(problems)}件")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
