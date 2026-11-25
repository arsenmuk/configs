DROP TABLE IF EXISTS source_table;
DROP TABLE IF EXISTS test_azure_write;

CREATE TABLE source_table (key Int, arr Array(UInt32)) 
ENGINE=MergeTree() 
ORDER BY tuple();

-- Insert some test data
INSERT INTO source_table VALUES (1, [1,2,3]), (2, [4,5,6]), (3, [7,8,9]);

-- Create a table on Azure Blob Storage and write data
CREATE TABLE test_azure_write (key Int, arr Array(UInt32)) 
ENGINE=MergeTree() 
ORDER BY tuple()
SETTINGS
   disk = disk(
       type = object_storage,
       metadata_type = local,
       object_storage_type = azure_blob_storage,
       name = 'azure_dynamic_disk',
       container_name = 'cont',
       endpoint = 'http://127.0.0.1:30000/devstoreaccount1/cont/',
       account_name = 'devstoreaccount1',
       account_key = 'Eby8vdM02xNOcqFlqUwJPLlmEtlCDXJ1OUzFT50uSRZ6IFsuFq2UVErCz4I6tq/K1SZFPTOtr/KBHBeksoGMGw=='
   );

-- Insert data into Azure-backed table
INSERT INTO test_azure_write SELECT * FROM source_table;

SELECT * FROM test_azure_write ORDER BY key;
