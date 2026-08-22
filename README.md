# Pretty Good AI Voice Bot - SignalWire + OpenAI Realtime

A Python patient simulator for the Pretty Good AI engineering challenge. The application places outbound calls through SignalWire, streams the live telephone audio to OpenAI Realtime, sends the generated patient voice back into the call, records both sides, and saves draft transcript and diagnostic events for later review.

## Architecture and design choices

SignalWire initiates the PSTN call and requests the protected `/voice` endpoint. That endpoint returns cXML containing a bidirectional `<Connect><Stream>` configured for PCMU at 8 kHz. FastAPI receives SignalWire's Base64 PCMU frames over a secure WebSocket and forwards them directly to OpenAI Realtime; OpenAI's PCMU audio deltas are sent back without transcoding. Avoiding a codec-conversion step keeps the bridge small and reduces avoidable latency and audio artifacts.

Patient behavior is isolated in `app/scenarios.py`, while telephony, security, persistence, and the media bridge are separate modules. The destination is hard-coded and validated, the public call-control endpoint requires a private header token, the SignalWire webhook and WebSocket use separate tokens, and every media session is capped at 210 seconds. Realtime transcript events are useful for fast iteration, but the dual-channel recording remains the source of truth for final transcripts and bug reports.

## Safety boundary

The code can call only:

```text
+1-805-439-8008
```

There is no destination argument in the CLI or HTTP API. A different number is rejected before the SignalWire API is called.

## Project layout

```text
app/
  main.py          FastAPI routes and SignalWire - OpenAI media bridge
  caller.py        Protected SignalWire outbound-call creation
  config.py        Environment validation and destination allowlist
  scenarios.py     Patient scenarios and natural-conversation prompts
  call_store.py    Per-call metadata, events, and draft transcripts
  voice_xml.py     Secure bidirectional cXML generation
calls/             Generated call artifacts
make_call.py       Safe local call launcher
preflight.py       Full tunnel/WebSocket/OpenAI test with no phone call
setup_tokens.py    Generates local security tokens in .env
smoke_test.py      Offline safety/configuration tests
```

## Windows setup

From the project folder in VS Code PowerShell, use the virtual environment's Python directly:

```powershell
.\.venv\Scripts\python.exe -m pip install --upgrade -r requirements.txt
.\.venv\Scripts\python.exe setup_tokens.py
.\.venv\Scripts\python.exe smoke_test.py
```

`setup_tokens.py` preserves your existing API credentials, generates three random application tokens, and makes `.env.backup`. Both `.env` and `.env.backup` are ignored by Git.

Your real `.env` needs these values:

```env
OPENAI_API_KEY=your_real_openai_key
OPENAI_REALTIME_MODEL=gpt-realtime
OPENAI_TRANSCRIPTION_MODEL=gpt-4o-mini-transcribe
OPENAI_VOICE=marin

SIGNALWIRE_SPACE=your-space.signalwire.com
SIGNALWIRE_PROJECT_ID=your_project_id
SIGNALWIRE_API_TOKEN=your_real_signalwire_token
SIGNALWIRE_FROM_NUMBER=+12025550123

PUBLIC_BASE_URL=https://your-current-quick-tunnel.trycloudflare.com

CALL_CONTROL_TOKEN=generated_by_setup_tokens
WEBHOOK_TOKEN=generated_by_setup_tokens
MEDIA_STREAM_TOKEN=generated_by_setup_tokens

MAX_CALL_SECONDS=210
PORT=8000
```

Never commit `.env` or `.env.backup`.

## Run the server and Cloudflare Tunnel

Terminal 1:

```powershell
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Terminal 2:

```powershell
cloudflared tunnel --url http://localhost:8000
```

When a Quick Tunnel restarts, it may issue a new `https://...trycloudflare.com` hostname. Update `PUBLIC_BASE_URL` and restart FastAPI whenever that happens.

## Preflight without placing a phone call

With FastAPI and `cloudflared` running:

```powershell
.\.venv\Scripts\python.exe preflight.py
```

Expected output:

```text
PASS: public HTTPS health endpoint
PASS: protected SignalWire voice cXML
PASS: Cloudflare WSS -> FastAPI -> OpenAI Realtime bridge
PASS: no phone call was placed
```

This checks the public HTTPS route, protected cXML, WebSocket authentication, SignalWire-style start/stop events, and the OpenAI Realtime session configuration. It does not contact the assessment phone number.

## First live call

List available scenarios:

```powershell
.\.venv\Scripts\python.exe make_call.py --list
```

After preflight passes, place one real recorded call:

```powershell
.\.venv\Scripts\python.exe make_call.py schedule_headache --confirm
```

Keep both FastAPI and `cloudflared` running until the conversation ends.

## Generated artifacts

Each real call creates a folder under `calls/<call-sid>/` containing:

- `metadata.json` - scenario, call status, model, stream, and recording metadata
- `events.jsonl` - selected SignalWire/OpenAI lifecycle and error events
- `transcript.jsonl` - machine-readable draft transcript turns
- `transcript.md` - readable draft transcript

SignalWire's recording callback is saved in `metadata.json`. The final selected calls include recording.mp3, and each recording was manually replayed against transcript.md before inclusion.


## Submission details

- Originating SignalWire number: `+12032801976`
- Assessment destination: `+18054398008`
- Final evidence set: 10 manually audited recorded calls

## Loom videos
- Build and architecture walkthrough: https://www.loom.com/share/de72d0daf12746ceb7e2e8f3b64bf700
- AI-assisted debugging walkthrough: https://www.loom.com/share/32f0aabe94e84ad78c52f808ea3498f0
