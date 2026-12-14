import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from sql_monitor.config import AppConfig, ConfigStore
from sql_monitor.model import QueryEvent
from sql_monitor.monitor import Monitor
from sql_monitor.sanitize import classify_statement, safe_pattern
from sql_monitor.sources import (
    QueryStoreCorrelator,
    QueryStoreReader,
    RunningRequestSource,
    ServerTraceSource,
    extract_cost_breakdown,
)
from sql_monitor.sqlserver import check_connection, classify_error, connection_string
from sql_monitor.storage import Storage


class RowsCursor:
    def __init__(self, rows):
        self.rows = rows

    def execute(self, sql, *params):
        self.sql = sql; self.params = params
        return self

    def fetchall(self): return self.rows
    def fetchone(self): return self.rows[0] if self.rows else None


class FakeConnection:
    def __init__(self, cursor): self._cursor = cursor; self.closed = False
    def cursor(self): return self._cursor
    def close(self): self.closed = True


class RoutingCursor:
    def __init__(self, routes): self.routes = routes; self.current = []
    def execute(self, sql, *params):
        for marker, value in self.routes:
            if marker in sql:
                if isinstance(value, Exception): raise value
                self.current = value
                return self
        raise AssertionError(f"Unexpected SQL: {sql}")
    def fetchall(self): return self.current
    def fetchone(self): return self.current[0] if self.current else None


class SqlIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.config = AppConfig(mode="running", server="TEST\\SQL", database="AppDb", threshold_ms=1000)
        self.configs = ConfigStore(root / "config.json")
        self.configs.save(self.config)
        self.storage = Storage(root / "history.db")
        self.alerts = []
        self.monitor = Monitor(self.configs, self.storage, lambda _: None, self.alerts.append)
        self.now = datetime.now(timezone.utc)

    def tearDown(self):
        self.storage.close(); self.temp.cleanup()

    def test_running_source_maps_request_and_has_read_only_filters(self):
        start = self.now - timedelta(seconds=2)
        rows = [(51, 0, start, 1350, 42, 7, "AppDb", "dbo.Work", "SELECT * FROM T WHERE Id=7", "Câu lệnh đang thực thi")]
        cursor = RowsCursor(rows)
        source = RunningRequestSource(self.config, connector=lambda *_args, **_kwargs: FakeConnection(cursor))
        events = source.poll()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].duration_ms, Decimal("1350"))
        self.assertEqual(events[0].event_name, "running_request")
        self.assertEqual(events[0].reads, 42)
        self.assertEqual(events[0].writes, 7)
        self.assertIn(":51:0:", events[0].event_id)
        self.assertIn("r.database_id = DB_ID()", cursor.sql)
        self.assertIn("r.session_id <> @@SPID", cursor.sql)
        self.assertNotRegex(cursor.sql.upper(), r"\b(INSERT|UPDATE|DELETE|ALTER|CREATE|DROP)\b")

    def test_running_request_alerts_once_only_after_threshold(self):
        identity = "running:test:51:0:2026-01-01T00:00:00+00:00"
        low = QueryEvent(identity, self.now, "AppDb", Decimal("999"), "SELECT 1", event_name="running_request")
        high = QueryEvent(identity, self.now, "AppDb", Decimal("1000"), "SELECT 1", event_name="running_request")
        later = QueryEvent(identity, self.now, "AppDb", Decimal("5000"), "SELECT 1", event_name="running_request")
        self.assertIsNone(self.monitor.process(low))
        self.monitor.process(high); self.monitor.process(later)
        self.assertEqual(len(self.alerts), 1)
        self.assertEqual(len(self.storage.list_slow()), 1)
        self.assertEqual(self.storage.list_slow()[0]["event_name"], "running_request")

    def test_server_trace_source_excludes_its_own_queries(self):
        start = self.now - timedelta(seconds=2)
        rows = [
            ("SELECT TextData FROM ::fn_trace_gettable(?, DEFAULT)", 500, 79, start, "AppDb", "SqlSlowMonitor", 12, "", 0, 0, None),
            ("SELECT * FROM dbo.Staff", 2000, 84, start, "AppDb", "Core Microsoft App", 12, "", 5, 0, 17),
        ]
        source = ServerTraceSource(self.config)
        source._connection = FakeConnection(RowsCursor(rows))
        source._trace_path = "C:\\Trace.trc"
        events = source.poll()
        self.assertEqual(len(events), 1)
        self.assertIn("dbo.Staff", events[0].statement)

    def test_server_trace_source_treats_zero_source_min_duration_as_capture_everything(self):
        self.config.source_min_duration_ms = 0

        class CreateTraceCursor:
            def __init__(self):
                self.create_params = None

            def execute(self, sql, *params):
                if "sp_trace_create" in sql:
                    self.create_params = params
                    self._result = (7, "C:\\Trace.trc")
                elif "sys.traces" in sql:
                    self._result = None
                return self

            def fetchone(self): return self._result

        cursor = CreateTraceCursor()
        source = ServerTraceSource(self.config, connector=lambda *_args, **_kwargs: FakeConnection(cursor))
        source._connect()
        source._ensure_trace()
        self.assertEqual(cursor.create_params[-1], 0)

    def test_query_store_correlator_shifts_window_by_servers_own_clock_drift(self):
        # Query Store's own interval boundaries are stamped using this
        # server's GETUTCDATE(), which can be out of sync with real time by
        # hours, independent of anything the tool itself does. correlate()
        # must shift its search window by that drift rather than assuming
        # occurred_utc and Query Store share the same clock.
        captured_params = {}
        cursor = RoutingCursor([
            ("DATEDIFF", [(660,)]),
            ("database_query_store_options", [("READ_WRITE",)]),
            ("GROUP BY q.query_id", [
                (55, "UPDATE dbo.ConfigCCManagement SET Status = @0 WHERE Id = @1",
                 "dbo.ConfigCCManagement", 7, 20, 1500.0, 2000.0, 2200),
            ]),
        ])
        original_execute = cursor.execute

        def spying_execute(sql, *params):
            if "GROUP BY q.query_id" in sql:
                captured_params["candidates"] = params
            return original_execute(sql, *params)

        cursor.execute = spying_execute
        correlator = QueryStoreCorrelator(self.config, connector=lambda *_args, **_kwargs: FakeConnection(cursor))
        correlator.correlate(
            "UPDATE dbo.ConfigCCManagement SET Status = 999 WHERE Id = 111",
            "dbo.ConfigCCManagement", self.now,
        )
        start, end = captured_params["candidates"]
        self.assertEqual(start, self.now - timedelta(minutes=660) - timedelta(minutes=30))
        self.assertEqual(end, self.now - timedelta(minutes=660) + timedelta(minutes=30))

    def test_on_activity_fires_for_every_inserted_event_not_just_slow(self):
        activity = []
        monitor = Monitor(self.configs, self.storage, lambda _cfg: None,
                           on_alert=self.alerts.append, on_activity=activity.append)
        fast = QueryEvent("batch-fast", self.now, "AppDb", Decimal("5"), "SELECT 1", event_name="sql_batch_completed")
        slow = QueryEvent("batch-slow", self.now, "AppDb", Decimal("2000"), "SELECT 2", event_name="sql_batch_completed")
        monitor.process(fast); monitor.process(slow)
        self.assertEqual(len(activity), 2)
        self.assertFalse(activity[0].is_slow)
        self.assertTrue(activity[1].is_slow)
        self.assertEqual(len(self.alerts), 1)

    def test_live_threshold_applies_to_next_poll(self):
        self.monitor.process(QueryEvent("one", self.now, "AppDb", Decimal("1200"), "SELECT 1", event_name="running_request"))
        self.config.threshold_ms = 1500; self.configs.save(self.config)
        self.monitor.process(QueryEvent("two", self.now, "AppDb", Decimal("1200"), "SELECT 2", event_name="running_request"))
        self.monitor.process(QueryEvent("three", self.now, "AppDb", Decimal("1500"), "SELECT 3", event_name="running_request"))
        self.assertEqual([x.threshold_ms for x in self.alerts], [1000, 1500])

    def test_connection_check_separates_request_and_query_store(self):
        cursor = RoutingCursor([
            ("@@SERVERNAME", [("TEST\\SQL", "AppDb", 1)]),
            ("HAS_PERMS_BY_NAME", [(1, 0)]),
            ("sys.dm_exec_requests", []),
            ("database_query_store_options", [("READ_WRITE", 0)]),
            ("sys.query_store_query", []),
        ])
        result = check_connection(self.config, connector=lambda *_args, **_kwargs: FakeConnection(cursor))
        self.assertTrue(result.connected)
        self.assertTrue(result.requests_allowed)
        self.assertTrue(result.query_store_allowed)

    def test_connection_check_reports_query_store_off_but_monitor_allowed(self):
        cursor = RoutingCursor([
            ("@@SERVERNAME", [("TEST\\SQL", "AppDb", 1)]),
            ("HAS_PERMS_BY_NAME", [(1, 0)]),
            ("sys.dm_exec_requests", []),
            ("database_query_store_options", [("OFF", 0)]),
        ])
        result = check_connection(self.config, connector=lambda *_args, **_kwargs: FakeConnection(cursor))
        self.assertTrue(result.requests_allowed)
        self.assertFalse(result.query_store_allowed)
        self.assertIn("đang tắt", result.query_store_message)

    def test_connection_check_classifies_failure_after_socket_connect(self):
        cursor = RoutingCursor([("@@SERVERNAME", Exception("08S01", "TCP connection lost private-host"))])
        result = check_connection(self.config, connector=lambda *_args, **_kwargs: FakeConnection(cursor))
        self.assertFalse(result.connected)
        self.assertIn("network:", result.connection_message)
        self.assertNotIn("private-host", result.connection_message)

    def test_query_store_reader_uses_source_column_names_and_sanitizes(self):
        last = self.now - timedelta(minutes=1)
        cursor = RoutingCursor([
            ("database_query_store_options", [("READ_WRITE",)]),
            ("query_store_query_text", [(9, "SELECT * FROM T WHERE Id=987", "", 12, 4.5, 21.0, last)]),
        ])
        reader = QueryStoreReader(self.config, connector=lambda *_args, **_kwargs: FakeConnection(cursor))
        rows = reader.read(self.now - timedelta(hours=1), self.now)
        self.assertEqual(rows[0]["execution_count"], 12)
        self.assertEqual(rows[0]["avg_duration_ms"], 4.5)
        self.assertNotIn("987", rows[0]["pattern"])

    def test_extract_cost_breakdown_ranks_by_optimizer_cost_not_by_operator_type(self):
        # A join plan where the Hash Match (not either Scan) dominates cost —
        # root-cause ranking must follow the optimizer's own cost numbers,
        # not default to blaming whichever Scan happens to exist.
        plan_xml = (
            '<ShowPlanXML xmlns="http://schemas.microsoft.com/sqlserver/2004/07/showplan">'
            '<BatchSequence><Batch><Statements><StmtSimple><QueryPlan>'
            '<RelOp PhysicalOp="Hash Match" EstimateRows="1000" EstimatedTotalSubtreeCost="100">'
            '  <RelOp PhysicalOp="Clustered Index Scan" EstimateRows="500" EstimatedTotalSubtreeCost="8">'
            '    <Object Schema="[dbo]" Table="[Small]" />'
            '  </RelOp>'
            '  <RelOp PhysicalOp="Clustered Index Scan" EstimateRows="2000" EstimatedTotalSubtreeCost="12">'
            '    <Object Schema="[dbo]" Table="[Big]" />'
            '  </RelOp>'
            '</RelOp>'
            '</QueryPlan></StmtSimple></Statements></Batch></BatchSequence></ShowPlanXML>'
        )
        breakdown = extract_cost_breakdown(plan_xml)
        self.assertEqual(breakdown[0]["physical_op"], "Hash Match")
        self.assertAlmostEqual(breakdown[0]["cost_percent"], 80.0, places=1)
        ops_by_cost_order = [b["physical_op"] for b in breakdown]
        self.assertIn("Clustered Index Scan", ops_by_cost_order[1:])

    def test_query_store_correlator_matches_by_object_name_and_extracts_plan_detail(self):
        plan_xml = (
            '<ShowPlanXML xmlns="http://schemas.microsoft.com/sqlserver/2004/07/showplan">'
            '<BatchSequence><Batch><Statements><StmtSimple><QueryPlan>'
            '<RelOp PhysicalOp="Clustered Index Scan" EstimateRows="500">'
            '<Object Schema="[dbo]" Table="[ConfigCCManagement]" /></RelOp>'
            '</QueryPlan></StmtSimple></Statements></Batch></BatchSequence></ShowPlanXML>'
        )
        cursor = RoutingCursor([
            ("DATEDIFF", [(0,)]),
            ("database_query_store_options", [("READ_WRITE",)]),
            ("GROUP BY q.query_id", [
                (55, "UPDATE dbo.ConfigCCManagement SET Status = @0 WHERE Id = @1",
                 "dbo.ConfigCCManagement", 7, 20, 1500.0, 2000.0, 2200),
            ]),
            ("CAST(query_plan", [(plan_xml,)]),
            ("wait_category", [(6, 800.0), (1, 200.0)]),
        ])
        correlator = QueryStoreCorrelator(self.config, connector=lambda *_args, **_kwargs: FakeConnection(cursor))
        result = correlator.correlate(
            "UPDATE dbo.ConfigCCManagement SET Status = 999 WHERE Id = 111",
            "dbo.ConfigCCManagement", self.now,
            actual={"duration_ms": 1331.0, "reads": 85304, "writes": 0},
        )
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["actual"], {"duration_ms": 1331.0, "reads": 85304, "writes": 0})
        self.assertEqual(len(result["candidates"]), 1)
        candidate = result["candidates"][0]
        self.assertEqual(candidate["query_id"], 55)
        self.assertEqual(candidate["missing_indexes"], [])
        self.assertEqual(candidate["scans"][0]["physical_op"], "Clustered Index Scan")
        self.assertEqual(candidate["scans"][0]["estimate_rows"], 500.0)
        self.assertEqual(candidate["scans"][0]["table"], "dbo.ConfigCCManagement")
        self.assertEqual(candidate["qs_avg_reads"], 2000.0)
        self.assertEqual(candidate["qs_max_reads"], 2200)
        self.assertEqual(candidate["waits"], [("Buffer IO", 800.0), ("CPU", 200.0)])

    def test_query_store_correlator_reports_no_match_when_nothing_similar(self):
        cursor = RoutingCursor([
            ("DATEDIFF", [(0,)]),
            ("database_query_store_options", [("READ_WRITE",)]),
            ("GROUP BY q.query_id", [
                (9, "SELECT * FROM dbo.OtherTable WHERE X = @0", "dbo.OtherTable", 3, 1, 10.0, 5.0, 5),
            ]),
        ])
        correlator = QueryStoreCorrelator(self.config, connector=lambda *_args, **_kwargs: FakeConnection(cursor))
        result = correlator.correlate("UPDATE dbo.ConfigCCManagement SET Status = 999 WHERE Id = 111", "", self.now)
        self.assertEqual(result["status"], "no_match")

    def test_password_is_not_saved_to_config(self):
        text = self.configs.path.read_text(encoding="utf-8")
        self.assertNotIn("secret", text)
        conn = connection_string(AppConfig(mode="running", server="S", database="D", use_windows_auth=False, sql_username="u"), "secret")
        self.assertIn("PWD={secret}", conn)
        self.assertNotIn("secret", json.dumps(self.config.__dict__))

    def test_safe_pattern_hides_literals(self):
        pattern, _ = safe_pattern("EXEC sp_executesql N'SELECT * FROM T WHERE Id=987 AND Token=''abc'''", "sp_executesql")
        self.assertNotIn("987", pattern); self.assertNotIn("abc", pattern)

    def test_safe_pattern_keeps_literals_when_redact_false(self):
        pattern, _ = safe_pattern(
            "EXEC sp_executesql N'SELECT * FROM T WHERE Id=987 AND Token=''abc'''", "sp_executesql", redact=False,
        )
        self.assertIn("987", pattern); self.assertIn("abc", pattern)

    def test_monitor_process_stores_full_statement_with_parameters(self):
        event = QueryEvent(
            "full-params-1", self.now, "AppDb", Decimal("1500"),
            statement="SELECT * FROM Staff WHERE SSN='123-45-6789'", event_name="sql_batch_completed",
        )
        self.monitor.process(event)
        stored = self.storage.list_slow()[0]
        self.assertIn("123-45-6789", stored["pattern"])

    def test_classify_statement_groups_known_shapes(self):
        cases = [
            ("exec sp_reset_connection", "", "CONTROL"),
            ("exec sp_unprepare ?", "", "CONTROL"),
            ("SELECT APPLOCK_MODE(?, @resource, ?)", "", "CONTROL"),
            ("declare @p1 int set @p1=? exec sp_prepexec @p1 output,?,?,? select @p1", "", "PREPARE"),
            ("EXEC sp_executesql N'SELECT 1'", "sp_executesql", "SELECT"),
            (
                "declare @p1 int set @p1=1 exec sp_prepexec @p1 output,N'@p1 int',"
                "N'UPDATE dbo.T SET X=@p1 WHERE Id=1'",
                "", "UPDATE",
            ),
            ("EXEC dbo.spGetStaff @id=1", "dbo.spGetStaff", "PROC"),
            ("INSERT INTO dbo.Log(a) VALUES (1)", "", "INSERT"),
            ("UPDATE dbo.Staff SET Name='x'", "", "UPDATE"),
            ("DELETE FROM dbo.Log WHERE Id=1", "", "DELETE"),
            ("WITH cte AS (SELECT 1 AS x) SELECT * FROM cte", "", "CTE"),
            ("SELECT TOP(10) * FROM dbo.Staff", "", "SELECT_TOP"),
            ("SELECT NULL AS [X], [dbo].[T].[Y] FROM dbo.T", "", "SELECT_ORM"),
            ("SELECT [dbo].[T].[Y] FROM dbo.T", "", "SELECT"),
            ("", "", "UNKNOWN"),
        ]
        for statement, object_name, expected in cases:
            self.assertEqual(classify_statement(statement, object_name), expected, msg=statement)

    def test_sql_errors_are_classified_without_echoing_driver_details(self):
        network = classify_error(Exception("08001", "TCP Provider timeout server=private"))
        auth = classify_error(Exception("28000", "Login failed for user secret-user"))
        source = classify_error(Exception("42000", "Cannot open database RequestedDb"))
        permission = classify_error(Exception("42000", "SELECT permission denied"))
        self.assertEqual((network.category, auth.category, source.category, permission.category),
                         ("network", "authentication", "source", "permission"))
        self.assertNotIn("private", str(network)); self.assertNotIn("secret-user", str(auth))


if __name__ == "__main__":
    unittest.main()
