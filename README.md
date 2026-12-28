# wayland-agent-sandbox

Run any Linux GUI application inside a **nested Sway Wayland compositor** with isolated virtual mouse/keyboard input, background screenshot capture, two-way Wayland clipboard sync, and dedicated PipeWire virtual audio routing.

Built for **desktop AI agents** and **background DAW / studio automation** — let an agent see, click, type, and listen to an app on a background workspace while you keep working uninterrupted on your main workspace, with zero cursor hijacking, zero focus theft, and zero audio bleed.

## Architecture

```text
Host Wayland Compositor (e.g., Hyprland / Sway / GNOME)
├── Workspace 1: Your desktop (physical mouse, keyboard, and speakers untouched)
└── Workspace 2: Nested Sway Compositor (wayland-sandbox)
    ├── Isolated Wayland Socket (e.g., wayland-2) + Private XWayland
    ├── Target GUI App (browser, DAW, Electron app, IDE, etc.)
    ├── Virtual Input & Capture (wayland-sandbox-gui)
    │   ├── Mouse:      swaymsg seat - cursor set/press/release
    │   ├── Keyboard:   WAYLAND_DISPLAY=wayland-2 wtype (+ XWayland XTest fallback)
    │   └── Capture:    WAYLAND_DISPLAY=wayland-2 grim
    ├── Two-Way Clipboard Bridge (wl-paste <-> wl-copy with SHA-256 loop guard)
    └── PipeWire Audio Isolation (wayland-audio-route)
        ├── Virtual Sink: agent_sandbox (+ pure agent_sandbox.monitor tap)
        └── Auto-Follow:  Workspace 2 -> speakers + monitor | Other WS -> virtual sink only
```

When you switch to the sandbox workspace, the target app is immediately full-size and interactive with your real mouse, keyboard, and speakers. When you switch back, the agent continues working silently in the background.

## Features

- **Zero Python dependencies** — 100% Python standard library (`Python >= 3.10`).
- **Any GUI application** — launch browsers, DAWs, editors, or XWayland apps via `--cmd`.
- **Isolated virtual pointer & keyboard** — no `/dev/uinput`, no physical cursor movement, no host focus stealing.
- **Background screenshots** — capture full or cropped PNGs via `grim` even when the sandbox is on an inactive workspace (uses Hyprland `render_unfocused` automatically).
- **Two-way clipboard sync** — lightweight event-driven `wl-paste`/`wl-copy` bridge between host and sandbox.
- **PipeWire virtual sink & workspace auto-follow** — tap clean app-only audio via `<sink>.monitor` and automatically mute/unmute physical speakers as you enter or leave the sandbox workspace.
- **XDG compliant** — stores runtime metadata under `$XDG_STATE_HOME/wayland-agent-sandbox` (or `~/.local/state/wayland-agent-sandbox`), overridable via `--state-dir` or `WAYLAND_SANDBOX_STATE_DIR`.

## System Dependencies

Install the native Wayland/PipeWire utilities for your Linux distribution:

| Tool | Package (Arch / Ubuntu) | Purpose |
| --- | --- | --- |
| `sway`, `swaymsg` | `sway` | Nested Wayland compositor & virtual cursor IPC |
| `grim` | `grim` | Background screenshot capture |
| `wtype` | `wtype` | Wayland virtual keyboard injection |
| `wl-paste`, `wl-copy` | `wl-clipboard` | Two-way Wayland clipboard sync |
| `pactl`, `pw-link` | `pipewire`, `libpulse` / `pipewire-pulse` | Virtual null sink & PipeWire link routing |
| `hyprctl` *(optional)* | `hyprland` | Silent workspace placement, `render_unfocused`, and audio auto-follow |

Example on Arch Linux:

```bash
sudo pacman -S sway grim wtype wl-clipboard pipewire pipewire-pulse
```

## Installation

```bash
pip install .
```

For development and running tests:

```bash
pip install -e ".[dev]"
pytest
```

## CLI Usage

### 1. Launch and manage a sandbox (`wayland-sandbox`)

Launch a browser for an AI desktop agent on Workspace 2:

```bash
wayland-sandbox start \
  --cmd "chromium --new-window https://example.com" \
  --app-id chromium \
  --workspace 2 \
  --width 1920 \
  --height 1080
```

Launch a DAW in isolation (e.g., Bitwig Studio):

```bash
wayland-sandbox start \
  --cmd "bitwig-studio" \
  --app-id BitwigStudio \
  --workspace 2 \
  --float-pattern "(?i)(Plugin|Settings|Export|Save|Open)"
```

Inspect status, execute an extra command inside the sandbox, restore focus, or stop cleanly:

```bash
wayland-sandbox status
wayland-sandbox exec "xterm"
wayland-sandbox restore --focus
wayland-sandbox stop
```

### 2. Background capture & isolated input (`wayland-sandbox-gui`)

All coordinates are sandbox output-relative pixels (`0..width-1`, `0..height-1`).

```bash
# Inspect sandbox dimensions and display sockets
wayland-sandbox-gui info

# Capture full window or cropped region (works even while you are on Workspace 1)
wayland-sandbox-gui screenshot -o /tmp/sandbox.png
wayland-sandbox-gui screenshot --crop 0,0,800,600 -o /tmp/topbar.png

# Virtual pointer actions (zero physical mouse movement)
wayland-sandbox-gui move 640 360
wayland-sandbox-gui click 640 360
wayland-sandbox-gui click 640 360 --button right
wayland-sandbox-gui click 640 360 --double
wayland-sandbox-gui drag 200 300 500 300 --steps 20 --duration 0.3
wayland-sandbox-gui scroll 640 360 -4

# Virtual keyboard actions (zero host focus theft)
wayland-sandbox-gui key "ctrl+l"
wayland-sandbox-gui type "https://example.com" --select-all --enter
```

### 3. PipeWire virtual sink & workspace-aware audio routing (`wayland-audio-route`)

Configure the virtual sink name via `--sink-name` or `WAYLAND_SANDBOX_SINK` (defaults to `agent_sandbox`).

```bash
# Create the PipeWire virtual null sink (exposes agent_sandbox.monitor)
wayland-audio-route ensure-sink --sink-name agent_sandbox

# Route app audio ONLY to the isolated virtual sink (silent on your speakers)
wayland-audio-route sandbox --app-node "Bitwig Studio"

# Route app audio to physical speakers while keeping the virtual monitor tap live
wayland-audio-route speakers --app-node "Bitwig Studio"

# One-shot workspace check (speakers if viewing sandbox workspace, else virtual sink)
wayland-audio-route sync --app-node "Bitwig Studio"

# Continuous Hyprland workspace auto-follow daemon
wayland-audio-route auto --app-node "Bitwig Studio" --interval 0.5

# Inspect current sink, links, and workspace state
wayland-audio-route status --app-node "Bitwig Studio"
```

Once active, any audio capture or analysis tool can record isolated app audio directly from `agent_sandbox.monitor` (e.g., via `pw-record --target agent_sandbox.monitor out.wav`) with zero desktop audio bleed.

## License

MIT License — see [LICENSE](LICENSE).

---

## Part of the NOVA Open-Source Suite

This repository is part of the modular [**NOVA Open-Source Suite**](https://github.com/calebhat/nova-suite) — [browse all `nova-suite` repositories on GitHub](https://github.com/calebhat?tab=repositories&q=topic:nova-suite).
