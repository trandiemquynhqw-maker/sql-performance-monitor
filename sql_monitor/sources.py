import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from decimal import Decimal

from .model import QueryEvent
from .sanitize import safe_pattern
from .sqlserver import SqlServerError, classify_error, connect


class ServerTraceSource:
    """Fallback live source when the account has ALTER TRACE but not VIEW SERVER
    STATE / ALTER ANY EVENT SESSION. Unlike every other source here, this one
    creates a real object on the monitored server (a classic SQL Trace) because
    there is no read-only way to get completed-batch events with that permission
    set alone. It reuses an existing trace with the same file path instead of
    creating duplicates, and close() always stops+drops the trace it owns so
    nothing is left running after the tool stops.
    """

    RPC_COMPLETED = 10
    SQL_BATCH_COMPLETED = 12

    def __init__(self, config, runtime_password="", connector=None):
        self.config = config
        self.runtime_password = runtime_password
        self.connector = connector
        self._connection = None
        self._trace_id = None
        self._base_path = (config.xel_path or "").strip()
        self._trace_path = None

    @property
    def label(self):
        return f"Server Trace (ALTER TRACE) — {self.config.server}/{self.config.database}"

    def _connect(self):
        self._connection = connect(self.config, self.runtime_password, self.connector)

    def _ensure_trace(self):
        cur = self._connection.cursor()
        try:
            # sp_trace_create appends its own ".trc" extension, so match on the
            # base name we asked for rather than assuming the final suffix.
            row = cur.execute(
                "SELECT id, path FROM sys.traces WHERE path LIKE ?", f"{self._base_path}%"
            ).fetchone()
        except Exception as exc:
            raise classify_error(exc) from exc
        if row:
            self._trace_id, self._trace_path = row[0], row[1]
            return
        threshold_us = int(self.config.source_min_duration_ms or self.config.threshold_ms) * 1000
        sql = """
            DECLARE @traceid INT, @path NVARCHAR(260) = ?, @duration_us BIGINT = ?;
            EXEC sp_trace_create @traceid OUTPUT, 0, @path, NULL, NULL;
            EXEC sp_trace_setevent @traceid, 10, 1, 1;
            EXEC sp_trace_setevent @traceid, 10, 13, 1;
            EXEC sp_trace_setevent @traceid, 10, 12, 1;
            EXEC sp_trace_setevent @traceid, 10, 14, 1;
            EXEC sp_trace_setevent @traceid, 10, 35, 1;
            EXEC sp_trace_setevent @traceid, 10, 10, 1;
            EXEC sp_trace_setevent @traceid, 12, 1, 1;
            EXEC sp_trace_setevent @traceid, 12, 13, 1;
            EXEC sp_trace_setevent @traceid, 12, 12, 1;
            EXEC sp_trace_setevent @traceid, 12, 14, 1;
            EXEC sp_trace_setevent @traceid, 12, 35, 1;
            EXEC sp_trace_setevent @traceid, 12, 10, 1;
            EXEC sp_trace_setfilter @traceid, 13, 0, 4, @duration_us;
            EXEC sp_trace_setstatus @traceid, 1;
            SELECT tr.id, tr.path FROM sys.traces tr WHERE tr.id = @traceid;
        """
        try:
            row = cur.execute(sql, self._base_path, threshold_us).fetchone()
        except Exception as exc:
            raise classify_error(exc) from exc
        if not row:
            raise SqlServerError("permission", "Không tạo được Server Trace. Cần quyền ALTER TRACE.")
        self._trace_id, self._trace_path = row[0], row[1]

    def poll(self):
        if self._connection is None:
            self._connect()
            self._ensure_trace()
        try:
            rows = self._connection.cursor().execute(
                "SELECT TextData, Duration, SPID, StartTime, DatabaseName, ApplicationName, EventClass, ObjectName "
                "FROM ::fn_trace_gettable(?, DEFAULT) WHERE EventClass IN (10, 12)",
                self._trace_path,
            ).fetchall()
        except Exception as exc:
            try:
                self._connection.close()
            finally:
                self._connection = None
                self._trace_id = None
            if isinstance(exc, SqlServerError): raise
            raise classify_error(exc) from exc
        events = []
        for text, duration_us, spid, start, database, app, event_class, obj in rows:
            if self.config.database and (database or "").lower() != self.config.database.lower():
                continue
            if start and start.tzinfo is None:
                start = start.replace(tzinfo=timezone.utc)
            events.append(QueryEvent(
                event_id=f"trace:{self.config.server}:{spid}:{start.isoformat() if start else ''}",
                occurred_utc=start or datetime.now(timezone.utc),
                database=database or self.config.database,
                duration_ms=Decimal(duration_us or 0) / Decimal(1000),
                statement=text or "", object_name=obj or "", application=app or "",
                event_name="rpc_completed" if event_class == self.RPC_COMPLETED else "sql_batch_completed",
            ))
        return events

    def close(self):
        if self._connection and self._trace_id is not None:
            try:
                cur = self._connection.cursor()
                cur.execute("EXEC sp_trace_setstatus ?, 0", self._trace_id)
                cur.execute("EXEC sp_trace_setstatus ?, 2", self._trace_id)
            except Exception:
                pass
        if self._connection:
            self._connection.close()
            self._connection = None
        self._trace_id = None


