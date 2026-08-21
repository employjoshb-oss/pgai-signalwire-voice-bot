from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import secrets
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import websockets
from fastapi import FastAPI, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect

from .call_store import CallStore
from .caller import get_client, place_assessment_call
from .config import (
    ASSESSMENT_NUMBER,
    CALL_CONTROL_HEADER,
    Settings,
    get_settings,
)
from .scenarios import DEFAULT_SCENARIO, build_prompt, get_scenario, scenario_summaries
from .voice_xml import build_voice_xml

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("pgai_voice_bot")

app = FastAPI(title="PGAI SignalWire Patient Bot", version="0.18.0")
store = CallStore("calls")


@dataclass
class PlaybackState:
    item_id: str | None = None
    started_at: float | None = None
    sent_ms: int = 0

    def begin(self, item_id: str | None) -> None:
        if item_id and item_id != self.item_id:
            self.item_id = item_id
            self.started_at = time.monotonic()
            self.sent_ms = 0
        elif self.started_at is None:
            self.started_at = time.monotonic()

    def reset(self) -> None:
        self.item_id = None
        self.started_at = None
        self.sent_ms = 0


PCMU_CHUNK_BYTES = 3200
PCMU_CHUNK_MS = 400
PCMU_CHUNK_SECONDS = PCMU_CHUNK_MS / 1000.0


class OutboundChunkPacer:
    """Send contiguous PCMU audio to SignalWire in ~400 ms chunks.

    SignalWire support suggested testing 3,200-byte PCMU chunks written roughly
    400 ms apart. At 8 kHz PCMU, 3,200 bytes represent exactly 400 ms of audio.
    The v13 800-byte/100 ms experiment increased audible choppiness and queue depth,
    so v14 restores the better-sounding 3,200-byte/400 ms transport while keeping
    the race-free first-turn logic. Audio bytes are preserved exactly; only the
    final chunk may be shorter.
    """

    def __init__(
        self,
        *,
        send_message,
        playback: PlaybackState,
        call_sid: str | None,
        log_events: bool,
        on_chunk_sent=None,
    ) -> None:
        self._send_message = send_message
        self._playback = playback
        self._call_sid = call_sid
        self._log_events = log_events
        self._on_chunk_sent = on_chunk_sent
        self._queue: asyncio.Queue[tuple[int, str | None, bytes] | None] = asyncio.Queue()
        self._residual = bytearray()
        self._residual_item_id: str | None = None
        self._idle = asyncio.Event()
        self._idle.set()
        self._generation = 0
        self._clock_reset = True
        self._next_send_at = 0.0
        self._last_send_at: float | None = None
        self._clock_item_id: str | None = None
        self.deadline_lateness_ms: list[int] = []
        self.clock_reanchors = 0
        self.chunks_sent = 0
        self.full_chunks_sent = 0
        self.partial_chunks_sent = 0
        self.max_queue_chunks = 0
        self.send_intervals_ms: list[int] = []

    async def enqueue_delta(self, base64_audio: str, item_id: str | None) -> None:
        try:
            raw = base64.b64decode(base64_audio, validate=False)
        except Exception as exc:
            if self._log_events and self._call_sid:
                store.append_event(
                    self._call_sid,
                    "bridge.audio_decode_error",
                    {"message": str(exc)},
                )
            return
        if not raw:
            return

        if self._residual_item_id not in {None, item_id} and self._residual:
            await self.flush(self._residual_item_id)
        self._residual_item_id = item_id
        self._residual.extend(raw)
        self._idle.clear()

        while len(self._residual) >= PCMU_CHUNK_BYTES:
            chunk = bytes(self._residual[:PCMU_CHUNK_BYTES])
            del self._residual[:PCMU_CHUNK_BYTES]
            await self._queue.put((self._generation, item_id, chunk))
            self.max_queue_chunks = max(self.max_queue_chunks, self._queue.qsize())

    async def flush(self, item_id: str | None = None) -> None:
        if self._residual:
            # Do not pad the final chunk. Padding changes the generated audio and
            # adds artificial silence; SignalWire can play a shorter final chunk.
            chunk = bytes(self._residual)
            await self._queue.put(
                (self._generation, item_id or self._residual_item_id, chunk)
            )
            self.max_queue_chunks = max(self.max_queue_chunks, self._queue.qsize())
            self._residual.clear()
        self._residual_item_id = None
        if self._queue.empty():
            self._idle.set()

    async def clear(self) -> int:
        """Drop audio not yet handed to SignalWire after a practice interruption."""
        dropped = len(self._residual)
        self._residual.clear()
        self._residual_item_id = None
        while True:
            try:
                queued = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if queued is not None:
                dropped += len(queued[2])
            self._queue.task_done()
        self._generation += 1
        self._clock_reset = True
        self._clock_item_id = None
        self._idle.set()
        return dropped

    async def wait_idle(self, timeout: float = 8.0) -> bool:
        try:
            await asyncio.wait_for(self._idle.wait(), timeout=timeout)
            return True
        except asyncio.TimeoutError:
            return False

    async def run(self) -> None:
        while True:
            queued = await self._queue.get()
            if queued is None:
                self._queue.task_done()
                return

            generation, item_id, chunk = queued
            now = time.monotonic()

            # Anchor each response item to one monotonic playback clock.  The old
            # pacer scheduled the next chunk from the *actual* previous send time,
            # so ordinary Windows/asyncio wake-up overshoot (for example 406 ms
            # instead of 400 ms) accumulated across an utterance.  Here the next
            # deadline advances from the planned deadline instead.
            if self._clock_reset or item_id != self._clock_item_id:
                target_send_at = now
                self._clock_reset = False
                self._clock_item_id = item_id
            else:
                target_send_at = self._next_send_at

            delay = target_send_at - now
            if delay > 0:
                await asyncio.sleep(delay)

            # The practice may start speaking while this chunk is waiting. Do not
            # leak stale patient audio after a local/SignalWire clear.
            if generation != self._generation:
                self._queue.task_done()
                continue

            send_started = time.monotonic()
            lateness_ms = max(0, round((send_started - target_send_at) * 1000))
            self.deadline_lateness_ms.append(lateness_ms)
            interval_ms = None
            if self._last_send_at is not None:
                interval_ms = max(0, round((send_started - self._last_send_at) * 1000))
                self.send_intervals_ms.append(interval_ms)

            self._playback.begin(item_id)
            await self._send_message(
                {
                    "event": "media",
                    "media": {
                        "payload": base64.b64encode(chunk).decode("ascii")
                    },
                }
            )
            duration_ms = max(1, round(len(chunk) / 8))
            self._playback.sent_ms += duration_ms
            self.chunks_sent += 1
            if len(chunk) == PCMU_CHUNK_BYTES:
                self.full_chunks_sent += 1
            else:
                self.partial_chunks_sent += 1

            if self._log_events and self._call_sid:
                store.append_event(
                    self._call_sid,
                    "bridge.audio_chunk_sent",
                    {
                        "chunk_index": self.chunks_sent,
                        "item_id": item_id,
                        "bytes": len(chunk),
                        "audio_ms": duration_ms,
                        "interval_since_previous_send_ms": interval_ms,
                        "queued_chunks_after_send": self._queue.qsize(),
                    },
                )

            if self._on_chunk_sent is not None:
                result = self._on_chunk_sent(
                    {
                        "chunk_index": self.chunks_sent,
                        "item_id": item_id,
                        "bytes": len(chunk),
                        "audio_ms": duration_ms,
                        "interval_since_previous_send_ms": interval_ms,
                    }
                )
                if asyncio.iscoroutine(result):
                    await result

            self._last_send_at = send_started
            # Advance from the planned deadline, not the actual wake-up time. This
            # cancels small scheduler drift instead of compounding it. If the event
            # loop misses a deadline by more than 40 ms, re-anchor rather than
            # trying to catch up with an unnaturally compressed next chunk.
            if lateness_ms > 40:
                self.clock_reanchors += 1
                self._next_send_at = send_started + (duration_ms / 1000.0)
            else:
                self._next_send_at = target_send_at + (duration_ms / 1000.0)
            self._queue.task_done()

            if self._queue.empty() and not self._residual:
                self._idle.set()

    async def close(self) -> None:
        await self.flush()
        await self._queue.put(None)


