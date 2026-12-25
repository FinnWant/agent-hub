"""Give a finished run in a demo database some screenshots, as if its agent had taken them.

Usage: python -m tests.seed_evidence <db path> <run id> <folder of kiln-shot PNGs and their .json notes>

Demo mode simulates the sandboxes, so there is nothing to collect from; this puts the files
through the same checks and rebuilding as collection, for looking at the UI.
"""

from __future__ import annotations

import dataclasses
import sys
from pathlib import Path
from types import SimpleNamespace

from app import config
from app.db import Database
from app.evidence import Evidence


def main(db_path: str, run_id: str, folder: str) -> None:
    config.settings = dataclasses.replace(config.settings, db_path=Path(db_path))
    db = Database(db_path)
    jobs = SimpleNamespace(add=lambda *a: None)
    ev = Evidence(SimpleNamespace(db=db, finish_listeners=[], hooks=[], jobs=jobs))
    run = db.get_run(run_id)
    if run is None:
        sys.exit(f"no run {run_id} in {db_path}")
    for png in sorted(Path(folder).glob("*.png")):
        note = png.with_suffix(".json")
        ev.store(run, run.id, png.name, png.read_bytes(), note.read_bytes() if note.exists() else None,
                 png.stat().st_mtime)
        print("stored", png.name)
    ev._update_report(run, ev.count(run.id))


if __name__ == "__main__":
    main(*sys.argv[1:4])
