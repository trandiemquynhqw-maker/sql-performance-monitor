import csv
import os
import queue
import re
import threading
import tkinter as tk
from datetime import datetime, time, timedelta, timezone
from tkinter import filedialog, messagebox, ttk
from zoneinfo import ZoneInfo

from .applog import get_logger, setup_logging
from .config import AppConfig, ConfigStore
from .monitor import Monitor
from .report import build_pdf_report
from .sources import (
    QueryStoreCorrelator,
    QueryStoreReader,
    RunningRequestSource,
    ServerTraceSource,
    SqlServerXelSource,
    explain_physical_op,
)
from .sqlserver import check_connection
from .storage import Storage


RUNNING_LABEL = "Truy vấn đang chạy"
XEL_LABEL = "Đã hoàn tất (.xel có sẵn)"
TRACE_LABEL = "Server Trace tự tạo (ALTER TRACE)"


class App:
    def __init__(self, root, config_store=None, storage=None):
        self.root = root
        self.config_store = config_store or ConfigStore.default()
        self.storage = storage or Storage(self.config_store.path.parent / "history.db")
        self.log = setup_logging(self.config_store.path.parent)
        self.messages = queue.Queue()
        self.tray = None
        self.exiting = False
        self.monitor = Monitor(
            self.config_store, self.storage, self._source,
            lambda event: self.messages.put(("alert", event)),
            lambda state, detail: self.messages.put(("state", state, detail)),
            lambda event: self.messages.put(("activity", event)),
        )
        self._build()
        self._load_form()
        self.root.protocol("WM_DELETE_WINDOW", self.hide)
        self.root.after(250, self._drain)
        self._setup_tray()

    def _source(self, config):
        password = self.password_var.get()
        if config.mode == "sqlserver":
            return ServerTraceSource(config, password)
        if config.mode == "xel":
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
        self.live = ttk.Frame(tabs, padding=14)
        self.overview = ttk.Frame(tabs, padding=14)
        self.rootcause_report = ttk.Frame(tabs, padding=14)
        self.daily_report = ttk.Frame(tabs, padding=14)
        tabs.add(self.dashboard, text="Theo dõi")
        tabs.add(self.settings, text="Kết nối & Cài đặt")
        tabs.add(self.history, text="Cảnh báo đã phát")
        tabs.add(self.live, text="Hoạt động Real-time")
        tabs.add(self.overview, text="Tổng quan Query Store")
        tabs.add(self.rootcause_report, text="Báo cáo nguyên nhân chậm")
        tabs.add(self.daily_report, text="Báo cáo theo ngày")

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
        self.mode_description_var = tk.StringVar(value="")
        ttk.Label(self.dashboard, textvariable=self.mode_description_var, wraplength=1000).pack(anchor="w", pady=28)

        self.fields = {}
        self.mode_var = tk.StringVar(value=RUNNING_LABEL)
        self.auth_var = tk.StringVar(value="Windows Authentication")
        row = 0
        ttk.Label(self.settings, text="Nguồn theo dõi").grid(row=row, column=0, sticky="w", padx=(0, 12), pady=5)
        ttk.Combobox(self.settings, textvariable=self.mode_var, values=[RUNNING_LABEL, XEL_LABEL, TRACE_LABEL], state="readonly", width=45).grid(row=row, column=1, sticky="w", pady=5)
        row += 1
        specs = [
            ("server", "SQL Server instance", False),
            ("database", "Database cần theo dõi", False),
            ("poll_seconds", "Chu kỳ đọc (giây)", False),
            ("threshold_ms", "Ngưỡng cảnh báo (ms)", False),
            ("exclude_patterns", "Mẫu kỹ thuật cần loại (phân cách dấu phẩy)", False),
            ("timezone", "Múi giờ hiển thị", False),
            ("xel_path", "Đường dẫn .xel có sẵn / đường dẫn trace trên server (2 chế độ dưới)", False),
            ("source_min_duration_ms", "Ngưỡng thu thập XE/Trace (ms, nếu biết)", False),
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

        history_cols = ("time", "database", "category", "scope", "pattern", "elapsed", "threshold", "source", "reads", "writes")
        history_headers = [
            ("time", "Lúc phát hiện", 165), ("database", "Database", 110),
            ("category", "Loại", 100), ("scope", "Cấp dữ liệu", 150), ("pattern", "Mẫu SQL / procedure", 390),
            ("elapsed", "Thời gian (ms)", 105), ("threshold", "Ngưỡng (ms)", 95),
            ("source", "Nguồn", 110), ("reads", "Reads", 90), ("writes", "Writes", 90),
        ]
        history_table = ttk.Frame(self.history)
        history_table.pack(fill="both", expand=True)
        self.history_tree = ttk.Treeview(history_table, columns=history_cols, show="headings")
        self._history_sort_state = {}
        for key, title, width in history_headers:
            self.history_tree.heading(key, text=title, command=lambda c=key: self._sort_tree(self.history_tree, c, self._history_sort_state))
            self.history_tree.column(key, width=width, anchor="w" if key == "pattern" else "center")
        history_xscroll = ttk.Scrollbar(history_table, orient="horizontal", command=self.history_tree.xview)
        self.history_tree.configure(xscrollcommand=history_xscroll.set)
        self.history_tree.grid(row=0, column=0, sticky="nsew")
        history_xscroll.grid(row=1, column=0, sticky="ew")
        history_table.rowconfigure(0, weight=1)
        history_table.columnconfigure(0, weight=1)
        self._history_row_map = {}
        history_buttons = ttk.Frame(self.history)
        history_buttons.pack(anchor="w", pady=8)
        ttk.Button(history_buttons, text="Làm mới", command=self.refresh_history).pack(side="left")
        ttk.Button(
            history_buttons, text="Xem nguyên nhân chậm", command=self._view_root_cause
        ).pack(side="left", padx=(8, 0))
        ttk.Label(
            self.history, foreground="#555", wraplength=1000,
            text=("Chọn 1 dòng rồi bấm \"Xem nguyên nhân chậm\" để so khớp gần đúng với Query Store (plan + "
                  "gợi ý thiếu index + wait stats) trong cửa sổ ±30 phút quanh lúc phát hiện. Đây là so khớp "
                  "gần đúng theo dạng câu lệnh, không phải dữ liệu riêng cho đúng lần chạy có tham số này."),
        ).pack(anchor="w")

        self.live_paused_var = tk.BooleanVar(value=False)
        live_top = ttk.Frame(self.live)
        live_top.pack(fill="x", pady=(0, 8))
        self.live_count_var = tk.StringVar(value="Đang chờ sự kiện… (0 dòng)")
        ttk.Label(live_top, textvariable=self.live_count_var).pack(side="left")
        ttk.Checkbutton(live_top, text="Tạm dừng cập nhật", variable=self.live_paused_var).pack(side="left", padx=(16, 0))
        ttk.Button(live_top, text="Xoá", command=self._clear_live_feed).pack(side="left", padx=(16, 0))
        live_cols = ("time", "database", "category", "scope", "pattern", "elapsed", "threshold", "source", "reads", "writes")
        self.live_tree = ttk.Treeview(self.live, columns=live_cols, show="headings")
        self._live_sort_state = {}
        for key, title, width in history_headers:
            self.live_tree.heading(key, text=title, command=lambda c=key: self._sort_tree(self.live_tree, c, self._live_sort_state))
            self.live_tree.column(key, width=width, anchor="w" if key == "pattern" else "center")
        self.live_tree.tag_configure("slow", background="#ffe1e1")
        self.live_tree.pack(fill="both", expand=True)
        self._live_row_count = 0
        ttk.Label(
            self.live, foreground="#555", wraplength=1000,
            text=("Hiển thị mọi sự kiện tool ghi nhận được (ở mode Request đang chạy: chỉ các lần vượt ngưỡng; ở "
                  "mode SQL Trace: mọi RPC/Batch đã hoàn tất, kể cả câu nhanh nếu Ngưỡng thu thập Trace đặt thấp), "
                  "tự cập nhật ngay khi có sự kiện mới — không bắt thêm, không tăng tải server. Dòng tô đỏ là dòng "
                  "đã vượt ngưỡng cảnh báo. Tick \"Tạm dừng cập nhật\" để giữ nguyên màn hình khi cần đọc kỹ 1 dòng."),
        ).pack(anchor="w", pady=(8, 0))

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
        self.slow_only_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            filters, text="Chỉ hiện mẫu chậm (Lâu nhất ≥ ngưỡng)", variable=self.slow_only_var,
            command=lambda: self._show_overview(self._last_overview_rows),
        ).pack(side="left", padx=(16, 6))
        self.overview_threshold_var = tk.StringVar(value="1000")
        self.overview_threshold_var.trace_add("write", lambda *_: self._show_overview(self._last_overview_rows))
        ttk.Entry(filters, textvariable=self.overview_threshold_var, width=8).pack(side="left")
        ttk.Label(filters, text="ms").pack(side="left", padx=(4, 0))
        ttk.Button(filters, text="Xuất PDF", command=self.export_overview_pdf).pack(side="left", padx=(16, 0))
        self._last_overview_rows = []
        self._overview_row_map = {}
        self.overview_status_var = tk.StringVar(value="Query Store chưa được tải.")
        ttk.Label(self.overview, textvariable=self.overview_status_var, wraplength=1000).pack(anchor="w", pady=(0, 8))

        footer = ttk.Frame(self.overview)
        ttk.Label(
            footer,
            text=("Số lượt/TB/Lâu nhất lấy trực tiếp từ Query Store và có thể bao gồm toàn bộ interval giao với khoảng chọn. "
                  "Không hiển thị số lượt vượt ngưỡng vì Query Store cung cấp số liệu tổng hợp, không phải từng lượt. "
                  "Bấm tiêu đề cột để sắp xếp."),
            wraplength=1000, foreground="#555",
        ).pack(anchor="w")
        ttk.Label(
            footer, text="Chọn một dòng để xem câu lệnh. Bôi đen và nhấn Ctrl+C để sao chép.",
            foreground="#555",
        ).pack(anchor="w")
        footer.pack(side="bottom", fill="x", pady=(8, 0))

        detail_frame = ttk.Frame(self.overview)
        ttk.Label(detail_frame, text="Chi tiết câu lệnh:").pack(anchor="w")
        detail_inner = ttk.Frame(detail_frame)
        detail_inner.pack(fill="both", expand=True)
        self.detail_text = tk.Text(
            detail_inner, height=9, wrap="none", font=("Consolas", 10),
            undo=False, exportselection=True,
        )
        detail_vsb = ttk.Scrollbar(detail_inner, orient="vertical", command=self.detail_text.yview)
        detail_hsb = ttk.Scrollbar(detail_inner, orient="horizontal", command=self.detail_text.xview)
        self.detail_text.configure(yscrollcommand=detail_vsb.set, xscrollcommand=detail_hsb.set)
        self.detail_text.grid(row=0, column=0, sticky="nsew")
        detail_vsb.grid(row=0, column=1, sticky="ns")
        detail_hsb.grid(row=1, column=0, sticky="ew")
        detail_inner.rowconfigure(0, weight=1)
        detail_inner.columnconfigure(0, weight=1)
        self.detail_text.bind("<Key>", self._guard_detail_text_readonly)
        self._set_detail_text("Chưa chọn dòng nào.")
        detail_frame.pack(side="bottom", fill="x", pady=(8, 0))

        tree_frame = ttk.Frame(self.overview)
        tree_frame.pack(fill="both", expand=True)
        overview_cols = ("id", "pattern", "count", "avg", "max", "last")
        self.overview_tree = ttk.Treeview(tree_frame, columns=overview_cols, show="headings", selectmode="extended")
        overview_headers = [
            ("id", "Query ID", 70, "center", False),
            ("pattern", "Mẫu SQL / procedure (xem trước)", 520, "w", True),
            ("count", "Số lượt chạy", 95, "center", False),
            ("avg", "TB thực thi (ms)", 110, "center", False),
            ("max", "Lâu nhất (ms)", 100, "center", False),
            ("last", "Lần chạy cuối", 150, "center", False),
        ]
        self._overview_sort_state = {}
        for key, title, width, anchor, stretch in overview_headers:
            self.overview_tree.heading(key, text=title, command=lambda c=key: self._sort_overview_tree(c))
            self.overview_tree.column(key, width=width, minwidth=60, anchor=anchor, stretch=stretch)
        vsb = ttk.Scrollbar(tree_frame, orient="vertical", command=self.overview_tree.yview)
        hsb = ttk.Scrollbar(tree_frame, orient="horizontal", command=self.overview_tree.xview)
        self.overview_tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        self.overview_tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        hsb.grid(row=1, column=0, sticky="ew")
        tree_frame.rowconfigure(0, weight=1)
        tree_frame.columnconfigure(0, weight=1)
        self.overview_tree.bind("<<TreeviewSelect>>", self._on_overview_select)

        rc_top = ttk.Frame(self.rootcause_report)
        rc_top.pack(fill="x", pady=(0, 8))
        ttk.Button(rc_top, text="Làm mới", command=self.refresh_root_cause_reports).pack(side="left")
        ttk.Button(rc_top, text="Xuất CSV", command=self.export_root_cause_csv).pack(side="left", padx=(8, 0))
        ttk.Label(
            self.rootcause_report, foreground="#555", wraplength=1000,
            text=("Báo cáo được lưu thủ công: mở \"Cảnh báo đã phát\" → chọn 1 dòng → \"Xem nguyên nhân chậm\" → "
                  "chọn 1 mẫu khớp trong Query Store → bấm \"Lưu vào báo cáo\". Mỗi dòng ở đây giữ ngưỡng đã đặt, "
                  "thời gian chạy thực tế đo được, và gợi ý CREATE INDEX lấy nguyên văn từ execution plan của SQL "
                  "Server tại thời điểm lưu (không phải suy diễn lại sau này)."),
        ).pack(anchor="w", pady=(0, 8))
        rc_tree_frame = ttk.Frame(self.rootcause_report)
        rc_tree_frame.pack(fill="both", expand=True)
        rc_cols = ("time", "database", "pattern", "object", "threshold", "duration", "reads", "writes", "similarity", "missing_count")
        rc_headers = [
            ("time", "Lúc phát hiện", 160), ("database", "Database", 100), ("pattern", "Mẫu SQL / procedure", 320),
            ("object", "Procedure", 150), ("threshold", "Ngưỡng (ms)", 95), ("duration", "Thời gian thực tế (ms)", 130),
            ("reads", "Reads", 80), ("writes", "Writes", 80), ("similarity", "Độ khớp QS", 90),
            ("missing_count", "Số gợi ý index", 100),
        ]
        self.rootcause_tree = ttk.Treeview(rc_tree_frame, columns=rc_cols, show="headings")
        self._rootcause_sort_state = {}
        for key, title, width in rc_headers:
            self.rootcause_tree.heading(key, text=title, command=lambda c=key: self._sort_tree(self.rootcause_tree, c, self._rootcause_sort_state))
            self.rootcause_tree.column(key, width=width, anchor="w" if key == "pattern" else "center")
        rc_vsb = ttk.Scrollbar(rc_tree_frame, orient="vertical", command=self.rootcause_tree.yview)
        rc_hsb = ttk.Scrollbar(rc_tree_frame, orient="horizontal", command=self.rootcause_tree.xview)
        self.rootcause_tree.configure(yscrollcommand=rc_vsb.set, xscrollcommand=rc_hsb.set)
        self.rootcause_tree.grid(row=0, column=0, sticky="nsew")
        rc_vsb.grid(row=0, column=1, sticky="ns")
        rc_hsb.grid(row=1, column=0, sticky="ew")
        rc_tree_frame.rowconfigure(0, weight=1)
        rc_tree_frame.columnconfigure(0, weight=1)
        self._rootcause_row_map = {}
        self.rootcause_tree.bind("<<TreeviewSelect>>", self._on_root_cause_report_select)

        rc_detail_frame = ttk.Frame(self.rootcause_report)
        rc_detail_frame.pack(fill="both", pady=(8, 0))
        ttk.Label(rc_detail_frame, text="Chi tiết đã lưu (gồm câu CREATE INDEX nguyên văn):").pack(anchor="w")
        self.rootcause_detail_text = tk.Text(rc_detail_frame, height=10, wrap="word", font=("Consolas", 10), undo=False)
        self.rootcause_detail_text.pack(fill="both", expand=True)
        self.rootcause_detail_text.configure(state="disabled")

        now = datetime.now()
        self.daily_from_var = tk.StringVar(value=now.replace(day=1, hour=0, minute=0).strftime("%Y-%m-%d %H:%M"))
        self.daily_to_var = tk.StringVar(value=now.strftime("%Y-%m-%d %H:%M"))
        daily_filters = ttk.Frame(self.daily_report)
        daily_filters.pack(fill="x", pady=(0, 8))
        ttk.Label(daily_filters, text="Từ").pack(side="left")
        ttk.Entry(daily_filters, textvariable=self.daily_from_var, width=18).pack(side="left", padx=6)
        ttk.Label(daily_filters, text="Đến").pack(side="left")
        ttk.Entry(daily_filters, textvariable=self.daily_to_var, width=18).pack(side="left", padx=6)
        ttk.Button(daily_filters, text="Tải báo cáo", command=self.refresh_daily_report).pack(side="left", padx=8)
        ttk.Button(daily_filters, text="Xuất CSV", command=self.export_daily_report_csv).pack(side="left", padx=(8, 0))
        self.daily_report_status_var = tk.StringVar(value="Chưa tải báo cáo.")
        ttk.Label(self.daily_report, textvariable=self.daily_report_status_var, wraplength=1000).pack(anchor="w", pady=(0, 8))
        ttk.Label(
            self.daily_report, foreground="#555", wraplength=1000,
            text=("Tổng hợp tự động mỗi ngày từ các lần vượt ngưỡng đã ghi nhận — không cần bấm lưu thủ công. "
                  "Gợi ý CREATE INDEX (nếu có) được tool tự chạy so khớp Query Store và lưu lại ngay khi cảnh báo "
                  "xảy ra (xem tab \"Báo cáo nguyên nhân chậm\" để biết nguồn), rồi gộp theo ngày/database/mẫu ở đây, "
                  "giống cách SSMS nhóm Query Store theo từng interval thời gian."),
        ).pack(anchor="w", pady=(0, 8))
        self._daily_report_groups = []
        self._daily_row_map = {}

        daily_tree_frame = ttk.Frame(self.daily_report)
        daily_tree_frame.pack(fill="both", expand=True)
        daily_cols = ("day", "database", "pattern", "slow_count", "avg", "max", "min_threshold", "max_threshold", "missing_count")
        daily_headers = [
            ("day", "Ngày", 95), ("database", "Database", 100), ("pattern", "Mẫu SQL / procedure", 320),
            ("slow_count", "Số lần vượt ngưỡng", 130), ("avg", "TB (ms)", 90), ("max", "Lâu nhất (ms)", 100),
            ("min_threshold", "Ngưỡng min (ms)", 110), ("max_threshold", "Ngưỡng max (ms)", 110),
            ("missing_count", "Số gợi ý index", 100),
        ]
        self.daily_tree = ttk.Treeview(daily_tree_frame, columns=daily_cols, show="headings")
        self._daily_sort_state = {}
        for key, title, width in daily_headers:
            self.daily_tree.heading(key, text=title, command=lambda c=key: self._sort_tree(self.daily_tree, c, self._daily_sort_state))
            self.daily_tree.column(key, width=width, anchor="w" if key == "pattern" else "center")
        daily_vsb = ttk.Scrollbar(daily_tree_frame, orient="vertical", command=self.daily_tree.yview)
        daily_hsb = ttk.Scrollbar(daily_tree_frame, orient="horizontal", command=self.daily_tree.xview)
        self.daily_tree.configure(yscrollcommand=daily_vsb.set, xscrollcommand=daily_hsb.set)
        self.daily_tree.grid(row=0, column=0, sticky="nsew")
        daily_vsb.grid(row=0, column=1, sticky="ns")
        daily_hsb.grid(row=1, column=0, sticky="ew")
        daily_tree_frame.rowconfigure(0, weight=1)
        daily_tree_frame.columnconfigure(0, weight=1)
        self.daily_tree.bind("<<TreeviewSelect>>", self._on_daily_report_select)

        daily_detail_frame = ttk.Frame(self.daily_report)
        daily_detail_frame.pack(fill="both", pady=(8, 0))
        ttk.Label(daily_detail_frame, text="Gợi ý CREATE INDEX đã ghi nhận cho dòng đã chọn (nguyên văn):").pack(anchor="w")
        self.daily_detail_text = tk.Text(daily_detail_frame, height=8, wrap="word", font=("Consolas", 10), undo=False)
        self.daily_detail_text.pack(fill="both", expand=True)
        self.daily_detail_text.configure(state="disabled")

    def _form_config(self):
        mode = {XEL_LABEL: "xel", TRACE_LABEL: "sqlserver"}.get(self.mode_var.get(), "running")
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

    @staticmethod
    def _mode_description(mode):
        if mode == "xel":
            return ("Chế độ Đã hoàn tất đọc lại file Extended Events (.xel) có sẵn do DBA/test tạo ra. "
                     "Tool chỉ đọc, không tạo/sửa/start/stop session nào.")
        if mode == "sqlserver":
            return ("Chế độ Server Trace tự tạo dùng ALTER TRACE để tạo 1 trace trên server (khác mọi chế độ khác, "
                     "đây là chế độ duy nhất chủ động tạo object trên SQL Server). Trace tự dừng và xoá khi bấm "
                     "Dừng theo dõi hoặc thoát ứng dụng bình thường; nếu tool bị tắt đột ngột, trace có thể còn sót lại "
                     "trên server và cần dọn tay bằng sp_trace_setstatus.")
        return ("Chế độ Truy vấn đang chạy đọc sys.dm_exec_requests theo chu kỳ. "
                "Một request chạy xong giữa hai lần đọc có thể bị bỏ sót. “Đã chạy X ms lúc phát hiện” "
                "là thời gian của request tại lần đọc, không phải duration riêng của câu lệnh trong cả batch.")

    def _load_form(self):
        config = self.config_store.get()
        self.mode_var.set({"xel": XEL_LABEL, "sqlserver": TRACE_LABEL}.get(config.mode, RUNNING_LABEL))
        self.auth_var.set("Windows Authentication" if config.use_windows_auth else "SQL Server Authentication")
        self.username_var.set(config.sql_username)
        self.overview_threshold_var.set(str(config.threshold_ms))
        for name, var in self.fields.items():
            value = getattr(config, name)
            if isinstance(value, list): value = ", ".join(value)
            var.set("" if value is None else str(value))
        self.threshold_var.set(f"Ngưỡng đang áp dụng: {config.threshold_ms} ms")
        self.mode_description_var.set(self._mode_description(config.mode))

    def save_settings(self, quiet=False):
        try:
            old = self.config_store.get()
            config = self._form_config()
            self.config_store.save(config)
            self.threshold_var.set(f"Ngưỡng đang áp dụng: {config.threshold_ms} ms")
            self.mode_description_var.set(self._mode_description(config.mode))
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
            self.log.info("Người dùng bấm Bắt đầu theo dõi (mode=%s)", self.config_store.get().mode)
        except Exception as exc:
            self.log.exception("Không thể bắt đầu theo dõi")
            messagebox.showerror("Không thể bắt đầu", str(exc))

    def stop(self):
        self.monitor.stop()
        self.log.info("Người dùng bấm Dừng theo dõi")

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
                    if msg[1] == Monitor.DISCONNECTED and msg[2]:
                        self.log.error("Monitor mất kết nối: %s", msg[2])
                    else:
                        self.log.info("Monitor trạng thái: %s %s", msg[1], msg[2])
                    if self.monitor.last_success_utc:
                        self.last_var.set("Lần đọc thành công gần nhất: " + self._local(self.monitor.last_success_utc))
                elif msg[0] == "alert":
                    event = msg[1]
                    running = event.event_name == "running_request"
                    timing = (f"Đã chạy {float(event.duration_ms):.0f} ms lúc phát hiện"
                              if running else f"Hoàn tất trong {float(event.duration_ms):.3f} ms")
                    text = (f"{self._local(event.occurred_utc)} — {event.database}\n{event.pattern}\n"
                            f"{timing} (ngưỡng {event.threshold_ms} ms)")
                    self.log.warning(
                        "CẢNH BÁO CHẬM [%s] db=%s category=%s %s reads=%s writes=%s pattern=%s",
                        event.data_scope, event.database, event.category, timing, event.reads,
                        event.writes, event.pattern,
                    )
                    if self.tray:
                        try: self.tray.notify(text, "Request đang chạy chậm" if running else "Truy vấn đã hoàn tất chậm")
                        except Exception: pass
                    self.refresh_history()
                    self._auto_save_root_cause(event)
                elif msg[0] == "root_cause_saved":
                    self.refresh_root_cause_reports()
                elif msg[0] == "activity":
                    event = msg[1]
                    self.log.info(
                        "activity db=%s category=%s duration_ms=%.0f reads=%s writes=%s slow=%s pattern=%s",
                        event.database, event.category, float(event.duration_ms), event.reads,
                        event.writes, event.is_slow, event.pattern,
                    )
                    self._append_live_event(event)
                elif msg[0] == "connection_check":
                    result = msg[1]
                    self.connection_result_var.set(
                        f"Kết nối: {result.connection_message}\n"
                        f"Theo dõi request: {result.requests_message}\n"
                        f"Query Store: {result.query_store_message}"
                    )
                elif msg[0] == "overview":
                    self._last_overview_rows = msg[1]
                    self._show_overview(self._last_overview_rows)
                elif msg[0] == "overview_error":
                    self.log.error("Lỗi tải Tổng quan Query Store: %s", msg[1])
                    self.overview_status_var.set(msg[1])
                elif msg[0] == "root_cause":
                    self._fill_root_cause_dialog(msg[1], msg[2])
                elif msg[0] == "root_cause_error":
                    self.log.error("Lỗi 'Xem nguyên nhân chậm': %s", msg[2])
                    self._fail_root_cause_dialog(msg[1], msg[2])
        except queue.Empty: pass
        if not self.exiting: self.root.after(250, self._drain)

    def _local(self, value):
        if not value: return ""
        dt = value if isinstance(value, datetime) else datetime.fromisoformat(value)
        if dt.tzinfo is None: dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(ZoneInfo(self.config_store.get().timezone)).strftime("%Y-%m-%d %H:%M:%S %Z")

    def refresh_history(self):
        for item in self.history_tree.get_children(): self.history_tree.delete(item)
        self._history_row_map = {}
        for row in self.storage.list_slow():
            source = "Đang chạy" if row["event_name"] == "running_request" else "Đã hoàn tất"
            item_id = self.history_tree.insert("", "end", values=(
                self._local(row["occurred_utc"]), row["database_name"], row["category"], row["data_scope"], row["pattern"],
                f'{row["duration_ms"]:.0f}', row["threshold_ms"], source, row["reads"], row["writes"],
            ))
            occurred = datetime.fromisoformat(row["occurred_utc"])
            if occurred.tzinfo is None:
                occurred = occurred.replace(tzinfo=timezone.utc)
            object_match = re.match(r"^PROC\s+([^\s:]+):?", row["pattern"])
            self._history_row_map[item_id] = {
                "source_event_id": row["source_event_id"],
                "occurred_utc": occurred, "database_name": row["database_name"], "pattern": row["pattern"],
                "object_name": object_match.group(1) if object_match else "", "duration_ms": row["duration_ms"],
                "threshold_ms": row["threshold_ms"],
                "reads": row["reads"], "writes": row["writes"], "rows_returned": row["rows_returned"],
            }

    def _append_live_event(self, event):
        if self.live_paused_var.get():
            return
        running = event.event_name == "running_request"
        source = "Đang chạy" if running else "Đã hoàn tất"
        tags = ("slow",) if event.is_slow else ()
        self.live_tree.insert("", 0, values=(
            self._local(event.occurred_utc), event.database, event.category, event.data_scope, event.pattern,
            f"{float(event.duration_ms):.0f}", event.threshold_ms, source, event.reads, event.writes,
        ), tags=tags)
        self._live_row_count += 1
        max_rows = 2000
        children = self.live_tree.get_children()
        if len(children) > max_rows:
            for item in children[max_rows:]:
                self.live_tree.delete(item)
        self.live_count_var.set(f"Đã ghi nhận {self._live_row_count} sự kiện trong phiên này ({len(self.live_tree.get_children())} dòng đang hiện).")

    def _clear_live_feed(self):
        for item in self.live_tree.get_children(): self.live_tree.delete(item)
        self._live_row_count = 0
        self.live_count_var.set("Đang chờ sự kiện… (0 dòng)")

    def _view_root_cause(self):
        selection = self.history_tree.selection()
        if not selection:
            messagebox.showinfo("Xem nguyên nhân chậm", "Chọn một dòng trong bảng trước.")
            return
        row = self._history_row_map.get(selection[0])
        if not row:
            return
        try:
            config = self.save_settings(quiet=True)
        except Exception as exc:
            messagebox.showerror("Xem nguyên nhân chậm", str(exc))
            return
        password = self.password_var.get()
        dialog = self._open_root_cause_dialog(row)

        def work():
            try:
                result = QueryStoreCorrelator(config, password).correlate(
                    row["pattern"], row["object_name"], row["occurred_utc"],
                    actual={"duration_ms": float(row["duration_ms"]), "reads": row["reads"], "writes": row["writes"],
                            "rows_returned": row["rows_returned"]},
                )
                self.messages.put(("root_cause", dialog, result))
            except Exception as exc:
                self.messages.put(("root_cause_error", dialog, str(exc)))

        threading.Thread(target=work, daemon=True).start()

    def _open_root_cause_dialog(self, row):
        win = tk.Toplevel(self.root)
        win.title("Xem nguyên nhân chậm")
        win.geometry("860x560")
        ttk.Label(
            win, wraplength=820,
            text=(f"Database: {row['database_name']}    Lúc phát hiện: {self._local(row['occurred_utc'])}    "
                  f"Thời gian: {row['duration_ms']:.0f} ms    Reads: {row['reads']}    Writes: {row['writes']} "
                  "(số liệu thực tế, đo trực tiếp từ SQL Trace cho đúng lần chạy này)"),
        ).pack(anchor="w", padx=10, pady=(10, 4))
        status_var = tk.StringVar(value="Đang tìm trong Query Store…")
        ttk.Label(win, textvariable=status_var, foreground="#555", wraplength=820).pack(anchor="w", padx=10)
        cols = ("query_id", "similarity", "object", "count", "max_ms")
        cand_tree = ttk.Treeview(win, columns=cols, show="headings", height=6)
        headers = [
            ("query_id", "Query ID", 80), ("similarity", "Độ khớp", 80), ("object", "Procedure", 240),
            ("count", "Số lượt (trong cửa sổ)", 160), ("max_ms", "Lâu nhất (ms)", 110),
        ]
        for key, title, width in headers:
            cand_tree.heading(key, text=title)
            cand_tree.column(key, width=width, anchor="center")
        cand_tree.pack(fill="x", padx=10, pady=(6, 6))
        detail = tk.Text(win, wrap="word", height=16, font=("Consolas", 10))
        detail.pack(fill="both", expand=True, padx=10, pady=(0, 6))
        detail.configure(state="disabled")
        save_row = ttk.Frame(win)
        save_row.pack(fill="x", padx=10, pady=(0, 10))
        save_status_var = tk.StringVar(value="")
        ttk.Button(
            save_row, text="Lưu vào báo cáo",
            command=lambda: self._save_root_cause_report(win, save_status_var),
        ).pack(side="left")
        ttk.Label(save_row, textvariable=save_status_var, foreground="#1769aa").pack(side="left", padx=(10, 0))
        win._status_var = status_var
        win._cand_tree = cand_tree
        win._detail = detail
        win._candidates = []
        win._actual = {}
        win._alert_row = row
        win._selected_candidate = None

        def on_select(_event=None):
            selected = cand_tree.selection()
            if not selected:
                return
            idx = cand_tree.index(selected[0])
            win._selected_candidate = win._candidates[idx]
            self._render_root_cause_detail(win, win._selected_candidate)

        cand_tree.bind("<<TreeviewSelect>>", on_select)
        return win

    def _fill_root_cause_dialog(self, dialog, result):
        try:
            dialog.winfo_exists()
        except tk.TclError:
            return
        if not dialog.winfo_exists():
            return
        if result["status"] in ("unavailable", "no_match"):
            dialog._status_var.set(result["message"])
            return
        candidates = result["candidates"]
        dialog._candidates = candidates
        dialog._actual = result.get("actual") or {}
        plural = "mẫu khả dĩ" if len(candidates) > 1 else "mẫu khớp"
        dialog._status_var.set(
            f"Tìm thấy {len(candidates)} {plural} trong Query Store (so khớp gần đúng, cửa sổ ±30 phút). "
            "Chọn một dòng để xem chi tiết."
        )
        for c in candidates:
            dialog._cand_tree.insert("", "end", values=(
                c["query_id"], f"{c['similarity'] * 100:.0f}%", c["object_name"] or "(ad-hoc)",
                c["execution_count"], f"{c['max_duration_ms']:.0f}",
            ))
        children = dialog._cand_tree.get_children()
        if children:
            dialog._cand_tree.selection_set(children[0])
            self._render_root_cause_detail(dialog, candidates[0])

    def _fail_root_cause_dialog(self, dialog, message):
        try:
            if dialog.winfo_exists():
                dialog._status_var.set(f"Lỗi: {message}")
        except tk.TclError:
            pass

    @staticmethod
    def _summarize_root_cause(candidate, actual=None):
        actual = actual or {}
        breakdown = candidate.get("cost_breakdown") or []
        waits = candidate["waits"]
        total_wait = sum(ms for _, ms in waits) or 0
        top_wait, top_wait_ms = (waits[0] if waits else (None, 0))
        top_wait_pct = (top_wait_ms / total_wait * 100) if total_wait else 0

        if not breakdown:
            # No plan XML / cost data at all — fall back to wait stats alone.
            if top_wait:
                return (
                    f"Không đọc được chi phí từng bước trong execution plan, nhưng thời gian chờ thực tế cho "
                    f"thấy phần lớn ({top_wait_pct:.0f}%) là chờ \"{top_wait}\" — nguyên nhân nhiều khả năng nằm "
                    "ở đây hơn là ở cách viết câu lệnh."
                )
            return (
                "Không đủ dữ liệu (không đọc được plan, không có wait stats) để kết luận rõ nguyên nhân — thử "
                "lại khi Query Store đã tích luỹ thêm dữ liệu cho câu lệnh này."
            )

        top = breakdown[0]
        op = top["physical_op"] or "(?)"
        pct = top["cost_percent"]
        rows = top["estimate_rows"]
        table = top["table"]
        root_rows = candidate.get("root_estimate_rows")
        is_system = table.split(".")[0].lower() == "sys" if table else False

        lede = (
            f"Theo chi phí ước tính của optimizer SQL Server, phần tốn nhất trong plan là \"{op}\""
            + (f" trên {table}" if table else "") + f", chiếm {pct:.0f}% tổng chi phí của cả câu lệnh — tức "
            f"{explain_physical_op(op)}."
        )

        extra = ""
        is_scan_or_lookup = any(k in op.lower() for k in ("scan", "lookup"))
        actual_rows = actual.get("rows_returned")
        if is_scan_or_lookup and rows:
            if actual_rows is not None and actual_rows > 0:
                ratio = rows / actual_rows
                if ratio >= 1.5:
                    extra = f" Quét {rows:,.0f} dòng, lấy thực tế {actual_rows:,.0f} dòng (chênh lệch {ratio:,.1f} lần) — đọc dư thừa."
                else:
                    extra = f" Quét {rows:,.0f} dòng, lấy thực tế {actual_rows:,.0f} dòng — không phải đọc dư thừa."
            else:
                extra = (
                    f" Quét ước tính {rows:,.0f} dòng. Chưa có số dòng thực tế đã lấy cho lần chạy này (dòng dữ "
                    "liệu cũ, ghi trước khi tool bật đo số dòng thực tế) nên chưa thể kết luận có đọc dư thừa hay "
                    "không — hãy chạy lại và xem một cảnh báo mới để có kết luận chính xác."
                )
        if is_system:
            extra += (
                " Đây là bảng hệ thống của SQL Server (metadata/schema) — không thể tạo index; nếu app gọi câu "
                "này lặp lại nhiều lần (ví dụ ORM đọc lại cấu trúc bảng mỗi request), nên cân nhắc cache kết quả "
                "ở phía ứng dụng."
            )
        elif is_scan_or_lookup and candidate["missing_indexes"]:
            extra += " SQL Server có gợi ý tạo index liên quan (xem chi tiết bên dưới) — có thể giúp giảm chi phí này."

        wait_note = ""
        if top_wait:
            wait_note = f" Thời gian chờ thực tế cũng cho thấy phần lớn ({top_wait_pct:.0f}%) là chờ \"{top_wait}\"."

        confidence_note = ""
        actual_reads = actual.get("reads")
        qs_avg_reads = candidate.get("qs_avg_reads")
        if actual_reads is not None and qs_avg_reads:
            ratio = actual_reads / qs_avg_reads if qs_avg_reads > 0 else None
            if ratio is not None:
                if 0.3 <= ratio <= 3:
                    confidence_note = (
                        f" Đối chiếu với số liệu thực tế: lần chạy này đọc {actual_reads:,} trang dữ liệu (Reads), "
                        f"khá khớp với trung bình {qs_avg_reads:,.0f} trang mà Query Store đo được cho plan này — "
                        "củng cố rằng đây đúng là plan đã chạy ở lần này."
                    )
                else:
                    confidence_note = (
                        f" Lưu ý: lần chạy này đọc {actual_reads:,} trang dữ liệu (Reads) thực tế, trong khi Query "
                        f"Store đo trung bình {qs_avg_reads:,.0f} trang cho plan khớp được — chênh lệch khá nhiều, "
                        "nên kết quả so khớp này có độ tin cậy không cao, chỉ mang tính tham khảo."
                    )

        return lede + extra + wait_note + confidence_note

    def _build_root_cause_detail_text(self, candidate, actual):
        lines = ["Mẫu SQL (Query Store, đã ẩn tham số):", candidate["pattern"], ""]
        breakdown = candidate.get("cost_breakdown") or []
        if breakdown:
            lines.append("Chi phí từng bước trong execution plan (theo ước tính của optimizer, xếp từ tốn nhất):")
            for b in breakdown[:5]:
                if b["cost_percent"] < 1:
                    continue
                rows_text = f"{b['estimate_rows']:,.0f} dòng" if b["estimate_rows"] is not None else "? dòng"
                table_text = f" trên {b['table']}" if b["table"] else ""
                lines.append(f"  - {b['physical_op']}{table_text}: {b['cost_percent']:.0f}% chi phí (ước tính {rows_text})")
            actual_rows = (actual or {}).get("rows_returned")
            if actual_rows is not None:
                lines.append(f"  Số dòng thực tế câu lệnh đã lấy (đo từ SQL Trace): {actual_rows:,} dòng.")
        else:
            lines.append("Không đọc được chi phí từng bước (không có plan XML hoặc plan không có dữ liệu chi phí).")
        lines.append("")
        if candidate["missing_indexes"]:
            lines.append("⚠ SQL Server gợi ý thiếu index (câu lệnh đầy đủ, chỉ cần đặt lại tên index cho phù hợp):")
            for h in candidate["missing_indexes"]:
                lines.append(f"  - [Mức ảnh hưởng ước tính ~{h['impact_percent']}%] {h['statement']}")
        else:
            lines.append("SQL Server không gợi ý thiếu index cho plan này.")
        lines.append("")
        if candidate["waits"]:
            total = sum(ms for _, ms in candidate["waits"]) or 1
            lines.append("Phân bổ thời gian chờ thực tế (gộp theo plan, trong cửa sổ thời gian):")
            for name, ms in candidate["waits"]:
                lines.append(f"  - {name}: {ms:.0f} ms ({ms / total * 100:.0f}%)")
        else:
            lines.append("Không có dữ liệu wait stats cho plan này (cần SQL Server 2017+ và đủ dữ liệu Query Store).")
        lines.append("")
        lines.append("Kết luận dễ hiểu:")
        lines.append(self._summarize_root_cause(candidate, actual or {}))
        return "\n".join(lines)

    def _render_root_cause_detail(self, dialog, candidate):
        text = self._build_root_cause_detail_text(candidate, getattr(dialog, "_actual", {}))
        dialog._detail.configure(state="normal")
        dialog._detail.delete("1.0", "end")
        dialog._detail.insert("1.0", text)
        dialog._detail.configure(state="disabled")

    def _persist_root_cause_match(self, *, source_event_id, occurred_utc, database_name, threshold_ms,
                                   duration_ms, reads, writes, candidate, actual):
        actual = actual or {}
        detail_text = self._build_root_cause_detail_text(candidate, actual)
        missing = candidate.get("missing_indexes") or []
        missing_text = "\n".join(
            f"-- Mức ảnh hưởng ước tính ~{h['impact_percent']}%\n{h['statement']};" for h in missing
        )
        self.storage.save_root_cause_report({
            "source_event_id": source_event_id,
            "query_id": str(candidate["query_id"]),
            "saved_utc": datetime.now(timezone.utc).isoformat(),
            "occurred_utc": occurred_utc.astimezone(timezone.utc).isoformat(),
            "database_name": database_name,
            "pattern": candidate["pattern"],
            "object_name": candidate.get("object_name") or "",
            "threshold_ms": int(threshold_ms or 0),
            "duration_ms": float(duration_ms),
            "reads": int(actual.get("reads") if actual.get("reads") is not None else (reads or 0)),
            "writes": int(actual.get("writes") if actual.get("writes") is not None else (writes or 0)),
            "rows_returned": actual.get("rows_returned"),
            "similarity": candidate.get("similarity"),
            "missing_index_count": len(missing),
            "missing_index_statements": missing_text,
            "detail_text": detail_text,
        })
        return len(missing)

    def _save_root_cause_report(self, dialog, status_var):
        candidate = getattr(dialog, "_selected_candidate", None)
        if not candidate:
            status_var.set("Chọn một mẫu khớp trong bảng trước.")
            return
        row = dialog._alert_row
        actual = getattr(dialog, "_actual", {}) or {}
        missing_count = self._persist_root_cause_match(
            source_event_id=row["source_event_id"], occurred_utc=row["occurred_utc"],
            database_name=row["database_name"], threshold_ms=row.get("threshold_ms"),
            duration_ms=row["duration_ms"], reads=row.get("reads"), writes=row.get("writes"),
            candidate=candidate, actual=actual,
        )
        status_var.set(f"Đã lưu vào Báo cáo nguyên nhân chậm ({missing_count} gợi ý index).")
        self.refresh_root_cause_reports()

    def _auto_save_root_cause(self, event):
        """Best-effort, fully automatic: run the same Query Store correlation
        as "Xem nguyên nhân chậm" for every new slow alert and persist the
        top match, so the daily/root-cause reports fill in without the user
        ever opening that dialog. Silently does nothing if Query Store is
        unavailable or no match is found — this must never interrupt
        monitoring."""
        try:
            config = self.save_settings(quiet=True)
        except Exception:
            return
        password = self.password_var.get()
        object_match = re.match(r"^PROC\s+([^\s:]+):?", event.pattern or "")
        object_name = object_match.group(1) if object_match else ""
        actual = {
            "duration_ms": float(event.duration_ms), "reads": event.reads,
            "writes": event.writes, "rows_returned": event.rows_returned,
        }

        def work():
            try:
                result = QueryStoreCorrelator(config, password).correlate(
                    event.pattern, object_name, event.occurred_utc, actual=actual,
                )
                if result.get("status") != "ok" or not result.get("candidates"):
                    return
                candidate = result["candidates"][0]
                self._persist_root_cause_match(
                    source_event_id=event.source_event_id, occurred_utc=event.occurred_utc,
                    database_name=event.database, threshold_ms=event.threshold_ms,
                    duration_ms=event.duration_ms, reads=event.reads, writes=event.writes,
                    candidate=candidate, actual=result.get("actual") or {},
                )
                self.messages.put(("root_cause_saved",))
            except Exception as exc:
                self.log.info("Không tự động lưu được nguyên nhân chậm cho %s: %s", event.source_event_id, exc)

        threading.Thread(target=work, daemon=True).start()

    def refresh_root_cause_reports(self):
        for item in self.rootcause_tree.get_children(): self.rootcause_tree.delete(item)
        self._rootcause_row_map = {}
        for row in self.storage.list_root_cause_reports():
            item_id = self.rootcause_tree.insert("", "end", values=(
                self._local(row["occurred_utc"]), row["database_name"], row["pattern"], row["object_name"],
                row["threshold_ms"], f'{row["duration_ms"]:.0f}', row["reads"], row["writes"],
                f'{row["similarity"] * 100:.0f}%' if row["similarity"] is not None else "",
                row["missing_index_count"],
            ))
            self._rootcause_row_map[item_id] = row
        self._set_root_cause_detail_text("Chưa chọn dòng nào." if self.rootcause_tree.get_children() else "Chưa có báo cáo nào được lưu.")

    def _set_root_cause_detail_text(self, text):
        self.rootcause_detail_text.configure(state="normal")
        self.rootcause_detail_text.delete("1.0", "end")
        self.rootcause_detail_text.insert("1.0", text)
        self.rootcause_detail_text.configure(state="disabled")

    def _on_root_cause_report_select(self, event=None):
        selection = self.rootcause_tree.selection()
        if not selection:
            self._set_root_cause_detail_text("Chưa chọn dòng nào.")
            return
        row = self._rootcause_row_map.get(selection[0])
        if not row:
            return
        self._set_root_cause_detail_text(row["detail_text"])

    def export_root_cause_csv(self):
        path = filedialog.asksaveasfilename(
            title="Xuất Báo cáo nguyên nhân chậm", defaultextension=".csv", filetypes=[("CSV", "*.csv")],
            initialfile=f"root_cause_report_{datetime.now().strftime('%Y%m%d_%H%M')}.csv",
        )
        if not path:
            return
        try:
            count = self.storage.export_root_cause_csv(path, timezone_name=self.config_store.get().timezone)
            messagebox.showinfo("Đã xuất báo cáo", f"Đã xuất {count} dòng ra {path}")
        except Exception as exc:
            messagebox.showerror("Xuất báo cáo thất bại", str(exc))

    def refresh_daily_report(self):
        try:
            config = self.save_settings(quiet=True)
            tz = ZoneInfo(config.timezone)
            start = datetime.strptime(self.daily_from_var.get(), "%Y-%m-%d %H:%M").replace(tzinfo=tz).astimezone(timezone.utc)
            end = datetime.strptime(self.daily_to_var.get(), "%Y-%m-%d %H:%M").replace(tzinfo=tz).astimezone(timezone.utc)
            if end <= start:
                raise ValueError("Thời điểm Đến phải sau thời điểm Từ")
        except Exception as exc:
            self.daily_report_status_var.set(str(exc))
            return
        rows = self.storage.daily_report_rows(start, end)
        groups = {}
        for r in rows:
            occurred = datetime.fromisoformat(r["occurred_utc"])
            if occurred.tzinfo is None:
                occurred = occurred.replace(tzinfo=timezone.utc)
            day = occurred.astimezone(tz).strftime("%Y-%m-%d")
            key = (day, r["database_name"], r["pattern"])
            g = groups.get(key)
            if g is None:
                g = groups[key] = {
                    "day": day, "database_name": r["database_name"], "pattern": r["pattern"],
                    "slow_count": 0, "durations": [], "min_threshold_ms": r["threshold_ms"],
                    "max_threshold_ms": r["threshold_ms"], "missing_index_count": 0,
                    "missing_index_statements": set(),
                }
            g["slow_count"] += 1
            g["durations"].append(r["duration_ms"])
            g["min_threshold_ms"] = min(g["min_threshold_ms"], r["threshold_ms"])
            g["max_threshold_ms"] = max(g["max_threshold_ms"], r["threshold_ms"])
            g["missing_index_count"] = max(g["missing_index_count"], r["missing_index_count"])
            if r["missing_index_statements"]:
                g["missing_index_statements"].add(r["missing_index_statements"])
        self._daily_report_groups = []
        for g in groups.values():
            durations = g["durations"]
            g["avg_duration_ms"] = sum(durations) / len(durations)
            g["max_duration_ms"] = max(durations)
            g["missing_index_statements"] = "\n\n".join(sorted(g["missing_index_statements"]))
            self._daily_report_groups.append(g)
        self._daily_report_groups.sort(key=lambda g: (g["day"], g["slow_count"]), reverse=True)
        self._show_daily_report()
        self.daily_report_status_var.set(
            f"Đã tổng hợp {len(rows)} lần vượt ngưỡng thành {len(self._daily_report_groups)} dòng theo ngày/database/mẫu."
        )

    def _show_daily_report(self):
        for item in self.daily_tree.get_children(): self.daily_tree.delete(item)
        self._daily_row_map = {}
        for g in self._daily_report_groups:
            item_id = self.daily_tree.insert("", "end", values=(
                g["day"], g["database_name"], self._preview_line(g["pattern"]), g["slow_count"],
                f'{g["avg_duration_ms"]:.0f}', f'{g["max_duration_ms"]:.0f}',
                g["min_threshold_ms"], g["max_threshold_ms"], g["missing_index_count"],
            ))
            self._daily_row_map[item_id] = g
        self._set_daily_detail_text(
            "Chưa chọn dòng nào." if self._daily_report_groups else "Không có lần vượt ngưỡng nào trong khoảng đã chọn."
        )

    def _set_daily_detail_text(self, text):
        self.daily_detail_text.configure(state="normal")
        self.daily_detail_text.delete("1.0", "end")
        self.daily_detail_text.insert("1.0", text)
        self.daily_detail_text.configure(state="disabled")

    def _on_daily_report_select(self, event=None):
        selection = self.daily_tree.selection()
        if not selection:
            self._set_daily_detail_text("Chưa chọn dòng nào.")
            return
        g = self._daily_row_map.get(selection[0])
        if not g:
            return
        text = g["missing_index_statements"] or "SQL Server không gợi ý thiếu index cho mẫu này (hoặc chưa có root-cause nào được tự động khớp)."
        self._set_daily_detail_text(f"{g['pattern']}\n\n{text}")

    def export_daily_report_csv(self):
        if not self._daily_report_groups:
            messagebox.showwarning("Chưa có dữ liệu", "Hãy bấm Tải báo cáo trước khi xuất.")
            return
        path = filedialog.asksaveasfilename(
            title="Xuất Báo cáo theo ngày", defaultextension=".csv", filetypes=[("CSV", "*.csv")],
            initialfile=f"daily_slow_report_{datetime.now().strftime('%Y%m%d_%H%M')}.csv",
        )
        if not path:
            return
        try:
            with open(path, "w", newline="", encoding="utf-8-sig") as handle:
                writer = csv.writer(handle)
                writer.writerow([
                    "day", "database", "pattern", "slow_count", "avg_duration_ms", "max_duration_ms",
                    "min_threshold_ms", "max_threshold_ms", "missing_index_count",
                    "missing_index_statements_verbatim",
                ])
                for g in self._daily_report_groups:
                    writer.writerow([
                        g["day"], g["database_name"], g["pattern"], g["slow_count"],
                        round(g["avg_duration_ms"], 3), round(g["max_duration_ms"], 3),
                        g["min_threshold_ms"], g["max_threshold_ms"], g["missing_index_count"],
                        g["missing_index_statements"],
                    ])
            messagebox.showinfo("Đã xuất báo cáo", f"Đã xuất {len(self._daily_report_groups)} dòng ra {path}")
        except Exception as exc:
            messagebox.showerror("Xuất báo cáo thất bại", str(exc))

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

    def _overview_filter(self, rows):
        """Returns (shown_rows, threshold_or_None, status_suffix)."""
        if not self.slow_only_var.get():
            return rows, None, ""
        try:
            threshold = float(self.overview_threshold_var.get())
        except ValueError:
            return None, None, "Ngưỡng lọc không hợp lệ."
        shown = sorted(
            (r for r in rows if r["max_duration_ms"] >= threshold),
            key=lambda r: r["max_duration_ms"], reverse=True,
        )
        return shown, threshold, f" Đang lọc: Lâu nhất ≥ {threshold:g} ms ({len(shown)}/{len(rows)} mẫu)."

    @staticmethod
    def _preview_line(pattern, limit=140):
        first_line = (pattern or "").splitlines()[0] if pattern else ""
        if len(first_line) > limit:
            return first_line[: limit - 1] + "…"
        if pattern and "\n" in pattern:
            return first_line + " …"
        return first_line

    def _show_overview(self, rows):
        shown, _, suffix = self._overview_filter(rows)
        if shown is None:
            self.overview_status_var.set(suffix)
            return
        self._overview_sort_state = {}
        self._overview_row_map = {}
        for item in self.overview_tree.get_children(): self.overview_tree.delete(item)
        for row in shown:
            item_id = self.overview_tree.insert("", "end", values=(
                row["query_id"], self._preview_line(row["pattern"]), row["execution_count"],
                f'{row["avg_duration_ms"]:.3f}', f'{row["max_duration_ms"]:.3f}',
                self._local(row["last_execution_utc"]),
            ))
            self._overview_row_map[item_id] = row
        self._set_detail_text("Chưa chọn dòng nào." if shown else "Không có mẫu nào.")

    def _describe_pattern_notes(self, pattern):
        notes = []
        if pattern.startswith("PROC "):
            notes.append(
                "Đây chỉ là tên procedure/object được gọi (lấy từ object_name), "
                "không phải toàn bộ nội dung SQL bên trong procedure đó."
            )
        if pattern.startswith("QUERY_HASH ") or pattern == "UNKNOWN_QUERY":
            notes.append("Không lấy được SQL text gốc từ Query Store; đây chỉ là định danh để phân biệt, không phải nội dung câu lệnh.")
        if "?" in pattern:
            notes.append(
                "Dấu \"?\" thay cho giá trị chuỗi/số/hex cụ thể đã bị ẩn (sanitize) để tránh lộ dữ liệu "
                "— không phải cú pháp SQL thật, không tự điền lại giá trị."
            )
        if re.search(r"@\w+", pattern):
            notes.append(
                "Câu lệnh có tham số dạng @tên_tham_số (sp_executesql/truy vấn tham số hoá) — "
                "tool không có giá trị tham số thực tế đã truyền vào, không tự tạo câu EXEC giả."
            )
        return notes

    def _set_detail_text(self, text):
        self.detail_text.configure(state="normal")
        self.detail_text.delete("1.0", "end")
        self.detail_text.insert("1.0", text)

    def _on_overview_select(self, event=None):
        selection = self.overview_tree.selection()
        if not selection:
            self._set_detail_text("Chưa chọn dòng nào.")
            return
        row = self._overview_row_map.get(selection[0])
        if not row:
            return
        pattern = row["pattern"] or ""
        notes = self._describe_pattern_notes(pattern)
        text = pattern
        if notes:
            text += "\n\n— Ghi chú —\n" + "\n".join(f"• {n}" for n in notes)
        self._set_detail_text(text)

    def _guard_detail_text_readonly(self, event):
        allowed_keysyms = {
            "Left", "Right", "Up", "Down", "Home", "End", "Prior", "Next",
            "Shift_L", "Shift_R", "Control_L", "Control_R",
        }
        if event.keysym in allowed_keysyms:
            return None
        if (event.state & 0x4) and event.keysym.lower() in {"c", "a"}:  # Ctrl+C / Ctrl+A
            return None
        return "break"

    def _sort_tree(self, tree, column, sort_state):
        reverse = sort_state.get(column, False)
        items = [(tree.set(item, column), item) for item in tree.get_children("")]

        def sort_key(pair):
            value = pair[0]
            try:
                return (0, float(value))
            except ValueError:
                return (1, value.lower())

        items.sort(key=sort_key, reverse=reverse)
        for index, (_, item) in enumerate(items):
            tree.move(item, "", index)
        sort_state.clear()
        sort_state[column] = not reverse

    def _sort_overview_tree(self, column):
        self._sort_tree(self.overview_tree, column, self._overview_sort_state)

    def export_overview_pdf(self):
        if not self._last_overview_rows:
            messagebox.showwarning("Chưa có dữ liệu", "Hãy bấm Tải Tổng quan trước khi xuất báo cáo.")
            return
        shown, threshold, _ = self._overview_filter(self._last_overview_rows)
        if shown is None:
            messagebox.showerror("Ngưỡng lọc không hợp lệ", "Kiểm tra lại ô ngưỡng lọc (ms).")
            return
        path = filedialog.asksaveasfilename(
            title="Xuất báo cáo PDF", defaultextension=".pdf", filetypes=[("PDF", "*.pdf")],
            initialfile=f"sql_slow_report_{datetime.now().strftime('%Y%m%d_%H%M')}.pdf",
        )
        if not path:
            return
        config = self.config_store.get()
        try:
            count = build_pdf_report(
                path, shown, server=config.server, database=config.database,
                period_label=f"{self.from_var.get()} → {self.to_var.get()}",
                threshold_ms=threshold if threshold is not None else config.threshold_ms,
                generated_at=datetime.now().astimezone(ZoneInfo(config.timezone)),
            )
            messagebox.showinfo("Đã xuất báo cáo", f"Đã xuất {count} mẫu ra {path}")
        except Exception as exc:
            messagebox.showerror("Xuất báo cáo thất bại", str(exc))


def main():
    if os.name == "nt":
        import ctypes
        mutex = ctypes.windll.kernel32.CreateMutexW(None, False, "Local\\SqlSlowMonitor-MVP")
        if ctypes.windll.kernel32.GetLastError() == 183:
            ctypes.windll.user32.MessageBoxW(None, "SQL Slow Monitor đã chạy.", "SQL Slow Monitor", 0x40)
            return
    root = tk.Tk(); App(root); root.mainloop()
