"""Logging: rotating file + optional callback handler for the GUI console."""
from __future__ import annotations

import logging
import logging.handlers
from pathlib import Path
from typing import Callable

FMT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"


class CallbackHandler(logging.Handler):
    def __init__(self, cb: Callable[[str, int], None]):
        super().__init__()
        self.cb = cb
        self.setFormatter(logging.Formatter("%(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        if not record.name.startswith("bo2inject"):
            return  # keep third-party library chatter out of the GUI console
        try:
            self.cb(self.format(record), record.levelno)
        except Exception:  # noqa: BLE001
            pass


def setup(log_file: Path, level: int = logging.INFO) -> logging.Logger:
    root = logging.getLogger()
    root.setLevel(level)
    if not any(isinstance(h, logging.handlers.RotatingFileHandler) for h in root.handlers):
        try:
            log_file.parent.mkdir(parents=True, exist_ok=True)
            fh = logging.handlers.RotatingFileHandler(log_file, maxBytes=1_000_000, backupCount=3)
            fh.setFormatter(logging.Formatter(FMT))
            root.addHandler(fh)
        except OSError:
            pass
    return root
