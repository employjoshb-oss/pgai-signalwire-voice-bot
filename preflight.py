from __future__ import annotations

import asyncio
import json
import time
import urllib.request
from urllib.parse import urlencode

import websockets

from app.config import get_settings
from app.scenarios import DEFAULT_SCENARIO


def check_public_http() -> None:
    settings = get_settings()

    with urllib.request.urlopen(settings.base_url + "/health", timeout=15) as response:
        payload = json.loads(response.read().decode("utf-8"))
    if payload.get("ok") is not True:
        raise RuntimeError(f"Unexpected /health response: {payload}")
    print("PASS: public HTTPS health endpoint")

    with urllib.request.urlopen(settings.voice_url(DEFAULT_SCENARIO), timeout=15) as response:
        xml = response.read().decode("utf-8")
    required = (
        "<Connect>",
        "<Stream",
        'codec="PCMU@8000h"',
        'realtime="true"',
        "wss://",
        "token=",
    )
    missing = [value for value in required if value not in xml]
    if missing:
        raise RuntimeError("Voice cXML is missing: " + ", ".join(missing))
    print("PASS: protected SignalWire voice cXML")


async def check_public_bridge() -> None:
    settings = get_settings()
    preflight_id = f"preflight-{int(time.time())}"
    media_url = settings.media_ws_url + "?" + urlencode(
        {"token": settings.media_stream_token}
    )

    try:
        async with websockets.connect(
            media_url,
            open_timeout=15,
            close_timeout=10,
            ping_interval=20,
            ping_timeout=20,
        ) as ws:
            await ws.send(
                json.dumps(
                    {"event": "connected", "protocol": "Call", "version": "0.2.0"}
                )
            )
            await ws.send(
                json.dumps(
                    {
                        "event": "start",
                        "sequenceNumber": "1",
                        "start": {
                            "streamSid": preflight_id,
                            "accountSid": "preflight",
                            "callSid": preflight_id,
                            "tracks": ["inbound"],
                            "customParameters": {
                                "scenario": DEFAULT_SCENARIO,
                                "preflight": "true",
                            },
                            "mediaFormat": {
                                "encoding": "audio/x-mulaw",
                                "sampleRate": 8000,
                                "channels": 1,
                            },
                        },
                    }
                )
            )
            await ws.send(json.dumps({"event": "stop", "sequenceNumber": "2"}))

            while True:
                await asyncio.wait_for(ws.recv(), timeout=20)
    except websockets.ConnectionClosed as exc:
        if exc.code not in {1000, 1001}:
            raise RuntimeError(
                f"Bridge closed with code {exc.code}: {exc.reason}. Check the FastAPI terminal."
            ) from exc

    print("PASS: Cloudflare WSS -> FastAPI -> OpenAI Realtime bridge")


async def main() -> None:
    check_public_http()
    await check_public_bridge()
    print("PASS: no phone call was placed")


if __name__ == "__main__":
    asyncio.run(main())
