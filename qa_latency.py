from __future__ import annotations

import json
import statistics
import sys
from pathlib import Path


CUTOFF_MARGIN_MS = 80
TARGET_CHUNK_INTERVAL_MS = 400


def _summary(values: list[int]) -> str:
    if not values:
        return "n/a"
    return (
        f"min={min(values)}  median={round(statistics.median(values))}  "
        f"max={max(values)}"
    )


def main() -> int:
    if len(sys.argv) != 2:
        print("Usage: python qa_latency.py CALL_SID")
        return 2

    call_sid = sys.argv[1].strip()
    events_path = Path("calls") / call_sid / "events.jsonl"
    if not events_path.exists():
        print(f"Missing: {events_path}")
        return 1

    model_latencies: list[int] = []
    playback_latencies: list[int] = []
    barge_ins: list[dict] = []
    chunk_events: list[dict] = []
    pacer_summary: dict | None = None
    practice_vad_durations: list[int] = []

    for line in events_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        source = event.get("source")
        payload = event.get("payload") or {}
        if source == "bridge.response_latency":
            value = payload.get("speech_stop_to_first_patient_audio_ms")
            if isinstance(value, (int, float)):
                model_latencies.append(int(value))
        elif source == "bridge.playback_latency":
            value = payload.get("speech_stop_to_first_signalwire_chunk_ms")
            if isinstance(value, (int, float)):
                playback_latencies.append(int(value))
        elif source == "bridge.barge_in":
            barge_ins.append(payload)
        elif source == "bridge.audio_chunk_sent":
            chunk_events.append(payload)
        elif source == "bridge.audio_pacer_summary":
            pacer_summary = payload
        elif source == "bridge.practice_vad_turn_duration":
            value = payload.get("speech_open_ms")
            if isinstance(value, (int, float)):
                practice_vad_durations.append(int(value))

    print(f"Call: {call_sid}")
    if model_latencies:
        print(f"Measured model replies: {len(model_latencies)}")
        print(f"Model latency ms - {_summary(model_latencies)}")
        print("Each model latency (ms):", ", ".join(str(v) for v in model_latencies))
    else:
        print("No model response-latency events found.")

    if playback_latencies:
        print(f"Measured SignalWire playback starts: {len(playback_latencies)}")
        print(f"End-to-first-chunk latency ms - {_summary(playback_latencies)}")
        print("Each playback latency (ms):", ", ".join(str(v) for v in playback_latencies))
    else:
        print("No SignalWire first-chunk latency events found.")


    if practice_vad_durations:
        print(f"Practice VAD open duration ms - {_summary(practice_vad_durations)}")
        long_turns = [v for v in practice_vad_durations if v >= 10000]
        print(f"Practice VAD turns >=10 s: {len(long_turns)}")

    true_cutoffs: list[dict] = []
    normal_turn_transitions: list[dict] = []
    for payload in barge_ins:
        sent = int(payload.get("audio_sent_ms") or 0)
        heard = int(payload.get("estimated_heard_ms") or 0)
        dropped_bytes = int(payload.get("locally_dropped_audio_bytes") or 0)
        if dropped_bytes > 0 or heard + CUTOFF_MARGIN_MS < sent:
            true_cutoffs.append(payload)
        else:
            normal_turn_transitions.append(payload)

    print(f"True patient cutoffs detected: {len(true_cutoffs)}")
    for index, payload in enumerate(true_cutoffs, start=1):
        print(
            f"  {index}. sent={payload.get('audio_sent_ms')} ms, "
            f"estimated_heard={payload.get('estimated_heard_ms')} ms, "
            f"local_dropped_bytes={payload.get('locally_dropped_audio_bytes', 0)}"
        )
    print(
        "Normal practice speech-starts after patient playback: "
        f"{len(normal_turn_transitions)}"
    )

    # Only compare intervals within the same generated patient item. A several-second
    # pause between different turns should not be treated as a pacing error.
    within_turn_intervals: list[int] = []
    previous_item: str | None = None
    for payload in chunk_events:
        item_id = str(payload.get("item_id") or "") or None
        interval = payload.get("interval_since_previous_send_ms")
        if item_id and item_id == previous_item and isinstance(interval, (int, float)):
            within_turn_intervals.append(int(interval))
        previous_item = item_id

    if pacer_summary:
        print(
            "Outbound audio pacing target: "
            f"{pacer_summary.get('chunk_bytes_target')} bytes / "
            f"{pacer_summary.get('chunk_ms_target')} ms"
        )
        print(
            f"Chunks sent: {pacer_summary.get('chunks_sent')}  "
            f"full: {pacer_summary.get('full_chunks_sent')}  "
            f"partial: {pacer_summary.get('partial_chunks_sent')}  "
            f"max queued: {pacer_summary.get('max_queue_chunks')}"
        )
        if within_turn_intervals:
            print(f"Within-turn chunk spacing ms - {_summary(within_turn_intervals)}")
            close = [v for v in within_turn_intervals if abs(v - TARGET_CHUNK_INTERVAL_MS) <= 80]
            print(
                f"Intervals within +/-80 ms of 400 ms: "
                f"{len(close)}/{len(within_turn_intervals)}"
            )
        else:
            print("No multi-chunk patient turns to measure spacing on this call.")

        deadline_lateness = pacer_summary.get("deadline_lateness_ms") or []
        deadline_lateness = [int(v) for v in deadline_lateness if isinstance(v, (int, float))]
        if deadline_lateness:
            print(f"Pacer deadline lateness ms - {_summary(deadline_lateness)}")
            late_over_40 = [v for v in deadline_lateness if v > 40]
            print(f"Pacer deadlines >40 ms late: {len(late_over_40)}/{len(deadline_lateness)}")
        if "clock_reanchors" in pacer_summary:
            print(f"Pacer clock reanchors: {pacer_summary.get('clock_reanchors')}")
    else:
       print("No outbound chunk-pacer summary found.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
