import os
import struct
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

SQL_SS_TIMESTAMPOFFSET = -155


def _parse_datetimeoffset(raw_value):
    # pyodbc has no built-in decoder for SQL Server's datetimeoffset (ODBC type -155);
    # without this converter, any datetimeoffset column raises "ODBC SQL type -155 is
    # not yet supported" (e.g. sys.query_store_runtime_stats.last_execution_time).
    year, month, day, hour, minute, second, nanoseconds, tz_hour, tz_minute = struct.unpack(
        "<6hI2h", raw_value
    )
    return datetime(
        year, month, day, hour, minute, second, nanoseconds // 1000,
        timezone(timedelta(hours=tz_hour, minutes=tz_minute)),
    )


class SqlServerError(RuntimeError):
    def __init__(self, category, message):
        super().__init__(message)
        self.category = category


@dataclass(frozen=True)
class ConnectionCheck:
    connected: bool
    connection_message: str
    requests_allowed: bool
    requests_message: str
    query_store_allowed: bool
    query_store_message: str


def _safe_odbc_value(value):
    return "{" + str(value).replace("}", "}}") + "}"


def connection_string(config, runtime_password=""):
    parts = [
        "DRIVER={ODBC Driver 18 for SQL Server}",
        f"SERVER={_safe_odbc_value(config.server)}",
        f"DATABASE={_safe_odbc_value(config.database)}",
        "Encrypt=yes", "TrustServerCertificate=yes", "APP=SqlSlowMonitor",
    ]
    if config.use_windows_auth:
        parts.append("Trusted_Connection=yes")
    else:
        password = runtime_password or os.environ.get(config.password_env_var, "")
        if not password:
            raise SqlServerError("authentication", "Chưa nhập mật khẩu SQL Server Authentication.")
        parts.extend([f"UID={_safe_odbc_value(config.sql_username)}", f"PWD={_safe_odbc_value(password)}"])
    return ";".join(parts)


def classify_error(exc):
    # Never include the connection string or password in returned messages.
    args = getattr(exc, "args", ())
    state = str(args[0]) if args else ""
    raw = " ".join(str(x) for x in args).lower()
    if "cannot open database" in raw or ("database" in raw and "not accessible" in raw):
        return SqlServerError("source", "Database không tồn tại hoặc tài khoản không có quyền truy cập database đã chọn.")
    if state.startswith("08") or "server does not exist" in raw or "timeout" in raw:
        return SqlServerError("network", "Không kết nối được tới SQL Server. Kiểm tra instance, mạng, cổng và mã hóa TLS.")
    if state == "28000" or "login failed" in raw:
        return SqlServerError("authentication", "Xác thực thất bại. Kiểm tra kiểu xác thực, username và mật khẩu/quyền Windows.")
    if state in {"IM002", "IM003"}:
        return SqlServerError("driver", "Không tìm thấy Microsoft ODBC Driver 18 for SQL Server.")
    if state.startswith("42") or "permission" in raw or "denied" in raw:
        return SqlServerError("permission", "Tài khoản không có quyền thực hiện thao tác chỉ đọc này.")
    return SqlServerError("unknown", "SQL Server trả về lỗi không xác định. Không có thông tin đăng nhập nào được ghi log.")


def connect(config, runtime_password="", connector=None):
    if connector is None:
        try:
            import pyodbc
        except ImportError as exc:
            raise SqlServerError("driver", "Chưa cài pyodbc. Chạy: python -m pip install -r requirements.txt") from exc
        connector = pyodbc.connect
    try:
        cn = connector(connection_string(config, runtime_password), timeout=10)
    except SqlServerError:
        raise
    except Exception as exc:
        raise classify_error(exc) from exc
    if hasattr(cn, "add_output_converter"):
        cn.add_output_converter(SQL_SS_TIMESTAMPOFFSET, _parse_datetimeoffset)
    return cn


def check_connection(config, runtime_password="", connector=None):
    try:
        db = connect(config, runtime_password, connector)
    except SqlServerError as exc:
        return ConnectionCheck(False, f"{exc.category}: {exc}", False, "Chưa kiểm tra", False, "Chưa kiểm tra")
    try:
        try:
            row = db.cursor().execute("SELECT @@SERVERNAME, DB_NAME(), HAS_DBACCESS(DB_NAME())").fetchone()
        except Exception as exc:
            classified = classify_error(exc)
            return ConnectionCheck(False, f"{classified.category}: {classified}", False, "Chưa kiểm tra", False, "Chưa kiểm tra")
        if not row or int(row[2] or 0) != 1:
            return ConnectionCheck(False, "Nguồn dữ liệu chưa truy cập được: database không tồn tại hoặc tài khoản không có quyền CONNECT.", False, "Chưa kiểm tra", False, "Chưa kiểm tra")
        connection_message = f"Đã kết nối {row[0]} / {row[1]}"
        try:
            perms = db.cursor().execute(
                "SELECT HAS_PERMS_BY_NAME(NULL, 'SERVER', 'VIEW SERVER STATE'), "
                "HAS_PERMS_BY_NAME(NULL, 'SERVER', 'VIEW SERVER PERFORMANCE STATE')"
            ).fetchone()
            if not perms or not any(int(value or 0) == 1 for value in perms):
                raise SqlServerError(
                    "permission",
                    "Thiếu VIEW SERVER STATE (SQL Server 2019 trở xuống) hoặc VIEW SERVER PERFORMANCE STATE (SQL Server 2022+).",
                )
            db.cursor().execute("SELECT TOP (0) session_id FROM sys.dm_exec_requests").fetchall()
            request_ok, request_message = True, "Có thể đọc request đang chạy."
        except SqlServerError as exc:
            request_ok, request_message = False, f"permission: {exc}"
        except Exception as exc:
            request_ok, request_message = False, f"permission: Không đọc được sys.dm_exec_requests ({classify_error(exc)})."
        try:
            state = db.cursor().execute(
                "SELECT actual_state_desc, readonly_reason FROM sys.database_query_store_options"
            ).fetchone()
            if not state or str(state[0]).upper() == "OFF":
                query_ok, query_message = False, "Nguồn dữ liệu chưa có: Query Store đang tắt."
            else:
                db.cursor().execute("SELECT TOP (0) query_id FROM sys.query_store_query").fetchall()
                query_ok, query_message = True, f"Query Store: {state[0]}."
        except Exception as exc:
            raw = " ".join(str(x) for x in getattr(exc, "args", ())).lower()
            if "invalid object name" in raw or "query store" in raw and "not supported" in raw:
                query_ok, query_message = False, "Nguồn dữ liệu chưa có: phiên bản SQL Server không cung cấp Query Store cho database này."
            else:
                classified = classify_error(exc)
                query_ok, query_message = False, f"{classified.category}: Không đọc được Query Store ({classified})."
        return ConnectionCheck(True, connection_message, request_ok, request_message, query_ok, query_message)
    finally:
        db.close()
