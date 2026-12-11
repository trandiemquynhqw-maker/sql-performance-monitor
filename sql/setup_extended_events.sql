/*
  SAMPLE ONLY — review and run manually as an administrator on a TEST server.
  SQL Slow Monitor never executes this script or manages the session.
  Change the filename and optional predicates for your environment.
*/
CREATE EVENT SESSION [SqlSlowMonitor_Test] ON SERVER
ADD EVENT sqlserver.rpc_completed(
    ACTION(sqlserver.client_app_name,sqlserver.database_name,sqlserver.query_hash,sqlserver.sql_text)
    WHERE ([duration] >= (1000000))), -- microseconds: source minimum 1000 ms
ADD EVENT sqlserver.sql_batch_completed(
    ACTION(sqlserver.client_app_name,sqlserver.database_name,sqlserver.query_hash,sqlserver.sql_text)
    WHERE ([duration] >= (1000000)))
ADD TARGET package0.event_file(
    SET filename=N'C:\SQLXE\SqlSlowMonitor_Test.xel', max_file_size=(20), max_rollover_files=(5))
WITH (MAX_MEMORY=4096 KB, EVENT_RETENTION_MODE=ALLOW_SINGLE_EVENT_LOSS,
      MAX_DISPATCH_LATENCY=5 SECONDS, TRACK_CAUSALITY=OFF, STARTUP_STATE=OFF);
GO

-- Explicitly start only when approved for the test environment:
-- ALTER EVENT SESSION [SqlSlowMonitor_Test] ON SERVER STATE = START;
-- Later, stop/remove manually if desired:
-- ALTER EVENT SESSION [SqlSlowMonitor_Test] ON SERVER STATE = STOP;
-- DROP EVENT SESSION [SqlSlowMonitor_Test] ON SERVER;

