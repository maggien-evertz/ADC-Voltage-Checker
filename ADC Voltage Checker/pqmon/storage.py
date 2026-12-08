"""SQLite storage in data/pqmon.db, written only by the storage thread.

Tables
    chunks  continuous recording: one row per second (~600 samples/s), L-G and
            N-G waveforms + 50 ms RMS/frequency summaries + per-second min/max
    events  power-quality events (kind, start/end, worst value, keep/ack flags)
    clips   full-rate waveform around events (2 s before .. 2 s after)

Waveforms are stored as int16 steps of 20 mV, delta-coded, byte-shuffled and
zlib-compressed. Retention runs hourly: anything older than the retention period
is deleted unless its event is marked "Keep", and the oldest recording is also
deleted whenever free space drops below the minimum.
"""

import contextlib
import logging
import math
import queue
import shutil
import sqlite3
import threading
import time
import zlib

import numpy as np

from .config import DATA_DIR, DB_PATH, STORE_LSB_V

SCHEMA = """
CREATE TABLE IF NOT EXISTS chunks (
    t0 REAL PRIMARY KEY, rate REAL, n INTEGER, lg BLOB, ng BLOB, summary BLOB,
    rms_min REAL, rms_max REAL, freq_avg REAL, ng_max REAL);
CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY, kind TEXT, t_start REAL, t_end REAL, duration_s REAL,
    min_pct REAL, max_pct REAL, worst_v REAL, nominal_v REAL,
    clip_id TEXT, clip_offset_s REAL, keep INTEGER DEFAULT 0, ack INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS events_start ON events(t_start);
CREATE TABLE IF NOT EXISTS clips (
    id TEXT PRIMARY KEY, t0 REAL, rate REAL, n INTEGER, lg BLOB, ng BLOB, truncated INTEGER);
"""
EVENT_COLUMNS = ("id", "kind", "t_start", "t_end", "duration_s", "min_pct", "max_pct", "worst_v",
                 "nominal_v", "clip_id", "clip_offset_s", "keep", "ack")


# ==============================================================================
# waveform packing
# ==============================================================================

def pack_wave(volts):
    q = np.clip(np.round(np.asarray(volts, dtype=np.float64) / STORE_LSB_V), -32768, 32767).astype("<i2")
    delta = np.empty_like(q)
    delta[:1] = q[:1]
    delta[1:] = np.diff(q)                       # wraps in int16; cumsum undoes it exactly
    return zlib.compress(delta.view(np.uint8).reshape(-1, 2).T.tobytes(), 6)


def unpack_wave(blob, n):
    raw = np.frombuffer(zlib.decompress(blob), dtype=np.uint8).reshape(2, n).T.copy()
    return np.cumsum(raw.view("<i2").ravel(), dtype=np.int16).astype(np.float32) * STORE_LSB_V


def _finite(value):
    return value if value is not None and math.isfinite(value) else None


# ==============================================================================
# storage
# ==============================================================================

