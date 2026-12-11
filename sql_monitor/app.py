import os
import queue
import threading
import tkinter as tk
from datetime import datetime, time, timedelta, timezone
from tkinter import messagebox, ttk
from zoneinfo import ZoneInfo

from .config import AppConfig, ConfigStore
from .monitor import Monitor
from .sources import QueryStoreReader, RunningRequestSource, SqlServerXelSource
from .sqlserver import check_connection
from .storage import Storage


RUNNING_LABEL = "Truy vấn đang chạy"
XEL_LABEL = "Đã hoàn tất (.xel có sẵn)"


class App:
    def __init__(self, root, config_store=None, storage=None):
        self.root = root
        self.config_store = config_store or ConfigStore.default()
        self.storage = storage or Storage(self.config_store.path.parent / "history.db")
        self.messages = queue.Queue()
        self.tray = None
        self.exiting = False
        self.monitor = Monitor(
            self.config_store, self.storage, self._source,
            lambda event: self.messages.put(("alert", event)),
            lambda state, detail: self.messages.put(("state", state, detail)),
        )
        self._build()
        self._load_form()
        self.root.protocol("WM_DELETE_WINDOW", self.hide)
        self.root.after(250, self._drain)
        self._setup_tray()

    def _source(self, config):
        password = self.password_var.get()
        if config.mode in {"xel", "sqlserver"}:
            return SqlServerXelSource(config, self.storage, password)
        return RunningRequestSource(config, password)

    def _build(self):
        self.root.title("SQL Slow Monitor")
        self.root.geometry("1120x720")
        tabs = ttk.Notebook(self.root)
        tabs.pack(fill="both", expand=True, padx=10, pady=10)
        self.dashboard = ttk.Frame(tabs, padding=14)
        self.settings = ttk.Frame(tabs, padding=14)
        self.history = ttk.Frame(tabs, padding=14)
        self.overview = ttk.Frame(tabs, padding=14)
        tabs.add(self.dashboard, text="Theo dõi")
        tabs.add(self.settings, text="Kết nối & Cài đặt")
        tabs.add(self.history, text="Cảnh báo đã phát")
        tabs.add(self.overview, text="Tổng quan Query Store")

        self.state_var = tk.StringVar(value=Monitor.STOPPED)
        self.detail_var = tk.StringVar(value="")
        self.last_var = tk.StringVar(value="Chưa có lần đọc thành công")
        self.threshold_var = tk.StringVar(value="")
        ttk.Label(self.dashboard, textvariable=self.state_var, font=("Segoe UI", 20, "bold")).pack(anchor="w")
        ttk.Label(self.dashboard, textvariable=self.detail_var, foreground="#b42318", wraplength=1000).pack(anchor="w", pady=(5, 12))
        ttk.Label(self.dashboard, textvariable=self.last_var).pack(anchor="w")
        ttk.Label(self.dashboard, textvariable=self.threshold_var).pack(anchor="w", pady=(5, 18))
        actions = ttk.Frame(self.dashboard)
        actions.pack(anchor="w")
        ttk.Button(actions, text="Bắt đầu theo dõi", command=self.start).pack(side="left", padx=(0, 8))
        ttk.Button(actions, text="Dừng theo dõi", command=self.stop).pack(side="left")
        ttk.Label(
            self.dashboard,
            text=("Chế độ Truy vấn đang chạy đọc sys.dm_exec_requests theo chu kỳ. "
                  "Một request chạy xong giữa hai lần đọc có thể bị bỏ sót. “Đã chạy X ms lúc phát hiện” "
                  "là thời gian của request tại lần đọc, không phải duration riêng của câu lệnh trong cả batch."),
            wraplength=1000,
        ).pack(anchor="w", pady=28)

        self.fields = {}
        self.mode_var = tk.StringVar(value=RUNNING_LABEL)
        self.auth_var = tk.StringVar(value="Windows Authentication")
        row = 0
        ttk.Label(self.settings, text="Nguồn theo dõi").grid(row=row, column=0, sticky="w", padx=(0, 12), pady=5)
        ttk.Combobox(self.settings, textvariable=self.mode_var, values=[RUNNING_LABEL, XEL_LABEL], state="readonly", width=45).grid(row=row, column=1, sticky="w", pady=5)
        row += 1
        specs = [
            ("server", "SQL Server instance", False),
            ("database", "Database cần theo dõi", False),
            ("poll_seconds", "Chu kỳ đọc (giây)", False),
            ("threshold_ms", "Ngưỡng cảnh báo (ms)", False),
            ("exclude_patterns", "Mẫu kỹ thuật cần loại (phân cách dấu phẩy)", False),
            ("timezone", "Múi giờ hiển thị", False),
            ("xel_path", "Đường dẫn .xel (chỉ chế độ Đã hoàn tất)", False),
            ("source_min_duration_ms", "Ngưỡng thu thập XE (ms, nếu biết)", False),
        ]
        for name, label, _ in specs:
            ttk.Label(self.settings, text=label).grid(row=row, column=0, sticky="w", padx=(0, 12), pady=5)
            var = tk.StringVar()
            self.fields[name] = var
            ttk.Entry(self.settings, textvariable=var, width=68).grid(row=row, column=1, sticky="ew", pady=5)
            row += 1
        ttk.Label(self.settings, text="Kiểu xác thực").grid(row=row, column=0, sticky="w", padx=(0, 12), pady=5)
        ttk.Combobox(self.settings, textvariable=self.auth_var,
                     values=["Windows Authentication", "SQL Server Authentication"],
                     state="readonly", width=45).grid(row=row, column=1, sticky="w", pady=5)
        row += 1
        self.username_var = tk.StringVar()
        ttk.Label(self.settings, text="SQL username").grid(row=row, column=0, sticky="w", padx=(0, 12), pady=5)
        ttk.Entry(self.settings, textvariable=self.username_var, width=45).grid(row=row, column=1, sticky="w", pady=5)
        row += 1
        self.password_var = tk.StringVar()
        ttk.Label(self.settings, text="Mật khẩu (chỉ giữ trong phiên chạy)").grid(row=row, column=0, sticky="w", padx=(0, 12), pady=5)
        ttk.Entry(self.settings, textvariable=self.password_var, show="•", width=45).grid(row=row, column=1, sticky="w", pady=5)
        row += 1
        buttons = ttk.Frame(self.settings)
        buttons.grid(row=row, column=1, sticky="w", pady=12)
        ttk.Button(buttons, text="Lưu cài đặt", command=self.save_settings).pack(side="left", padx=(0, 8))
        ttk.Button(buttons, text="Kiểm tra kết nối", command=self.test_connection).pack(side="left")
        row += 1
        self.connection_result_var = tk.StringVar(value="Chưa kiểm tra kết nối.")
        ttk.Label(self.settings, textvariable=self.connection_result_var, wraplength=820, justify="left").grid(
            row=row, column=0, columnspan=2, sticky="w", pady=8)
        row += 1
        ttk.Label(
            self.settings,
            text="Tool chỉ đọc. Không tạo/sửa database, bảng, Query Store hay Extended Events. Mật khẩu không được lưu vào config, lịch sử hoặc log.",
            foreground="#555", wraplength=850,
        ).grid(row=row, column=0, columnspan=2, sticky="w", pady=5)
        self.settings.columnconfigure(1, weight=1)

        history_cols = ("time", "database", "scope", "pattern", "elapsed", "threshold", "source")
        self.history_tree = ttk.Treeview(self.history, columns=history_cols, show="headings")
        history_headers = [
            ("time", "Lúc phát hiện", 165), ("database", "Database", 110),
            ("scope", "Cấp dữ liệu", 150), ("pattern", "Mẫu SQL / procedure", 390),
            ("elapsed", "Thời gian (ms)", 105), ("threshold", "Ngưỡng (ms)", 95),
            ("source", "Nguồn", 110),
        ]
        for key, title, width in history_headers:
            self.history_tree.heading(key, text=title); self.history_tree.column(key, width=width, anchor="w")
        self.history_tree.pack(fill="both", expand=True)
        ttk.Button(self.history, text="Làm mới", command=self.refresh_history).pack(anchor="w", pady=8)

        now = datetime.now()
        self.from_var = tk.StringVar(value=now.replace(day=1, hour=0, minute=0).strftime("%Y-%m-%d %H:%M"))
        self.to_var = tk.StringVar(value=now.strftime("%Y-%m-%d %H:%M"))
        filters = ttk.Frame(self.overview)
        filters.pack(fill="x", pady=(0, 10))
        ttk.Label(filters, text="Từ").pack(side="left")
        ttk.Entry(filters, textvariable=self.from_var, width=18).pack(side="left", padx=6)
        ttk.Label(filters, text="Đến").pack(side="left")
        ttk.Entry(filters, textvariable=self.to_var, width=18).pack(side="left", padx=6)
        ttk.Button(filters, text="Tải Tổng quan", command=self.refresh_overview).pack(side="left", padx=8)
        self.overview_status_var = tk.StringVar(value="Query Store chưa được tải.")
        ttk.Label(self.overview, textvariable=self.overview_status_var, wraplength=1000).pack(anchor="w", pady=(0, 8))
        overview_cols = ("id", "pattern", "count", "avg", "max", "last")
        self.overview_tree = ttk.Treeview(self.overview, columns=overview_cols, show="headings")
        overview_headers = [
            ("id", "Query ID", 75), ("pattern", "Mẫu SQL / procedure", 500),
            ("count", "Số lượt chạy", 105), ("avg", "TB thực thi (ms)", 125),
            ("max", "Lâu nhất (ms)", 115), ("last", "Lần chạy cuối", 165),
        ]
        for key, title, width in overview_headers:
            self.overview_tree.heading(key, text=title); self.overview_tree.column(key, width=width, anchor="w")
        self.overview_tree.pack(fill="both", expand=True)
        ttk.Label(
            self.overview,
            text=("Số lượt/TB/Lâu nhất lấy trực tiếp từ Query Store và có thể bao gồm toàn bộ interval giao với khoảng chọn. "
                  "Không hiển thị số lượt vượt ngưỡng vì Query Store cung cấp số liệu tổng hợp, không phải từng lượt."),
            wraplength=1000, foreground="#555",
        ).pack(anchor="w", pady=8)

    def _form_config(self):
        mode = "xel" if self.mode_var.get() == XEL_LABEL else "running"
        source_min = self.fields["source_min_duration_ms"].get().strip()
        config = AppConfig(
            mode=mode, server=self.fields["server"].get().strip(),
            database=self.fields["database"].get().strip(), poll_seconds=int(self.fields["poll_seconds"].get()),
            threshold_ms=int(self.fields["threshold_ms"].get()),
            exclude_patterns=[x.strip() for x in self.fields["exclude_patterns"].get().split(",") if x.strip()],
            timezone=self.fields["timezone"].get().strip(), xel_path=self.fields["xel_path"].get().strip(),
            source_min_duration_ms=int(source_min) if source_min else None,
            use_windows_auth=self.auth_var.get() == "Windows Authentication",
            sql_username=self.username_var.get().strip(), password_env_var="SQL_MONITOR_PASSWORD",
        )
        ZoneInfo(config.timezone)
        config.validate()
        return config

    def _load_form(self):
        config = self.config_store.get()
        self.mode_var.set(XEL_LABEL if config.mode in {"xel", "sqlserver"} else RUNNING_LABEL)
        self.auth_var.set("Windows Authentication" if config.use_windows_auth else "SQL Server Authentication")
        self.username_var.set(config.sql_username)
        for name, var in self.fields.items():
            value = getattr(config, name)
            if isinstance(value, list): value = ", ".join(value)
            var.set("" if value is None else str(value))
        self.threshold_var.set(f"Ngưỡng đang áp dụng: {config.threshold_ms} ms")

    def save_settings(self, quiet=False):
        try:
            old = self.config_store.get()
            config = self._form_config()
            self.config_store.save(config)
            self.threshold_var.set(f"Ngưỡng đang áp dụng: {config.threshold_ms} ms")
            source_changed = (old.mode, old.server, old.database, old.use_windows_auth, old.sql_username, old.xel_path) != \
                             (config.mode, config.server, config.database, config.use_windows_auth, config.sql_username, config.xel_path)
            if not quiet:
                suffix = " Nguồn mới áp dụng sau khi Dừng và Bắt đầu lại." if source_changed and self.monitor.state != Monitor.STOPPED else ""
                messagebox.showinfo("Đã lưu", "Cài đặt đã được lưu. Ngưỡng mới áp dụng ngay cho lần đọc kế tiếp." + suffix)
            return config
        except Exception as exc:
            if not quiet: messagebox.showerror("Cài đặt không hợp lệ", str(exc))
            raise

    def test_connection(self):
        try: config = self.save_settings(quiet=True)
        except Exception as exc:
            self.connection_result_var.set(str(exc)); return
        password = self.password_var.get()
        self.connection_result_var.set("Đang kiểm tra kết nối, quyền xem request và Query Store…")
        threading.Thread(target=lambda: self.messages.put(("connection_check", check_connection(config, password))), daemon=True).start()

    def start(self):
        try:
            self.save_settings(quiet=True)
            self.monitor.start()
        except Exception as exc: messagebox.showerror("Không thể bắt đầu", str(exc))

    def stop(self): self.monitor.stop()

    def hide(self):
        if self.tray: self.root.withdraw()
        else: self.root.iconify()

    def show(self, *_): self.root.after(0, lambda: (self.root.deiconify(), self.root.lift()))

    def exit(self, *_):
        self.exiting = True
        self.monitor.stop(); self.storage.close()
        if self.tray: self.tray.stop()
        self.root.after(0, self.root.destroy)

    def _setup_tray(self):
        try:
            import pystray
            from PIL import Image, ImageDraw
            image = Image.new("RGB", (64, 64), "#1769aa")
            ImageDraw.Draw(image).text((10, 18), "SQL", fill="white")
            self.tray = pystray.Icon(
                "SqlSlowMonitor", image, "SQL Slow Monitor",
                pystray.Menu(pystray.MenuItem("Mở", self.show, default=True),
                             pystray.MenuItem("Bắt đầu", lambda *_: self.root.after(0, self.start)),
                             pystray.MenuItem("Dừng", lambda *_: self.root.after(0, self.stop)),
                             pystray.MenuItem("Thoát hẳn", self.exit)),
            )
            self.tray.run_detached()
        except Exception as exc:
            self.detail_var.set(f"Không tạo được biểu tượng khay hệ thống: {exc}")

    def _drain(self):
        try:
            while True:
                msg = self.messages.get_nowait()
                if msg[0] == "state":
                    self.state_var.set(msg[1]); self.detail_var.set(msg[2])
                    if self.monitor.last_success_utc:
                        self.last_var.set("Lần đọc thành công gần nhất: " + self._local(self.monitor.last_success_utc))
                elif msg[0] == "alert":
                    event = msg[1]
                    running = event.event_name == "running_request"
                    timing = (f"Đã chạy {float(event.duration_ms):.0f} ms lúc phát hiện"
                              if running else f"Hoàn tất trong {float(event.duration_ms):.3f} ms")
                    text = (f"{self._local(event.occurred_utc)} — {event.database}\n{event.pattern}\n"
                            f"{timing} (ngưỡng {event.threshold_ms} ms)")
                    if self.tray:
                        try: self.tray.notify(text, "Request đang chạy chậm" if running else "Truy vấn đã hoàn tất chậm")
                        except Exception: pass
                    self.refresh_history()
                elif msg[0] == "connection_check":
                    result = msg[1]
                    self.connection_result_var.set(
                        f"Kết nối: {result.connection_message}\n"
                        f"Theo dõi request: {result.requests_message}\n"
                        f"Query Store: {result.query_store_message}"
                    )
                elif msg[0] == "overview":
                    rows = msg[1]
                    self._show_overview(rows)
                elif msg[0] == "overview_error":
                    self.overview_status_var.set(msg[1])
        except queue.Empty: pass
        if not self.exiting: self.root.after(250, self._drain)

    def _local(self, value):
        if not value: return ""
        dt = value if isinstance(value, datetime) else datetime.fromisoformat(value)
        if dt.tzinfo is None: dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(ZoneInfo(self.config_store.get().timezone)).strftime("%Y-%m-%d %H:%M:%S %Z")

    def refresh_history(self):
        for item in self.history_tree.get_children(): self.history_tree.delete(item)
        for row in self.storage.list_slow():
            source = "Đang chạy" if row["event_name"] == "running_request" else "Đã hoàn tất"
            self.history_tree.insert("", "end", values=(
                self._local(row["occurred_utc"]), row["database_name"], row["data_scope"], row["pattern"],
                f'{row["duration_ms"]:.0f}', row["threshold_ms"], source,
            ))

    def refresh_overview(self):
        try:
            config = self.save_settings(quiet=True)
            tz = ZoneInfo(config.timezone)
            start = datetime.strptime(self.from_var.get(), "%Y-%m-%d %H:%M").replace(tzinfo=tz).astimezone(timezone.utc)
            end = datetime.strptime(self.to_var.get(), "%Y-%m-%d %H:%M").replace(tzinfo=tz).astimezone(timezone.utc)
            if end <= start: raise ValueError("Thời điểm Đến phải sau thời điểm Từ")
            password = self.password_var.get()
            self.overview_status_var.set("Đang đọc Query Store…")
            def work():
                try: self.messages.put(("overview", QueryStoreReader(config, password).read(start, end)))
                except Exception as exc: self.messages.put(("overview_error", f"Không đọc được Query Store: {exc}"))
            threading.Thread(target=work, daemon=True).start()
        except Exception as exc:
            self.overview_status_var.set(str(exc))

    def _show_overview(self, rows):
        for item in self.overview_tree.get_children(): self.overview_tree.delete(item)
        for row in rows:
            self.overview_tree.insert("", "end", values=(
                row["query_id"], row["pattern"], row["execution_count"],
                f'{row["avg_duration_ms"]:.3f}', f'{row["max_duration_ms"]:.3f}',
                self._local(row["last_execution_utc"]),
            ))
        self.overview_status_var.set(f"Đã tải {len(rows)} mẫu từ Query Store. Số liệu là dữ liệu tổng hợp của nguồn.")


def main():
    if os.name == "nt":
        import ctypes
        mutex = ctypes.windll.kernel32.CreateMutexW(None, False, "Local\\SqlSlowMonitor-MVP")
        if ctypes.windll.kernel32.GetLastError() == 183:
            ctypes.windll.user32.MessageBoxW(None, "SQL Slow Monitor đã chạy.", "SQL Slow Monitor", 0x40)
            return
    root = tk.Tk(); App(root); root.mainloop()
