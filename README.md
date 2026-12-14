# SQL Slow Monitor — SQL Server integration

Ứng dụng Windows chỉ đọc để phát hiện request SQL Server đang chạy lâu và xem số liệu tổng hợp từ Query Store. Tool đứng ngoài ứng dụng được theo dõi: không sửa source, không ghi vào SQL Server và không tự tạo database, bảng, Query Store hay Extended Events.

## Cài đặt và chạy

Yêu cầu:

- Windows, Python 3.11+;
- Microsoft ODBC Driver 18 for SQL Server;
- kết nối mạng tới SQL Server;
- quyền SQL Server do DBA cấp phù hợp với từng chức năng.

```powershell
cd D:\Documents\Alliance\sql-performance-monitor
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python run.py
```

Có thể chạy `run.pyw` để không hiện console. Đóng cửa sổ sẽ ẩn xuống system tray; theo dõi vẫn tiếp tục. Menu khay có Mở, Bắt đầu, Dừng và Thoát hẳn.

## Kết nối

Mở tab **Kết nối & Cài đặt**, nhập:

- SQL Server instance, ví dụ `SERVER01\APP`;
- database cần theo dõi;
- Windows Authentication hoặc SQL Server Authentication;
- chu kỳ đọc và ngưỡng cảnh báo;
- múi giờ hiển thị.

Với SQL Server Authentication, mật khẩu nhập trong giao diện chỉ nằm trong bộ nhớ của tiến trình hiện tại. Mật khẩu không được ghi vào `config.json`, SQLite, cảnh báo hoặc log. Có thể dùng biến môi trường `SQL_MONITOR_PASSWORD` thay cho ô mật khẩu.

Bấm **Kiểm tra kết nối**. Tool báo riêng ba kết quả:

1. kết nối tới đúng server/database;
2. quyền xem request đang chạy;
3. trạng thái và quyền đọc Query Store.

Lỗi được phân loại thành mạng, xác thực, quyền hoặc nguồn Query Store chưa có. Query Store không dùng được không ngăn phần Theo dõi hoạt động nếu tài khoản vẫn xem được request.

### Quyền tối thiểu

Quyền cụ thể phụ thuộc phiên bản và chính sách server. DBA cần xem xét cấp quyền chỉ đọc:

- SQL Server 2019 trở xuống: `VIEW SERVER STATE` để quan sát request của session khác;
- SQL Server 2022+: `VIEW SERVER PERFORMANCE STATE`;
- quyền kết nối database và quyền đọc catalog Query Store, thường là `VIEW DATABASE STATE` hoặc quyền tương ứng của phiên bản.

Tool chỉ kiểm tra quyền, không tự chạy `GRANT`.

## Theo dõi request đang chạy

Chọn **Truy vấn đang chạy**, lưu cài đặt rồi bấm **Bắt đầu theo dõi**. Mỗi chu kỳ, tool thực hiện một truy vấn `SELECT` trên:

- `sys.dm_exec_requests`;
- `sys.dm_exec_sessions`;
- `sys.dm_exec_sql_text`.

Nguồn chỉ lấy request của database đã chọn, loại chính session có `@@SPID` của tool và loại program name `SqlSlowMonitor`.

Khi `total_elapsed_time >= ngưỡng`, tool:

- tạo đúng một cảnh báo cho lượt thực thi dựa trên `session_id + request_id + start_time`;
- ghi lại câu lệnh đầy đủ, **bao gồm giá trị tham số/literal thật** (không ẩn thành `?`) — xem cảnh báo bảo mật bên dưới;
- ghi cấp dữ liệu là **Câu lệnh đang thực thi** hoặc **Toàn batch/procedure**;
- hiển thị **Đã chạy X ms lúc phát hiện**;
- gửi thông báo Windows và lưu vào tab **Cảnh báo đã phát**.

Ngưỡng mặc định là 1.000 ms và thay đổi có hiệu lực ở lần đọc kế tiếp, không tính lại lịch sử. Khi cửa sổ ẩn xuống khay, monitor và cảnh báo vẫn chạy.

