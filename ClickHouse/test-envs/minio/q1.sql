--SELECT version();
--SELECT * FROM system.disks;
--SELECT * FROM system.storage_policies;
--select * from system.query_log;
SELECT 
    *
--    event_time, type, query,
--    ProfileEvents['ParquetPrefetcherReadRandomRead'],
--    ProfileEvents['ParquetPrefetcherReadSeekAndRead'],
--    ProfileEvents['ParquetPrefetcherReadEntireFile']
FROM system.query_log
WHERE query == 'SELECT * FROM t_parquet_prefetcher_read_big_at;'
--    AND current_database = currentDatabase()
ORDER BY event_time DESC
LIMIT 2;

