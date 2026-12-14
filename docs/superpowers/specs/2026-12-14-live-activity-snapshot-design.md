# Thiết kế: Tab "Hoạt động Real-time" hiển thị mọi request đang chạy

## Mục đích

Tab "Hoạt động Real-time" hiện tại chỉ nhận cùng dữ liệu với tab "Cảnh báo đã
phát" (chỉ request đã vượt ngưỡng cảnh báo), nên hai tab gần như trùng nhau.
Mục tiêu: tab Real-time hiển thị **mọi** request đang chạy trên database được
theo dõi tại lần đọc gần nhất, không chỉ request vượt ngưỡng, để người dùng
thấy được hoạt động hiện tại của server ngay cả khi chưa đủ chậm để cảnh báo.

## Không phải mục tiêu

- Không thay đổi cơ chế alert/ngưỡng/lưu SQLite của tab "Cảnh báo đã phát".
- Không chuyển sang Extended Events/Trace để bắt sự kiện tức thời — vẫn giữ
  polling DMV theo `poll_seconds`, đúng tinh thần read-only của tool.
- Không cố bắt request bắt đầu/kết thúc giữa hai lần đọc (giới hạn cố hữu của
  polling, đã nêu rõ trong README).

## Cách tiếp cận đã chọn: Live snapshot (thay toàn bộ bảng mỗi chu kỳ)

Mỗi chu kỳ đọc, `RunningRequestSource.poll()` vẫn trả về toàn bộ request đang
chạy (không lọc ngưỡng) như hiện nay. Thêm một đường dữ liệu mới, song song
với luồng alert hiện có:

- `Monitor` gọi thêm callback `on_activity(events)` sau mỗi lần `poll()`
  thành công, gửi **toàn bộ danh sách** request của lần đọc đó (không lọc
  ngưỡng, không qua `process()`/lưu DB).
- Luồng alert (`process()`, ngưỡng, lưu SQLite, callback `on_alert`) giữ
  nguyên y hệt — không đổi.
- UI (tab Real-time) nhận danh sách qua queue, **xoá sạch rồi chèn lại toàn
  bộ** `self.live_tree` mỗi khi nhận được một lô mới (snapshot, không cộng
  dồn).
- Bảng thêm cột `session_id` để phân biệt các request chạy đồng thời (hiện
  `QueryEvent` chưa mang `session_id`, cần bổ sung field này).
- Dòng nào có `duration_ms >= threshold_ms` được tô nổi bật (tag riêng trong
  Treeview) để phân biệt với request bình thường, dùng chung ngưỡng hiện tại
  từ config — không cần lưu trạng thái is_slow riêng, suy ra tại thời điểm vẽ.
- Nút "Tạm dừng cập nhật" vẫn hoạt động như cũ: khi bật, bỏ qua lô mới, giữ
  nguyên màn hình. Nút "Xoá" xoá bảng hiện tại (không ảnh hưởng dữ liệu nền).
- Bỏ giới hạn "2000 dòng" và biến đếm cộng dồn `_live_row_count` (không còn ý
  nghĩa với cơ chế snapshot); thay nhãn trạng thái bằng "Đang hiện N request
  tại lần đọc gần nhất — HH:MM:SS".

## Việc cần sửa (map file)

- `sql_monitor/model.py`: thêm field `session_id: str = ""` vào `QueryEvent`.
- `sql_monitor/sources.py` (`RunningRequestSource.poll`): gán `session_id` từ
  `row[0]` khi dựng `QueryEvent`.
- `sql_monitor/monitor.py`: thêm tham số `on_activity` cho `Monitor.__init__`
  (mặc định no-op), gọi `self.on_activity(events)` trong `_run()` ngay sau
  `events = self._source.poll()` thành công, trước vòng lặp `process()`.
- `sql_monitor/app.py`:
  - Khi tạo `Monitor(...)`, truyền thêm
    `on_activity=lambda events: self.messages.put(("activity", events))`.
  - `_drain()`: thêm nhánh `elif msg[0] == "activity":` gọi hàm mới
    `self._replace_live_feed(msg[1])`.
  - Thay `_append_live_event`/`_live_row_count`/giới hạn 2000 dòng bằng
    `_replace_live_feed(events)`: nếu `live_paused_var` đang bật thì bỏ qua;
    ngược lại xoá hết `self.live_tree` rồi chèn lại theo `events`, cập nhật
    `live_cols` (thêm `session`), tô tag `slow` cho dòng vượt ngưỡng dựa vào
    `config_store.get().threshold_ms`.
  - Đổi nhãn mô tả dưới bảng Real-time cho đúng hành vi mới (snapshot, không
    phải log cộng dồn).

## Review Focus

- Khi monitor đang `DISCONNECTED` (lỗi), không có `events` mới gửi lên —
  bảng Real-time phải giữ nguyên lần đọc thành công gần nhất, không tự xoá
  trắng do lỗi tạm thời.
- Khi không có request nào đang chạy (`events == []`), bảng phải được xoá
  sạch (đúng "ảnh chụp"), không giữ lại dòng cũ gây hiểu nhầm là vẫn đang chạy.
- `live_paused_var` bật: lô activity mới phải bị bỏ qua hoàn toàn, không làm
  mất dữ liệu đang hiển thị.
- Request không có SQL text (`t.text IS NULL`, `data_scope = "Không có SQL
  text"`) vẫn phải hiển thị được, không crash khi statement rỗng.
- Dừng monitor (`Dừng theo dõi`) phải xoá bảng Real-time về rỗng (không còn
  "đang chạy" vì monitor đã dừng), tránh hiển thị dữ liệu cũ gây nhầm server
  vẫn đang được theo dõi.

## Approaches cân nhắc (đã chọn ở bước brainstorm)

1. Append mọi request mỗi poll — bị loại vì tạo dòng trùng lặp cho request
   chạy lâu qua nhiều chu kỳ.
2. **Live snapshot (đã chọn)** — không trùng lặp, đúng ngữ nghĩa "đang chạy
   ngay bây giờ", tách bạch rõ với tab Cảnh báo.
3. Log theo đổi trạng thái (so sánh giữa các lần đọc để suy ra bắt đầu/kết
   thúc) — bị loại vì phức tạp hơn hẳn, vẫn chỉ là suy luận từ polling, lợi
   ích không tương xứng độ phức tạp thêm.
