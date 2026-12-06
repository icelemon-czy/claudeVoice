"""Configuration: the environment snapshot every component reads, redaction, and the Qwen endpoint.

Three jobs. (1) `~/.config/claudevoice/.env` is read ONCE into a snapshot that never shadows the
real environment — secrets and endpoint config only; harness-control names (`CLAUDEVOICE_*`,
except the two timing knobs) are refused from the file so a checked-out file cannot re-wire the
host. (2) Anything derived from a secret name is redacted before it can reach a log or a prompt.
(3) The realtime WebSocket URI is built here and nowhere else.

No component reads os.environ for config; they call cfg. `CLAUDEVOICE_STATE_DIR` is the deliberate
exception: the plugin hooks run under system python without this package, so both sides read that
name from the environment only — a file value could never reach the hooks anyway.

Adapted from bettercallgpt (MIT License, StoryArcade) — voice/config.py.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

DEFAULT_MODEL = "qwen3.8-omni-flash-realtime"
DEFAULT_VOICE = "Tina"
DEFAULT_VAD = "semantic_vad"
DEFAULT_REGION = "cn-beijing"
DEFAULT_INPUT_RATE = 16000
DEFAULT_OUTPUT_RATE = 24000

# Names loaded from the file, keyed by name. Populated once by `load_env_file`; a name already
# present in the real environment is never overwritten by the file.
_ENV_FILE: dict[str, str] = {}
_LOADED = False

# Harness-control names the file may not set. The two timing knobs are daemon policy, allowed.
_REFUSED_PREFIXES = ("CLAUDEVOICE_",)
_FILE_ALLOWED = ("CLAUDEVOICE_IDLE_MINUTES", "CLAUDEVOICE_ROLLOVER_MINUTES",
                 "CLAUDEVOICE_INPUT_DEVICE", "CLAUDEVOICE_OUTPUT_DEVICE")

# Names whose VALUE is a secret. Anything matching is redacted wherever it would be printed.
_SECRET_MARKERS = ("KEY", "SECRET", "TOKEN", "PASSWORD", "CREDENTIAL")

_REDACTED = "<redacted>"


class ConfigError(ValueError):
    """A missing or invalid setting, named — never with its value."""


def env_file_path() -> Path:
    """Where the snapshot is read from. `CLAUDEVOICE_ENV_FILE` (environment only) wins;
    otherwise the installed per-user config file."""
    override = os.environ.get("CLAUDEVOICE_ENV_FILE")
    if override:
        return Path(override)
    return Path.home() / ".config" / "claudevoice" / ".env"


def load_env_file(path: str | Path | None = None, *, force: bool = False) -> dict[str, str]:
    """Read the `.env` snapshot. Idempotent: later calls are no-ops unless `force`.

    Parsing is deliberately dumb — `KEY=VALUE`, `#` comments, an inline `  #` comment stripped,
    one layer of surrounding quotes removed. No interpolation, no export syntax, no multi-line
    values: a config file that can compute is a config file that can surprise.
    """
    global _LOADED
    if _LOADED and not force:
        return _ENV_FILE
    if force:
        _ENV_FILE.clear()
    target = Path(path) if path is not None else env_file_path()
    try:
        text = target.read_text(encoding="utf-8")
    except Exception:
        # A missing or unreadable .env is the normal case on a machine configured by real
        # environment variables. It is never an error.
        _LOADED = True
        return _ENV_FILE
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = (part.strip() for part in line.split("=", 1))
        if not name:
            continue
        if name.startswith(_REFUSED_PREFIXES) and name not in _FILE_ALLOWED:
            continue
        if "  #" in value:
            value = value.split("  #", 1)[0].strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if name not in os.environ:
            _ENV_FILE[name] = value
    _LOADED = True
    return _ENV_FILE


def cfg(name: str, default: str = "") -> str:
    """The value of `name`: real environment first, then the file snapshot, then `default`."""
    load_env_file()
    return os.environ.get(name) or _ENV_FILE.get(name) or default


def state_root() -> Path:
    """Root of the per-session call state directories. ENVIRONMENT ONLY — the plugin hooks
    (system python, no package import) resolve the same name the same way."""
    override = os.environ.get("CLAUDEVOICE_STATE_DIR")
    if override:
        return Path(override)
    return Path.home() / ".local" / "state" / "claudevoice"


def input_rate() -> int:
    return int(cfg("QWEN_INPUT_RATE", str(DEFAULT_INPUT_RATE)))


def input_device() -> str:
    """Input device name substring or index; empty = the Mac's current default input, which
    the call also follows when it changes mid-call. Pin a name only to override the default
    (macOS also lists phantom devices, e.g. AirPods '- Find My', that open but deliver
    silence)."""
    return cfg("CLAUDEVOICE_INPUT_DEVICE").strip()


def output_device() -> str:
    """Output device name substring or index; empty = the Mac's current default output."""
    return cfg("CLAUDEVOICE_OUTPUT_DEVICE").strip()


