import csv
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from zoneinfo import ZoneInfo

from .model import ProcessedEvent


class Storage:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = RLock()
        self._db = sqlite3.connect(self.path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript("""
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY,
                source_event_id TEXT NOT NULL UNIQUE,
                occurred_utc TEXT NOT NULL,
                processed_utc TEXT NOT NULL,
                database_name TEXT NOT NULL,
                pattern TEXT NOT NULL,
                pattern_id TEXT NOT NULL,
                duration_ms REAL NOT NULL,
                threshold_ms INTEGER NOT NULL,
                event_name TEXT NOT NULL,
                is_slow INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS ix_events_time ON events(occurred_utc);
            CREATE INDEX IF NOT EXISTS ix_events_report ON events(is_slow, database_name, pattern_id);
            CREATE TABLE IF NOT EXISTS checkpoints (
                source_key TEXT PRIMARY KEY,
                file_name TEXT,
                file_offset INTEGER,
                updated_utc TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS root_cause_reports (
                id INTEGER PRIMARY KEY,
                source_event_id TEXT NOT NULL,
                query_id TEXT NOT NULL DEFAULT '',
                saved_utc TEXT NOT NULL,
                occurred_utc TEXT NOT NULL,
                database_name TEXT NOT NULL,
                pattern TEXT NOT NULL,
                object_name TEXT NOT NULL DEFAULT '',
                threshold_ms INTEGER NOT NULL,
                duration_ms REAL NOT NULL,
                reads INTEGER NOT NULL DEFAULT 0,
                writes INTEGER NOT NULL DEFAULT 0,
                rows_returned INTEGER,
                similarity REAL,
                missing_index_count INTEGER NOT NULL DEFAULT 0,
                missing_index_statements TEXT NOT NULL DEFAULT '',
                detail_text TEXT NOT NULL DEFAULT '',
                UNIQUE(source_event_id, query_id)
            );
            CREATE INDEX IF NOT EXISTS ix_root_cause_time ON root_cause_reports(occurred_utc);
        """)
        columns = {row[1] for row in self._db.execute("PRAGMA table_info(events)").fetchall()}
        if "data_scope" not in columns:
            self._db.execute("ALTER TABLE events ADD COLUMN data_scope TEXT NOT NULL DEFAULT 'Câu lệnh đã hoàn tất'")
        if "reads" not in columns:
            self._db.execute("ALTER TABLE events ADD COLUMN reads INTEGER NOT NULL DEFAULT 0")
        if "writes" not in columns:
            self._db.execute("ALTER TABLE events ADD COLUMN writes INTEGER NOT NULL DEFAULT 0")
        if "category" not in columns:
            self._db.execute("ALTER TABLE events ADD COLUMN category TEXT NOT NULL DEFAULT 'OTHER'")
        if "rows_returned" not in columns:
            self._db.execute("ALTER TABLE events ADD COLUMN rows_returned INTEGER")
        self._db.commit()

    def insert(self, event: ProcessedEvent) -> bool:
        with self._lock:
            try:
                self._db.execute(
                    """INSERT INTO events(source_event_id, occurred_utc, processed_utc, database_name,
                       pattern, pattern_id, duration_ms, threshold_ms, event_name, is_slow, data_scope,
                       reads, writes, category, rows_returned)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (event.source_event_id, event.occurred_utc.astimezone(timezone.utc).isoformat(),
                     datetime.now(timezone.utc).isoformat(), event.database, event.pattern,
                     event.pattern_id, float(event.duration_ms), event.threshold_ms,
                     event.event_name, int(event.is_slow), event.data_scope,
                     event.reads, event.writes, event.category, event.rows_returned),
                )
                self._db.commit()
                return True
            except sqlite3.IntegrityError:
                return False

    def list_slow(self, limit=500):
        with self._lock:
            return self._db.execute(
                """SELECT source_event_id, occurred_utc, database_name, pattern, duration_ms, threshold_ms,
                          event_name, data_scope, reads, writes, category, rows_returned
                   FROM events WHERE is_slow=1 ORDER BY occurred_utc DESC LIMIT ?""", (limit,)
            ).fetchall()

    def report(self, start_utc: datetime, end_utc: datetime):
        with self._lock:
            return self._db.execute(
                """SELECT database_name, pattern, pattern_id, COUNT(*) slow_count,
                          AVG(duration_ms) avg_duration_ms, MAX(duration_ms) max_duration_ms,
                          MAX(occurred_utc) latest_slow_utc,
                          MIN(threshold_ms) min_threshold_ms, MAX(threshold_ms) max_threshold_ms
                   FROM events WHERE is_slow=1 AND occurred_utc >= ? AND occurred_utc < ?
                   GROUP BY database_name, pattern_id, pattern ORDER BY slow_count DESC, max_duration_ms DESC""",
                (start_utc.astimezone(timezone.utc).isoformat(), end_utc.astimezone(timezone.utc).isoformat()),
            ).fetchall()

    def export_csv(self, path: Path, start_utc: datetime, end_utc: datetime, timezone_name="UTC"):
        rows = self.report(start_utc, end_utc)
        display_tz = ZoneInfo(timezone_name)
        with Path(path).open("w", newline="", encoding="utf-8-sig") as handle:
            writer = csv.writer(handle)
            writer.writerow(["database", "sql_pattern_or_procedure", "slow_count", "avg_duration_ms",
                             "max_duration_ms", "latest_slow_time", "timezone", "min_threshold_ms", "max_threshold_ms"])
            for r in rows:
                latest = datetime.fromisoformat(r["latest_slow_utc"]).astimezone(display_tz).isoformat()
                writer.writerow([r["database_name"], r["pattern"], r["slow_count"],
                                 round(r["avg_duration_ms"], 3), round(r["max_duration_ms"], 3),
                                 latest, timezone_name, r["min_threshold_ms"], r["max_threshold_ms"]])
        return len(rows)

    def save_root_cause_report(self, data: dict) -> None:
        with self._lock:
            self._db.execute(
                """INSERT INTO root_cause_reports(
                       source_event_id, query_id, saved_utc, occurred_utc, database_name, pattern,
                       object_name, threshold_ms, duration_ms, reads, writes, rows_returned, similarity,
                       missing_index_count, missing_index_statements, detail_text)
                   VALUES (:source_event_id, :query_id, :saved_utc, :occurred_utc, :database_name, :pattern,
                           :object_name, :threshold_ms, :duration_ms, :reads, :writes, :rows_returned, :similarity,
                           :missing_index_count, :missing_index_statements, :detail_text)
                   ON CONFLICT(source_event_id, query_id) DO UPDATE SET
                       saved_utc=excluded.saved_utc, threshold_ms=excluded.threshold_ms,
                       duration_ms=excluded.duration_ms, reads=excluded.reads, writes=excluded.writes,
                       rows_returned=excluded.rows_returned, similarity=excluded.similarity,
                       missing_index_count=excluded.missing_index_count,
                       missing_index_statements=excluded.missing_index_statements,
                       detail_text=excluded.detail_text""",
                data,
            )
            self._db.commit()

    def list_root_cause_reports(self, limit=500):
        with self._lock:
            return self._db.execute(
                """SELECT source_event_id, query_id, saved_utc, occurred_utc, database_name, pattern,
                          object_name, threshold_ms, duration_ms, reads, writes, rows_returned, similarity,
                          missing_index_count, missing_index_statements, detail_text
                   FROM root_cause_reports ORDER BY occurred_utc DESC LIMIT ?""", (limit,)
            ).fetchall()

    def export_root_cause_csv(self, path: Path, timezone_name="UTC"):
        rows = self.list_root_cause_reports(limit=100000)
        display_tz = ZoneInfo(timezone_name)
        with Path(path).open("w", newline="", encoding="utf-8-sig") as handle:
            writer = csv.writer(handle)
            writer.writerow([
                "occurred_time", "database", "pattern", "object_name", "threshold_ms", "duration_ms",
                "reads", "writes", "rows_returned", "similarity_to_query_store", "missing_index_count",
                "missing_index_statements_verbatim",
            ])
            for r in rows:
                occurred = datetime.fromisoformat(r["occurred_utc"]).astimezone(display_tz).isoformat()
                writer.writerow([
                    occurred, r["database_name"], r["pattern"], r["object_name"], r["threshold_ms"],
                    round(r["duration_ms"], 3), r["reads"], r["writes"], r["rows_returned"],
                    r["similarity"], r["missing_index_count"], r["missing_index_statements"],
                ])
        return len(rows)

    def daily_report_rows(self, start_utc: datetime, end_utc: datetime):
        """Raw slow-alert rows in range, each enriched with the best-matching
        (highest-similarity) auto-saved root-cause report if one exists, so a
        daily rollup can be built in Python using the caller's display
        timezone (SQLite cannot group by a non-UTC calendar day)."""
        with self._lock:
            return self._db.execute(
                """SELECT e.source_event_id, e.occurred_utc, e.database_name, e.pattern,
                          e.duration_ms, e.threshold_ms,
                          COALESCE((SELECT r.missing_index_count FROM root_cause_reports r
                                    WHERE r.source_event_id = e.source_event_id
                                    ORDER BY r.similarity DESC LIMIT 1), 0) AS missing_index_count,
                          COALESCE((SELECT r.missing_index_statements FROM root_cause_reports r
                                    WHERE r.source_event_id = e.source_event_id
                                    ORDER BY r.similarity DESC LIMIT 1), '') AS missing_index_statements
                   FROM events e
                   WHERE e.is_slow=1 AND e.occurred_utc >= ? AND e.occurred_utc < ?
                   ORDER BY e.occurred_utc""",
                (start_utc.astimezone(timezone.utc).isoformat(), end_utc.astimezone(timezone.utc).isoformat()),
            ).fetchall()

    def get_checkpoint(self, key):
        with self._lock:
            return self._db.execute("SELECT file_name, file_offset FROM checkpoints WHERE source_key=?", (key,)).fetchone()

    def set_checkpoint(self, key, file_name, file_offset):
        with self._lock:
            self._db.execute(
                """INSERT INTO checkpoints(source_key,file_name,file_offset,updated_utc) VALUES(?,?,?,?)
                   ON CONFLICT(source_key) DO UPDATE SET file_name=excluded.file_name,
                   file_offset=excluded.file_offset,updated_utc=excluded.updated_utc""",
                (key, file_name, file_offset, datetime.now(timezone.utc).isoformat()),
            )
            self._db.commit()

    def set_meta(self, key, value):
        with self._lock:
            self._db.execute("INSERT INTO metadata(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
            self._db.commit()

    def get_meta(self, key, default=None):
        with self._lock:
            row = self._db.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
            return row[0] if row else default

    def close(self):
        with self._lock:
            self._db.close()
