cd <minio path>

curl -O https://dl.min.io/server/minio/release/linux-arm64/minio bin/.
curl -O https://dl.min.io/server/minio/release/linux-amd64/minio bin/.
chmod +x bin/minio 

./bin/minio -v
mkdir minio-data
MINIO_ROOT_USER=clickhouse MINIO_ROOT_PASSWORD=clickhouse ./bin/minio server --address ":11111" minio-data


curl -O https://dl.min.io/client/mc/release/linux-arm64/mc bin/.
curl -O https://dl.min.io/client/mc/release/linux-amd64/mc bin/.
chmod +x bin/mc

./bin/mc alias set clickminio http://localhost:11111 clickhouse clickhouse
./bin/mc admin user add clickminio test testtest
./bin/mc admin policy attach clickminio readwrite --user=test ||:
./bin/mc mb --ignore-existing clickminio/test
./bin/mc ls clickminio


clickhouse-client:
CREATE TABLE s3_test_parquet (a Int32, c String) ENGINE = S3('http://localhost:11111/test/a.prqt', access_key_id='clickhouse', secret_access_key='clickhouse', format='Parquet')
INSERT INTO s3_test_parquet SETTINGS s3_truncate_on_insert=1 VALUES (2, '2')
