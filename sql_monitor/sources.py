import difflib
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from .model import QueryEvent
from .sanitize import normalize_for_matching, safe_pattern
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
        min_duration = self.config.source_min_duration_ms
        threshold_us = int(min_duration if min_duration is not None else self.config.threshold_ms) * 1000
        sql = """
            DECLARE @traceid INT, @path NVARCHAR(260) = ?, @duration_us BIGINT = ?, @maxfilesize BIGINT = 100;
            EXEC sp_trace_create @traceid OUTPUT, 2, @path, @maxfilesize, NULL;
            EXEC sp_trace_setevent @traceid, 10, 1, 1;
            EXEC sp_trace_setevent @traceid, 10, 13, 1;
            EXEC sp_trace_setevent @traceid, 10, 12, 1;
            EXEC sp_trace_setevent @traceid, 10, 14, 1;
            EXEC sp_trace_setevent @traceid, 10, 35, 1;
            EXEC sp_trace_setevent @traceid, 10, 36, 1;
            EXEC sp_trace_setevent @traceid, 10, 10, 1;
            EXEC sp_trace_setevent @traceid, 10, 16, 1;
            EXEC sp_trace_setevent @traceid, 10, 17, 1;
            EXEC sp_trace_setevent @traceid, 10, 48, 1;
            EXEC sp_trace_setevent @traceid, 12, 1, 1;
            EXEC sp_trace_setevent @traceid, 12, 13, 1;
            EXEC sp_trace_setevent @traceid, 12, 12, 1;
            EXEC sp_trace_setevent @traceid, 12, 14, 1;
            EXEC sp_trace_setevent @traceid, 12, 35, 1;
            EXEC sp_trace_setevent @traceid, 12, 36, 1;
            EXEC sp_trace_setevent @traceid, 12, 10, 1;
            EXEC sp_trace_setevent @traceid, 12, 16, 1;
            EXEC sp_trace_setevent @traceid, 12, 17, 1;
            EXEC sp_trace_setevent @traceid, 12, 48, 1;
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
                "SELECT TextData, Duration, SPID, StartTime, DatabaseName, ApplicationName, EventClass, ObjectName, "
                "Reads, Writes, RowCounts "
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
        for text, duration_us, spid, start, database, app, event_class, obj, reads, writes, row_counts in rows:
            if self.config.database and (database or "").lower() != self.config.database.lower():
                continue
            if (app or "").strip().lower() == "sqlslowmonitor":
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
                reads=int(reads or 0), writes=int(writes or 0),
                rows_returned=int(row_counts) if row_counts is not None else None,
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
               r.reads, r.writes,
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
            statement = row[8] or ""
            obj = row[7] or ""
            scope = row[9] or "Toàn batch/procedure"
            events.append(QueryEvent(
                event_id=f"running:{self.config.server}:{row[0]}:{row[1]}:{start.astimezone(timezone.utc).isoformat()}",
                occurred_utc=observed, database=row[6] or self.config.database,
                duration_ms=Decimal(str(row[3] or 0)), statement=statement,
                object_name=obj, application="", event_name="running_request",
                data_scope=scope, reads=int(row[4] or 0), writes=int(row[5] or 0),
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


_SHOWPLAN_NS = "{http://schemas.microsoft.com/sqlserver/2004/07/showplan}"

# sys.query_store_wait_stats.wait_category codes, per Microsoft docs.
WAIT_CATEGORY_NAMES = {
    0: "Unknown", 1: "CPU", 2: "Worker Thread", 3: "Lock", 4: "Latch",
    5: "Buffer Latch", 6: "Buffer IO", 7: "Compilation", 8: "SQL CLR",
    9: "Mirroring", 10: "Transaction", 11: "Idle", 12: "Preemptive",
    13: "Transaction Log IO", 14: "Network IO", 15: "Parallelism",
    16: "Memory", 17: "User Wait", 18: "Tracing", 19: "Full Text Search",
    20: "Other", 21: "Log Rate Governor",
}


def _extract_missing_indexes(plan_xml: str) -> list[dict]:
    """Returns structured missing-index hints (table, columns, impact, and a
    ready-to-run CREATE INDEX statement with a generated name), not just a
    pre-formatted string, so the UI can show the full evidence."""
    if not plan_xml:
        return []
    try:
        root = ET.fromstring(plan_xml)
    except ET.ParseError:
        return []
    ns = _SHOWPLAN_NS
    hints = []
    for group in root.iter(f"{ns}MissingIndexGroup"):
        impact = group.get("Impact", "")
        for idx in group.findall(f"{ns}MissingIndex"):
            table = f"{(idx.get('Schema') or '').strip('[]')}.{(idx.get('Table') or '').strip('[]')}".strip(".")
            table_short = (idx.get("Table") or "").strip("[]")
            equality, inequality, include = [], [], []
            for cg in idx.findall(f"{ns}ColumnGroup"):
                usage = cg.get("Usage", "")
                cols = [(c.get("Name") or "").strip("[]") for c in cg.findall(f"{ns}Column")]
                if usage == "EQUALITY":
                    equality.extend(cols)
                elif usage == "INEQUALITY":
                    inequality.extend(cols)
                elif usage == "INCLUDE":
                    include.extend(cols)
            key_cols = equality + inequality
            index_name = f"IX_{table_short}_{'_'.join(key_cols)}"[:128] if key_cols else f"IX_{table_short}"
            statement = f"CREATE INDEX {index_name} ON {table} ({', '.join(key_cols)})"
            if include:
                statement += f" INCLUDE ({', '.join(include)})"
            hints.append({
                "impact_percent": impact, "table": table, "key_columns": key_cols,
                "include_columns": include, "statement": statement,
            })
    return hints


def _extract_scan_operations(plan_xml: str) -> list[dict]:
    """Returns structured scan evidence (operator, table, estimated rows
    scanned) rather than a pre-formatted string, so the UI can compare it
    against the statement's actual result size as concrete evidence."""
    if not plan_xml:
        return []
    try:
        root = ET.fromstring(plan_xml)
    except ET.ParseError:
        return []
    ns = _SHOWPLAN_NS
    scans = []
    for relop in root.iter(f"{ns}RelOp"):
        physical_op = relop.get("PhysicalOp", "")
        if physical_op in {"Table Scan", "Clustered Index Scan", "Index Scan"}:
            object_el = relop.find(f".//{ns}Object")
            table = ""
            is_system = False
            if object_el is not None:
                schema = (object_el.get("Schema") or "").strip("[]")
                table_name = (object_el.get("Table") or "").strip("[]")
                table = f"{schema}.{table_name}".strip(".")
                is_system = schema.lower() == "sys"
            try:
                estimate_rows = float(relop.get("EstimateRows"))
            except (TypeError, ValueError):
                estimate_rows = None
            scans.append({
                "physical_op": physical_op, "table": table or "(?)",
                "estimate_rows": estimate_rows, "is_system_table": is_system,
            })
    return scans