def _token_matches(provided: str | None, expected: str) -> bool:
    return bool(provided) and secrets.compare_digest(provided, expected)


def _require_webhook_token(provided: str | None, settings: Settings) -> None:
    if not _token_matches(provided, settings.webhook_token):
        raise HTTPException(status_code=403, detail="Invalid webhook token")


def _call_sid_from_result(result: Any) -> str:
    if isinstance(result, dict):
        sid = result.get("sid") or result.get("call_sid")
    else:
        sid = getattr(result, "sid", None)
    return str(sid or result)


def _openai_url(settings: Settings) -> str:
    return "wss://api.openai.com/v1/realtime?" + urlencode(
        {"model": settings.openai_realtime_model}
    )


def _turn_detection(create_response: bool) -> dict[str, Any]:
    # Use predictable silence-based VAD for telephony. The previous semantic-VAD
    # configuration could wait several seconds after a complete practice-agent
    # sentence. A 500 ms silence window is fast enough for natural phone timing.
    # The 0.65 threshold is intentionally more conservative for telephony so
    # low-level line/comfort noise is less likely to hold a speech turn open.
    return {
        "type": "server_vad",
        "threshold": 0.65,
        "prefix_padding_ms": 300,
        "silence_duration_ms": 500,
        "create_response": create_response,
        "interrupt_response": True,
    }


def session_update(
    settings: Settings,
    scenario_name: str,
    *,
    create_response: bool = False,
) -> dict[str, Any]:
    return {
        "type": "session.update",
        "session": {
            "type": "realtime",
            "output_modalities": ["audio"],
            "instructions": build_prompt(scenario_name),
            "audio": {
                "input": {
                    "format": {"type": "audio/pcmu"},
                    "transcription": {
                        "model": settings.openai_transcription_model,
                        "language": "en",
                    },
                    "turn_detection": _turn_detection(create_response),
                },
                "output": {
                    "format": {"type": "audio/pcmu"},
                    "voice": settings.openai_voice,
                    "speed": 1.0,
                },
            },
        },
    }


