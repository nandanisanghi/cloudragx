"""Order API (good version). POST /orders: write the order to DynamoDB, publish an event to SQS.

``SLOW_MS`` (optional env var) adds a fixed delay; the "slow-config" fault adds it, restore removes it.
"""

import json
import os
import time
import uuid

import boto3

ddb = boto3.client("dynamodb")
sqs = boto3.client("sqs")
TABLE = os.environ["TABLE_NAME"]
QUEUE = os.environ["QUEUE_URL"]


def handler(event, context):
    slow = int(os.environ.get("SLOW_MS", "0") or 0)
    if slow:
        time.sleep(slow / 1000.0)
    oid = uuid.uuid4().hex
    ddb.put_item(TableName=TABLE, Item={"order_id": {"S": oid}, "status": {"S": "new"},
                                        "ts": {"N": str(int(time.time()))}})
    sqs.send_message(QueueUrl=QUEUE, MessageBody=json.dumps({"order_id": oid}))
    return {"statusCode": 201, "headers": {"content-type": "application/json"}, "body": json.dumps({"order_id": oid})}
