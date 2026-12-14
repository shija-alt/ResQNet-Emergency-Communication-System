"""Structured logging: one JSON object per line in a file, short text on the console.

Cloud Run: setup_logging(stdout_json=True) writes the JSON lines to stdout instead;
Cloud Logging reads `severity` and `message` from them.

Never logs passwords, tokens or the service account key (no code here receives them).
"""

from __future__ import annotations

import json
import logging
import logging.handlers
import os
import sys
from datetime import datetime, timezone
from pathlib import Path


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        out = {"time": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
               "severity": record.levelname, "level": record.levelname, "logger": record.name, "message": record.getMessage()}
        if record.exc_info:
            out["error"] = self.formatException(record.exc_info)[-2000:]
        return json.dumps(out, ensure_ascii=False)


def setup_logging(path: str | Path | None = None, level: str | None = None, *,
                  stdout_json: bool = False) -> None:
    level = (level or os.environ.get("RESQNET_LOG_LEVEL", "INFO")).upper()
    root = logging.getLogger()
    root.setLevel(level)
    if stdout_json:                       # Cloud Run: structured lines on stdout, nothing on disk
        out = logging.StreamHandler(sys.stdout)
        out.setFormatter(JsonFormatter())
        root.addHandler(out)
        return
    console = logging.StreamHandler()
    console.setLevel("WARNING")
    console.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s", "%H:%M:%S"))
    root.addHandler(console)
    if path:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        fh = logging.handlers.RotatingFileHandler(path, maxBytes=5_000_000, backupCount=3, encoding="utf-8")
        fh.setFormatter(JsonFormatter())
        root.addHandler(fh)
