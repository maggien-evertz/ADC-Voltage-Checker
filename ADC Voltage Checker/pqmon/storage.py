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

# ------------------------------------------------------------------ database layout
# Times are Unix epoch seconds (float). "IF NOT EXISTS" makes this safe to run at every
# start: an existing database keeps its data, a new one gets the tables.
#   chunks  t0 (start of the 1-second chunk) is the primary key, so playback can look up a
#           time range quickly. lg/ng/summary are compressed blobs (see pack_wave); the
#           rms_min/rms_max/freq_avg/ng_max columns repeat the summary's extremes as plain
#           numbers so the day timeline (overview) can be built in SQL without unpacking blobs.
#   events  clip_id points to the clips row holding the full-rate waveform; clip_offset_s is
#           where the event starts inside that clip. keep=1 protects the event (and its clip)
#           from retention; ack=1 hides it from the dashboard's unacknowledged list.
#           events_start indexes t_start because the list/count/retention queries filter
#           and sort on it. For DISTORTION events max_pct is the worst cycle-to-cycle shape
#           change and thd_pct the worst THD (thd_pct is empty for every other kind).
#   clips   one full-rate capture; events that happen close together share one clip.
#           truncated=1 means it hit the maximum clip length while an event was still active.
SCHEMA = """
CREATE TABLE IF NOT EXISTS chunks (
    t0 REAL PRIMARY KEY, rate REAL, n INTEGER, lg BLOB, ng BLOB, summary BLOB,
    rms_min REAL, rms_max REAL, freq_avg REAL, ng_max REAL);
CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY, kind TEXT, t_start REAL, t_end REAL, duration_s REAL,
    min_pct REAL, max_pct REAL, worst_v REAL, nominal_v REAL,
    clip_id TEXT, clip_offset_s REAL, keep INTEGER DEFAULT 0, ack INTEGER DEFAULT 0,
    thd_pct REAL);
CREATE INDEX IF NOT EXISTS events_start ON events(t_start);
CREATE TABLE IF NOT EXISTS clips (
    id TEXT PRIMARY KEY, t0 REAL, rate REAL, n INTEGER, lg BLOB, ng BLOB, truncated INTEGER);
"""


# ==============================================================================
# waveform packing
# Turns a float waveform into a small blob for the chunks/clips tables and back.
# A mains waveform changes little from sample to sample, so storing differences
# (delta) gives small numbers; putting all low bytes before all high bytes
# (byte-shuffle) groups the mostly-zero high bytes, and zlib then squeezes them well.
# ==============================================================================

def pack_wave(volts):
    """Volts -> compressed blob: int16 steps of STORE_LSB_V (clipped to +/-655 V at 20 mV),
    delta-coded, low/high bytes split into two runs, zlib level 6."""
    q = np.clip(np.round(np.asarray(volts, dtype=np.float64) / STORE_LSB_V), -32768, 32767).astype("<i2")
    delta = np.empty_like(q)
    delta[:1] = q[:1]
    delta[1:] = np.diff(q)                       # wraps in int16; cumsum undoes it exactly
    return zlib.compress(delta.view(np.uint8).reshape(-1, 2).T.tobytes(), 6)


def unpack_wave(blob, n):
    """Reverse of pack_wave: blob of n samples -> float32 volts."""
    raw = np.frombuffer(zlib.decompress(blob), dtype=np.uint8).reshape(2, n).T.copy()
    return np.cumsum(raw.view("<i2").ravel(), dtype=np.int16).astype(np.float32) * STORE_LSB_V


def unpack_summary(blob):
    """A chunk's stored 50 ms summary rows -> list of 5-value rows."""
    return np.frombuffer(zlib.decompress(blob), dtype="<f8").reshape(-1, 5).tolist()


def _finite(value):
    """NaN/inf -> None (stored as NULL), e.g. freq_avg for a second with no frequency reading."""
    return value if value is not None and math.isfinite(value) else None


# ==============================================================================
# storage
# ==============================================================================

