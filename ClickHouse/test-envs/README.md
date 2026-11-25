# ClickHouse test environments

Server configs for running a dev build against local storage emulators. Each dir has its own README.

- `simple/`: plain server, local disk.
- `minio/`: S3 disk and named collection on MinIO (default `clickhouse`/`clickhouse` credentials).
- `azurite/`: Azure Blob disk on Azurite (the public Azurite dev account key).
- `iceberg/`: Iceberg tables.
- `smt-simple/`: server + MinIO via docker-compose (S3-backed storage).

Run from the env's dir: `clickhouse server --config-file=ch-config.xml`. Data goes to `./ch-data` (ignored).
