"""Relay between the public URL and the Mac.

The Mac keeps one outbound WebSocket open to API Gateway. Every HTTPS request to the public
URL lands here, is forwarded down that socket, and the Mac's reply comes back up it as
WebSocket messages, which are parked in DynamoDB until the waiting request collects them.
Nothing is stored beyond the few seconds a request takes.
"""
import base64
import hmac
import json
import os
import time
import uuid
import zlib

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

TABLE = boto3.resource("dynamodb").Table(os.environ["TABLE"])
WS = boto3.client("apigatewaymanagementapi", endpoint_url=os.environ["WS_ENDPOINT"])
SECRET = os.environ["RELAY_SECRET"]
CHUNK = 90_000          # API Gateway allows 128 KB per message to the Mac
WAIT_SECONDS = 27       # API Gateway gives up at 30


def handler(event, _context):
    ctx = event.get("requestContext", {})
    if "connectionId" in ctx:
        return websocket(event, ctx)
    return http(event, ctx)


# ---------- The Mac's WebSocket ----------

def websocket(event, ctx):
    conn, route = ctx["connectionId"], ctx.get("routeKey")
    if route == "$connect":
        headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
        given = headers.get("authorization", "")
        if not hmac.compare_digest(given.encode(), f"Bearer {SECRET}".encode()):
            return {"statusCode": 401}
        TABLE.put_item(Item={"pk": "conn", "sk": 0, "id": conn})
        return {"statusCode": 200}
    if route == "$disconnect":
        try:  # only if a newer connection hasn't already replaced it
            TABLE.delete_item(Key={"pk": "conn", "sk": 0}, ConditionExpression="#i = :c",
                              ExpressionAttributeNames={"#i": "id"}, ExpressionAttributeValues={":c": conn})
        except ClientError:
            pass
        return {"statusCode": 200}
    msg = json.loads(event.get("body") or "{}")
    if msg.get("t") == "res":  # one chunk of a reply
        TABLE.put_item(Item={"pk": f"res#{msg['id']}", "sk": int(msg["i"]), "n": int(msg["n"]),
                             "meta": json.dumps(msg.get("meta")), "d": msg.get("d", ""),
                             "ttl": int(time.time()) + 300})
    return {"statusCode": 200}


def connection():
    for _ in range(12):  # the Mac reconnects within a second or two
        item = TABLE.get_item(Key={"pk": "conn", "sk": 0}, ConsistentRead=True).get("Item")
        if item:
            return item["id"]
        time.sleep(0.25)
    return None


# ---------- Public HTTPS requests ----------

def reply(status, message):
    return {"statusCode": status, "headers": {"content-type": "application/json"},
            "body": json.dumps({"error": message})}


def http(event, ctx):
    conn = connection()
    if not conn:
        return reply(503, "The host is offline")
    body = event.get("body") or ""
    raw = base64.b64decode(body) if event.get("isBase64Encoded") else body.encode()
    data = base64.b64encode(zlib.compress(raw, 1)).decode()  # JSON shrinks ~10x: fewer messages
    headers = dict(event.get("headers") or {})
    if event.get("cookies"):
        headers["cookie"] = "; ".join(event["cookies"])
    rid = uuid.uuid4().hex
    meta = {"method": ctx["http"]["method"], "path": event.get("rawPath", "/"),
            "query": event.get("rawQueryString", ""), "headers": headers}
    parts = [data[i:i + CHUNK] for i in range(0, len(data), CHUNK)] or [""]
    try:
        for i, part in enumerate(parts):
            WS.post_to_connection(ConnectionId=conn, Data=json.dumps(
                {"t": "req", "id": rid, "i": i, "n": len(parts), "meta": meta if i == 0 else None, "d": part}))
    except ClientError:
        return reply(503, "The host is offline")

    deadline = time.time() + WAIT_SECONDS
    while time.time() < deadline:
        items = TABLE.query(KeyConditionExpression=Key("pk").eq(f"res#{rid}"), ConsistentRead=True)["Items"]
        if items and len(items) == int(items[0]["n"]):
            break
        time.sleep(0.02)
    else:
        return reply(504, "The host did not answer in time")
    with TABLE.batch_writer() as batch:
        for item in items:
            batch.delete_item(Key={"pk": item["pk"], "sk": item["sk"]})
    items.sort(key=lambda item: int(item["sk"]))
    meta = json.loads(items[0]["meta"])
    content = zlib.decompress(base64.b64decode("".join(item["d"] for item in items)))
    return {"statusCode": meta["status"], "headers": meta["headers"], "cookies": meta["cookies"],
            "body": base64.b64encode(content).decode(), "isBase64Encoded": True}
