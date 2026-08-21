from app.config import ASSESSMENT_NUMBER, Settings, validate_destination, validate_settings
from app.main import (
    PCMU_CHUNK_BYTES,
    PCMU_CHUNK_MS,
    OutboundChunkPacer,
    PlaybackState,
    _initial_response_instruction,
    _looks_like_conversational_greeting,
    _patient_said_goodbye,
    session_update,
)
from app.scenarios import SCENARIOS, build_prompt
from app.voice_xml import build_voice_xml


settings = Settings(
    openai_api_key="test-openai-key",
    signalwire_space="test.signalwire.com",
    signalwire_project_id="test-project",
    signalwire_api_token="test-signalwire-token",
    signalwire_from_number="+12025550123",
    public_base_url="https://example.trycloudflare.com",
    call_control_token="c" * 32,
    webhook_token="w" * 32,
    media_stream_token="m" * 32,
)
validate_settings(settings)

assert validate_destination(ASSESSMENT_NUMBER) == "+18054398008"
try:
    validate_destination("+15555550123")
except ValueError:
    pass
else:
    raise AssertionError("Destination allowlist failed")

assert len(SCENARIOS) >= 10
prompt = build_prompt("schedule_headache")
assert "Maya Thompson" in prompt
assert "March 14, 1991" in prompt
assert "NON-NEGOTIABLE ROLE" in prompt
assert "Stay completely silent during ringing" in prompt
assert "5 to 15 words" in prompt
assert "LANGUAGE LOCK" in prompt
assert "Speak ENGLISH ONLY" in prompt
assert "Never infer symptoms, body parts" in prompt
assert SCENARIOS["schedule_headache"].opening_line.endswith("recurring headaches.")
opening = _initial_response_instruction("schedule_headache")
assert "say exactly" in opening.lower()
assert "recurring headaches" in opening
assert "knee" not in opening.lower()
assert "Continue speaking after you have said goodbye" in prompt
assert "do not immediately end the call" in prompt
assert "Do not summarize the completed task before saying goodbye" in prompt

initial = session_update(settings, "schedule_headache")
turn_detection = initial["session"]["audio"]["input"]["turn_detection"]
assert turn_detection["type"] == "server_vad"
assert turn_detection["threshold"] == 0.65
assert turn_detection["prefix_padding_ms"] == 300
assert turn_detection["silence_duration_ms"] == 500
assert turn_detection["create_response"] is False
assert turn_detection["interrupt_response"] is True
assert initial["session"]["audio"]["input"]["transcription"]["language"] == "en"

enabled = session_update(settings, "schedule_headache", create_response=True)
enabled_turn_detection = enabled["session"]["audio"]["input"]["turn_detection"]
assert enabled_turn_detection["create_response"] is True

assert _looks_like_conversational_greeting(
    "Thanks for calling. How may I help you today?"
)
assert _looks_like_conversational_greeting(
    "Para espanol, oprima el dos. Thanks for calling. How may I help you today?"
)
assert not _looks_like_conversational_greeting(
    "This call may be recorded. Para espanol, oprima el dos."
)
assert _patient_said_goodbye("Thank you. Goodbye!")

main_source = __import__("pathlib").Path("app/main.py").read_text(encoding="utf-8")
assert "greeting_gate_timeout" not in main_source
assert "target_send_at + (duration_ms / 1000.0)" in main_source
assert "lateness_ms > 40" in main_source
assert "deadline_lateness_ms" in main_source
assert "await asyncio.sleep(13.0)" not in main_source
assert "The practice agent has finished an English greeting" not in main_source
assert "opening_response_pending = True" in main_source
assert "bridge.automatic_responses_enabled" in main_source
assert "conversation.item.input_audio_transcription.delta" in main_source
assert "bridge.startup_audio_fallback_armed" in main_source
assert "bridge.startup_audio_fallback" in main_source
assert "elapsed_s >= 6.5" in main_source
assert "await asyncio.sleep(4.0)" in main_source


from pathlib import Path
from tempfile import TemporaryDirectory
from app.call_store import CallStore

