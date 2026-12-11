import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from sql_monitor.config import AppConfig, ConfigStore
from sql_monitor.model import QueryEvent
from sql_monitor.monitor import Monitor
from sql_monitor.sanitize import safe_pattern
from sql_monitor.sources import QueryStoreReader, RunningRequestSource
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
        rows = [(51, 0, start, 1350, "AppDb", "dbo.Work", "SELECT * FROM T WHERE Id=7", "Câu lệnh đang thực thi")]
        cursor = RowsCursor(rows)
        source = RunningRequestSource(self.config, connector=lambda *_args, **_kwargs: FakeConnection(cursor))
        events = source.poll()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].duration_ms, Decimal("1350"))
        self.assertEqual(events[0].event_name, "running_request")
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

    def test_password_is_not_saved_to_config(self):
        text = self.configs.path.read_text(encoding="utf-8")
        self.assertNotIn("secret", text)
        conn = connection_string(AppConfig(mode="running", server="S", database="D", use_windows_auth=False, sql_username="u"), "secret")
        self.assertIn("PWD={secret}", conn)
        self.assertNotIn("secret", json.dumps(self.config.__dict__))

    def test_safe_pattern_hides_literals(self):
        pattern, _ = safe_pattern("EXEC sp_executesql N'SELECT * FROM T WHERE Id=987 AND Token=''abc'''", "sp_executesql")
        self.assertNotIn("987", pattern); self.assertNotIn("abc", pattern)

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