Đây là lấy mẫu trạng thái hiện tại. Request bắt đầu và kết thúc giữa hai chu kỳ có thể bị bỏ sót. `total_elapsed_time` là thời gian của request tại lần đọc, không được diễn giải thành duration riêng của statement nếu nguồn chỉ xác định được cả batch/procedure.

**Cảnh báo bảo mật:** tab **Cảnh báo đã phát** và **Hoạt động Real-time** lưu nguyên văn câu lệnh SQL, kể cả giá trị tham số thật (tên, ngày sinh, số điện thoại, SSN... nếu ứng dụng đang theo dõi xử lý các dữ liệu đó). File `history.db` trên máy chạy tool vì vậy có thể chứa dữ liệu khách hàng nhạy cảm dưới dạng văn bản thường. Hãy tự giới hạn quyền truy cập máy chạy tool và cân nhắc chính sách tuân thủ (GDPR/PII) trước khi bật theo dõi trên môi trường có dữ liệu thật.

## Tổng quan Query Store

Tab **Tổng quan Query Store** đọc trực tiếp các catalog `sys.query_store_*` của database được chọn. Chọn khoảng thời gian rồi bấm **Tải Tổng quan** để xem:

- Query ID và mẫu SQL/procedure đã ẩn literal;
- **Số lượt chạy** (`count_executions`);
- **TB thực thi (ms)** từ `avg_duration` có trọng số theo số lượt;
- **Lâu nhất (ms)** từ `max_duration`;
- lần thực thi cuối.

Query Store lưu số liệu theo interval. Một interval giao với khoảng chọn có thể đóng góp toàn bộ số liệu của interval đó; giao diện nói rõ đây là dữ liệu tổng hợp của nguồn. Tool không hiển thị “số lượt vượt ngưỡng” vì Query Store không cung cấp từng lượt để đếm chính xác.

Nút xuất CSV đã được bỏ; báo cáo được xem trực tiếp trong tool.

## Chế độ Đã hoàn tất

Nguồn `.xel` cũ được giữ riêng dưới tên **Đã hoàn tất (.xel có sẵn)**. Chỉ dùng khi server đã có Extended Events file target phù hợp. Tool không tạo, sửa, start hoặc stop session. Script tham khảo dành cho DBA/test nằm tại [sql/setup_extended_events.sql](sql/setup_extended_events.sql).

## Kiểm thử tự động

```powershell
python -m unittest discover -v
```

Bộ test kiểm tra nguồn DMV chỉ đọc, ánh xạ request, vượt ngưỡng mới cảnh báo, chống cảnh báo lặp, thay đổi ngưỡng khi chạy, tách kết quả quyền/Query Store, số liệu Query Store, ẩn literal và không lưu mật khẩu.

## Kiểm thử thủ công trên SQL Server test

1. Bấm **Kiểm tra kết nối** và xác nhận ba trạng thái.
2. Trong một SSMS session khác, chọn đúng database và chạy:

```sql
WAITFOR DELAY '00:00:10';
SELECT DB_NAME() AS database_name, @@SPID AS session_id;
```

3. Với chu kỳ đọc đủ ngắn, đối chiếu session và statement trong tool; giữ request qua nhiều lần đọc để xác nhận chỉ có một cảnh báo, kể cả khi cửa sổ đã bấm X xuống khay.
4. Mở [sql/verify_query_store.sql](sql/verify_query_store.sql), chạy trong SSMS trên cùng database/khoảng UTC, rồi đối chiếu Query ID, số lượt, trung bình và lớn nhất với tab Tổng quan.

## Trạng thái xác minh

Code tích hợp và test giả lập đã hoàn thành. Môi trường phát triển hiện tại chưa có `pyodbc`, ODBC Driver/credential và địa chỉ SQL Server test, nên chưa thể xác minh end-to-end trên SQL Server thật. Cần thực hiện checklist trên máy có đường mạng và tài khoản test; Query Store phải được DBA bật sẵn nếu muốn dùng tab Tổng quan.

