"""Log files: one per day in data/logs/, older ones deleted after the retention period.

Power-quality events are written as one JSON object per line; errors and
system messages as plain text. The web pages can view, export and clear them.
"""

import csv
import io
import json
import logging
import logging.handlers
import os
import re

from .config import LOG_DIR

LOG_FILE = LOG_DIR / "pqmon.log"
LOG_FORMAT = "%(asctime)s %(levelname)s %(message)s"
_handler = None


def setup_logging(retention_days=30):
    """Daily log file + console. Werkzeug request logs are silenced."""
    global _handler
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    _handler = logging.handlers.TimedRotatingFileHandler(
        LOG_FILE, when="midnight", backupCount=max(1, int(retention_days)), encoding="utf-8",
    )
    _handler.setFormatter(logging.Formatter(LOG_FORMAT))
    console = logging.StreamHandler()
    console.setFormatter(logging.Formatter(LOG_FORMAT))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.handlers[:] = [_handler, console]
    logging.getLogger("werkzeug").setLevel(logging.ERROR)


def log_event(record):
    """One power-quality event as a JSON line."""
    logging.info(json.dumps(record, default=str))


def _log_files_oldest_first():
    """Rotated files (pqmon.log.YYYY-MM-DD) then the current one."""
    rotated = sorted(LOG_DIR.glob("pqmon.log.*"))
    return rotated + ([LOG_FILE] if LOG_FILE.exists() else [])


def read_tail(lines=50, max_bytes=64 * 1024):
    """Last lines of the current log, reading only the end of the file.

    Doesn't take the handler lock: the handler flushes after every record, and
    holding the lock would stall threads that log while the file is read.
    """
    try:
        with LOG_FILE.open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            size = stream.tell()
            stream.seek(max(0, size - max_bytes))
            data = stream.read()
    except FileNotFoundError:
        return []
    text = data.decode("utf-8", errors="replace").splitlines()
    if size > max_bytes and text:
        text = text[1:]   # first line is probably cut off
    return text[-lines:]


def read_all():
    """All log files joined, oldest first (for export)."""
    if _handler is not None:
        with _handler.lock:
            _handler.flush()
    parts = []
    for path in _log_files_oldest_first():
        try:
            parts.append(path.read_bytes())
        except FileNotFoundError:
            pass
    return b"".join(parts)


def clear_all():
    """Delete rotated files and truncate the current one in place."""
    for path in LOG_DIR.glob("pqmon.log.*"):
        path.unlink(missing_ok=True)
    if _handler is not None:
        with _handler.lock:
            _handler.flush()
            with LOG_FILE.open("w", encoding="utf-8"):
                pass


def _csv_safe(value):
    """Stop log text being treated as a spreadsheet formula."""
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def to_csv(snapshot):
    """Structured event columns plus every original line."""
    keys = ["event", "kind", "id", "start", "end", "duration_s", "min_pct", "max_pct", "peak_v"]
    fields = ["log_timestamp", "level", *keys, "message", "raw_line"]
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    pattern = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3}) ([A-Z]+) (.*)$")
    for line in snapshot.decode("utf-8", errors="replace").splitlines():
        row = {"raw_line": line, "message": line}
        match = pattern.match(line)
        if match:
            row.update(log_timestamp=match[1], level=match[2], message=match[3])
            try:
                record = json.loads(match[3])
            except ValueError:
                record = None
            if isinstance(record, dict):
                row.update({key: record.get(key, "") for key in keys})
        writer.writerow({key: _csv_safe(value) for key, value in row.items()})
    return output.getvalue().encode("utf-8-sig")