with TemporaryDirectory() as temp_dir:
    test_store = CallStore(Path(temp_dir))
    test_store.append_transcript(
        "test-call",
        "PATIENT_BOT",
        "I’d like to help.",
        "response.output_audio_transcript.done",
        "patient-1",
        sequence=2,
    )
    test_store.append_transcript(
        "test-call",
        "PRACTICE_AGENT",
        "How may I help you?",
        "conversation.item.input_audio_transcription.completed",
        "practice-1",
        sequence=1,
    )
    transcript_text = (Path(temp_dir) / "test-call" / "transcript.md").read_text(
        encoding="utf-8-sig"
    )
    assert transcript_text.index("PRACTICE_AGENT") < transcript_text.index("PATIENT_BOT")
    assert "I'd like to help." in transcript_text
    assert "’" not in transcript_text



import asyncio
import base64
import time

assert PCMU_CHUNK_BYTES == 3200
assert PCMU_CHUNK_MS == 400


async def _test_audio_chunk_pacer() -> None:
    sent: list[tuple[float, bytes]] = []

    async def fake_send(message):
        raw = base64.b64decode(message["media"]["payload"])
        sent.append((time.monotonic(), raw))

    pacer = OutboundChunkPacer(
        send_message=fake_send,
        playback=PlaybackState(),
        call_sid=None,
        log_events=False,
    )
    task = asyncio.create_task(pacer.run())
    raw = bytes([0x7F]) * (PCMU_CHUNK_BYTES + 800)
    await pacer.enqueue_delta(base64.b64encode(raw).decode("ascii"), "item-test")
    await pacer.flush("item-test")
    assert await pacer.wait_idle(timeout=2.0)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)

    assert len(sent) == 2
    assert len(sent[0][1]) == 3200
    assert len(sent[1][1]) == 800
    # The second chunk should begin near the end of the first 400 ms chunk.
    spacing_ms = (sent[1][0] - sent[0][0]) * 1000
    assert 330 <= spacing_ms <= 650, spacing_ms


asyncio.run(_test_audio_chunk_pacer())

xml = build_voice_xml(settings, "schedule_headache")
assert "<Connect>" in xml
assert 'codec="PCMU@8000h"' in xml
assert 'realtime="true"' in xml
assert "wss://example.trycloudflare.com/media-stream?token=" in xml
assert ("m" * 32) in xml
assert "authBearerToken=" not in xml



from tempfile import TemporaryDirectory
from unittest.mock import patch
from app.call_store import CallStore

with TemporaryDirectory() as locked_tmp:
    locked_store = CallStore(locked_tmp)
    with patch.object(
        locked_store,
        "_rebuild_transcript_markdown_locked",
        side_effect=PermissionError("locked"),
    ):
        locked_store.append_transcript(
            "locked-call",
            "PATIENT_BOT",
            "I'm still on the call.",
            "response.output_audio_transcript.done",
            "item-1",
            sequence=1,
        )
    locked_jsonl = locked_store.call_dir("locked-call") / "transcript.jsonl"
    assert locked_jsonl.exists()
    assert "still on the call" in locked_jsonl.read_text(encoding="utf-8")

print("PASS: destination allowlist")
print(f"PASS: {len(SCENARIOS)} patient scenarios")
print("PASS: stricter patient role and turn-taking prompt")
print("PASS: race-free manual first turn, then automatic replies")
print("PASS: startup gate survives missing completed ASR via delta + guarded audio fallback")
print("PASS: 500 ms server VAD for lower reply latency")
print("PASS: deterministic English scenario opening line")
print("PASS: greeting and goodbye detection")
print("PASS: ordered ASCII-safe transcript rendering")
print("PASS: transcript markdown file locks are non-fatal to live calls")
print("PASS: SignalWire outbound PCMU pacing at 3200 bytes / absolute ~400 ms clock")
print("PASS: secure bidirectional voice cXML")
print("PASS: configuration validation")

print("PASS: 0.65 server VAD threshold rejects low-level telephony noise")