class Storage:
    """The one database object, shared by three kinds of caller:

    * the processing thread (dsp.py) hands over chunks, events and clips with put();
    * the storage thread (_run) is the only one that writes those to the database;
    * the web threads (web.py) read, and change flags/delete, through short sessions.

    Each thread uses its own SQLite connection (a connection must not be shared
    between threads). WAL mode lets readers carry on while the writer writes.
    """

    def __init__(self, settings, path=DB_PATH):
        self.settings = settings
        self.path = path
        # buffer between the processing thread and the disk; ~1 chunk/s plus events and
        # clips normally, so 20000 items only fill up if the disk stalls for a long time
        self.queue = queue.Queue(maxsize=20000)
        self._stats_cache = (0.0, None)             # (monotonic time, database counts), see stats()
        self.dropped = 0                            # items lost because the queue was full
        self.error = None                           # last write/commit error, shown on the pages
        self.damaged = None                         # set if the database file is found damaged (see note_damage)
        self._stop = threading.Event()
        self._thread = None
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        with self._session() as conn:
            conn.executescript(SCHEMA)
            # databases made before DISTORTION events existed have no thd_pct column yet
            columns = [row["name"] for row in conn.execute("PRAGMA table_info(events)")]
            if "thd_pct" not in columns:
                conn.execute("ALTER TABLE events ADD COLUMN thd_pct REAL")

    def _connect(self):
        """Open a connection. timeout=15: wait up to 15 s for a lock held by another
        connection instead of failing at once. WAL (write-ahead log, the pqmon.db-wal
        file) lets the web pages read while the storage thread writes. synchronous=NORMAL
        syncs to the SD card less often; a power cut can lose the last commits but
        doesn't corrupt the database. Row factory: rows can be read by column name."""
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
    # The processing thread must keep up with ~8000 samples/s, so it never waits on the
    # SD card: it drops items into a queue and this thread writes them. Writes are batched
    # into one commit per second, because a commit per row would be much slower on an SD card.
    def put(self, kind, item):
        """Called from the processing thread; never blocks.
        kind is "chunk", "event_start", "event_end" or "clip" (picks the _write_ method).
        If the queue is full the item is dropped and counted (Settings -> system status)."""
        try:
            self.queue.put_nowait((kind, item))
        except queue.Full:
            self.dropped += 1

    def start(self):
        """Start the storage thread (daemon: it won't keep the program alive on its own)."""
        self._thread = threading.Thread(target=self._run, name="storage", daemon=True)
        self._thread.start()

    def stop(self):
        """Ask the thread to finish; it writes what is still queued first (up to 10 s)."""
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=10)

    def _run(self):
        """Storage thread: write queued items, commit every second, retention every hour.
        The first retention pass runs 60 s after start, then hourly."""
        conn = self._connect()
        # quick check of the whole file at start-up (a few seconds; items queue meanwhile)
        try:
            result = conn.execute("PRAGMA quick_check(1)").fetchone()[0]
            if result != "ok":
                self.note_damage(result)
        except sqlite3.DatabaseError as exc:
            try:
                self.note_damage(exc)
            except sqlite3.DatabaseError:
                logging.warning("Database check at start-up skipped: %s", exc)
        last_commit = time.monotonic()
        next_retention = time.monotonic() + 60
        # keep going after stop() until the queue is empty, so nothing already handed over is lost
        while not (self._stop.is_set() and self.queue.empty()):
            try:
                # the 0.5 s timeout lets the loop check for stop and do commits when idle
                kind, item = self.queue.get(timeout=0.5)
                getattr(self, "_write_" + kind)(conn, item)
            except queue.Empty:
                pass
            except Exception as exc:
                # one bad item mustn't stop the recording: report it and carry on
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
        """Commit the writes since the last commit. Success clears a previous error
        (e.g. the disk was full and now has room); failure is shown on the pages."""
        try:
            conn.commit()
            self.error = None
        except sqlite3.Error as exc:
            self.error = f"Storage error: {exc}"
            logging.error("Database commit failed: %s", exc)

    # The _write_* methods run on the storage thread, one per put() kind.
    def _write_chunk(self, conn, chunk):
        """One second of continuous recording. chunk["summary"] holds the 50 ms rows
        (time, min L-N RMS, max L-N RMS, frequency, N-G RMS); their extremes are also
        stored as columns for the day timeline. errstate: a second with all-NaN columns
        (e.g. no frequency) gives NaN without warnings; _finite turns that into NULL.
        INSERT OR REPLACE: a chunk with the same t0 overwrites the old one."""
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
        """New event (end/duration still empty). INSERT OR IGNORE: if the row already
        exists it is left alone."""
        conn.execute(
            "INSERT OR IGNORE INTO events (id, kind, t_start, min_pct, max_pct, worst_v, nominal_v,"
            " clip_id, clip_offset_s, thd_pct) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (event["id"], event["kind"], event["start"], event["min_pct"], event["max_pct"],
             event["worst_v"], event["nominal_v"], event["clip_id"], event["clip_offset_s"],
             event.get("thd_pct")),
        )

    def _write_event_end(self, conn, event):
        """Finished event: fill in end, duration and final worst values. The kind is
        updated too, because a sag can turn into an interruption or a brownout while it lasts.
        Inserting first means the event is still saved if its start item was dropped."""
        self._write_event_start(conn, event)
        conn.execute(
            "UPDATE events SET kind=?, t_end=?, duration_s=?, min_pct=?, max_pct=?, worst_v=?, thd_pct=?"
            " WHERE id=?",
            (event["kind"], event["end"], event["duration_s"], event["min_pct"], event["max_pct"],
             event["worst_v"], event.get("thd_pct"), event["id"]),
        )

    def _write_clip(self, conn, clip):
        """Full-rate waveform around one or more events, written once the capture ends
        (2 s after the last event in it ends, at the maximum clip length, or at shutdown)."""
        conn.execute(
            "INSERT OR REPLACE INTO clips VALUES (?,?,?,?,?,?,?)",
            (clip["id"], clip["t0"], clip["rate"], len(clip["lg"]), pack_wave(clip["lg"]),
             pack_wave(clip["ng"]), int(clip["truncated"])),
        )

    # ---------------------------------------------------------------- retention
    # Runs hourly on the storage thread with the writer's connection, so it doesn't compete
    # with the writer for the database lock.
    def _retention(self, conn):
        """Delete data older than the retention period, then make room if the disk is low.
        Settings are read each time, so a changed retention/free-space value applies
        at the next run without a restart."""
        try:
            cfg = self.settings.snapshot()
            cutoff = time.time() - cfg["retention_days"] * 86400
            # "Keep": a kept event's row stays, and so does the clip it points to (this
            # subquery). The continuous recording (chunks) around it is NOT kept.
            # "IS NOT NULL" matters: NOT IN a list containing NULL would match nothing.
            kept = "SELECT clip_id FROM events WHERE keep=1 AND clip_id IS NOT NULL"
            conn.execute("DELETE FROM chunks WHERE t0 < ?", (cutoff,))
            conn.execute("DELETE FROM events WHERE t_start < ? AND keep=0", (cutoff,))
            conn.execute(f"DELETE FROM clips WHERE t0 < ? AND id NOT IN ({kept})", (cutoff,))
            conn.commit()
            # low disk space: delete the oldest hour of recording until there's room
            # (at most 500 hours per run, so a disk filled by something else can't loop forever).
            # Event rows stay. Clips from that hour go too unless a kept event uses them
            # (the Playback page then says that event's clip was deleted).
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
            # logged only; recording carries on and the next hourly run tries again
            logging.error("Retention cleanup failed: %s", exc)

    def _free_bytes(self, conn):
        """Disk free space + space SQLite can reuse inside the database file.
        DELETE doesn't shrink pqmon.db; freed pages go on SQLite's free list and are
        reused for new rows. Without counting them, the loop above would keep deleting
        while the disk number never went up."""
        free_pages = conn.execute("PRAGMA freelist_count").fetchone()[0]
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        return shutil.disk_usage(DATA_DIR).free + free_pages * page_size

    # ---------------------------------------------------------------- delete (web thread)
    # Web-thread methods each open a short _session() connection. WAL lets them run while
    # the storage thread is writing; a write here waits (up to the 15 s timeout) for the
    # storage thread's current transaction to commit.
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
            # then every clip no remaining event points to (a shared clip stays while any
            # of its events is left)
            conn.execute("DELETE FROM clips WHERE id NOT IN "
                         "(SELECT clip_id FROM events WHERE clip_id IS NOT NULL)")
            remaining = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        self._stats_cache = (0.0, None)             # Settings page shows the new counts at once
        return deleted, remaining

    # ---------------------------------------------------------------- reads (web thread)
    # Note: items still in the queue (up to about a second) aren't visible to these yet.
    def count_events_since(self, t):
        """{kind: count} of events started at/after t (today's counts after a restart)."""
        with self._session() as conn:
            rows = conn.execute("SELECT kind, COUNT(*) FROM events WHERE t_start >= ? GROUP BY kind", (t,))
            return {kind: count for kind, count in rows}

    def list_events(self, t0=None, t1=None, limit=500):
        """Events with t0 <= t_start < t1 (either end optional), newest first, as dicts.
        "WHERE 1=1" lets every filter start with AND; values are always passed as ?
        parameters, never pasted into the SQL."""
        sql = "SELECT * FROM events WHERE 1=1"
        args = []
        if t0 is not None:
            sql += " AND t_start >= ?"
            args.append(t0)
        if t1 is not None:
            sql += " AND t_start < ?"
            args.append(t1)
        sql += " ORDER BY t_start DESC LIMIT ?"
        args.append(int(limit))
        with self._session() as conn:
            return [dict(row) for row in conn.execute(sql, args)]

    def event_days(self, t0, t1):
        """{"YYYY-MM-DD": {kind: count}} of events started in [t0, t1), grouped by the
        Pi's local date (SQLite "localtime" = the same timezone as /api/day's days).
        Used by the Playback calendar to mark days that had events."""
        days = {}
        with self._session() as conn:
            rows = conn.execute("SELECT date(t_start, 'unixepoch', 'localtime'), kind, COUNT(*) FROM events"
                                " WHERE t_start >= ? AND t_start < ? GROUP BY 1, 2", (t0, t1))
            for day, kind, count in rows:
                days.setdefault(day, {})[kind] = count
        return days

    def get_event(self, event_id):
        """One event as a dict, or None."""
        with self._session() as conn:
            row = conn.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone()
            return dict(row) if row else None

    def set_event_flags(self, event_id, keep=None, ack=None):
        """Set Keep and/or acknowledged (None = leave as is). Returns False if no row
        matched, e.g. the event is so new its start is still in the write queue."""
        with self._session() as conn:
            if keep is not None:
                conn.execute("UPDATE events SET keep=? WHERE id=?", (int(bool(keep)), event_id))
            if ack is not None:
                conn.execute("UPDATE events SET ack=? WHERE id=?", (int(bool(ack)), event_id))
            return conn.total_changes > 0

    def ack_all(self):
        """Acknowledge every event; returns how many changed."""
        with self._session() as conn:
            conn.execute("UPDATE events SET ack=1 WHERE ack=0")
            return conn.total_changes

    def unacked(self, since, limit=20):
        """Newest unacknowledged events started at/after since (dashboard list)."""
        with self._session() as conn:
            rows = conn.execute("SELECT * FROM events WHERE ack=0 AND t_start >= ? ORDER BY t_start DESC LIMIT ?",
                                (since, limit))
            return [dict(row) for row in rows]

    def get_clip(self, clip_id):
        """A clip with its waveforms unpacked to volts, or None."""
        with self._session() as conn:
            row = conn.execute("SELECT * FROM clips WHERE id=?", (clip_id,)).fetchone()
        if not row:
            return None
        return {"id": row["id"], "t0": row["t0"], "rate": row["rate"], "truncated": bool(row["truncated"]),
                "lg": unpack_wave(row["lg"], row["n"]), "ng": unpack_wave(row["ng"], row["n"])}

    def overview(self, t0, t1, bucket_s):
        """Min/max L-N RMS, mean frequency, max N-G per bucket (for the day timeline).
        Uses only the per-chunk columns (no blobs), so this is quick even for a whole day.
        Rows are grouped by bucket number (seconds since t0 // bucket_s); each row starts
        with the time of the bucket's first chunk. Buckets with no recording are absent.
        Read one hour at a time: if part of the database file is damaged, only the hours
        stored there are missing (and reported via self.damaged) instead of the whole day."""
        rows = []
        step = max(1, round(3600.0 / bucket_s)) * bucket_s     # about an hour, in whole buckets
        with self._session() as conn:
            start = t0
            while start < t1:
                end = min(t1, start + step)
                try:
                    rows += [list(row) for row in conn.execute(
                        "SELECT MIN(t0), MIN(rms_min), MAX(rms_max), AVG(freq_avg), MAX(ng_max) FROM chunks"
                        " WHERE t0 >= ? AND t0 < ? GROUP BY CAST((t0 - ?) / ? AS INTEGER) ORDER BY 1",
                        (start, end, t0, bucket_s))]
                except sqlite3.DatabaseError as exc:
                    self.note_damage(exc)
                start = end
        return rows

    def note_damage(self, exc):
        """A read hit a damaged part of the database file: remember it (shown on every
        page as the Storage error pill) and log it once. exc is the exception, or the
        text of a failed quick_check. Other database errors (e.g. "database is locked",
        which is also a DatabaseError) are not damage and are re-raised unchanged."""
        if isinstance(exc, Exception) and not any(
                word in str(exc).lower() for word in ("malformed", "corrupt", "not a database")):
            raise exc
        if not self.damaged:
            logging.error("Database read failed: %s", exc)
        self.damaged = (f"The database file is damaged ({exc}). Recording continues, but some "
                        "stored data can't be read. See the README section 'Repairing the database'.")

    @property
    def problem(self):
        """Write error or damage message for the pages, or None when all is well."""
        return self.error or self.damaged

    def segments(self, t0, t1):
        """Continuous recording between t0 and t1 as contiguous segments + summaries.
        Each segment is {t0, rate, n, lg, ng} with lg/ng as volt arrays. The query starts
        1 s early to include the chunk that covers t0, so segments may run slightly past
        the range on either side; the summaries are trimmed to [t0, t1) here."""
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
                summary.extend(unpack_summary(row["summary"]))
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
                rows.extend(unpack_summary(blob))
        return [tuple(r) for r in rows]

    def stats(self):
        """Database and disk figures for the Settings page's system status."""
        # Counting a month of recording (~2.6 million chunks) takes a while on the SD card,
        # and the Settings page asks every 2 s, so the database part is reused for 15 s.
        # The cache is reset by delete_events.
        # Disk space and queue figures below are always fresh.
        cached_at, counts = self._stats_cache
        if counts is None or time.monotonic() - cached_at > 15.0:
            with self._session() as conn:
                chunks, oldest = conn.execute("SELECT COUNT(*), MIN(t0) FROM chunks").fetchone()
                events = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
                kept = conn.execute("SELECT COUNT(*) FROM events WHERE keep=1").fetchone()[0]
                clips = conn.execute("SELECT COUNT(*) FROM clips").fetchone()[0]
            # pqmon.db plus its -wal/-shm side files
            size = sum(p.stat().st_size for p in DATA_DIR.glob("pqmon.db*") if p.exists())
            # one chunk = one second of recording
            counts = {"db_bytes": size, "recorded_hours": chunks / 3600.0, "oldest": oldest,
                      "events": events, "kept": kept, "clips": clips}
            self._stats_cache = (time.monotonic(), counts)
        disk = shutil.disk_usage(DATA_DIR)
        return {**counts, "disk_free": disk.free, "disk_total": disk.total,
                "queue": self.queue.qsize(), "dropped": self.dropped, "error": self.problem}
