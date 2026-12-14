from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal


@dataclass(frozen=True)
class QueryEvent:
    event_id: str
    occurred_utc: datetime
    database: str
    duration_ms: Decimal
    statement: str = ""
    object_name: str = ""
    query_hash: str = ""
    application: str = ""
    event_name: str = "sql_batch_completed"
    data_scope: str = "Câu lệnh đã hoàn tất"
    reads: int = 0
    writes: int = 0
    rows_returned: int | None = None

    def __post_init__(self):
        if self.occurred_utc.tzinfo is None:
            object.__setattr__(self, "occurred_utc", self.occurred_utc.replace(tzinfo=timezone.utc))


@dataclass(frozen=True)
class ProcessedEvent:
    source_event_id: str
    occurred_utc: datetime
    database: str
    pattern: str
    pattern_id: str
    duration_ms: Decimal
    threshold_ms: int
    event_name: str
    is_slow: bool
    data_scope: str = "Câu lệnh đã hoàn tất"
    reads: int = 0
    writes: int = 0
    category: str = "OTHER"
    rows_returned: int | None = None