def _looks_like_conversational_greeting(transcript: str) -> bool:
    text = " ".join(transcript.lower().split())
    cues = (
        "how may i help",
        "how can i help",
        "how may we help",
        "how can we help",
        "how may i assist",
        "how can i assist",
        "what can i help",
        "what can we help",
        "what brings you",
        "what are you calling about",
        "how can i direct your call",
    )
    return any(cue in text for cue in cues)


def _initial_response_instruction(scenario_name: str) -> str:
    scenario = get_scenario(scenario_name)
    return (
        'You are the patient. ENGLISH ONLY. For this first turn, say exactly '
        f'this sentence and nothing else: "{scenario.opening_line}" '
        'Do not translate it. Do not add commentary or meta-instructions. '
        'Do not infer or mention any symptom, body part, or reason for calling '
        'that is not already present in that exact sentence.'
    )


def _patient_said_goodbye(transcript: str) -> bool:
    text = " ".join(transcript.lower().replace("’", "'").split())
    endings = (
        "goodbye",
        "good bye",
        "bye",
        "bye!",
        "take care",
        "have a great day",
        "have a good day",
    )
    return any(ending in text for ending in endings)


async def _hangup_signalwire_call(
    settings: Settings,
    call_sid: str,
    *,
    reason: str,
) -> None:
    """Best-effort completion of a live SignalWire call.

    This is deliberately idempotent: if the practice has already ended the
    call, there is nothing to do.
    """

    def stop_call() -> str:
        client = get_client(settings)
        call = client.compat.calls.get(call_sid)
        if isinstance(call, dict):
            status = str(call.get("status") or "").lower()
        else:
            status = str(getattr(call, "status", "") or "").lower()
        if status == "completed":
            return "already-completed"
        client.compat.calls.update(call_sid, Status="completed")
        return "hangup-requested"

    try:
        result = await asyncio.to_thread(stop_call)
        store.append_event(
            call_sid,
            "bridge.hangup",
            {"reason": reason, "result": result},
        )
        logger.info("SignalWire hangup for %s: %s (%s)", call_sid, result, reason)
    except Exception as exc:
        # The call may have completed between GET and UPDATE. Do not turn a
        # harmless race into a media-bridge failure.
        store.append_event(
            call_sid,
            "bridge.hangup_error",
            {"reason": reason, "message": str(exc)},
        )
        logger.warning("SignalWire hangup failed for %s: %s", call_sid, exc)


@app.get("/health")
async def health() -> dict[str, Any]:
    return {"ok": True, "service": "pgai-signalwire-bot", "version": app.version}


@app.get("/scenarios")
async def scenarios() -> dict[str, Any]:
    return {"default": DEFAULT_SCENARIO, "scenarios": scenario_summaries()}


@app.api_route("/voice", methods=["GET", "POST"])
async def voice(
    token: str | None = Query(default=None),
    scenario: str = Query(default=DEFAULT_SCENARIO),
) -> Response:
    settings = get_settings()
    _require_webhook_token(token, settings)
    try:
        xml = build_voice_xml(settings, scenario)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return Response(content=xml, media_type="application/xml")


@app.post("/call")
async def call(
    request: Request,
    scenario: str = Query(default=DEFAULT_SCENARIO),
) -> dict[str, Any]:
    settings = get_settings()
    if not _token_matches(request.headers.get(CALL_CONTROL_HEADER), settings.call_control_token):
        raise HTTPException(status_code=403, detail="Invalid call-control token")

    try:
        selected = get_scenario(scenario)
        result = await asyncio.to_thread(place_assessment_call, settings, scenario)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("SignalWire call creation failed")
        raise HTTPException(
            status_code=502,
            detail="SignalWire call creation failed. Check the server log for details.",
        ) from exc

    call_sid = _call_sid_from_result(result)
    store.merge_metadata(
        call_sid,
        {
            "call_sid": call_sid,
            "scenario": scenario,
            "scenario_name": selected.name,
            "to": ASSESSMENT_NUMBER,
            "from": settings.signalwire_from_number,
            "openai_model": settings.openai_realtime_model,
            "status": "created",
        },
    )
    return {
        "ok": True,
        "call_sid": call_sid,
        "scenario": scenario,
        "to": ASSESSMENT_NUMBER,
    }


async def _request_payload(request: Request) -> dict[str, Any]:
    content_type = request.headers.get("content-type", "")
    if "application/json" in content_type:
        value = await request.json()
        return dict(value) if isinstance(value, dict) else {"value": value}

    form = await request.form()
    return {str(key): str(value) for key, value in form.multi_items()}


@app.api_route("/callbacks/call-status", methods=["GET", "POST"])
async def call_status_callback(
    request: Request,
    token: str | None = Query(default=None),
) -> Response:
    settings = get_settings()
    _require_webhook_token(token, settings)
    payload = await _request_payload(request)
    call_sid = str(payload.get("CallSid") or payload.get("call_sid") or "unmatched-call")
    store.append_event(call_sid, "signalwire.call_status", payload)
    store.merge_metadata(
        call_sid,
        {
            "status": payload.get("CallStatus") or payload.get("status"),
            "call_status_callback": payload,
        },
    )
    return Response(status_code=204)


