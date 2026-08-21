from __future__ import annotations

import argparse
import json
import urllib.error
import urllib.parse
import urllib.request

from app.config import ASSESSMENT_NUMBER, CALL_CONTROL_HEADER, get_settings
from app.scenarios import DEFAULT_SCENARIO, SCENARIOS


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Place one protected call to the Pretty Good AI assessment line."
    )
    parser.add_argument(
        "scenario",
        nargs="?",
        default=DEFAULT_SCENARIO,
        choices=sorted(SCENARIOS),
        help="Patient scenario to run",
    )
    parser.add_argument(
        "--confirm",
        action="store_true",
        help="Required acknowledgement that this places a real recorded call",
    )
    parser.add_argument("--list", action="store_true", help="List scenarios and exit")
    args = parser.parse_args()

    if args.list:
        for scenario_id, scenario in SCENARIOS.items():
            print(f"{scenario_id:22} {scenario.name}")
        return

    if not args.confirm:
        raise SystemExit(
            "No call placed. Re-run with --confirm after preflight.py passes.\n"
            f"Destination is locked to {ASSESSMENT_NUMBER}."
        )

    settings = get_settings()
    url = (
        f"http://127.0.0.1:{settings.port}/call?"
        + urllib.parse.urlencode({"scenario": args.scenario})
    )
    request = urllib.request.Request(
        url,
        data=b"",
        method="POST",
        headers={CALL_CONTROL_HEADER: settings.call_control_token},
    )

    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            result = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise SystemExit(f"Call request failed ({exc.code}): {body}") from exc
    except urllib.error.URLError as exc:
        raise SystemExit(
            "Could not reach local FastAPI. Make sure uvicorn is running on port "
            f"{settings.port}: {exc}"
        ) from exc

    print(json.dumps(result, indent=2))
    print("Leave FastAPI and cloudflared running until the conversation ends.")


if __name__ == "__main__":
    main()
