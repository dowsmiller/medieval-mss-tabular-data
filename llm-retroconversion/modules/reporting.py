from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path


def create_report(report_dir: Path) -> Path:
    report_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = report_dir / f"report-{stamp}.jsonl"
    counter = 1
    while True:
        try:
            with path.open("x", encoding="utf-8", newline="\n"):
                return path
        except FileExistsError:
            path = report_dir / f"report-{stamp}-{counter}.jsonl"
            counter += 1


def append_report(path: Path, entry: dict[str, object]) -> None:
    with path.open("a", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(entry, ensure_ascii=False) + "\n")
