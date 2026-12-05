"""Order worker: consumes order events from SQS and marks each order processed in DynamoDB."""

import json
import os

import boto3

ddb = boto3.client("dynamodb")
TABLE = os.environ["TABLE_NAME"]


def handler(event, context):
    for rec in event.get("Records", []):
        oid = json.loads(rec["body"])["order_id"]
        ddb.update_item(TableName=TABLE, Key={"order_id": {"S": oid}},
                        UpdateExpression="SET #s = :p", ExpressionAttributeNames={"#s": "status"},
                        ExpressionAttributeValues={":p": {"S": "processed"}})
    return {"processed": len(event.get("Records", []))}