_OP_EXPLANATIONS = [
    ("Key Lookup", "phải tra cứu thêm theo từng dòng để lấy các cột không có sẵn trong index đang dùng — "
                    "dấu hiệu index hiện có thiếu cột (nên cân nhắc index bao phủ/INCLUDE)"),
    ("RID Lookup", "phải tra cứu thêm theo từng dòng từ bảng (heap, không có clustered index) — dấu hiệu "
                    "thiếu index phù hợp"),
    ("Scan", "phải đọc tuần tự qua nhiều dòng trong bảng/index thay vì tìm thẳng đến đúng dòng cần"),
    ("Sort", "phải sắp xếp lại dữ liệu — thường do ORDER BY/GROUP BY không khớp sẵn với thứ tự của index đang dùng"),
    ("Hash Match", "phải dựng bảng băm trong bộ nhớ để so khớp/gộp dữ liệu (join hoặc gộp nhóm) — thường do "
                   "thiếu index phù hợp cho điều kiện join, hoặc lượng dữ liệu quá lớn để dùng cách khác"),
    ("Nested Loops", "phải lặp qua từng dòng của một nhánh để dò nhánh còn lại — có thể chậm nếu nhánh ngoài "
                      "có nhiều dòng"),
    ("Spool", "phải lưu tạm một phần kết quả trung gian để dùng lại nhiều lần trong cùng plan"),
    ("Parallelism", "là chi phí đồng bộ hoá giữa các luồng xử lý song song"),
    ("Compute Scalar", "phải tính toán biểu thức/hàm trên từng dòng"),
    ("Filter", "phải lọc lại dữ liệu sau khi đã đọc, thay vì lọc ngay từ index/scan"),
]


