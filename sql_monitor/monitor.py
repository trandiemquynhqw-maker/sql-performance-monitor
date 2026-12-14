import threading
from datetime import datetime, timezone
from decimal import Decimal

from .model import ProcessedEvent
from .sanitize import classify_statement, is_excluded, safe_pattern


class Monitor:
    STOPPED = "Đã dừng"
    RUNNING = "Đang theo dõi"
    DISCONNECTED = "Mất kết nối"

    def __init__(self, config_store, storage, source_factory, on_alert=None, on_state=None, on_activity=None):
        self.config_store = config_store
        self.storage = storage
        self.source_factory = source_factory
        self.on_alert = on_alert or (lambda event: None)
        self.on_state = on_state or (lambda state, detail: None)
        self.on_activity = on_activity or (lambda event: None)
        self.state = self.STOPPED
        self.last_success_utc = None
        self.last_error = ""
        self._stop = threading.Event()
        self._thread = None
        self._source = None

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self.config_store.get().validate()
        self._stop.clear()
        self._source = self.source_factory(self.config_store.get())
        self._thread = threading.Thread(target=self._run, name="sql-monitor", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=5)
        if self._source and hasattr(self._source, "close"):
            self._source.close()
        self._set_state(self.STOPPED, "")

    def _set_state(self, state, detail):
        self.state, self.last_error = state, detail
        self.on_state(state, detail)

    def _run(self):
        self._set_state(self.RUNNING, "")
        while not self._stop.is_set():
            config = self.config_store.get()
            try:
                events = self._source.poll()
                for event in events:
                    self.process(event, config)
                self.last_success_utc = datetime.now(timezone.utc)
                self._set_state(self.RUNNING, "")
            except Exception as exc:
                self._set_state(self.DISCONNECTED, str(exc))
            self._stop.wait(config.poll_seconds)
        self._set_state(self.STOPPED, "")

    def process(self, event, config=None):
        config = config or self.config_store.get()
        combined = f"{event.object_name} {event.statement}"
        if is_excluded(combined, config.exclude_patterns):
            return None
        object_for_pattern = "" if event.event_name == "running_request" and event.statement else event.object_name
        pattern, pattern_id = safe_pattern(event.statement, object_for_pattern, event.query_hash, redact=False)
        category = classify_statement(event.statement, event.object_name)
        slow = event.duration_ms >= Decimal(config.threshold_ms)
        # Running requests are sampled repeatedly. Do not persist them before
        # crossing the threshold, otherwise the unique execution id would block
        # the later one-time alert.
        if event.event_name == "running_request" and not slow:
            return None
        processed = ProcessedEvent(
            source_event_id=event.event_id, occurred_utc=event.occurred_utc,
            database=event.database, pattern=pattern, pattern_id=pattern_id,
            duration_ms=event.duration_ms, threshold_ms=config.threshold_ms,
            event_name=event.event_name, is_slow=slow, data_scope=event.data_scope,
            reads=event.reads, writes=event.writes, category=category,
            rows_returned=event.rows_returned,
        )
        inserted = self.storage.insert(processed)
        if inserted:
            self.on_activity(processed)
            if slow:
                self.on_alert(processed)
        return processed if inserted else None
