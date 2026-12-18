"""Runs inside the CodeKB image before a negative control: the dropped service's real AWS
endpoint must be unreachable (connection error), never answered. An answer means requests
would leave the machine, so the run must not start.

  python3 e2e_block_check.py bedrock|s3vectors|s3 BUCKET
"""

import sys

import boto3
from botocore.config import Config
from botocore.exceptions import EndpointConnectionError

service, bucket = sys.argv[1], sys.argv[2]
creds = {"region_name": "us-east-1", "aws_access_key_id": "BLOCKCHECK", "aws_secret_access_key": "x"}
retry = Config(retries={"max_attempts": 1}, connect_timeout=3)
if service == "bedrock":
    client = boto3.client("bedrock-runtime", config=retry, **creds)
    call = lambda: client.invoke_model(modelId="block-check", body=b"{}")  # noqa: E731
elif service == "s3vectors":
    client = boto3.client("s3vectors", config=retry, **creds)
    call = lambda: client.list_vector_buckets()  # noqa: E731
else:
    # Same addressing CodeKB's knowledge base manager pins.
    cfg = retry.merge(Config(s3={"addressing_style": "virtual", "us_east_1_regional_endpoint": "regional"}))
    client = boto3.client("s3", config=cfg, **creds)
    call = lambda: client.head_bucket(Bucket=bucket)  # noqa: E731
try:
    call()
except EndpointConnectionError as e:
    print(f"blocked: {e}")
    sys.exit(0)
except Exception as e:  # any reply from AWS means the request left the machine
    print(f"NOT BLOCKED, endpoint answered: {type(e).__name__}: {e}")
    sys.exit(1)
print("NOT BLOCKED, call succeeded")
sys.exit(1)
