"""Append-only injection history (JSON lines)."""
from __future__ import annotations

import json
import threading
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path


@dataclass
class Entry:
    time: str
    action: str
    payload: str
    success: bool
    detail: str
    title_id: str = ""
    sha256: str = ""


class History:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()

    def add(self, action: str, payload: str, success: bool, detail: str,
            title_id: str = "", sha256: str = "") -> Entry:
        e = Entry(datetime.now().isoformat(timespec="seconds"), action, payload, success, detail, title_id, sha256)
        with self._lock:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(asdict(e)) + "\n")
            except OSError:
                pass  # history must never break an operation
        return e

    def load(self, limit: int = 500) -> list[Entry]:
        out: list[Entry] = []
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return out
        for line in lines[-limit:]:
            try:
                out.append(Entry(**json.loads(line)))
            except (json.JSONDecodeError, TypeError):
                continue
        return out
