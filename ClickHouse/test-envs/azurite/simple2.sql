DROP TABLE IF EXISTS test_azure_write;
CREATE TABLE test_azure_write (id UInt64, name String)
-- IceberAzure
ENGINE = AzureBlobStorage(
'http://localhost:10000/devstoreaccount1',
'cont',
'devstoreaccount1',
'Eby8vdM02xNOcqFlqUwJPLlmEtlCDXJ1OUzFT50uSRZ6IFsuFq2UVErCz4I6tq/K1SZFPTOtr/KBHBeksoGMGw==',
'test_output.parquet',
'Parquet'
);
INSERT INTO test_azure_write VALUES (1, 'Alice'), (2, 'Bob'), (3, 'Charlie');
-- Test 2: Read back from Azure
SELECT * FROM test_azure_write ORDER BY id;
-- Test 3: Count rows
SELECT count() FROM test_azure_write;
-- Cleanup
DROP TABLE test_azure_write;