class RunningRequestSource:
    """Read-only polling of requests currently executing in one database."""
    SQL = """
        SELECT r.session_id, r.request_id, r.start_time, r.total_elapsed_time,
               DB_NAME(r.database_id) AS database_name,
               COALESCE(OBJECT_SCHEMA_NAME(t.objectid, r.database_id) + '.', '') +
                   COALESCE(OBJECT_NAME(t.objectid, r.database_id), '') AS object_name,
               CASE
                 WHEN r.statement_start_offset >= 0 THEN
                   SUBSTRING(t.text, (r.statement_start_offset / 2) + 1,
                     ((CASE r.statement_end_offset WHEN -1 THEN DATALENGTH(t.text)
                         ELSE r.statement_end_offset END - r.statement_start_offset) / 2) + 1)
                 ELSE t.text
               END AS statement_text,
               CASE WHEN r.statement_start_offset >= 0 AND t.text IS NOT NULL
                    THEN N'Câu lệnh đang thực thi'
                    WHEN t.text IS NULL THEN N'Không có SQL text'
                    ELSE N'Toàn batch/procedure' END AS data_scope
        FROM sys.dm_exec_requests AS r
        JOIN sys.dm_exec_sessions AS s ON s.session_id = r.session_id
        OUTER APPLY sys.dm_exec_sql_text(r.sql_handle) AS t
        WHERE r.session_id <> @@SPID
          AND r.database_id = DB_ID()
          AND ISNULL(s.program_name, '') <> N'SqlSlowMonitor'
          AND s.is_user_process = 1
        ORDER BY r.total_elapsed_time DESC
    """

    def __init__(self, config, runtime_password="", connector=None):
        self.config = config
        self.runtime_password = runtime_password
        self.connector = connector
        self._connection = None

    @property
    def label(self):
        return f"Request đang chạy — {self.config.server}/{self.config.database}"

    def _connect(self):
        self._connection = connect(self.config, self.runtime_password, self.connector)

    def poll(self):
        if self._connection is None:
            self._connect()
        try:
            rows = self._connection.cursor().execute(self.SQL).fetchall()
        except Exception as exc:
            try:
                self._connection.close()
            finally:
                self._connection = None
            if isinstance(exc, SqlServerError): raise
            raise classify_error(exc) from exc
        observed = datetime.now(timezone.utc)
        events = []
        for row in rows:
            start = row[2]
            if start.tzinfo is None:
                start = start.replace(tzinfo=timezone.utc)
            statement = row[6] or ""
            obj = row[5] or ""
            scope = row[7] or "Toàn batch/procedure"
            events.append(QueryEvent(
                event_id=f"running:{self.config.server}:{row[0]}:{row[1]}:{start.astimezone(timezone.utc).isoformat()}",
                occurred_utc=observed, database=row[4] or self.config.database,
                duration_ms=Decimal(str(row[3] or 0)), statement=statement,
                object_name=obj, application="", event_name="running_request",
                data_scope=scope,
            ))
        return events

    def close(self):
        if self._connection:
            self._connection.close()
            self._connection = None


class QueryStoreReader:
    SQL_TEMPLATE = """
        SELECT {top}q.query_id, qt.query_sql_text,
               COALESCE(OBJECT_SCHEMA_NAME(q.object_id, DB_ID()) + '.', '') +
                   COALESCE(OBJECT_NAME(q.object_id, DB_ID()), '') AS object_name,
               SUM(CONVERT(bigint, rs.count_executions)) AS execution_count,
               SUM(CONVERT(float, rs.avg_duration) * rs.count_executions) /
                   NULLIF(SUM(CONVERT(bigint, rs.count_executions)), 0) / 1000.0 AS avg_duration_ms,
               MAX(rs.max_duration) / 1000.0 AS max_duration_ms,
               MAX(rs.last_execution_time) AS last_execution_time
        FROM sys.query_store_query_text AS qt
        JOIN sys.query_store_query AS q ON q.query_text_id = qt.query_text_id
        JOIN sys.query_store_plan AS p ON p.query_id = q.query_id
        JOIN sys.query_store_runtime_stats AS rs ON rs.plan_id = p.plan_id
        JOIN sys.query_store_runtime_stats_interval AS rsi
             ON rsi.runtime_stats_interval_id = rs.runtime_stats_interval_id
        WHERE rsi.end_time > ? AND rsi.start_time < ?
        GROUP BY q.query_id, qt.query_sql_text, q.object_id
        ORDER BY max_duration_ms DESC
    """

    def __init__(self, config, runtime_password="", connector=None):
        self.config = config
        self.runtime_password = runtime_password
        self.connector = connector

    def read(self, start_utc, end_utc, limit=None):
        db = connect(self.config, self.runtime_password, self.connector)
        try:
            try:
                state = db.cursor().execute(
                    "SELECT actual_state_desc FROM sys.database_query_store_options"
                ).fetchone()
            except Exception as exc:
                raw = " ".join(str(x) for x in getattr(exc, "args", ())).lower()
                if "invalid object name" in raw:
                    raise SqlServerError("source", "Phiên bản/database này không cung cấp Query Store.") from exc
                raise classify_error(exc) from exc
            if not state or str(state[0]).upper() == "OFF":
                raise RuntimeError("Nguồn dữ liệu chưa có: Query Store đang tắt trên database này.")
            top = f"TOP ({int(limit)}) " if limit else ""
            sql = self.SQL_TEMPLATE.format(top=top)
            params = (limit, start_utc, end_utc) if limit else (start_utc, end_utc)
            try:
                rows = db.cursor().execute(sql, *params).fetchall()
            except Exception as exc:
                if isinstance(exc, SqlServerError): raise
                raise classify_error(exc) from exc
            output = []
            for row in rows:
                pattern, _ = safe_pattern(row[1] or "", row[2] or "", "")
                last = row[6]
                if last and last.tzinfo is None:
                    last = last.replace(tzinfo=timezone.utc)
                output.append({
                    "query_id": row[0], "pattern": pattern,
                    "execution_count": int(row[3] or 0),
                    "avg_duration_ms": float(row[4] or 0),
                    "max_duration_ms": float(row[5] or 0),
                    "last_execution_utc": last,
                })
            return output
        finally:
            db.close()