@app.api_route("/callbacks/recording-status", methods=["GET", "POST"])
async def recording_status_callback(
    request: Request,
    token: str | None = Query(default=None),
) -> Response:
    settings = get_settings()
    _require_webhook_token(token, settings)
    payload = await _request_payload(request)
    call_sid = str(payload.get("CallSid") or payload.get("call_sid") or "unmatched-recording")
    store.append_event(call_sid, "signalwire.recording_status", payload)
    store.merge_metadata(
        call_sid,
        {
            "recording_sid": payload.get("RecordingSid") or payload.get("recording_sid"),
            "recording_url": payload.get("RecordingUrl") or payload.get("recording_url"),
            "recording_status": payload.get("RecordingStatus") or payload.get("recording_status"),
            "recording_duration": payload.get("RecordingDuration")
            or payload.get("recording_duration"),
            # A completed recording is emitted after the call has ended. Keep local
            # metadata useful even when the separate call-status callback is delayed
            # or omitted by the provider.
            "status": (
                "completed"
                if str(payload.get("RecordingStatus") or payload.get("recording_status") or "").lower()
                == "completed"
                else None
            ),
        },
    )
    return Response(status_code=204)


@app.api_route("/callbacks/stream-status", methods=["GET", "POST"])
async def stream_status_callback(
    request: Request,
    token: str | None = Query(default=None),
) -> Response:
    settings = get_settings()
    _require_webhook_token(token, settings)
    payload = await _request_payload(request)
    call_sid = str(payload.get("CallSid") or payload.get("call_sid") or "unmatched-stream")
    store.append_event(call_sid, "signalwire.stream_status", payload)
    return Response(status_code=204)


async def _receive_start(sw: WebSocket) -> dict[str, Any]:
    deadline = time.monotonic() + 12.0
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("SignalWire did not send a start event")
        raw = await asyncio.wait_for(sw.receive_text(), timeout=remaining)
        event = json.loads(raw)
        kind = event.get("event")
        if kind == "start":
            return event
        if kind == "stop":
            raise RuntimeError("SignalWire stopped the stream before sending start")


async def _wait_for_openai_session(oa: Any, call_sid: str | None) -> None:
    deadline = time.monotonic() + 12.0
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("OpenAI did not confirm the Realtime session update")
        raw = await asyncio.wait_for(oa.recv(), timeout=remaining)
        event = json.loads(raw)
        kind = event.get("type")
        if call_sid:
            if kind in {"session.created", "session.updated", "error"}:
                store.append_event(call_sid, f"openai.{kind}", event)
        if kind == "session.updated":
            return
        if kind == "error":
            message = event.get("error", {}).get("message") or "Unknown OpenAI Realtime error"
            raise RuntimeError(str(message))


def _pcmu_duration_ms(base64_audio: str) -> int:
    try:
        byte_count = len(base64.b64decode(base64_audio, validate=False))
    except Exception:
        return 0
    # G.711 PCMU at 8 kHz is one byte per sample: eight bytes per millisecond.
    return max(0, round(byte_count / 8))


