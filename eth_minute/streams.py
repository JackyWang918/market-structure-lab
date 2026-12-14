import asyncio
import json
import sys
from dataclasses import dataclass
from uuid import uuid4

from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException


@dataclass
class CollectionCounts:
    book_samples: int = 0
    closed_candles: int = 0


async def messages(url: str, label: str):
    delay = 1
    while True:
        try:
            async with connect(url, open_timeout=10, close_timeout=1) as socket:
                session = uuid4().hex
                while True:
                    raw = await asyncio.wait_for(socket.recv(), timeout=10)
                    delay = 1
                    yield session, json.loads(raw)
        except (OSError, WebSocketException, ValueError) as exc:
            print(f"{label}流中断，{delay} 秒后重连：{exc}", file=sys.stderr, flush=True)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)