class SqlServerXelSource:
    """Read-only access to an existing Extended Events file target."""
    def __init__(self, config, storage, runtime_password="", connector=None):
        self.config = config
        self.storage = storage
        self.key = f"xel:{config.server}:{config.xel_path}"
        self._connection = None
        self._primed = False
        self.runtime_password = runtime_password
        self.connector = connector

    @property
    def label(self):
        return f"{self.config.server} — {self.config.xel_path}"

    def _connect(self):
        self._connection = connect(self.config, self.runtime_password, self.connector)

    def poll(self):
        if self._connection is None:
            self._connect()
        checkpoint = self.storage.get_checkpoint(self.key)
        initial_file = checkpoint[0] if checkpoint else None
        initial_offset = checkpoint[1] if checkpoint else None
        sql = """SELECT file_name, file_offset, CAST(event_data AS nvarchar(max))
                 FROM sys.fn_xe_file_target_read_file(?, NULL, ?, ?)
                 ORDER BY file_name, file_offset"""
        try:
            cursor = self._connection.cursor()
            rows = cursor.execute(sql, self.config.xel_path, initial_file, initial_offset).fetchall()
        except Exception as first_error:
            # A rollover can remove the saved starting file. If a full retained-file
            # read still works, record the gap explicitly and continue with dedup.
            try:
                if not checkpoint:
                    raise
                rows = self._connection.cursor().execute(sql, self.config.xel_path, None, None).fetchall()
                self.storage.set_meta("data_gap", f"Có khoảng trống dữ liệu trước {datetime.now(timezone.utc).isoformat()}: file checkpoint không còn trong .xel")
            except Exception:
                try:
                    self._connection.close()
                finally:
                    self._connection = None
                raise first_error
        events = []
        for file_name, file_offset, xml_text in rows:
            event = self._parse(file_name, file_offset, xml_text)
            if event:
                events.append(event)
            self.storage.set_checkpoint(self.key, file_name, int(file_offset))
        # A manual start establishes a fresh baseline. This prevents alerts for
        # events produced while the user had explicitly stopped monitoring.
        if not self._primed:
            self._primed = True
            return []
        return events

    def _parse(self, file_name, file_offset, xml_text):
        root = ET.fromstring(xml_text)
        event_name = root.attrib.get("name", "")
        if event_name not in {"rpc_completed", "sql_batch_completed"}:
            return None
        values = {}
        for node in list(root.findall("data")) + list(root.findall("action")):
            value = node.find("value")
            values[node.attrib.get("name", "")] = "" if value is None or value.text is None else value.text
        duration_us = Decimal(values.get("duration", "0"))
        database = values.get("database_name", "")
        app = values.get("client_app_name", "")
        if self.config.database and database.lower() != self.config.database.lower():
            return None
        if self.config.application_name and app.lower() != self.config.application_name.lower():
            return None
        statement = values.get("statement") or values.get("batch_text") or values.get("sql_text", "")
        timestamp = datetime.fromisoformat(root.attrib["timestamp"].replace("Z", "+00:00"))
        return QueryEvent(
            event_id=f"{file_name}:{file_offset}", occurred_utc=timestamp,
            database=database or "(không rõ)", duration_ms=duration_us / Decimal(1000),
            statement=statement, object_name=values.get("object_name", ""),
            query_hash=values.get("query_hash", ""), application=app, event_name=event_name,
        )

    def close(self):
        if self._connection:
            self._connection.close()
            self._connection = None
