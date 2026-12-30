"""Connects this Mac out to the AWS relay and answers the requests it forwards.

The relay (relay/lambda_function.py) can't reach a Mac behind a home router, so this agent
dials out over a WebSocket and keeps it open. Each forwarded request is replayed against
the local server on 127.0.0.1 and the reply is sent back up the socket.
"""
import asyncio
import base64
import json
import os
import zlib

import httpx
import websockets

RELAY_URL = os.environ["RELAY_URL"]
RELAY_SECRET = os.environ["RELAY_SECRET"]
LOCAL = f"http://127.0.0.1:{os.environ.get('PORT', '8799')}"
ANSWER_WITHIN = 25       # the relay stops waiting after 27
CHUNK = 20_000           # API Gateway closes the socket on frames over 32 KB
RECONNECT_AFTER = 100 * 60   # API Gateway ends connections after two hours
DROP_REQUEST = {"host", "content-length", "connection", "accept-encoding", "x-amzn-trace-id"}
DROP_RESPONSE = {"content-length", "content-encoding", "transfer-encoding", "connection", "keep-alive"}


async def answer(ws, client: httpx.AsyncClient, meta: dict, body: bytes, rid: str) -> None:
    try:
        headers = {k: v for k, v in meta["headers"].items() if k.lower() not in DROP_REQUEST}
        headers["host"] = meta["headers"].get("host", "")
        url = LOCAL + meta["path"] + ("?" + meta["query"] if meta["query"] else "")
        # httpx's own timeout only counts silence. A reply that keeps trickling would hold its connection for good,
        # and once all of them are held nothing gets through.
        async with asyncio.timeout(ANSWER_WITHIN):
            r = await client.request(meta["method"], url, headers=headers, content=body)
        out: dict[str, str] = {}
        for k, v in r.headers.multi_items():
            k = k.lower()
            if k not in DROP_RESPONSE and k != "set-cookie":
                out[k] = f"{out[k]}, {v}" if k in out else v
        head = {"status": r.status_code, "headers": out, "cookies": r.headers.get_list("set-cookie")}
        data = base64.b64encode(zlib.compress(r.content, 1)).decode()
    except Exception as error:  # the local server is down or too slow
        print("request failed:", meta.get("method"), meta.get("path"), repr(error), flush=True)
        head = {"status": 502, "headers": {"content-type": "application/json"}, "cookies": []}
        data = base64.b64encode(zlib.compress(b'{"error":"The health server on the host is not answering"}')).decode()
    parts = [data[i:i + CHUNK] for i in range(0, len(data), CHUNK)] or [""]
    for i, part in enumerate(parts):
        await ws.send(json.dumps({"t": "res", "id": rid, "i": i, "n": len(parts),
                                  "meta": head if i == 0 else None, "d": part}))


async def serve(ws, client: httpx.AsyncClient) -> None:
    pending: dict[str, dict] = {}
    tasks: set[asyncio.Task] = set()
    async for raw in ws:
        msg = json.loads(raw)
        if msg.get("t") != "req":
            continue
        entry = pending.setdefault(msg["id"], {"parts": {}, "meta": None})
        entry["parts"][msg["i"]] = msg["d"]
        entry["meta"] = msg["meta"] or entry["meta"]
        if len(entry["parts"]) == msg["n"]:
            del pending[msg["id"]]
            body = zlib.decompress(base64.b64decode("".join(entry["parts"][i] for i in range(msg["n"]))))
            task = asyncio.create_task(answer(ws, client, entry["meta"], body, msg["id"]))
            tasks.add(task)
            task.add_done_callback(tasks.discard)


async def keepalive(ws) -> None:
    while True:  # API Gateway drops sockets that are silent for ten minutes
        await asyncio.sleep(240)
        await ws.send('{"t":"ping"}')


async def session(client: httpx.AsyncClient, connected: asyncio.Event) -> None:
    async with websockets.connect(RELAY_URL, additional_headers={"Authorization": f"Bearer {RELAY_SECRET}"},
                                  max_size=4 * 1024 * 1024) as ws:
        print("connected to the relay", flush=True)
        connected.set()
        ping = asyncio.create_task(keepalive(ws))
        try:
            await serve(ws, client)
        finally:
            ping.cancel()


async def main() -> None:
    # No redirects and no automatic decompression surprises: replay requests as they came.
    async with httpx.AsyncClient(timeout=ANSWER_WITHIN, follow_redirects=False) as client:
        current: asyncio.Task | None = None
        while True:
            connected = asyncio.Event()
            fresh = asyncio.create_task(session(client, connected))
            waiter = asyncio.create_task(connected.wait())
            await asyncio.wait({fresh, waiter}, return_when=asyncio.FIRST_COMPLETED)
            waiter.cancel()
            if fresh.done():  # could not connect
                print("relay connection failed:", repr(fresh.exception()), flush=True)
                await asyncio.sleep(5)
                continue
            if current:  # the new socket is up, so the old one can go without a gap
                await asyncio.sleep(5)
                current.cancel()
            current = fresh
            done, _ = await asyncio.wait({current}, timeout=RECONNECT_AFTER)
            if done:
                print("relay connection lost:", repr(current.exception()) if not current.cancelled() else "", flush=True)
                current = None
                await asyncio.sleep(2)


if __name__ == "__main__":
    asyncio.run(main())
