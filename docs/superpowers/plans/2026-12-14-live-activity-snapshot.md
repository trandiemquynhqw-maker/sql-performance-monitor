# Live Activity Snapshot Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the "Hoạt động Real-time" tab show every currently running
request on the monitored database each poll cycle, instead of only requests
that crossed the alert threshold.

**Architecture:** Add a second, unfiltered callback path (`on_activity`)
alongside the existing threshold-gated alert path in `Monitor._run`. The UI
replaces the entire Treeview contents each time a new activity batch arrives
(snapshot), instead of appending rows. The alert/threshold/SQLite path is
untouched.

**Tech Stack:** Python, tkinter/ttk, unittest (existing stack, no new deps).

**Spec:** [docs/superpowers/specs/2026-12-14-live-activity-snapshot-design.md](../specs/2026-12-14-live-activity-snapshot-design.md)

## Global Constraints

- Read-only: no new SQL writes; `RunningRequestSource.SQL` stays unchanged.
- Must not alter alert semantics: a request's `on_alert`/`storage.insert`
  behavior for threshold crossing must be identical to before this change.
- No new third-party dependencies.

## Review Focus

- Monitor in `DISCONNECTED` state (poll raised) must not clear the live
  table — it should keep showing the last successful snapshot.
- Empty poll result (`events == []`) must clear the live table to empty,
  not leave stale rows.
- `live_paused_var` checked must make the UI ignore incoming activity
  batches entirely, leaving the current display untouched.
- Request rows with `data_scope == "Không có SQL text"` (empty statement)
  must render without raising.
- Pressing "Dừng theo dõi" must clear the live table (monitor no longer
  running, so nothing is "currently running").

---

### Task 1: `QueryEvent.session_id` + `RunningRequestSource` populates it

**Files:**
- Modify: `sql_monitor/model.py` (`QueryEvent` dataclass)
- Modify: `sql_monitor/sources.py:169-197` (`RunningRequestSource.poll`)
- Test: `tests/test_mvp.py`

**Interfaces:**
- Produces: `QueryEvent.session_id: str` (default `""`), populated from
  `row[0]` (the existing `r.session_id` column already selected by `SQL`).

- [ ] **Step 1: Write the failing test**

```python
def test_running_source_populates_session_id(self):
    start = self.now - timedelta(seconds=2)
    rows = [(51, 0, start, 1350, "AppDb", "dbo.Work", "SELECT * FROM T WHERE Id=7", "Câu lệnh đang thực thi")]
    cursor = RowsCursor(rows)
    source = RunningRequestSource(self.config, connector=lambda *_args, **_kwargs: FakeConnection(cursor))
    events = source.poll()
    self.assertEqual(events[0].session_id, "51")
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python -m pytest tests/test_mvp.py -k test_running_source_populates_session_id -v`
Expected: FAIL with `AttributeError: 'QueryEvent' object has no attribute 'session_id'`

- [ ] **Step 3: Implement**

In `sql_monitor/model.py`, add `session_id: str = ""` as a field on
`QueryEvent` (place it near `object_name`/`application`, any order is fine
since all `QueryEvent` construction in this codebase uses keyword args or
positional args only up through `duration_ms`).

In `sql_monitor/sources.py`, inside `RunningRequestSource.poll`, when
building each `QueryEvent`, pass `session_id=str(row[0])`.

- [ ] **Step 4: Run test to verify it passes**

Run: `python -m pytest tests/test_mvp.py -k test_running_source_populates_session_id -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add sql_monitor/model.py sql_monitor/sources.py tests/test_mvp.py
git commit -m "feat: carry session_id on running-request QueryEvent"
```

---

### Task 2: `Monitor` emits unfiltered activity batches

**Files:**
- Modify: `sql_monitor/monitor.py`
- Test: `tests/test_mvp.py`

**Interfaces:**
- Consumes: `Monitor.__init__(config_store, storage, source_factory,
  on_alert=None, on_state=None, on_activity=None)` — new optional
  `on_activity` parameter, default no-op `lambda events: None`.
