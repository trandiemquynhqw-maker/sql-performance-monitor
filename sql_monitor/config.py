import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from threading import RLock


@dataclass
class AppConfig:
    mode: str = "running"
    server: str = ""
    database: str = ""
    application_name: str = ""
    xel_path: str = ""
    poll_seconds: int = 3
    threshold_ms: int = 1000
    source_min_duration_ms: int | None = None
    exclude_patterns: list[str] = field(default_factory=lambda: ["ApiRequestLog"])
    timezone: str = "Asia/Ho_Chi_Minh"
    use_windows_auth: bool = True
    sql_username: str = ""
    password_env_var: str = "SQL_MONITOR_PASSWORD"

    def validate(self):
        if self.mode not in {"running", "xel", "sqlserver"}:
            raise ValueError("Chế độ không hợp lệ")
        if not isinstance(self.threshold_ms, int) or self.threshold_ms <= 0:
            raise ValueError("Ngưỡng phải là số nguyên dương")
        if self.mode in {"xel", "sqlserver"} and self.source_min_duration_ms is not None and self.threshold_ms < self.source_min_duration_ms:
            raise ValueError(
                f"Ngưỡng cảnh báo không thể thấp hơn ngưỡng thu thập của Extended Events "
                f"({self.source_min_duration_ms} ms)."
            )
        if not isinstance(self.poll_seconds, int) or self.poll_seconds <= 0:
            raise ValueError("Chu kỳ đọc phải là số nguyên dương")
        if self.mode in {"running", "xel", "sqlserver"} and (not self.server.strip() or not self.database.strip()):
            raise ValueError("Cần nhập SQL Server instance và database")
        if self.mode in {"xel", "sqlserver"} and not self.xel_path.strip():
            raise ValueError("Chế độ Đã hoàn tất cần đường dẫn .xel")
        if not self.use_windows_auth and not self.sql_username.strip():
            raise ValueError("SQL Server Authentication cần username")


class ConfigStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = RLock()
        self._config = self._load()

    @classmethod
    def default(cls):
        base = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "SqlSlowMonitor"
        return cls(base / "config.json")

    def _load(self):
        if not self.path.exists():
            return AppConfig()
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            allowed = AppConfig.__dataclass_fields__.keys()
            return AppConfig(**{k: v for k, v in data.items() if k in allowed})
        except (OSError, ValueError, TypeError):
            return AppConfig()

    def get(self):
        with self._lock:
            return AppConfig(**asdict(self._config))

    def save(self, config: AppConfig):
        config.validate()
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temp = self.path.with_suffix(".tmp")
            temp.write_text(json.dumps(asdict(config), ensure_ascii=False, indent=2), encoding="utf-8")
            temp.replace(self.path)
            self._config = AppConfig(**asdict(config))
