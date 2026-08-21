from __future__ import annotations

from signalwire.rest import RestClient

from .config import ASSESSMENT_NUMBER, Settings, validate_destination
from .scenarios import get_scenario


def get_client(settings: Settings) -> RestClient:
    return RestClient(
        project=settings.signalwire_project_id,
        token=settings.signalwire_api_token,
        host=settings.signalwire_space,
    )


def place_assessment_call(settings: Settings, scenario_name: str):
    destination = validate_destination(ASSESSMENT_NUMBER)
    get_scenario(scenario_name)
    client = get_client(settings)

    return client.compat.calls.create(
        To=destination,
        From=settings.signalwire_from_number,
        Url=settings.voice_url(scenario_name),
        Method="POST",
        Timeout=45,
        StatusCallback=settings.call_status_url,
        StatusCallbackMethod="POST",
        StatusCallbackEvent=["initiated", "ringing", "answered", "completed"],
        Record=True,
        RecordingChannels="dual",
        RecordingTrack="both",
        RecordingStatusCallback=settings.recording_status_url,
        RecordingStatusCallbackMethod="POST",
        RecordingStatusCallbackEvent="completed",
        Trim="do-not-trim",
    )