- Produces: `on_activity` is called once per successful `poll()` with the
  full list of `QueryEvent` returned by `self._source.poll()` (same list
  object passed to the `process()` loop, unfiltered by threshold).

- [ ] **Step 1: Write the failing test**

```python
def test_monitor_emits_activity_for_every_poll_regardless_of_threshold(self):
    activity_batches = []
    monitor = Monitor(self.configs, self.storage, lambda _cfg: None,
                       on_alert=self.alerts.append, on_activity=activity_batches.append)
    low = QueryEvent("a", self.now, "AppDb", Decimal("10"), "SELECT 1", event_name="running_request")
    high = QueryEvent("b", self.now, "AppDb", Decimal("5000"), "SELECT 1", event_name="running_request")
    source = type("Src", (), {"poll": lambda self: [low, high]})()
    monitor._source = source
    monitor._run_once_for_test(self.config)  # see Step 3 note
    self.assertEqual(activity_batches, [[low, high]])
```

Note: `Monitor._run` currently loops forever with `self._stop.wait(...)`, so
it has no single-iteration entry point to call from a test. Factor the body
of the `while` loop in `_run` (the try/except around `poll()`/`process()`)
into a new method `_poll_once(self)` that `_run` calls each iteration; the
test calls `monitor._poll_once()` directly instead of `_run_once_for_test`.
Update the test above to call `monitor._poll_once()`.

- [ ] **Step 2: Run test to verify it fails**

Run: `python -m pytest tests/test_mvp.py -k test_monitor_emits_activity_for_every_poll_regardless_of_threshold -v`
Expected: FAIL (`TypeError: __init__() got an unexpected keyword argument 'on_activity'` or `AttributeError: _poll_once`)

- [ ] **Step 3: Implement**

In `sql_monitor/monitor.py`:
- Add `on_activity=None` param to `Monitor.__init__`, store as
  `self.on_activity = on_activity or (lambda events: None)`.
- Extract the body of the `while not self._stop.is_set():` loop (everything
  from `config = self.config_store.get()` through `self._set_state(self.RUNNING, "")`
  in the try block, and the `except Exception as exc:` branch) into
  `def _poll_once(self):`. Inside it, right after
  `events = self._source.poll()` succeeds (before the `for event in events:`
  loop), call `self.on_activity(events)`.
- `_run` becomes: `while not self._stop.is_set(): self._poll_once();
  self._stop.wait(self.config_store.get().poll_seconds)`.

- [ ] **Step 4: Run test to verify it passes**

Run: `python -m pytest tests/test_mvp.py -k test_monitor_emits_activity_for_every_poll_regardless_of_threshold -v`
Expected: PASS

- [ ] **Step 5: Run full test suite**

Run: `python -m pytest tests/test_mvp.py -v`
Expected: All PASS (no regressions in existing alert/threshold tests)

- [ ] **Step 6: Commit**

```bash
git add sql_monitor/monitor.py tests/test_mvp.py
git commit -m "feat: emit unfiltered activity batches from Monitor each poll"
```

---

### Task 3: UI renders live snapshot instead of appended alert log

**Files:**
- Modify: `sql_monitor/app.py:28-34` (Monitor construction, message queue wiring)
- Modify: `sql_monitor/app.py:145-164` (live tab widgets)
- Modify: `sql_monitor/app.py:357-390` (`_drain`)
- Modify: `sql_monitor/app.py:407-425` (`_append_live_event`/`_clear_live_feed`)
- Test: manual (tkinter UI; no existing UI test harness in this repo)

**Interfaces:**
- Consumes: `Monitor(..., on_activity=...)` from Task 2;
  `QueryEvent.session_id` from Task 1; `self.config_store.get().threshold_ms`
  for highlighting.
- Produces: `self._replace_live_feed(events)` method; `"slow"` Treeview tag
  on `self.live_tree`.

- [ ] **Step 1: Wire `on_activity` into the message queue**

At the `Monitor(...)` construction (around `app.py:31-34`), add
`on_activity=lambda events: self.messages.put(("activity", events))` as a
keyword argument.