class Storage:
    def __init__(self, settings, path=DB_PATH):
        self.settings = settings
        self.path = path
        self.queue = queue.Queue(maxsize=20000)
        self.dropped = 0
        self.error = None
        self._stop = threading.Event()
        self._thread = None
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        with self._session() as conn:
            conn.executescript(SCHEMA)

    def _connect(self):
        conn = sqlite3.connect(self.path, timeout=15)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.row_factory = sqlite3.Row
        return conn

    @contextlib.contextmanager
    def _session(self):
        """Short-lived connection for the web thread: commit on success, always close."""
        conn = self._connect()
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    # ---------------------------------------------------------------- writer thread
    def put(self, kind, item):
        """Called from the processing thread; never blocks."""
        try:
            self.queue.put_nowait((kind, item))
        except queue.Full:
            self.dropped += 1

    def start(self):
        self._thread = threading.Thread(target=self._run, name="storage", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=10)

    def _run(self):
        conn = self._connect()
        last_commit = time.monotonic()
        next_retention = time.monotonic() + 60
        while not (self._stop.is_set() and self.queue.empty()):
            try:
                kind, item = self.queue.get(timeout=0.5)
                getattr(self, "_write_" + kind)(conn, item)
            except queue.Empty:
                pass
            except Exception as exc:
                self.error = f"Storage error: {exc}"
                logging.exception("Storage write failed")
            now = time.monotonic()
            if now - last_commit >= 1.0:
                self._commit(conn)
                last_commit = now
            if now >= next_retention:
                self._retention(conn)
                next_retention = now + 3600
        self._commit(conn)
        conn.close()

    def _commit(self, conn):
        try:
            conn.commit()
            self.error = None
        except sqlite3.Error as exc:
            self.error = f"Storage error: {exc}"
            logging.error("Database commit failed: %s", exc)

    def _write_chunk(self, conn, chunk):
        summary = np.array(chunk["summary"], dtype="<f8").reshape(-1, 5)
        with np.errstate(all="ignore"):
            stats = ((float(np.nanmin(summary[:, 1])), float(np.nanmax(summary[:, 2])),
                      float(np.nanmean(summary[:, 3])), float(np.nanmax(summary[:, 4])))
                     if len(summary) else (None,) * 4)
        conn.execute(
            "INSERT OR REPLACE INTO chunks VALUES (?,?,?,?,?,?,?,?,?,?)",
            (chunk["t0"], chunk["rate"], len(chunk["lg"]), pack_wave(chunk["lg"]), pack_wave(chunk["ng"]),
             zlib.compress(summary.tobytes(), 6), *[_finite(v) for v in stats]),
        )

    def _write_event_start(self, conn, event):
        conn.execute(
            "INSERT OR IGNORE INTO events (id, kind, t_start, min_pct, max_pct, worst_v, nominal_v,"
            " clip_id, clip_offset_s) VALUES (?,?,?,?,?,?,?,?,?)",
            (event["id"], event["kind"], event["start"], event["min_pct"], event["max_pct"],
             event["worst_v"], event["nominal_v"], event["clip_id"], event["clip_offset_s"]),
        )

    def _write_event_end(self, conn, event):
        self._write_event_start(conn, event)
        conn.execute(
            "UPDATE events SET kind=?, t_end=?, duration_s=?, min_pct=?, max_pct=?, worst_v=? WHERE id=?",
            (event["kind"], event["end"], event["duration_s"], event["min_pct"], event["max_pct"],
             event["worst_v"], event["id"]),
        )

    def _write_clip(self, conn, clip):
        conn.execute(
            "INSERT OR REPLACE INTO clips VALUES (?,?,?,?,?,?,?)",
            (clip["id"], clip["t0"], clip["rate"], len(clip["lg"]), pack_wave(clip["lg"]),
             pack_wave(clip["ng"]), int(clip["truncated"])),
        )

    # ---------------------------------------------------------------- retention
    def _retention(self, conn):
        try:
            cfg = self.settings.snapshot()
            cutoff = time.time() - cfg["retention_days"] * 86400
            kept = "SELECT clip_id FROM events WHERE keep=1 AND clip_id IS NOT NULL"
            conn.execute("DELETE FROM chunks WHERE t0 < ?", (cutoff,))
            conn.execute("DELETE FROM events WHERE t_start < ? AND keep=0", (cutoff,))
            conn.execute(f"DELETE FROM clips WHERE t0 < ? AND id NOT IN ({kept})", (cutoff,))
            conn.commit()
            # low disk space: delete the oldest hour of recording until there's room
            for _ in range(500):
                if self._free_bytes(conn) >= cfg["min_free_gb"] * 1e9:
                    break
                oldest = conn.execute("SELECT MIN(t0) FROM chunks").fetchone()[0]
                if oldest is None:
                    break
                conn.execute("DELETE FROM chunks WHERE t0 < ?", (oldest + 3600,))
                conn.execute(f"DELETE FROM clips WHERE t0 < ? AND id NOT IN ({kept})", (oldest + 3600,))
                conn.commit()
                logging.warning("Low disk space: deleted recording older than %s",
                                time.strftime("%Y-%m-%d %H:%M", time.localtime(oldest + 3600)))
        except sqlite3.Error as exc:
            logging.error("Retention cleanup failed: %s", exc)

    def _free_bytes(self, conn):
        """Disk free space + space SQLite can reuse inside the database file."""
        free_pages = conn.execute("PRAGMA freelist_count").fetchone()[0]
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        return shutil.disk_usage(DATA_DIR).free + free_pages * page_size

    # ---------------------------------------------------------------- delete (web thread)
    def delete_events(self, include_kept=False, skip_ids=()):
        """Delete events and their full-rate clips. Events marked Keep stay unless
        include_kept; skip_ids (events still in progress) always stay.
        The continuous recording is not touched. Returns (deleted, remaining)."""
        sql = "DELETE FROM events WHERE 1=1"
        args = list(skip_ids)
        if args:
            sql += f" AND id NOT IN ({','.join('?' * len(args))})"
        if not include_kept:
            sql += " AND keep=0"
        with self._session() as conn:
            deleted = conn.execute(sql, args).rowcount
            conn.execute("DELETE FROM clips WHERE id NOT IN "
                         "(SELECT clip_id FROM events WHERE clip_id IS NOT NULL)")
            remaining = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        self._stats_cache = (0.0, None)             # Settings page shows the new counts at once
        return deleted, remaining

    # ---------------------------------------------------------------- reads (web thread)
    def count_events_since(self, t):
        with self._session() as conn:
            rows = conn.execute("SELECT kind, COUNT(*) FROM events WHERE t_start >= ? GROUP BY kind", (t,))
            return {kind: count for kind, count in rows}

    def list_events(self, t0=None, t1=None, kinds=None, limit=500):
        sql = "SELECT * FROM events WHERE 1=1"
        args = []
        if t0 is not None:
            sql += " AND t_start >= ?"
            args.append(t0)
        if t1 is not None:
            sql += " AND t_start < ?"
            args.append(t1)
        if kinds:
            sql += f" AND kind IN ({','.join('?' * len(kinds))})"
            args.extend(kinds)
        sql += " ORDER BY t_start DESC LIMIT ?"
        args.append(int(limit))
        with self._session() as conn:
            return [dict(row) for row in conn.execute(sql, args)]

    def get_event(self, event_id):
        with self._session() as conn:
            row = conn.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone()
            return dict(row) if row else None

    def set_event_flags(self, event_id, keep=None, ack=None):
        with self._session() as conn:
            if keep is not None:
                conn.execute("UPDATE events SET keep=? WHERE id=?", (int(bool(keep)), event_id))
            if ack is not None:
                conn.execute("UPDATE events SET ack=? WHERE id=?", (int(bool(ack)), event_id))
            return conn.total_changes > 0

    def ack_all(self):
        with self._session() as conn:
            conn.execute("UPDATE events SET ack=1 WHERE ack=0")
            return conn.total_changes

    def unacked(self, since, limit=20):
        with self._session() as conn:
            rows = conn.execute("SELECT * FROM events WHERE ack=0 AND t_start >= ? ORDER BY t_start DESC LIMIT ?",
                                (since, limit))
            return [dict(row) for row in rows]

    def get_clip(self, clip_id):
        with self._session() as conn:
            row = conn.execute("SELECT * FROM clips WHERE id=?", (clip_id,)).fetchone()
        if not row:
            return None
        return {"id": row["id"], "t0": row["t0"], "rate": row["rate"], "truncated": bool(row["truncated"]),
                "lg": unpack_wave(row["lg"], row["n"]), "ng": unpack_wave(row["ng"], row["n"])}

    def overview(self, t0, t1, bucket_s):
        """Min/max L-N RMS, mean frequency, max N-G per bucket (for the day timeline)."""
        with self._session() as conn:
            rows = conn.execute(
                "SELECT MIN(t0), MIN(rms_min), MAX(rms_max), AVG(freq_avg), MAX(ng_max) FROM chunks"
                " WHERE t0 >= ? AND t0 < ? GROUP BY CAST((t0 - ?) / ? AS INTEGER) ORDER BY 1",
                (t0, t1, t0, bucket_s))
            return [list(row) for row in rows]

    def segments(self, t0, t1):
        """Continuous recording between t0 and t1 as contiguous segments + summaries."""
        with self._session() as conn:
            rows = conn.execute("SELECT * FROM chunks WHERE t0 >= ? AND t0 < ? ORDER BY t0", (t0 - 1.0, t1)).fetchall()
        segments, summary = [], []
        for row in rows:
            lg, ng = unpack_wave(row["lg"], row["n"]), unpack_wave(row["ng"], row["n"])
            last = segments[-1] if segments else None
            # consecutive seconds join into one segment; a real gap (restart, clock change) starts a new one
            if last and abs(last["t0"] + last["n"] / last["rate"] - row["t0"]) < 0.05:
                last["lg"].append(lg)
                last["ng"].append(ng)
                last["n"] += row["n"]
            else:
                segments.append({"t0": row["t0"], "rate": row["rate"], "n": row["n"], "lg": [lg], "ng": [ng]})
            if row["summary"]:
                summary.extend(np.frombuffer(zlib.decompress(row["summary"]), dtype="<f8").reshape(-1, 5).tolist())
        for seg in segments:
            seg["lg"], seg["ng"] = np.concatenate(seg["lg"]), np.concatenate(seg["ng"])
        return segments, [r for r in summary if t0 <= r[0] < t1]

    def summary_rows(self, t0, t1):
        """Only the 50 ms summaries (no waveforms) - used to refill the live trend after a restart."""
        with self._session() as conn:
            blobs = conn.execute("SELECT summary FROM chunks WHERE t0 >= ? AND t0 < ? ORDER BY t0", (t0, t1)).fetchall()
        rows = []
        for (blob,) in blobs:
            if blob:
                rows.extend(np.frombuffer(zlib.decompress(blob), dtype="<f8").reshape(-1, 5).tolist())
        return [tuple(r) for r in rows]

    def stats(self):
        # Counting a month of recording (~2.6 million chunks) takes a while on the SD card,
        # and the Settings page asks every 2 s, so the database part is reused for 15 s.
        cached_at, counts = getattr(self, "_stats_cache", (0.0, None))
        if counts is None or time.monotonic() - cached_at > 15.0:
            with self._session() as conn:
                chunks, oldest = conn.execute("SELECT COUNT(*), MIN(t0) FROM chunks").fetchone()
                events = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
                kept = conn.execute("SELECT COUNT(*) FROM events WHERE keep=1").fetchone()[0]
                clips = conn.execute("SELECT COUNT(*) FROM clips").fetchone()[0]
            size = sum(p.stat().st_size for p in DATA_DIR.glob("pqmon.db*") if p.exists())
            counts = {"db_bytes": size, "recorded_hours": chunks / 3600.0, "oldest": oldest,
                      "events": events, "kept": kept, "clips": clips}
            self._stats_cache = (time.monotonic(), counts)
        disk = shutil.disk_usage(DATA_DIR)
        return {**counts, "disk_free": disk.free, "disk_total": disk.total,
                "queue": self.queue.qsize(), "dropped": self.dropped, "error": self.error}
