from __future__ import annotations

import argparse
import base64
import json
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from app.call_store import CallStore
from app.caller import get_client
from app.config import get_settings


def _first_recording(result: Any) -> dict[str, Any] | None:
    if isinstance(result, dict):
        rows = result.get("recordings") or result.get("data") or []
    else:
        rows = getattr(result, "recordings", None) or []
    if not rows:
        return None
    row = rows[0]
    return dict(row) if isinstance(row, dict) else vars(row)


def _download_mp3(settings, recording_sid: str, output: Path) -> tuple[bool, str]:
    url = (
        f"https://{settings.signalwire_space}/api/laml/2010-04-01/Accounts/"
        f"{settings.signalwire_project_id}/Recordings/{recording_sid}.mp3"
    )

    # Some projects expose recording media directly; others protect it. Try the
    # least-privileged public request first, then Basic Auth.
    attempts: list[urllib.request.Request] = [urllib.request.Request(url)]
    credentials = base64.b64encode(
        f"{settings.signalwire_project_id}:{settings.signalwire_api_token}".encode("utf-8")
    ).decode("ascii")
    attempts.append(
        urllib.request.Request(url, headers={"Authorization": f"Basic {credentials}"})
    )

    last_error = "unknown download error"
    for request in attempts:
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                data = response.read()
            if not data:
                last_error = "recording response was empty"
                continue
            output.write_bytes(data)
            return True, url
        except urllib.error.HTTPError as exc:
            last_error = f"HTTP {exc.code}: {exc.reason}"
        except Exception as exc:  # noqa: BLE001 - CLI should report and continue
            last_error = f"{type(exc).__name__}: {exc}"
    return False, last_error


def main() -> None:
    parser = argparse.ArgumentParser(description="Finalize one completed PGAI test call")
    parser.add_argument("call_sid")
    args = parser.parse_args()

    settings = get_settings()
    client = get_client(settings)
    store = CallStore("calls")
    call_sid = args.call_sid.strip()

    call = client.compat.calls.get(call_sid)
    if not isinstance(call, dict):
        call = vars(call)

    recordings = client.compat.recordings.list(CallSid=call_sid, PageSize=20)
    recording = _first_recording(recordings)

    metadata: dict[str, Any] = {
        "call_sid": call_sid,
        "status": call.get("status"),
        "duration": call.get("duration"),
        "start_time": call.get("start_time"),
        "end_time": call.get("end_time"),
    }

    if recording:
        recording_sid = str(recording.get("sid") or "")
        metadata.update(
            {
                "recording_sid": recording_sid,
                "recording_status": recording.get("status"),
                "recording_duration": recording.get("duration"),
                "recording_channels": recording.get("channels") or recording.get("channel"),
            }
        )
        if recording_sid:
            output = store.call_dir(call_sid) / "recording.mp3"
            ok, detail = _download_mp3(settings, recording_sid, output)
            metadata["recording_downloaded"] = ok
            if ok:
                metadata["recording_file"] = str(output)
            else:
                metadata["recording_download_error"] = detail

    store.merge_metadata(call_sid, metadata)

    # Rebuild the human-readable transcript after the call, when transient
    # Windows file locks are much less likely. JSONL remains authoritative if
    # the markdown file is still open in another program.
    transcript_rebuilt = store.rebuild_transcript_markdown(call_sid)
    metadata["transcript_markdown_rebuilt"] = transcript_rebuilt

    store.merge_metadata(call_sid, metadata)

    call_dir = store.call_dir(call_sid)
    transcript = call_dir / "transcript.md"
    recording_path = call_dir / "recording.mp3"

    print(json.dumps(metadata, indent=2, default=str))
    print(f"\nCall folder: {call_dir}")
    print(f"Transcript: {'OK' if transcript.exists() else 'MISSING'} - {transcript}")
    print(f"Recording:  {'OK' if recording_path.exists() else 'NOT DOWNLOADED'} - {recording_path}")
    if metadata.get("recording_download_error"):
        print(
            "Recording download failed. The recording still exists in SignalWire; "
            "download it from the dashboard if the API token does not permit media retrieval."
        )


if __name__ == "__main__":
    main()
