from __future__ import annotations

import json
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_SAFE_ID = re.compile(r"[^A-Za-z0-9_.-]+")
_LOCK = threading.Lock()


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _safe_id(value: str) -> str:
    cleaned = _SAFE_ID.sub("-", value).strip(".-")
    return cleaned or "unknown-call"


def _ascii_transcript_text(value: str) -> str:
    """Normalize ASR punctuation for PowerShell/GitHub portability."""
    replacements = {
        "\u2018": "'",
        "\u2019": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u2013": "-",
        "\u2014": "-",
        "\u2026": "...",
        "\u00a0": " ",
    }
    for old, new in replacements.items():
        value = value.replace(old, new)
    return " ".join(value.split()).strip()


class CallStore:
    def __init__(self, root: Path | str = "calls") -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def call_dir(self, call_sid: str) -> Path:
        path = self.root / _safe_id(call_sid)
        path.mkdir(parents=True, exist_ok=True)
        return path

    def merge_metadata(self, call_sid: str, values: dict[str, Any]) -> None:
        path = self.call_dir(call_sid) / "metadata.json"
        with _LOCK:
            existing: dict[str, Any] = {}
            if path.exists():
                try:
                    existing = json.loads(path.read_text(encoding="utf-8"))
                except (json.JSONDecodeError, OSError):
                    existing = {}
            existing.update(values)
            existing["updated_at"] = utc_now()
            temp = path.with_suffix(".json.tmp")
            temp.write_text(
                json.dumps(existing, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            temp.replace(path)

    def append_event(self, call_sid: str, source: str, payload: dict[str, Any]) -> None:
        record = {"timestamp": utc_now(), "source": source, "payload": payload}
        path = self.call_dir(call_sid) / "events.jsonl"
        with _LOCK, path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")

    def append_transcript(
        self,
        call_sid: str,
        speaker: str,
        text: str,
        source_event: str,
        item_id: str | None = None,
        *,
        sequence: int | None = None,
        turn_started_at: str | None = None,
    ) -> None:
        """Append the canonical JSONL transcript without risking live audio.

        ``transcript.jsonl`` is the source of truth while the call is active.
        Rebuilding ``transcript.md`` is best-effort only: on Windows an editor,
        antivirus scanner, or ``Get-Content`` can briefly hold the markdown file
        without delete sharing, which makes ``Path.replace`` raise WinError 5.
        A presentation artifact must never be able to tear down the media bridge.
        """
        clean_text = _ascii_transcript_text(text)
        if not clean_text:
            return

        callback_timestamp = utc_now()
        record = {
            "timestamp": turn_started_at or callback_timestamp,
            "callback_timestamp": callback_timestamp,
            "speaker": speaker,
            "text": clean_text,
            "source_event": source_event,
            "item_id": item_id,
            "sequence": sequence,
        }
        call_dir = self.call_dir(call_sid)

        with _LOCK:
            jsonl_path = call_dir / "transcript.jsonl"
            with jsonl_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            # Never let a transient Windows file-sharing error escape into the
            # OpenAI -> SignalWire sender task. A stale markdown preview is far
            # preferable to an abruptly terminated phone call.
            try:
                self._rebuild_transcript_markdown_locked(call_sid)
            except OSError:
                pass

    def rebuild_transcript_markdown(self, call_sid: str) -> bool:
        """Best-effort markdown rebuild. Returns False if the file is locked."""
        with _LOCK:
            try:
                self._rebuild_transcript_markdown_locked(call_sid)
                return True
            except OSError:
                return False

    def _rebuild_transcript_markdown_locked(self, call_sid: str) -> None:
        call_dir = self.call_dir(call_sid)
        jsonl_path = call_dir / "transcript.jsonl"
        markdown_path = call_dir / "transcript.md"

        records: list[dict[str, Any]] = []
        if jsonl_path.exists():
            for raw_line in jsonl_path.read_text(encoding="utf-8").splitlines():
                if not raw_line.strip():
                    continue
                try:
                    record = json.loads(raw_line)
                except json.JSONDecodeError:
                    continue
                record["text"] = _ascii_transcript_text(str(record.get("text") or ""))
                records.append(record)

        # New v10 records carry audio-turn sequence numbers captured when speech
        # or output begins. This fixes lines that arrived in callback order rather
        # than conversational order. Older records fall back to callback time.
        def sort_key(record: dict[str, Any]) -> tuple[Any, ...]:
            sequence = record.get("sequence")
            if isinstance(sequence, int):
                return (0, sequence, str(record.get("timestamp") or ""))
            return (1, str(record.get("timestamp") or ""), "")

        records.sort(key=sort_key)

        lines = [
            f"# Realtime Draft Transcript - {call_sid}",
            "",
            "> This is a live ASR transcript. The final submission transcript should be checked against the dual-channel recording.",
            "",
        ]
        for record in records:
            timestamp = str(record.get("timestamp") or "")
            speaker = str(record.get("speaker") or "UNKNOWN")
            text = str(record.get("text") or "").strip()
            if text:
                lines.append(f"- `{timestamp}` **{speaker}:** {text}")

        # UTF-8 with BOM makes Windows PowerShell 5.1 display the file correctly.
        # Replace atomically so a concurrent Get-Content never observes a half-written
        # markdown file or two transcript entries glued together.
        temp_path = markdown_path.with_suffix(".md.tmp")
        temp_path.write_text("\n".join(lines) + "\n", encoding="utf-8-sig")
        try:
            temp_path.replace(markdown_path)
        except OSError:
            # Keep JSONL authoritative. Remove the temp file when possible; if
            # Windows also has it locked, the next rebuild will overwrite it.
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
