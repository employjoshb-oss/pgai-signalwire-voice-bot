from __future__ import annotations

import os
import re
from dataclasses import dataclass
from urllib.parse import urlencode, urlsplit

from dotenv import load_dotenv

load_dotenv(override=True)

ASSESSMENT_NUMBER = "+18054398008"
CALL_CONTROL_HEADER = "X-Call-Control-Token"
_E164_RE = re.compile(r"^\+[1-9]\d{7,14}$")
_PLACEHOLDER_VALUES = {
    "",
    "change-me",
    "replace-me",
    "your-token-here",
    "your_secret_token",
    "your-secret-token",
}


@dataclass(frozen=True)
class Settings:
    openai_api_key: str
    signalwire_space: str
    signalwire_project_id: str
    signalwire_api_token: str
    signalwire_from_number: str
    public_base_url: str
    call_control_token: str
    webhook_token: str
    media_stream_token: str
    openai_realtime_model: str = "gpt-realtime-2.1"
    openai_transcription_model: str = "gpt-4o-mini-transcribe"
    openai_voice: str = "marin"
    max_call_seconds: int = 240
    port: int = 8000

    @property
    def base_url(self) -> str:
        return self.public_base_url.rstrip("/")

    @property
    def media_ws_url(self) -> str:
        # SignalWire supports secure WSS streams only.
        return "wss://" + self.base_url.removeprefix("https://") + "/media-stream"

    def protected_webhook_url(self, path: str, **extra_query: str) -> str:
        query = {"token": self.webhook_token, **extra_query}
        return f"{self.base_url}{path}?{urlencode(query)}"

    def voice_url(self, scenario: str) -> str:
        return self.protected_webhook_url("/voice", scenario=scenario)

    @property
    def call_status_url(self) -> str:
        return self.protected_webhook_url("/callbacks/call-status")

    @property
    def recording_status_url(self) -> str:
        return self.protected_webhook_url("/callbacks/recording-status")

    @property
    def stream_status_url(self) -> str:
        return self.protected_webhook_url("/callbacks/stream-status")


def _required_environment() -> dict[str, str]:
    names = [
        "OPENAI_API_KEY",
        "SIGNALWIRE_SPACE",
        "SIGNALWIRE_PROJECT_ID",
        "SIGNALWIRE_API_TOKEN",
        "SIGNALWIRE_FROM_NUMBER",
        "PUBLIC_BASE_URL",
        "CALL_CONTROL_TOKEN",
        "WEBHOOK_TOKEN",
        "MEDIA_STREAM_TOKEN",
    ]
    values = {name: (os.getenv(name) or "").strip() for name in names}
    missing = [name for name, value in values.items() if not value]
    if missing:
        raise RuntimeError(
            "Missing environment variables: "
            + ", ".join(missing)
            + ". Run setup_tokens.py for the three local app tokens."
        )
    return values


def validate_settings(settings: Settings) -> Settings:
    parsed = urlsplit(settings.public_base_url)
    if parsed.scheme != "https" or not parsed.netloc:
        raise ValueError("PUBLIC_BASE_URL must be a public https:// URL")
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ValueError("PUBLIC_BASE_URL must contain only the HTTPS base URL, with no path or query")

    if not _E164_RE.fullmatch(settings.signalwire_from_number):
        raise ValueError("SIGNALWIRE_FROM_NUMBER must use E.164 format, such as +12025550123")

    if settings.max_call_seconds < 60 or settings.max_call_seconds > 600:
        raise ValueError("MAX_CALL_SECONDS must be between 60 and 600")

    for name, value in (
        ("CALL_CONTROL_TOKEN", settings.call_control_token),
        ("WEBHOOK_TOKEN", settings.webhook_token),
        ("MEDIA_STREAM_TOKEN", settings.media_stream_token),
    ):
        if value.lower() in _PLACEHOLDER_VALUES or len(value) < 24:
            raise ValueError(f"{name} must be a random value at least 24 characters long")

    return settings


def get_settings() -> Settings:
    values = _required_environment()
    space = values["SIGNALWIRE_SPACE"]
    space = space.removeprefix("https://").removeprefix("http://").rstrip("/")

    settings = Settings(
        openai_api_key=values["OPENAI_API_KEY"],
        signalwire_space=space,
        signalwire_project_id=values["SIGNALWIRE_PROJECT_ID"],
        signalwire_api_token=values["SIGNALWIRE_API_TOKEN"],
        signalwire_from_number=values["SIGNALWIRE_FROM_NUMBER"],
        public_base_url=values["PUBLIC_BASE_URL"],
        call_control_token=values["CALL_CONTROL_TOKEN"],
        webhook_token=values["WEBHOOK_TOKEN"],
        media_stream_token=values["MEDIA_STREAM_TOKEN"],
        openai_realtime_model=os.getenv("OPENAI_REALTIME_MODEL", "gpt-realtime-2.1").strip(),
        openai_transcription_model=os.getenv(
            "OPENAI_TRANSCRIPTION_MODEL", "gpt-4o-mini-transcribe"
        ).strip(),
        openai_voice=os.getenv("OPENAI_VOICE", "marin").strip(),
        max_call_seconds=int(os.getenv("MAX_CALL_SECONDS", "240")),
        port=int(os.getenv("PORT", "8000")),
    )
    return validate_settings(settings)


def validate_destination(number: str) -> str:
    if number != ASSESSMENT_NUMBER:
        raise ValueError(
            f"Blocked outbound destination {number}; the only allowed destination is "
            f"{ASSESSMENT_NUMBER}"
        )
    return number
