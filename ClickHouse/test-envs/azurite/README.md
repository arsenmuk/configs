
Operate Azurite in docker:
```
AZURITE_PORT=10000 docker compose -f tests/integration/compose/docker_compose_azurite.yml stop
AZURITE_PORT=10000 docker compose -f tests/integration/compose/docker_compose_azurite.yml up -d
```

[NOT SURE IF NEEDED] ?Creating a container via cli?:
curl -X PUT "http://127.0.0.1:10000/devstoreaccount1/mycontainer" \\n  -H "x-ms-date: $(date -u +'%a, %d %b %Y %H:%M:%S GMT')" \\n  -H "x-ms-version: 2021-04-10"
curl -X GET "http://127.0.0.1:10000/devstoreaccount1?comp=list" \\n  -H "x-ms-date: $(date -u +'%a, %d %b %Y %H:%M:%S GMT')" \\n  -H "x-ms-version: 2021-04-10"


Create container 'cont' in Azure
```
python3 << 'EOF'
from azure.storage.blob import BlobServiceClient
import os

# Connect to Azurite
connection_string = "DefaultEndpointsProtocol=http;AccountName=devstoreaccount1;AccountKey=Eby8vdM02xNOcqFlqUwJPLlmEtlCDXJ1OUzFT50uSRZ6IFsuFq2UVErCz4I6tq/K1SZFPTOtr/KBHBeksoGMGw==;BlobEndpoint=http://127.0.0.1:10000/devstoreaccount1;"

blob_service_client = BlobServiceClient.from_connection_string(connection_string)
container_client = blob_service_client.create_container("cont")
EOF
```

Create table in ClickHouse:
```
CREATE TABLE iceberg_azure_test2
(
    `dummy1` Int64,
    `s` String
)
ENGINE = IcebergAzure(
    'DefaultEndpointsProtocol=http;AccountName=devstoreaccount1;AccountKey=Eby8vdM02xNOcqFlqUwJPLlmEtlCDXJ1OUzFT50uSRZ6IFsuFq2UVErCz4I6tq/K1SZFPTOtr/KBHBeksoGMGw==;BlobEndpoint=http://127.0.0.1:10000/devstoreaccount1;',
    'cont2',
    '/test_table/')
```

Insert:
```
INSERT INTO iceberg_azure_test2 SETTINGS allow_experimental_insert_into_iceberg=1 VALUES (1, '1')
```

Select:
```
select * from iceberg_azure_test2
```
