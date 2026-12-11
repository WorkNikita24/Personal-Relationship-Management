"""Bounded host-wizard input; serialize only in application process memory.

No credentials are accepted in arguments or environment. This short-lived helper
lets Bash use Python's serializer without requiring a Python installation on host.
The standalone CLI validates input only and never emits the secret bootstrap.
"""

import json
import sys
from typing import BinaryIO

MAX_BOOTSTRAP_BYTES = 16384
MAX_LINE_BYTES = 8192
PROVIDERS = {"off", "openai", "deepseek", "anthropic", "xai", "compatible", "ollama", "local_compatible"}


def encode_lines(stream: BinaryIO) -> dict:
    """Read ten records, not EOF: blank optional fields retain their position."""
    lines = []
    total = 0
    for _ in range(10):
        raw = stream.readline(MAX_LINE_BYTES + 1)
        total += len(raw)
        if not raw.endswith(b"\n") or len(raw) > MAX_LINE_BYTES or total > MAX_BOOTSTRAP_BYTES:
            raise ValueError("Invalid or oversized launcher input")
        text = raw[:-1].removesuffix(b"\r").decode("utf-8")
        if "\x00" in text or "\r" in text:
            raise ValueError("Invalid launcher input")
        lines.append(text)
    token, provider, model, key, base, fallback, fallback_model, fallback_key, fallback_base, live = lines
    if provider not in PROVIDERS or fallback not in PROVIDERS or live not in {"yes", "no"}:
        raise ValueError("Invalid launcher choice")
    if provider == "off" and fallback != "off":
        raise ValueError("Fallback requires an active provider")
    if fallback != "off" and fallback == provider:
        raise ValueError("Fallback must use a different provider")
    providers = []
    for identifier, selected_model, api_key, base_url in (
        (provider, model, key, base), (fallback, fallback_model, fallback_key, fallback_base),
    ):
        if identifier != "off":
            providers.append({
                "provider": identifier, "model": selected_model,
                "api_key": api_key, "base_url": base_url,
            })
    return {
        "version": 1, "telegram": {"bot_token": token},
        "llm": {"active_provider": provider, "providers": providers,
                "fallback_enabled": fallback != "off"},
        "live_smoke": live == "yes",
    }


def main() -> int:
    try:
        payload = encode_lines(sys.stdin.buffer)
        serialized = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        if len(serialized) > MAX_BOOTSTRAP_BYTES:
            raise ValueError("Serialized bootstrap is too large")
        sys.stdout.buffer.write(b"Launcher input valid; no credentials were printed.\n")
        sys.stdout.buffer.flush()
        return 0
    except (ValueError, UnicodeError, OSError):
        sys.stderr.buffer.write(b"Launcher input rejected; no credentials were printed.\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
