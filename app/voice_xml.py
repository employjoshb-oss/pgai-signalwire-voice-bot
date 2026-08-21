from __future__ import annotations

from urllib.parse import urlencode
from xml.sax.saxutils import quoteattr

from .config import Settings
from .scenarios import get_scenario


def build_voice_xml(settings: Settings, scenario_name: str) -> str:
    get_scenario(scenario_name)

    media_url = settings.media_ws_url + "?" + urlencode(
        {"token": settings.media_stream_token}
    )

    return "\n".join(
        [
            '<?xml version="1.0" encoding="UTF-8"?>',
            "<Response>",
            "  <Connect>",
            (
                "    <Stream"
                f" name={quoteattr('pgai-' + scenario_name)}"
                f" url={quoteattr(media_url)}"
                ' codec="PCMU@8000h"'
                ' realtime="true"'
                f" statusCallback={quoteattr(settings.stream_status_url)}"
                ' statusCallbackMethod="POST">'
            ),
            f"      <Parameter name=\"scenario\" value={quoteattr(scenario_name)} />",
            "    </Stream>",
            "  </Connect>",
            "</Response>",
        ]
    )