@app.websocket("/media-stream")
async def media_stream(sw: WebSocket) -> None:
    settings = get_settings()
    # SignalWire supports Bearer authentication on the WebSocket upgrade, but
    # some tunnel/proxy combinations can interfere with that header. Accept a
    # cryptographically-random query token as the primary path and retain
    # Bearer auth for compatibility/preflight.
    query_token = sw.query_params.get("token")
    authorization = sw.headers.get("authorization")
    expected_header = f"Bearer {settings.media_stream_token}"
    query_ok = bool(query_token) and secrets.compare_digest(
        query_token, settings.media_stream_token
    )
    header_ok = bool(authorization) and secrets.compare_digest(
        authorization, expected_header
    )
    if not (query_ok or header_ok):
        logger.warning(
            "Rejected media stream: query_token=%s authorization_header=%s",
            "present" if query_token else "missing",
            "present" if authorization else "missing",
        )
        await sw.close(code=1008, reason="Unauthorized media stream")
        return

    await sw.accept()
    call_sid: str | None = None
    is_preflight = False

    try:
        start_event = await _receive_start(sw)
        stream_started_monotonic = time.monotonic()
        start = start_event.get("start", {})
        stream_sid = str(start.get("streamSid") or start_event.get("streamSid") or "")
        call_sid = str(start.get("callSid") or f"unknown-{int(time.time())}")
        custom = start.get("customParameters") or {}
        scenario_name = str(custom.get("scenario") or DEFAULT_SCENARIO)
        is_preflight = str(custom.get("preflight", "false")).lower() == "true"
        scenario = get_scenario(scenario_name)

        media_format = start.get("mediaFormat") or {}
        encoding = str(media_format.get("encoding") or "").lower()
        sample_rate = int(media_format.get("sampleRate") or 0)
        if encoding not in {"audio/x-mulaw", "audio/pcmu"} or sample_rate != 8000:
            raise RuntimeError(
                f"Unexpected SignalWire media format: {encoding or 'unknown'} at {sample_rate} Hz"
            )
        if not stream_sid:
            raise RuntimeError("SignalWire start event did not include streamSid")

        if not is_preflight:
            store.merge_metadata(
                call_sid,
                {
                    "call_sid": call_sid,
                    "stream_sid": stream_sid,
                    "scenario": scenario_name,
                    "media_format": media_format,
                    "openai_model": settings.openai_realtime_model,
                },
            )
            store.append_event(call_sid, "signalwire.start", start_event)

        openai_headers = {
            "Authorization": f"Bearer {settings.openai_api_key}",
            "OpenAI-Safety-Identifier": "pgai-challenge-patient-simulator",
        }

        async with websockets.connect(
            _openai_url(settings),
            additional_headers=openai_headers,
            ping_interval=20,
            ping_timeout=20,
            close_timeout=5,
            max_size=None,
        ) as oa:
            # Start in listen-only mode. The practice line begins with prerecorded
            # disclosures/IVR audio; allowing automatic responses immediately is what
            # caused early "Hi there" / Spanish replies in our first QA calls.
            await oa.send(
                json.dumps(
                    session_update(
                        settings,
                        scenario_name,
                        create_response=False,
                    )
                )
            )
            await _wait_for_openai_session(oa, None if is_preflight else call_sid)

            playback = PlaybackState()
            sw_send_lock = asyncio.Lock()

            async def send_signalwire(message: dict[str, Any]) -> None:
                payload = dict(message)
                payload.setdefault("streamSid", stream_sid)
                async with sw_send_lock:
                    await sw.send_text(json.dumps(payload))

            playback_latency_pending = False

            async def on_audio_chunk_sent(_info: dict[str, Any]) -> None:
                nonlocal playback_latency_pending
                if (
                    playback_latency_pending
                    and practice_speech_stopped_at is not None
                    and not is_preflight
                    and call_sid
                ):
                    latency_ms = max(
                        0,
                        round((time.monotonic() - practice_speech_stopped_at) * 1000),
                    )
                    playback_latency_pending = False
                    store.append_event(
                        call_sid,
                        "bridge.playback_latency",
                        {"speech_stop_to_first_signalwire_chunk_ms": latency_ms},
                    )

            audio_pacer = OutboundChunkPacer(
                send_message=send_signalwire,
                playback=playback,
                call_sid=call_sid,
                log_events=(not is_preflight and bool(call_sid)),
                on_chunk_sent=on_audio_chunk_sent,
            )
            pacer_task = asyncio.create_task(
                audio_pacer.run(), name=f"audio-chunk-pacer-{call_sid}"
            )

            last_output_item_id: str | None = None
            conversation_gate_open = asyncio.Event()
            gate_lock = asyncio.Lock()
            startup_item_ids: list[str] = []
            startup_speech_items: list[tuple[str, float]] = []
            startup_transcript_parts: dict[str, str] = {}
            startup_fallback_task: asyncio.Task[Any] | None = None
            auto_response_enabled = False
            opening_response_pending = False
            final_mark_received = asyncio.Event()
            final_mark_name: str | None = None

            # Transcript callbacks can arrive out of order relative to the audio.
            # Track the audio-turn order at speech/output start so the markdown can
            # be rebuilt in conversational order instead of callback-arrival order.
            turn_sequence = 0
            item_turn_order: dict[str, int] = {}

            # Measure practice-speech-stop -> first patient-audio latency. This is
            # written to events.jsonl so QA can tune timing using data, not guesses.
            practice_speech_started_at: float | None = None
            practice_speech_stopped_at: float | None = None
            response_latency_pending = False

            async def enable_conversation(
                reason: str,
                trigger_transcript: str = "",
                trigger_item_id: str = "",
            ) -> None:
                """Open the conversation and request one deterministic first turn."""
                nonlocal opening_response_pending
                async with gate_lock:
                    if conversation_gate_open.is_set():
                        return

                    # Delete only the prerecorded startup/IVR turns. Preserve the
                    # actual conversational greeting that opened the gate so the
                    # patient's first turn is grounded in the real dialogue.
                    seen: set[str] = set()
                    for item_id in startup_item_ids:
                        if not item_id or item_id in seen or item_id == trigger_item_id:
                            continue
                        seen.add(item_id)
                        await oa.send(
                            json.dumps(
                                {
                                    "type": "conversation.item.delete",
                                    "item_id": item_id,
                                }
                            )
                        )

                    # Keep automatic VAD responses disabled for this first turn.
                    # v12 enabled them before sending response.create, which could
                    # race and produce a generic/meta response before the exact
                    # scenario opener. The manual first response is now the only
                    # response that can be created here.
                    conversation_gate_open.set()
                    opening_response_pending = True
                    await oa.send(
                        json.dumps(
                            {
                                "type": "response.create",
                                "response": {
                                    "instructions": _initial_response_instruction(
                                        scenario_name
                                    )
                                },
                            }
                        )
                    )

                    if not is_preflight and call_sid:
                        store.append_event(
                            call_sid,
                            "bridge.conversation_gate_open",
                            {
                                "reason": reason,
                                "trigger_transcript": trigger_transcript,
                                "trigger_item_id": trigger_item_id,
                                "startup_items_scrubbed": len(seen),
                                "opening_line": scenario.opening_line,
                                "automatic_responses_enabled": False,
                                "response_requested_immediately": True,
                            },
                        )

            # Primary startup path is still transcript-based. However, input
            # transcription is asynchronous and can occasionally fail to emit a
            # completed event. A guarded fallback is armed only for a *later* speech
            # item that begins well after the initial IVR window, and only after at
            # least one earlier startup speech item was observed. This prevents a
            # missing ASR callback from producing a completely silent patient while
            # avoiding the old fixed timer that could fire during the Spanish menu.
            async def guarded_startup_audio_fallback(
                trigger_item_id: str,
                trigger_elapsed_s: float,
            ) -> None:
                await asyncio.sleep(4.0)
                if conversation_gate_open.is_set():
                    return
                if not is_preflight and call_sid:
                    store.append_event(
                        call_sid,
                        "bridge.startup_audio_fallback",
                        {
                            "trigger_item_id": trigger_item_id,
                            "trigger_elapsed_seconds": round(trigger_elapsed_s, 3),
                            "startup_speech_items": len(startup_speech_items),
                            "grace_seconds": 4.0,
                        },
                    )
                await enable_conversation(
                    "startup_audio_fallback",
                    trigger_item_id=trigger_item_id,
                )

            async def signalwire_to_openai() -> None:
                nonlocal final_mark_name
                while True:
                    raw = await sw.receive_text()
                    event = json.loads(raw)
                    kind = event.get("event")
                    if kind == "media":
                        payload = event.get("media", {}).get("payload")
                        if payload:
                            await oa.send(
                                json.dumps(
                                    {
                                        "type": "input_audio_buffer.append",
                                        "audio": payload,
                                    }
                                )
                            )
                    elif kind == "mark":
                        mark_name = str(event.get("mark", {}).get("name") or "")
                        if final_mark_name and mark_name == final_mark_name:
                            final_mark_received.set()
                            if not is_preflight and call_sid:
                                store.append_event(
                                    call_sid,
                                    "bridge.final_playback_confirmed",
                                    {"mark": mark_name},
                                )
                    elif kind == "stop":
                        if not is_preflight and call_sid:
                            store.append_event(call_sid, "signalwire.stop", event)
                        return

            async def openai_to_signalwire() -> None:
                nonlocal last_output_item_id, final_mark_name, turn_sequence
                nonlocal practice_speech_started_at, practice_speech_stopped_at
                nonlocal response_latency_pending
                nonlocal playback_latency_pending
                nonlocal auto_response_enabled, opening_response_pending
                nonlocal startup_fallback_task
                async for raw in oa:
                    event = json.loads(raw)
                    kind = str(event.get("type") or "")

                    practice_transcript = ""
                    patient_transcript = ""
                    startup_partial_transcript = ""
                    if kind == "conversation.item.input_audio_transcription.delta":
                        item_id = str(event.get("item_id") or "")
                        delta = str(event.get("delta") or "")
                        if item_id and delta and not conversation_gate_open.is_set():
                            startup_transcript_parts[item_id] = (
                                startup_transcript_parts.get(item_id, "") + delta
                            )
                            startup_partial_transcript = startup_transcript_parts[item_id].strip()
                    elif kind == "conversation.item.input_audio_transcription.completed":
                        item_id = str(event.get("item_id") or "")
                        practice_transcript = str(event.get("transcript") or "").strip()
                        if item_id:
                            startup_transcript_parts.pop(item_id, None)
                            if not conversation_gate_open.is_set() and item_id not in startup_item_ids:
                                startup_item_ids.append(item_id)
                    elif kind == "response.output_audio_transcript.done":
                        patient_transcript = str(event.get("transcript") or "").strip()

                    if not is_preflight and call_sid:
                        if practice_transcript:
                            store.append_transcript(
                                call_sid,
                                "PRACTICE_AGENT",
                                practice_transcript,
                                kind,
                                event.get("item_id"),
                                sequence=item_turn_order.get(str(event.get("item_id") or "")),
                            )
                        elif patient_transcript:
                            store.append_transcript(
                                call_sid,
                                "PATIENT_BOT",
                                patient_transcript,
                                kind,
                                event.get("item_id"),
                                sequence=item_turn_order.get(str(event.get("item_id") or "")),
                            )
                        elif kind in {
                            "error",
                            "session.updated",
                            "response.created",
                            "response.done",
                            "response.output_audio.done",
                            "input_audio_buffer.speech_started",
                            "input_audio_buffer.speech_stopped",
                            "conversation.item.truncated",
                            "conversation.item.input_audio_transcription.failed",
                        }:
                            store.append_event(call_sid, f"openai.{kind}", event)

                    if (
                        startup_partial_transcript
                        and not conversation_gate_open.is_set()
                        and _looks_like_conversational_greeting(startup_partial_transcript)
                    ):
                        await enable_conversation(
                            "practice_greeting_transcription_delta",
                            startup_partial_transcript,
                            str(event.get("item_id") or ""),
                        )

                    if (
                        practice_transcript
                        and not conversation_gate_open.is_set()
                        and _looks_like_conversational_greeting(practice_transcript)
                    ):
                        await enable_conversation(
                            "practice_greeting",
                            practice_transcript,
                            str(event.get("item_id") or ""),
                        )

                    if (
                        kind == "response.done"
                        and opening_response_pending
                        and not auto_response_enabled
                    ):
                        response = event.get("response") or {}
                        if response.get("status") == "completed":
                            # The deterministic opener finished successfully. Enable
                            # normal VAD-created replies only now, after the race-prone
                            # startup turn is completely over.
                            await oa.send(
                                json.dumps(
                                    session_update(
                                        settings,
                                        scenario_name,
                                        create_response=True,
                                    )
                                )
                            )
                            opening_response_pending = False
                            auto_response_enabled = True
                            if not is_preflight and call_sid:
                                store.append_event(
                                    call_sid,
                                    "bridge.automatic_responses_enabled",
                                    {"after_opening_response": True},
                                )

                    if kind == "response.output_item.added":
                        item = event.get("item") or {}
                        if item.get("type") == "message":
                            output_item_id = str(item.get("id") or "")
                            last_output_item_id = output_item_id or last_output_item_id
                            if output_item_id and output_item_id not in item_turn_order:
                                turn_sequence += 1
                                item_turn_order[output_item_id] = turn_sequence

                    elif kind == "response.output_audio.delta":
                        audio = event.get("delta")
                        item_id = event.get("item_id") or last_output_item_id
                        if audio:
                            if response_latency_pending and practice_speech_stopped_at is not None:
                                latency_ms = max(
                                    0,
                                    round((time.monotonic() - practice_speech_stopped_at) * 1000),
                                )
                                response_latency_pending = False
                                if not is_preflight and call_sid:
                                    store.append_event(
                                        call_sid,
                                        "bridge.response_latency",
                                        {"speech_stop_to_first_patient_audio_ms": latency_ms},
                                    )
                            await audio_pacer.enqueue_delta(
                                str(audio),
                                str(item_id or "") or None,
                            )

                    elif kind == "response.output_audio.done":
                        await audio_pacer.flush(last_output_item_id)

                    elif kind == "input_audio_buffer.speech_started":
                        practice_speech_started_at = time.monotonic()
                        input_item_id = str(event.get("item_id") or "")
                        if input_item_id and input_item_id not in item_turn_order:
                            turn_sequence += 1
                            item_turn_order[input_item_id] = turn_sequence

                        if not conversation_gate_open.is_set() and input_item_id:
                            elapsed_s = max(
                                0.0, time.monotonic() - stream_started_monotonic
                            )
                            prior_distinct_items = {
                                item for item, _elapsed in startup_speech_items
                            }
                            if input_item_id not in prior_distinct_items:
                                startup_speech_items.append((input_item_id, elapsed_s))
                            if input_item_id not in startup_item_ids:
                                startup_item_ids.append(input_item_id)

                            # The fixed challenge line normally finishes its initial
                            # disclosure/language prompt before this point. Require a
                            # later startup item plus >=6.5 s elapsed so the fallback
                            # cannot fire on the first prerecorded prompt.
                            if (
                                elapsed_s >= 6.5
                                and len(prior_distinct_items) >= 1
                                and (
                                    startup_fallback_task is None
                                    or startup_fallback_task.done()
                                )
                            ):
                                startup_fallback_task = asyncio.create_task(
                                    guarded_startup_audio_fallback(
                                        input_item_id, elapsed_s
                                    ),
                                    name=f"startup-gate-fallback-{call_sid}",
                                )
                                if not is_preflight and call_sid:
                                    store.append_event(
                                        call_sid,
                                        "bridge.startup_audio_fallback_armed",
                                        {
                                            "trigger_item_id": input_item_id,
                                            "trigger_elapsed_seconds": round(elapsed_s, 3),
                                            "prior_startup_items": len(prior_distinct_items),
                                            "grace_seconds": 4.0,
                                        },
                                    )

                        # SignalWire may still have patient audio queued even after
                        # OpenAI cancels its response. Clear that queue immediately
                        # so the practice does not hear a chopped-off tail.
                        dropped_audio_bytes = await audio_pacer.clear()
                        await send_signalwire({"event": "clear"})
                        if playback.item_id and playback.started_at is not None:
                            elapsed_ms = max(
                                0,
                                int((time.monotonic() - playback.started_at) * 1000),
                            )
                            heard_ms = min(playback.sent_ms, elapsed_ms)
                            await oa.send(
                                json.dumps(
                                    {
                                        "type": "conversation.item.truncate",
                                        "item_id": playback.item_id,
                                        "content_index": 0,
                                        "audio_end_ms": heard_ms,
                                    }
                                )
                            )
                            if not is_preflight and call_sid:
                                store.append_event(
                                    call_sid,
                                    "bridge.barge_in",
                                    {
                                        "item_id": playback.item_id,
                                        "audio_sent_ms": playback.sent_ms,
                                        "estimated_heard_ms": heard_ms,
                                        "locally_dropped_audio_bytes": dropped_audio_bytes,
                                    },
                                )
                        playback.reset()

                    elif kind == "input_audio_buffer.speech_stopped":
                        practice_speech_stopped_at = time.monotonic()
                        if practice_speech_started_at is not None and not is_preflight and call_sid:
                            vad_open_ms = max(0, int((practice_speech_stopped_at - practice_speech_started_at) * 1000))
                            store.append_event(
                                call_sid,
                                "bridge.practice_vad_turn_duration",
                                {"speech_open_ms": vad_open_ms},
                            )
                        practice_speech_started_at = None
                        response_latency_pending = conversation_gate_open.is_set()
                        playback_latency_pending = conversation_gate_open.is_set()

                    elif kind == "response.output_audio_transcript.done":
                        if (
                            patient_transcript
                            and _patient_said_goodbye(patient_transcript)
                            and call_sid
                            and not is_preflight
                        ):
                            # Put the final mark behind every locally queued
                            # audio chunk so SignalWire acknowledges it only after
                            # the complete goodbye has played.
                            await audio_pacer.flush(last_output_item_id)
                            pacer_drained = await audio_pacer.wait_idle(timeout=8.0)
                            if not pacer_drained:
                                store.append_event(
                                    call_sid,
                                    "bridge.audio_pacer_drain_timeout",
                                    {"chunks_sent": audio_pacer.chunks_sent},
                                )
                            final_mark_name = f"final-goodbye-{int(time.time() * 1000)}"
                            final_mark_received.clear()
                            await send_signalwire(
                                {
                                    "event": "mark",
                                    "mark": {"name": final_mark_name},
                                }
                            )
                            store.append_event(
                                call_sid,
                                "bridge.patient_goodbye",
                                {
                                    "transcript": patient_transcript,
                                    "mark": final_mark_name,
                                },
                            )
                            try:
                                await asyncio.wait_for(
                                    final_mark_received.wait(),
                                    timeout=5.0,
                                )
                            except asyncio.TimeoutError:
                                store.append_event(
                                    call_sid,
                                    "bridge.final_playback_timeout",
                                    {"mark": final_mark_name},
                                )
                            await _hangup_signalwire_call(
                                settings,
                                call_sid,
                                reason="patient_goodbye",
                            )
                            return

                    elif kind == "error":
                        logger.error("OpenAI Realtime error for %s: %s", call_sid, event)

            try:
                receiver = asyncio.create_task(
                    signalwire_to_openai(), name=f"sw-to-openai-{call_sid}"
                )
                sender = asyncio.create_task(
                    openai_to_signalwire(), name=f"openai-to-sw-{call_sid}"
                )
                tasks = {receiver, sender}
                done, pending = await asyncio.wait(
                    tasks,
                    timeout=settings.max_call_seconds,
                    return_when=asyncio.FIRST_COMPLETED,
                )

                if not is_preflight and call_sid:
                    store.append_event(
                        call_sid,
                        "bridge.task_completion",
                        {
                            "done": [task.get_name() for task in done],
                            "pending": [task.get_name() for task in pending],
                            "openai_close_code": getattr(oa, "close_code", None),
                            "openai_close_reason": getattr(oa, "close_reason", None),
                        },
                    )

                if not done and not is_preflight and call_sid:
                    store.append_event(
                        call_sid,
                        "bridge.max_duration",
                        {"max_call_seconds": settings.max_call_seconds},
                    )
                    logger.warning("Maximum stream duration reached for %s", call_sid)
                    await _hangup_signalwire_call(
                        settings,
                        call_sid,
                        reason="max_call_seconds",
                    )

                for task in pending:
                    task.cancel()
                for task in done:
                    with contextlib.suppress(asyncio.CancelledError):
                        exc = task.exception()
                        if exc:
                            raise exc
                await asyncio.gather(*pending, return_exceptions=True)

                if not is_preflight and call_sid:
                    store.rebuild_transcript_markdown(call_sid)
            finally:
                if startup_fallback_task is not None:
                    startup_fallback_task.cancel()
                    await asyncio.gather(startup_fallback_task, return_exceptions=True)
                pacer_task.cancel()
                await asyncio.gather(pacer_task, return_exceptions=True)
                if not is_preflight and call_sid:
                    store.append_event(
                        call_sid,
                        "bridge.audio_pacer_summary",
                        {
                            "chunk_bytes_target": PCMU_CHUNK_BYTES,
                            "chunk_ms_target": PCMU_CHUNK_MS,
                            "chunks_sent": audio_pacer.chunks_sent,
                            "full_chunks_sent": audio_pacer.full_chunks_sent,
                            "partial_chunks_sent": audio_pacer.partial_chunks_sent,
                            "max_queue_chunks": audio_pacer.max_queue_chunks,
                            "send_intervals_ms": audio_pacer.send_intervals_ms,
                            "deadline_lateness_ms": audio_pacer.deadline_lateness_ms,
                            "clock_reanchors": audio_pacer.clock_reanchors,
                        },
                    )
                    store.rebuild_transcript_markdown(call_sid)

    except (WebSocketDisconnect, websockets.ConnectionClosed):
        logger.info("Media stream disconnected for %s", call_sid or "unknown call")
    except Exception as exc:
        logger.exception("Media bridge failed for %s", call_sid or "unknown call")
        if call_sid and not is_preflight:
            store.append_event(call_sid, "bridge.error", {"message": str(exc)})
        with contextlib.suppress(Exception):
            await sw.close(code=1011, reason="Media bridge error")
        return

    with contextlib.suppress(Exception):
        await sw.close(code=1000, reason="Media stream complete")