def explain_physical_op(physical_op: str) -> str:
    for key, text in _OP_EXPLANATIONS:
        if key.lower() in (physical_op or "").lower():
            return text
    return f"thực hiện thao tác \"{physical_op}\""


def _find_direct_child_relops(elem, ns):
    children = []
    for child in elem:
        if child.tag == f"{ns}RelOp":
            children.append(child)
        else:
            children.extend(_find_direct_child_relops(child, ns))
    return children


def _own_object_table(relop, ns):
    """The Object (table/index) this operator itself reads, without
    accidentally picking up an Object that belongs to a nested child
    operator (e.g. the inner side of a join)."""
    def search(elem):
        if elem.tag == f"{ns}Object":
            schema = (elem.get("Schema") or "").strip("[]")
            table = (elem.get("Table") or elem.get("Index") or "").strip("[]")
            return f"{schema}.{table}".strip(".")
        for child in elem:
            if child.tag == f"{ns}RelOp":
                continue
            found = search(child)
            if found:
                return found
        return ""
    return search(relop)


def extract_cost_breakdown(plan_xml: str) -> list[dict]:
    """Ranks every operator in the plan by its OWN estimated cost share (the
    optimizer's EstimatedTotalSubtreeCost for that node, minus whatever its
    children already account for) — so the reported root cause is whichever
    operator SQL Server's own cost model says is most expensive (a Scan, a
    Sort, a Hash Match, a Key Lookup, ...), instead of assuming any one
    operator type is always the culprit."""
    if not plan_xml:
        return []
    try:
        root = ET.fromstring(plan_xml)
    except ET.ParseError:
        return []
    ns = _SHOWPLAN_NS

    def own_cost(relop):
        try:
            return float(relop.get("EstimatedTotalSubtreeCost") or 0)
        except (TypeError, ValueError):
            return 0.0

    rows = []
    total_cost = 0.0
    for qp in root.iter(f"{ns}QueryPlan"):
        for top in _find_direct_child_relops(qp, ns):
            total_cost += own_cost(top)

            def visit(relop):
                children = _find_direct_child_relops(relop, ns)
                self_cost = max(own_cost(relop) - sum(own_cost(c) for c in children), 0.0)
                try:
                    est_rows = float(relop.get("EstimateRows"))
                except (TypeError, ValueError):
                    est_rows = None
                rows.append({
                    "physical_op": relop.get("PhysicalOp", "") or relop.get("LogicalOp", ""),
                    "table": _own_object_table(relop, ns),
                    "estimate_rows": est_rows, "self_cost": self_cost,
                })
                for c in children:
                    visit(c)

            visit(top)
    if total_cost <= 0:
        return []
    for r in rows:
        r["cost_percent"] = r["self_cost"] / total_cost * 100
    rows.sort(key=lambda r: r["cost_percent"], reverse=True)
    return rows