def output_rate() -> int:
    return int(cfg("QWEN_OUTPUT_RATE", str(DEFAULT_OUTPUT_RATE)))


def speech_rate() -> float:
    """Voice output speed for the qwen-audio family, 0.5–2.0 (default 1.0)."""
    try:
        rate = float(cfg("QWEN_SPEECH_RATE", "1.0"))
    except ValueError:
        return 1.0
    return max(0.5, min(2.0, rate))


def vad_type() -> str:
    vad = cfg("QWEN_VAD", DEFAULT_VAD).strip()
    allowed = ("semantic_vad", "semantic_vad_ec", "server_vad",   # omni family
               "smart_turn", "smart_turn_v2")                     # audio family
    if vad not in allowed:
        raise ConfigError(f"QWEN_VAD must be one of {', '.join(allowed)} (got {vad!r})")
    return vad


def realtime_uri() -> str:
    """The WebSocket URI. `QWEN_ENDPOINT` (a full wss:// base, for legacy models) wins;
    otherwise the workspace-bound domain current models require."""
    model = cfg("QWEN_REALTIME_MODEL", DEFAULT_MODEL).strip()
    endpoint = cfg("QWEN_ENDPOINT").strip()
    if endpoint:
        if "model=" in endpoint:
            return endpoint
        sep = "&" if "?" in endpoint else "?"
        return f"{endpoint}{sep}model={model}"
    workspace = cfg("QWEN_WORKSPACE_ID").strip()
    region = cfg("QWEN_REGION", DEFAULT_REGION).strip()
    if not workspace:
        raise ConfigError(
            "QWEN_WORKSPACE_ID is required (or set QWEN_ENDPOINT to a legacy wss:// endpoint)")
    return f"wss://{workspace}.{region}.maas.aliyuncs.com/api-ws/v1/realtime?model={model}"


def _is_placeholder(value: str) -> bool:
    """The .env.example ships PASTE_YOUR_... placeholders; a non-empty placeholder is still
    a missing setting (otherwise doctor smiles and the first connection eats a 401)."""
    return value.strip().upper().startswith("PASTE_YOUR")


def missing_credentials() -> list[str]:
    """Names of missing required settings — names only, never values. What doctor/start print."""
    missing = []
    key = cfg("DASHSCOPE_API_KEY").strip()
    if not key or _is_placeholder(key):
        missing.append("DASHSCOPE_API_KEY")
    workspace = cfg("QWEN_WORKSPACE_ID").strip()
    if not cfg("QWEN_ENDPOINT").strip() and (not workspace or _is_placeholder(workspace)):
        missing.append("QWEN_WORKSPACE_ID")
    return missing


def is_secret_name(name: str) -> bool:
    """Whether a name's VALUE must never be printed. Name-based, not value-based: a heuristic on
    the value would leak the one key that happens not to look like one."""
    upper = name.upper()
    return any(marker in upper for marker in _SECRET_MARKERS)


def redact(name: str, value: str) -> str:
    """The printable form of one setting."""
    if not value:
        return ""
    return _REDACTED if is_secret_name(name) else value


def redact_text(text: str) -> str:
    """Remove every known secret VALUE from free text before it is logged or spoken.

    Values, not names: a stack trace or a provider error can echo a key without naming it.
    """
    load_env_file()
    values = set()
    for name in set(list(_ENV_FILE) + list(os.environ)):
        if not is_secret_name(name):
            continue
        value = os.environ.get(name) or _ENV_FILE.get(name) or ""
        # Short values are not distinctive enough to substring-replace safely.
        if len(value) >= 8 and value in text:
            values.add(value)
    if not values:
        return text
    # ONE pass, longest first: a secret that is a prefix of another must not be replaced
    # first and leave the longer one's tail behind.
    pattern = "|".join(re.escape(v) for v in sorted(values, key=len, reverse=True))
    return re.sub(pattern, _REDACTED, text)


def redact_tree(value: Any) -> Any:
    """`redact_text` over every string leaf of a JSON-shaped value (dicts, lists, strings).
    Keys and non-string leaves pass unchanged. For records that leave the process or persist."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {k: redact_tree(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_tree(v) for v in value]
    return value


def snapshot(names: tuple[str, ...]) -> dict[str, str]:
    """A printable view of the named settings — secrets already redacted. What a diagnostic
    prints, so no caller has to remember which names are sensitive."""
    return {name: redact(name, cfg(name)) for name in names}