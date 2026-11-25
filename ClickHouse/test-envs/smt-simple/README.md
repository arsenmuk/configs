```bash
cd <configs>/ClickHouse/test-envs/smt-simple
```

## min.io setup

Start:
```bash
docker compose up -d
```

If clickhouse-server is running from under Docker, the network needs to be connected:
```bash
docker ls 
  >> smt-simple-minio-1

docker inspect smt-simple-minio-1 --format '{{range $k,$v := .NetworkSettings.Networks}}{{$k}}{{end}}'
  >> smt-simple_default

docker network connect smt-simple_default $(hostname)
```

NOT NEEDED (LEGACY)
```bash
mc alias set clickminio http://localhost:11111 clickhouse clickhouse
mc mb clickminio/mybucket
```

Stop & Cleanup:
```bash
docker compose rm -vs
```

## ClickHouse startup

After starting min.io, ClickHouse server should work with current configuration:
```bash
~/_builds/Linux/private-ClickHouse/debug/programs/clickhouse server --config ch-config.xml
```

## data init

Start interactive client session:
```bash
<build-dir>/programs/clickhouse client
```

Create simple SMT table:
```sql
CREATE TABLE test (
  timestamp DateTime,
  user_id UInt64,
  event String
)
ENGINE = SharedMergeTree
ORDER BY (timestamp, user_id);

```

Or simple SMT with projections:
```sql
CREATE TABLE test
(
  timestamp DateTime,
  user_id UInt64,
  event String,
  PROJECTION proj_by_user
  (
    SELECT *
    ORDER BY user_id
  ),
  PROJECTION proj_user_counts
  (
    SELECT
      user_id,
      count() AS cnt
    GROUP BY user_id
  )
)
ENGINE = SharedMergeTree
ORDER BY (timestamp, user_id)
```

Populate data:
```sql
INSERT INTO test VALUES ('2024-01-01', 1, 'login'), ('2024-01-01', 2, 'click');
INSERT INTO test VALUES ('2024-01-02', 3, 'signup');

SELECT uuid FROM system.tables WHERE name='test';
```

## data check
```bash
~/_builds/Linux/private-ClickHouse/debug/programs/clickhouse disks -C ch-config.xml --disk s3_with_keeper --query "ls --recursive /data"
```