- [ ] **Step 2: Update live tab columns and remove row-count state**

In the live tab setup (around `app.py:153-158`):
- Change `live_cols` to `("time", "session", "database", "scope", "pattern", "elapsed", "threshold", "source")`.
- Add a heading/column for `"session"` (e.g. width 70, header "Session") in
  the same loop that sets headings for the other columns — reuse
  `history_headers`-style tuples but insert a `("session", "Session", 70)`
  entry; since `history_headers` is shared with the history tab, define a
  separate `live_headers` tuple instead of reusing `history_headers` for
  this tab, with the same (key, title, width) entries as `history_headers`
  plus the new session one.
- Delete `self._live_row_count = 0`.
- Configure a Treeview tag for highlighting:
  `self.live_tree.tag_configure("slow", background="#ffe1e1")`.
- Change the status label text below the table to describe snapshot
  behavior, e.g.: `"Hiển thị ảnh chụp mọi request đang chạy tại lần đọc gần "
  "nhất (chu kỳ hiện tại). Không lưu lịch sử ở đây — xem tab Cảnh báo đã "
  "phát để biết các lần vượt ngưỡng."`
- Change `self.live_count_var` initial value to
  `"Đang chờ dữ liệu từ lần đọc đầu tiên…"`.

- [ ] **Step 3: Replace `_append_live_event`/`_clear_live_feed` with `_replace_live_feed`**

Remove `_append_live_event` (`app.py:407-422`). Add:

```python
def _replace_live_feed(self, events):
    if self.live_paused_var.get():
        return
    for item in self.live_tree.get_children():
        self.live_tree.delete(item)
    threshold_ms = self.config_store.get().threshold_ms
    now_local = self._local(datetime.now(timezone.utc))
    for event in events:
        slow = float(event.duration_ms) >= threshold_ms
        tags = ("slow",) if slow else ()
        self.live_tree.insert("", "end", values=(
            self._local(event.occurred_utc), event.session_id, event.database,
            event.data_scope, event.statement, f"{float(event.duration_ms):.0f}",
            threshold_ms, "Đang chạy",
        ), tags=tags)
    self.live_count_var.set(f"Đang hiện {len(events)} request tại lần đọc gần nhất — {now_local}.")
```

Keep `_clear_live_feed` as-is (still used by the "Xoá" button to manually
blank the table; it stays a pure UI clear, independent of the next snapshot
which will repopulate it on the next poll).

- [ ] **Step 4: Wire `_drain` to call `_replace_live_feed`, and clear on stop**

In `_drain()` (around `app.py:357-390`), add a branch:

```python
elif msg[0] == "activity":
    self._replace_live_feed(msg[1])
```

Note: do **not** clear the live table on `"state"` messages reporting
`DISCONNECTED` (Review Focus: keep last successful snapshot visible). Find
the `stop()` handler (the method bound to the "Dừng theo dõi" button) and
call `self._clear_live_feed()` there so the table blanks when monitoring
stops.

- [ ] **Step 5: Manual verification**

Run: `python run.py`, connect to a test SQL Server instance (or point at any
reachable instance with `VIEW SERVER STATE`), start monitoring, open a
second session running `WAITFOR DELAY '00:00:10'`, and confirm:
- The row appears in "Hoạt động Real-time" with its `session_id` and
  elapsed time increasing across polls (table redraws every `poll_seconds`).
- The row disappears once the query finishes.
- Checking "Tạm dừng cập nhật" freezes the table while the background
  query keeps running.
- Clicking "Dừng theo dõi" clears the table.
- A query that crosses `threshold_ms` shows a highlighted ("slow") row here
  and still produces exactly one entry in "Cảnh báo đã phát" as before.

Expected: all five behaviors confirmed visually; no exceptions in console.

- [ ] **Step 6: Run full automated test suite**

Run: `python -m pytest tests/test_mvp.py -v`
Expected: All PASS

- [ ] **Step 7: Commit**

```bash
git add sql_monitor/app.py
git commit -m "feat: show live snapshot of all running requests in real-time tab"
```
