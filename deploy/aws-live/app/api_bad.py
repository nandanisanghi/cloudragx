"""Order API, broken release used by the "bad-deploy" fault: a new pricing step fails on about 40 % of requests."""

import json
import os
import random
import time
import uuid

import boto3

ddb = boto3.client("dynamodb")
sqs = boto3.client("sqs")
TABLE = os.environ["TABLE_NAME"]
QUEUE = os.environ["QUEUE_URL"]


def price(order_id: str) -> float:
    if random.random() < 0.4:
        raise RuntimeError("pricing v2: discount table missing for region")  # the injected bug
    return 9.99


def handler(event, context):
    slow = int(os.environ.get("SLOW_MS", "0") or 0)
    if slow:
        time.sleep(slow / 1000.0)
    oid = uuid.uuid4().hex
    amount = price(oid)
    ddb.put_item(TableName=TABLE, Item={"order_id": {"S": oid}, "status": {"S": "new"},
                                        "ts": {"N": str(int(time.time()))}, "amount": {"N": str(amount)}})
    sqs.send_message(QueueUrl=QUEUE, MessageBody=json.dumps({"order_id": oid}))
    return {"statusCode": 201, "headers": {"content-type": "application/json"}, "body": json.dumps({"order_id": oid})}
