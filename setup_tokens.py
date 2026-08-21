from __future__ import annotations

import secrets
import shutil
from pathlib import Path

ENV_PATH = Path(".env")
EXAMPLE_PATH = Path(".env.example")
TOKEN_KEYS = ("CALL_CONTROL_TOKEN", "WEBHOOK_TOKEN", "MEDIA_STREAM_TOKEN")
PLACEHOLDERS = {
    "",
    "change-me",
    "replace-me",
    "your-token-here",
    "your_secret_token",
    "your-secret-token",
}


def parse_env(lines: list[str]) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        values[key.strip()] = value.strip()
    return values


def main() -> None:
    if not ENV_PATH.exists():
        if not EXAMPLE_PATH.exists():
            raise SystemExit("Neither .env nor .env.example exists")
        shutil.copyfile(EXAMPLE_PATH, ENV_PATH)
        print("Created .env from .env.example")

    original = ENV_PATH.read_text(encoding="utf-8").splitlines()
    existing = parse_env(original)
    generated: dict[str, str] = {}

    for key in TOKEN_KEYS:
        current = existing.get(key, "")
        if current.lower() in PLACEHOLDERS or len(current) < 24:
            generated[key] = secrets.token_urlsafe(32)

    if not generated:
        print("PASS: app security tokens already exist; no changes made")
        return

    backup = ENV_PATH.with_name(".env.backup")
    shutil.copyfile(ENV_PATH, backup)

    output: list[str] = []
    replaced: set[str] = set()
    for line in original:
        if "=" in line and not line.lstrip().startswith("#"):
            key = line.split("=", 1)[0].strip()
            if key in generated:
                output.append(f"{key}={generated[key]}")
                replaced.add(key)
                continue
        output.append(line)

    for key, value in generated.items():
        if key not in replaced:
            output.append(f"{key}={value}")

    ENV_PATH.write_text("\n".join(output).rstrip() + "\n", encoding="utf-8")
    print("PASS: generated and saved " + ", ".join(generated))
    print("A backup was saved as .env.backup. Restart FastAPI so it loads the new values.")


if __name__ == "__main__":
    main()
