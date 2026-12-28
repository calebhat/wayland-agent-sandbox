"""Isolated nested Wayland compositor sandbox, virtual GUI input, and PipeWire audio routing."""

from __future__ import annotations

import os
from pathlib import Path

__version__ = "0.1.0"

DEFAULT_APP_DIRNAME = "wayland-agent-sandbox"
STATE_FILENAME = "sandbox.json"


def get_runtime_dir() -> Path:
    """Return the active XDG runtime directory."""
    raw = os.environ.get("XDG_RUNTIME_DIR")
    if raw:
        return Path(raw)
    return Path(f"/run/user/{os.getuid()}")


def get_state_dir(override: str | Path | None = None) -> Path:
    """Resolve the sandbox state directory (CLI override > env var > XDG_STATE_HOME)."""
    if override:
        return Path(override).expanduser()
    env_override = os.environ.get("WAYLAND_SANDBOX_STATE_DIR")
    if env_override:
        return Path(env_override).expanduser()
    xdg_state = os.environ.get("XDG_STATE_HOME")
    base = Path(xdg_state).expanduser() if xdg_state else (Path.home() / ".local" / "state")
    return base / DEFAULT_APP_DIRNAME


def get_state_file(state_dir: str | Path | None = None) -> Path:
    """Return the path to the sandbox state JSON file."""
    return get_state_dir(state_dir) / STATE_FILENAME


__all__ = [
    "__version__",
    "DEFAULT_APP_DIRNAME",
    "STATE_FILENAME",
    "get_runtime_dir",
    "get_state_dir",
    "get_state_file",
]
