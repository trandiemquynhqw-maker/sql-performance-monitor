/*
  Read-only verification query. In SSMS, switch to the SAME database selected
  in SQL Slow Monitor and set the same UTC time range used in the tool.
*/
DECLARE @from_utc datetimeoffset = '2026-01-01T00:00:00+00:00';
DECLARE @to_utc   datetimeoffset = '2026-01-02T00:00:00+00:00';

SELECT q.query_id,
       qt.query_sql_text,
       SUM(CONVERT(bigint, rs.count_executions)) AS execution_count,
       SUM(CONVERT(float, rs.avg_duration) * rs.count_executions)
         / NULLIF(SUM(CONVERT(bigint, rs.count_executions)), 0) / 1000.0 AS avg_duration_ms,
       MAX(rs.max_duration) / 1000.0 AS max_duration_ms,
       MAX(rs.last_execution_time) AS last_execution_time
FROM sys.query_store_query_text AS qt
JOIN sys.query_store_query AS q ON q.query_text_id = qt.query_text_id
JOIN sys.query_store_plan AS p ON p.query_id = q.query_id
JOIN sys.query_store_runtime_stats AS rs ON rs.plan_id = p.plan_id
JOIN sys.query_store_runtime_stats_interval AS rsi
  ON rsi.runtime_stats_interval_id = rs.runtime_stats_interval_id
WHERE rsi.end_time > @from_utc
  AND rsi.start_time < @to_utc
GROUP BY q.query_id, qt.query_sql_text
ORDER BY max_duration_ms DESC;