def _extract_root_estimate_rows(plan_xml: str):
    """Estimated rows the whole statement returns (the outermost/root
    operator), used as the "actually needed" comparison point against a
    scan's "rows read" estimate."""
    if not plan_xml:
        return None
    try:
        root = ET.fromstring(plan_xml)
    except ET.ParseError:
        return None
    first = next(root.iter(f"{_SHOWPLAN_NS}RelOp"), None)
    if first is None:
        return None
    try:
        return float(first.get("EstimateRows"))
    except (TypeError, ValueError):
        return None


class QueryStoreCorrelator:
    """Best-effort link from a captured (full-parameter) alert row back to a
    Query Store query_id/plan, for root-cause drill-down. This is inherently
    approximate: Query Store aggregates by normalised query shape and time
    interval, not by single execution, so the result describes "the plan this
    query shape was using around that time", not proof about this exact run.
    Read-only: only SELECTs against existing Query Store catalog views.
    """

    CANDIDATES_SQL = """
        SELECT q.query_id, qt.query_sql_text,
               COALESCE(OBJECT_SCHEMA_NAME(q.object_id, DB_ID()) + '.', '') +
                   COALESCE(OBJECT_NAME(q.object_id, DB_ID()), '') AS object_name,
               p.plan_id,
               SUM(CONVERT(bigint, rs.count_executions)) AS execution_count,
               MAX(rs.max_duration) / 1000.0 AS max_duration_ms,
               SUM(CONVERT(float, rs.avg_logical_io_reads) * rs.count_executions) /
                   NULLIF(SUM(CONVERT(bigint, rs.count_executions)), 0) AS avg_reads,
               MAX(rs.max_logical_io_reads) AS max_reads
        FROM sys.query_store_query_text AS qt
        JOIN sys.query_store_query AS q ON q.query_text_id = qt.query_text_id
        JOIN sys.query_store_plan AS p ON p.query_id = q.query_id
        JOIN sys.query_store_runtime_stats AS rs ON rs.plan_id = p.plan_id
        JOIN sys.query_store_runtime_stats_interval AS rsi
             ON rsi.runtime_stats_interval_id = rs.runtime_stats_interval_id
        WHERE rsi.end_time > ? AND rsi.start_time < ?
        GROUP BY q.query_id, qt.query_sql_text, q.object_id, p.plan_id
    """

    PLAN_SQL = """
        SELECT TOP (1) CAST(query_plan AS nvarchar(max)) FROM sys.query_store_plan
        WHERE plan_id = ? ORDER BY last_execution_time DESC
    """

    WAIT_SQL = """
        SELECT ws.wait_category, SUM(ws.total_query_wait_time_ms) AS total_ms
        FROM sys.query_store_wait_stats AS ws
        JOIN sys.query_store_runtime_stats_interval AS rsi
             ON rsi.runtime_stats_interval_id = ws.runtime_stats_interval_id
        WHERE ws.plan_id = ? AND rsi.end_time > ? AND rsi.start_time < ?
        GROUP BY ws.wait_category
        ORDER BY total_ms DESC
    """

    def __init__(self, config, runtime_password="", connector=None):
        self.config = config
        self.runtime_password = runtime_password
        self.connector = connector

    def correlate(self, pattern_text, object_name, occurred_utc, actual=None,
                  window_minutes=30, min_similarity=0.5, limit=5):
        """actual, when given, is a dict with the REAL measured values from
        the specific captured execution being investigated (duration_ms,
        reads, writes) — used to ground the result in what SQL Trace actually
        observed for this row, rather than relying only on Query Store's
        aggregated/estimated numbers."""
        db = connect(self.config, self.runtime_password, self.connector)
        try:
            # Query Store's own interval boundaries are stamped using this
            # server's GETUTCDATE(), which can be badly out of sync with real
            # time (seen in the wild: tens of minutes to hours off, independent
            # of timezone) without affecting anything else the tool shows. Treat
            # occurred_utc as living in "true" time and shift the search window
            # into the server's own clock, instead of assuming they match.
            try:
                offset_row = db.cursor().execute(
                    "SELECT DATEDIFF(MINUTE, GETUTCDATE(), GETDATE())"
                ).fetchone()
                server_offset_minutes = int(offset_row[0]) if offset_row and offset_row[0] is not None else 0
            except Exception:
                server_offset_minutes = 0
            anchor = occurred_utc - timedelta(minutes=server_offset_minutes)
            start = anchor - timedelta(minutes=window_minutes)
            end = anchor + timedelta(minutes=window_minutes)
            try:
                state = db.cursor().execute(
                    "SELECT actual_state_desc FROM sys.database_query_store_options"
                ).fetchone()
            except Exception as exc:
                raw = " ".join(str(x) for x in getattr(exc, "args", ())).lower()
                if "invalid object name" in raw:
                    return {"status": "unavailable", "message": "Phiên bản/database này không cung cấp Query Store."}
                raise classify_error(exc) from exc
            if not state or str(state[0]).upper() == "OFF":
                return {"status": "unavailable", "message": "Query Store đang tắt trên database này."}
            try:
                rows = db.cursor().execute(self.CANDIDATES_SQL, start, end).fetchall()
            except Exception as exc:
                raise classify_error(exc) from exc
            target = normalize_for_matching(pattern_text)
            target_obj = (object_name or "").strip().lower()
            scored = []
            for query_id, sql_text, obj, plan_id, exec_count, max_duration_ms, avg_reads, max_reads in rows:
                ratio = difflib.SequenceMatcher(None, target, normalize_for_matching(sql_text or "")).ratio()
                if target_obj and (obj or "").strip().lower() == target_obj:
                    ratio = max(ratio, 0.95)
                if ratio < min_similarity:
                    continue
                pattern, _ = safe_pattern(sql_text or "", obj or "", "")
                scored.append({
                    "query_id": query_id, "plan_id": plan_id, "object_name": obj or "",
                    "pattern": pattern, "execution_count": int(exec_count or 0),
                    "max_duration_ms": float(max_duration_ms or 0), "similarity": ratio,
                    "qs_avg_reads": float(avg_reads) if avg_reads is not None else None,
                    "qs_max_reads": int(max_reads) if max_reads is not None else None,
                })
            if not scored:
                return {"status": "no_match", "message": (
                    "Không tìm thấy mẫu khớp trong Query Store quanh thời điểm này (cửa sổ "
                    f"{window_minutes} phút mỗi phía). Có thể dữ liệu đã bị dọn/xoay vòng khỏi "
                    "Query Store, hoặc Query Store không giữ query này."
                )}
            # One row per (query_id, plan_id) pair already; keep the plan with
            # most executions in-window per query_id so a parameter-sniffing
            # query doesn't list the same shape twice.
            best_per_query = {}
            for c in scored:
                key = c["query_id"]
                if key not in best_per_query or c["execution_count"] > best_per_query[key]["execution_count"]:
                    best_per_query[key] = c
            candidates = sorted(
                best_per_query.values(), key=lambda c: (c["similarity"], c["execution_count"]), reverse=True
            )[:limit]
            for c in candidates:
                try:
                    plan_row = db.cursor().execute(self.PLAN_SQL, c["plan_id"]).fetchone()
                    plan_xml = plan_row[0] if plan_row else ""
                except Exception:
                    plan_xml = ""
                c["missing_indexes"] = _extract_missing_indexes(plan_xml)
                c["scans"] = _extract_scan_operations(plan_xml)
                c["root_estimate_rows"] = _extract_root_estimate_rows(plan_xml)
                c["cost_breakdown"] = extract_cost_breakdown(plan_xml)
                try:
                    wait_rows = db.cursor().execute(self.WAIT_SQL, c["plan_id"], start, end).fetchall()
                    c["waits"] = [(WAIT_CATEGORY_NAMES.get(cat, f"Loại {cat}"), float(ms or 0)) for cat, ms in wait_rows]
                except Exception:
                    c["waits"] = []
            return {"status": "ok", "candidates": candidates, "actual": actual or {}}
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
