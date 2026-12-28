#!/usr/bin/env python3
"""Sandbox-isolated GUI screenshot and virtual input primitives.

Operates exclusively against an active nested Sway compositor sandbox:
  - `screenshot`: background capture via `WAYLAND_DISPLAY=<sandbox> grim`
  - `move` / `click` / `drag` / `scroll`: isolated virtual cursor via `swaymsg seat - cursor`
  - `key` / `type`: isolated virtual keyboard via `WAYLAND_DISPLAY=<sandbox> wtype`
    with private XWayland `XTest` fallback for X11/XWayland clients

All coordinates are sandbox output-relative pixels (0..width-1, 0..height-1).
Zero host pointer movement and zero host window focus theft.
"""

from __future__ import annotations

import argparse
import ctypes
import fcntl
import json
import os
import shutil
import struct
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from . import get_runtime_dir, get_state_dir, get_state_file

MODIFIER_MAP: dict[str, str] = {
    "ctrl": "ctrl",
    "control": "ctrl",
    "shift": "shift",
    "alt": "alt",
    "super": "logo",
    "meta": "logo",
    "logo": "logo",
}

WTYPE_KEY_MAP: dict[str, str] = {
    "enter": "Return",
    "return": "Return",
    "esc": "Escape",
    "escape": "Escape",
    "space": "space",
    "tab": "Tab",
    "backspace": "BackSpace",
    "del": "Delete",
    "delete": "Delete",
    "up": "Up",
    "down": "Down",
    "left": "Left",
    "right": "Right",
    "home": "Home",
    "end": "End",
    "pageup": "Prior",
    "pagedown": "Next",
}

# Linux /dev/uinput ioctl & evdev constants for optional host-compositor absolute pointer fallback
_UI_SET_EVBIT = 0x40045564
_UI_SET_KEYBIT = 0x40045565
_UI_SET_RELBIT = 0x40045566
_UI_SET_ABSBIT = 0x40045567
_UI_DEV_CREATE = 0x5501
_UI_DEV_DESTROY = 0x5502
_UI_DEV_SETUP = 0x405C5503
_UI_ABS_SETUP = 0x401C5504
_EV_SYN = 0x00
_EV_KEY = 0x01
_EV_REL = 0x02
_EV_ABS = 0x03
_SYN_REPORT = 0x00
_REL_WHEEL = 0x08
_ABS_X = 0x00
_ABS_Y = 0x01
_ABS_MAX = 65535
_BUS_USB = 0x03
BTN_LEFT = 0x110
BTN_RIGHT = 0x111
BTN_MIDDLE = 0x112


class UInputPointer:
    """Kernel /dev/uinput absolute pointer fallback when driving a host Wayland compositor directly."""

    def __init__(self, screen_w: int, screen_h: int, *, device_name: str = "wayland-sandbox-uinput") -> None:
        self.screen_w = max(1, int(screen_w))
        self.screen_h = max(1, int(screen_h))
        self.fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)
        try:
            for ev in (_EV_KEY, _EV_ABS, _EV_REL):
                fcntl.ioctl(self.fd, _UI_SET_EVBIT, ev)
            for btn in (BTN_LEFT, BTN_RIGHT, BTN_MIDDLE):
                fcntl.ioctl(self.fd, _UI_SET_KEYBIT, btn)
            fcntl.ioctl(self.fd, _UI_SET_RELBIT, _REL_WHEEL)
            fcntl.ioctl(self.fd, _UI_SET_ABSBIT, _ABS_X)
            fcntl.ioctl(self.fd, _UI_SET_ABSBIT, _ABS_Y)
            for code in (_ABS_X, _ABS_Y):
                abs_setup = struct.pack("=H2x6i", code, 0, 0, _ABS_MAX, 0, 0, 0)
                fcntl.ioctl(self.fd, _UI_ABS_SETUP, abs_setup)
            name = device_name.encode("utf-8")[:79].ljust(80, b"\x00")
            dev_setup = struct.pack("=4H80sI", _BUS_USB, 0x1234, 0x5678, 1, name, 0)
            fcntl.ioctl(self.fd, _UI_DEV_SETUP, dev_setup)
            fcntl.ioctl(self.fd, _UI_DEV_CREATE)
            time.sleep(0.18)
        except Exception:
            os.close(self.fd)
            raise

    @staticmethod
    def scale_abs(coord: int, extent: int) -> int:
        clamped = max(0, min(max(1, extent) - 1, int(coord)))
        return int(round((clamped / max(1, extent - 1)) * _ABS_MAX))

    def _emit(self, ev_type: int, code: int, value: int) -> None:
        now = time.time()
        sec = int(now)
        usec = int((now - sec) * 1_000_000)
        os.write(self.fd, struct.pack("=qqHHi", sec, usec, ev_type, code, value))

    def _syn(self) -> None:
        self._emit(_EV_SYN, _SYN_REPORT, 0)

    def move_abs(self, screen_x: int, screen_y: int) -> None:
        self._emit(_EV_ABS, _ABS_X, self.scale_abs(screen_x, self.screen_w))
        self._emit(_EV_ABS, _ABS_Y, self.scale_abs(screen_y, self.screen_h))
        self._syn()

    def button(self, btn_code: int, pressed: bool) -> None:
        self._emit(_EV_KEY, btn_code, 1 if pressed else 0)
        self._syn()

    def wheel(self, delta: int) -> None:
        self._emit(_EV_REL, _REL_WHEEL, int(delta))
        self._syn()

    def close(self) -> None:
        try:
            fcntl.ioctl(self.fd, _UI_DEV_DESTROY)
        except OSError:
            pass
        os.close(self.fd)

    def __enter__(self) -> "UInputPointer":
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()


def parse_tesseract_tsv(
    tsv_text: str,
    *,
    offset_x: int = 0,
    offset_y: int = 0,
    scale: int = 1,
    min_conf: float = 25.0,
) -> tuple[list[str], list[dict[str, Any]]]:
    """Parse Tesseract TSV output into grouped lines and sandbox-relative word bounding boxes."""
    eff_scale = max(1, int(scale))
    words: list[dict[str, Any]] = []
    lines_map: dict[tuple[str, str, str], list[str]] = {}
    for row in tsv_text.splitlines()[1:]:
        cols = row.split("\t")
        if len(cols) < 12:
            continue
        txt = cols[11].strip()
        if not txt:
            continue
        try:
            conf = float(cols[10])
        except ValueError:
            conf = -1.0
        if conf < float(min_conf):
            continue
        lx = int(cols[6]) // eff_scale + int(offset_x)
        ly = int(cols[7]) // eff_scale + int(offset_y)
        lw = max(1, int(cols[8]) // eff_scale)
        lh = max(1, int(cols[9]) // eff_scale)
        words.append(
            {
                "text": txt,
                "x": lx + lw // 2,
                "y": ly + lh // 2,
                "box": [lx, ly, lw, lh],
                "conf": round(conf, 1),
            }
        )
        key = (cols[2], cols[3], cols[4])
        lines_map.setdefault(key, []).append(txt)
    return [" ".join(v) for v in lines_map.values()], words


def get_active_sandbox(
    state_dir: str | Path | None = None,
    runtime_dir: Path | None = None,
    swaysock: str | None = None,
    wayland_display: str | None = None,
) -> dict[str, Any]:
    """Load and validate an active nested Sway sandbox with live output geometry."""
    rt = runtime_dir or get_runtime_dir()
    data: dict[str, Any]
    if swaysock and wayland_display:
        data = {
            "pid": 0,
            "swaysock": swaysock,
            "wayland_display": wayland_display,
        }
    else:
        state_file = get_state_file(state_dir)
        if not state_file.exists():
            raise RuntimeError(
                f"No active sandbox state at {state_file}. Start one with `wayland-sandbox start`."
            )
        data = json.loads(state_file.read_text(encoding="utf-8"))
        pid = int(data.get("pid", 0))
        sock = Path(str(data.get("swaysock", "")))
        wd = str(data.get("wayland_display", ""))
        if pid <= 0 or not sock.exists() or not wd or not (rt / wd).exists():
            raise RuntimeError("Sandbox state is stale or nested Sway is not running.")
        try:
            os.kill(pid, 0)
        except OSError as exc:
            raise RuntimeError(f"Sandbox Sway process (pid {pid}) is no longer running.") from exc

    proc = subprocess.run(
        ["swaymsg", "-s", str(data["swaysock"]), "-t", "get_outputs"],
        capture_output=True,
        text=True,
        timeout=2.0,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"Failed to query nested Sway outputs: {proc.stderr.strip() or proc.stdout.strip()}")

    outs = json.loads(proc.stdout)
    if not outs:
        raise RuntimeError("Nested Sway compositor has no active outputs.")
    rect = outs[0].get("rect") or outs[0].get("current_mode") or {}
    w = int(rect.get("width", 0))
    h = int(rect.get("height", 0))
    if w <= 0 or h <= 0:
        raise RuntimeError("Nested Sway output reported zero dimensions.")

    data["width"] = w
    data["height"] = h
    return data


def sandbox_env(sb: dict[str, Any], runtime_dir: Path | None = None) -> dict[str, str]:
    """Construct an environment dict targeting ONLY the isolated nested Sway compositor."""
    env = os.environ.copy()
    env["XDG_RUNTIME_DIR"] = str(runtime_dir or get_runtime_dir())
    env["WAYLAND_DISPLAY"] = str(sb["wayland_display"])
    env["SWAYSOCK"] = str(sb["swaysock"])
    return env


def sway_cmd(sb: dict[str, Any], command: str) -> None:
    """Execute a command via swaymsg against the sandbox's IPC socket."""
    proc = subprocess.run(
        ["swaymsg", "-s", str(sb["swaysock"]), command],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"swaymsg '{command}' failed: {proc.stderr.strip() or proc.stdout.strip()}")


def validate_bounds(width: int, height: int, x: int, y: int) -> None:
    """Ensure coordinates lie within the sandbox output bounds."""
    if x < 0 or y < 0 or x >= width or y >= height:
        raise ValueError(
            f"Coordinates ({x}, {y}) are outside sandbox bounds (0..{width - 1}, 0..{height - 1})."
        )


def parse_crop(crop: str, width: int, height: int) -> tuple[int, int, int, int]:
    """Parse and clamp an 'x,y,w,h' crop string against sandbox output bounds."""
    parts = [int(p.strip()) for p in crop.split(",")]
    if len(parts) != 4:
        raise ValueError("--crop must be x,y,w,h (sandbox-relative pixels).")
    cx, cy, cw, ch = parts
    cx = max(0, min(width - 1, cx))
    cy = max(0, min(height - 1, cy))
    cw = max(1, min(width - cx, cw))
    ch = max(1, min(height - cy, ch))
    return cx, cy, cw, ch


def build_wtype_key_cmd(combo: str) -> list[str]:
    """Build a `wtype` argv list for a key combination like 'ctrl+shift+s' or 'Escape'."""
    parts = [p.strip() for p in combo.split("+") if p.strip()]
    if not parts:
        raise ValueError("Empty key combo.")
    mods = [MODIFIER_MAP.get(p.lower(), p.lower()) for p in parts[:-1]]
    mapped = WTYPE_KEY_MAP.get(parts[-1].lower(), parts[-1])
    cmd = ["wtype"]
    for mod in mods:
        cmd.extend(["-M", mod])
    cmd.extend(["-k", mapped])
    for mod in reversed(mods):
        cmd.extend(["-m", mod])
    return cmd


def get_sandbox_x11_display(sb: dict[str, Any]) -> str | None:
    """Locate the sandbox's private XWayland DISPLAY (e.g. ':1') if active."""
    if sb.get("x11_display"):
        return str(sb["x11_display"])
    try:
        sway_pid = int(sb.get("pid", 0))
        proc_root = Path("/proc")
        if sway_pid > 0:
            for entry in proc_root.iterdir():
                if not entry.name.isdigit():
                    continue
                try:
                    cmd = (entry / "cmdline").read_bytes()
                    if b"Xwayland" in cmd:
                        ppid_lines = [
                            line
                            for line in (entry / "status").read_text(encoding="utf-8", errors="ignore").splitlines()
                            if line.startswith("PPid:")
                        ]
                        if ppid_lines and int(ppid_lines[0].split()[1]) == sway_pid:
                            parts = [p.decode("utf-8", "ignore") for p in cmd.split(b"\x00") if p]
                            for p in parts[1:]:
                                if p.startswith(":"):
                                    return p
                except OSError:
                    continue

        wd_token = f"WAYLAND_DISPLAY={sb['wayland_display']}".encode()
        for entry in proc_root.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                env_bytes = (entry / "environ").read_bytes()
                if wd_token in env_bytes:
                    for item in env_bytes.split(b"\x00"):
                        if item.startswith(b"DISPLAY="):
                            return item.split(b"=", 1)[1].decode("utf-8", "ignore")
            except OSError:
                continue
    except Exception:
        pass
    return None


class XTestKeyboard:
    """Direct XTest keyboard injector targeting ONLY the sandbox's private XWayland DISPLAY."""

    SHIFT_CHARS = set('~!@#$%^&*()_+{}|:"<>?ABCDEFGHIJKLMNOPQRSTUVWXYZ')
    CHAR_TO_KEYSYM: dict[str, str] = {
        " ": "space",
        "-": "minus",
        "_": "underscore",
        ".": "period",
        ",": "comma",
        "/": "slash",
        "\\": "backslash",
        ":": "colon",
        ";": "semicolon",
        "'": "apostrophe",
        '"': "quotedbl",
        "(": "parenleft",
        ")": "parenright",
        "[": "bracketleft",
        "]": "bracketright",
        "{": "braceleft",
        "}": "braceright",
        "+": "plus",
        "=": "equal",
        "!": "exclam",
        "@": "at",
        "#": "numbersign",
        "$": "dollar",
        "%": "percent",
        "^": "asciicircum",
        "&": "ampersand",
        "*": "asterisk",
        "?": "question",
        "<": "less",
        ">": "greater",
        "~": "asciitilde",
        "`": "grave",
        "|": "bar",
    }
    KEY_ALIASES: dict[str, str] = {
        "ctrl": "Control_L",
        "control": "Control_L",
        "shift": "Shift_L",
        "alt": "Alt_L",
        "super": "Super_L",
        "meta": "Super_L",
        "logo": "Super_L",
        "enter": "Return",
        "return": "Return",
        "esc": "Escape",
        "escape": "Escape",
        "space": "space",
        "tab": "Tab",
        "backspace": "BackSpace",
        "del": "Delete",
        "delete": "Delete",
        "up": "Up",
        "down": "Down",
        "left": "Left",
        "right": "Right",
        "home": "Home",
        "end": "End",
        "pageup": "Prior",
        "pagedown": "Next",
    }

    def __init__(self, display_name: str) -> None:
        self.x11 = ctypes.CDLL("libX11.so.6")
        self.xtst = ctypes.CDLL("libXtst.so.6")
        self.x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        self.x11.XOpenDisplay.restype = ctypes.c_void_p
        self.x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
        self.x11.XFlush.argtypes = [ctypes.c_void_p]
        self.x11.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
        self.x11.XStringToKeysym.argtypes = [ctypes.c_char_p]
        self.x11.XStringToKeysym.restype = ctypes.c_ulong
        self.x11.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        self.x11.XKeysymToKeycode.restype = ctypes.c_uint
        self.xtst.XTestFakeKeyEvent.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_int,
            ctypes.c_ulong,
        ]
        self.dpy = self.x11.XOpenDisplay(display_name.encode("utf-8"))
        if not self.dpy:
            raise RuntimeError(f"Failed to open sandbox XWayland display {display_name}")

    def __enter__(self) -> "XTestKeyboard":
        return self

    def __exit__(self, *exc: Any) -> None:
        if self.dpy:
            self.x11.XSync(self.dpy, 0)
            self.x11.XCloseDisplay(self.dpy)
            self.dpy = None

    def _keycode(self, keysym_name: str) -> int:
        ks = self.x11.XStringToKeysym(keysym_name.encode("utf-8"))
        if not ks:
            raise ValueError(f"Unknown X11 keysym: {keysym_name}")
        kc = self.x11.XKeysymToKeycode(self.dpy, ks)
        if not kc:
            raise ValueError(f"No X11 keycode for keysym: {keysym_name}")
        return kc

    def _key_event(self, keycode: int, is_press: bool) -> None:
        self.xtst.XTestFakeKeyEvent(self.dpy, keycode, 1 if is_press else 0, 0)
        self.x11.XFlush(self.dpy)

    def send_combo(self, combo: str) -> None:
        parts = [p.strip() for p in combo.split("+") if p.strip()]
        if not parts:
            raise ValueError("Empty key combo.")
        mod_codes = [self._keycode(self.KEY_ALIASES.get(p.lower(), p)) for p in parts[:-1]]
        last = parts[-1]
        key_name = self.KEY_ALIASES.get(last.lower(), self.CHAR_TO_KEYSYM.get(last, last))
        kc = self._keycode(key_name)
        for mc in mod_codes:
            self._key_event(mc, True)
            time.sleep(0.015)
        self._key_event(kc, True)
        time.sleep(0.025)
        self._key_event(kc, False)
        time.sleep(0.015)
        for mc in reversed(mod_codes):
            self._key_event(mc, False)
            time.sleep(0.015)

    def type_text(self, text: str) -> None:
        shift_kc = self._keycode("Shift_L")
        for ch in text:
            need_shift = ch in self.SHIFT_CHARS
            ks_name = self.CHAR_TO_KEYSYM.get(ch, ch)
            kc = self._keycode(ks_name)
            if need_shift:
                self._key_event(shift_kc, True)
                time.sleep(0.008)
            self._key_event(kc, True)
            time.sleep(0.012)
            self._key_event(kc, False)
            if need_shift:
                time.sleep(0.008)
                self._key_event(shift_kc, False)
            time.sleep(0.012)


def _wtype_run(cmd: list[str], sb: dict[str, Any]) -> None:
    proc = subprocess.run(cmd, env=sandbox_env(sb), capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"wtype failed: {proc.stderr.strip() or proc.stdout.strip()}")


def cmd_info(args: argparse.Namespace) -> dict[str, Any]:
    sb = get_active_sandbox(
        state_dir=args.state_dir,
        swaysock=args.swaysock,
        wayland_display=args.wayland_display,
    )
    return {
        "ok": True,
        "mode": "isolated-sandbox",
        "width": sb["width"],
        "height": sb["height"],
        "wayland_display": sb["wayland_display"],
        "swaysock": sb["swaysock"],
        "x11_display": get_sandbox_x11_display(sb),
        "workspace": sb.get("workspace"),
    }


def cmd_screenshot(args: argparse.Namespace) -> dict[str, Any]:
    sb = get_active_sandbox(
        state_dir=args.state_dir,
        swaysock=args.swaysock,
        wayland_display=args.wayland_display,
    )
    w, h = int(sb["width"]), int(sb["height"])
    if args.crop:
        cx, cy, cw, ch = parse_crop(args.crop, w, h)
    else:
        cx, cy, cw, ch = 0, 0, w, h

    if args.output:
        out_path = Path(args.output).expanduser()
        out_path.parent.mkdir(parents=True, exist_ok=True)
    else:
        captures_dir = get_state_dir(args.state_dir) / "captures"
        captures_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        out_path = captures_dir / f"shot-{stamp}.png"

    geom = f"{cx},{cy} {cw}x{ch}"
    proc = subprocess.run(
        ["grim", "-g", geom, str(out_path)],
        env=sandbox_env(sb),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0 or not out_path.exists():
        raise RuntimeError(f"grim screenshot failed: {proc.stderr.strip() or proc.stdout.strip()}")

    return {
        "ok": True,
        "action": "screenshot",
        "image_path": str(out_path),
        "output": {"width": w, "height": h},
        "region": {"x": cx, "y": cy, "width": cw, "height": ch},
    }


def cmd_move(args: argparse.Namespace) -> dict[str, Any]:
    sb = get_active_sandbox(
        state_dir=args.state_dir,
        swaysock=args.swaysock,
        wayland_display=args.wayland_display,
    )
    validate_bounds(sb["width"], sb["height"], args.x, args.y)
    sway_cmd(sb, f"seat - cursor set {args.x} {args.y}")
    return {"ok": True, "action": "move", "x": args.x, "y": args.y}


def cmd_click(args: argparse.Namespace) -> dict[str, Any]:
    sb = get_active_sandbox(
        state_dir=args.state_dir,
        swaysock=args.swaysock,
        wayland_display=args.wayland_display,
    )
    validate_bounds(sb["width"], sb["height"], args.x, args.y)
    btn = {"left": "button1", "middle": "button2", "right": "button3"}[args.button]
    sway_cmd(sb, f"seat - cursor set {args.x} {args.y}")
    time.sleep(0.03)
    clicks = 2 if args.double else 1
    for i in range(clicks):
        sway_cmd(sb, f"seat - cursor press {btn}")
        time.sleep(0.03)
        sway_cmd(sb, f"seat - cursor release {btn}")
        if i + 1 < clicks:
            time.sleep(0.08)
    return {
        "ok": True,
        "action": "double-click" if args.double else "click",
        "button": args.button,
        "x": args.x,
        "y": args.y,
    }


def cmd_drag(args: argparse.Namespace) -> dict[str, Any]:
    sb = get_active_sandbox(
        state_dir=args.state_dir,
        swaysock=args.swaysock,
        wayland_display=args.wayland_display,
    )
    validate_bounds(sb["width"], sb["height"], args.x1, args.y1)
    validate_bounds(sb["width"], sb["height"], args.x2, args.y2)
    btn = {"left": "button1", "middle": "button2", "right": "button3"}[args.button]
    steps = max(2, min(60, args.steps))
    step_delay = max(0.005, args.duration / steps)

    sway_cmd(sb, f"seat - cursor set {args.x1} {args.y1}")
    time.sleep(0.03)
    sway_cmd(sb, f"seat - cursor press {btn}")
    time.sleep(0.03)
    for i in range(1, steps + 1):
        t = i / steps
        ix = int(round(args.x1 + (args.x2 - args.x1) * t))
        iy = int(round(args.y1 + (args.y2 - args.y1) * t))
        sway_cmd(sb, f"seat - cursor set {ix} {iy}")
        time.sleep(step_delay)
    time.sleep(0.03)
    sway_cmd(sb, f"seat - cursor release {btn}")
    return {
        "ok": True,
        "action": "drag",
        "button": args.button,
        "from": [args.x1, args.y1],
        "to": [args.x2, args.y2],
    }


def cmd_scroll(args: argparse.Namespace) -> dict[str, Any]:
    sb = get_active_sandbox(
        state_dir=args.state_dir,
        swaysock=args.swaysock,
        wayland_display=args.wayland_display,
    )
    validate_bounds(sb["width"], sb["height"], args.x, args.y)
    btn = "button4" if args.delta > 0 else "button5"
    sway_cmd(sb, f"seat - cursor set {args.x} {args.y}")
    time.sleep(0.03)
    for _ in range(abs(args.delta)):
        sway_cmd(sb, f"seat - cursor press {btn}")
        sway_cmd(sb, f"seat - cursor release {btn}")
        time.sleep(0.025)
    return {"ok": True, "action": "scroll", "x": args.x, "y": args.y, "delta": args.delta}


def cmd_key(args: argparse.Namespace) -> dict[str, Any]:
    sb = get_active_sandbox(
        state_dir=args.state_dir,
        swaysock=args.swaysock,
        wayland_display=args.wayland_display,
    )
    cmd = build_wtype_key_cmd(args.combo)

    wtype_err: Exception | None = None
    if shutil.which("wtype"):
        try:
            _wtype_run(cmd, sb)
            return {
                "ok": True,
                "backend": "wtype",
                "wayland_display": sb["wayland_display"],
                "action": "key",
                "combo": args.combo,
            }
        except Exception as exc:
            wtype_err = exc

    x11_disp = get_sandbox_x11_display(sb)
    if x11_disp:
        with XTestKeyboard(x11_disp) as kb:
            kb.send_combo(args.combo)
        return {
            "ok": True,
            "backend": "xtest",
            "display": x11_disp,
            "action": "key",
            "combo": args.combo,
        }

    if wtype_err is not None:
        raise wtype_err
    raise RuntimeError("Neither `wtype` nor a sandbox XWayland display is available for key injection.")


def cmd_type(args: argparse.Namespace) -> dict[str, Any]:
    sb = get_active_sandbox(
        state_dir=args.state_dir,
        swaysock=args.swaysock,
        wayland_display=args.wayland_display,
    )
    cmd = ["wtype"]
    if args.select_all:
        cmd.extend(["-M", "ctrl", "-k", "a", "-m", "ctrl", "-s", "40"])
    cmd.extend(["--", args.text])

    wtype_err: Exception | None = None
    if shutil.which("wtype"):
        try:
            _wtype_run(cmd, sb)
            if args.enter:
                _wtype_run(["wtype", "-k", "Return"], sb)
            return {
                "ok": True,
                "backend": "wtype",
                "wayland_display": sb["wayland_display"],
                "action": "type",
                "text": args.text,
                "enter": args.enter,
            }
        except Exception as exc:
            wtype_err = exc

    x11_disp = get_sandbox_x11_display(sb)
    if x11_disp:
        with XTestKeyboard(x11_disp) as kb:
            if args.select_all:
                kb.send_combo("ctrl+a")
                time.sleep(0.04)
            kb.type_text(args.text)
            if args.enter:
                time.sleep(0.04)
                kb.send_combo("Return")
        return {
            "ok": True,
            "backend": "xtest",
            "display": x11_disp,
            "action": "type",
            "text": args.text,
            "enter": args.enter,
        }

    if wtype_err is not None:
        raise wtype_err
    raise RuntimeError("Neither `wtype` nor a sandbox XWayland display is available for text injection.")


def cmd_ocr(args: argparse.Namespace) -> dict[str, Any]:
    """Capture a sandbox screenshot (optionally cropped) and extract word boxes via local Tesseract OCR."""
    if not shutil.which("grim"):
        raise RuntimeError("`grim` is not installed.")
    if not shutil.which("tesseract"):
        raise RuntimeError("`tesseract` is not installed.")
    sb = get_active_sandbox(
        state_dir=args.state_dir,
        swaysock=args.swaysock,
        wayland_display=args.wayland_display,
    )
    w, h = int(sb["width"]), int(sb["height"])
    cx, cy, cw, ch = 0, 0, w, h
    cmd = ["grim"]
    if args.crop:
        cx, cy, cw, ch = parse_crop(args.crop, w, h)
        cmd.extend(["-g", f"{cx},{cy} {cw}x{ch}"])

    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
        raw_path = Path(tf.name)
    try:
        cmd.append(str(raw_path))
        proc = subprocess.run(cmd, env=sandbox_env(sb), capture_output=True, text=True, timeout=6.0, check=False)
        if proc.returncode != 0 or not raw_path.exists():
            raise RuntimeError(f"grim failed: {proc.stderr.strip()}")
        tp = subprocess.run(
            ["tesseract", str(raw_path), "stdout", "--psm", str(args.psm), "tsv"],
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
        )
        if tp.returncode != 0:
            raise RuntimeError(f"tesseract failed: {tp.stderr.strip()}")
        lines, words = parse_tesseract_tsv(
            tp.stdout,
            offset_x=cx,
            offset_y=cy,
            scale=1,
            min_conf=float(args.min_conf),
        )
        return {
            "ok": True,
            "wayland_display": sb["wayland_display"],
            "region": {"x": cx, "y": cy, "width": cw, "height": ch},
            "lines": lines,
            "words": words[:120],
        }
    finally:
        raw_path.unlink(missing_ok=True)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="wayland-sandbox-gui",
        description="Sandbox-isolated screenshot and virtual pointer/keyboard primitives for nested Sway.",
    )
    parser.add_argument("--state-dir", default=None, help="Override sandbox state directory.")
    parser.add_argument("--swaysock", default=None, help="Explicit nested Sway IPC socket path.")
    parser.add_argument("--wayland-display", default=None, help="Explicit nested Wayland display name.")

    sub = parser.add_subparsers(dest="subcommand", required=True)

    def _add_shared(p: argparse.ArgumentParser) -> None:
        p.add_argument("--state-dir", default=argparse.SUPPRESS)
        p.add_argument("--swaysock", default=argparse.SUPPRESS)
        p.add_argument("--wayland-display", default=argparse.SUPPRESS)

    _add_shared(sub.add_parser("info", help="Show active sandbox geometry and display sockets."))

    p_shot = sub.add_parser("screenshot", help="Capture a PNG screenshot from the nested Sway output.")
    _add_shared(p_shot)
    p_shot.add_argument("--output", "-o", default=None, help="Output PNG path.")
    p_shot.add_argument("--crop", default=None, help="Optional crop rectangle 'x,y,w,h'.")

    p_move = sub.add_parser("move", help="Move the sandbox's virtual cursor to (x, y).")
    _add_shared(p_move)
    p_move.add_argument("x", type=int)
    p_move.add_argument("y", type=int)

    p_click = sub.add_parser("click", help="Click at sandbox-relative (x, y).")
    _add_shared(p_click)
    p_click.add_argument("x", type=int)
    p_click.add_argument("y", type=int)
    p_click.add_argument("--button", choices=("left", "right", "middle"), default="left")
    p_click.add_argument("--double", action="store_true")

    p_drag = sub.add_parser("drag", help="Drag from (x1, y1) to (x2, y2).")
    _add_shared(p_drag)
    p_drag.add_argument("x1", type=int)
    p_drag.add_argument("y1", type=int)
    p_drag.add_argument("x2", type=int)
    p_drag.add_argument("y2", type=int)
    p_drag.add_argument("--button", choices=("left", "right", "middle"), default="left")
    p_drag.add_argument("--steps", type=int, default=16)
    p_drag.add_argument("--duration", type=float, default=0.25)

    p_scroll = sub.add_parser("scroll", help="Scroll mouse wheel at (x, y).")
    _add_shared(p_scroll)
    p_scroll.add_argument("x", type=int)
    p_scroll.add_argument("y", type=int)
    p_scroll.add_argument("delta", type=int, help="Positive scrolls up, negative scrolls down.")

    p_key = sub.add_parser("key", help="Send a keyboard shortcut (e.g. 'ctrl+s', 'Escape').")
    _add_shared(p_key)
    p_key.add_argument("combo", type=str)

    p_type = sub.add_parser("type", help="Type literal text into the sandbox.")
    _add_shared(p_type)
    p_type.add_argument("text", type=str)
    p_type.add_argument("--select-all", action="store_true")
    p_type.add_argument("--enter", action="store_true")

    p_ocr = sub.add_parser("ocr", help="Run local Tesseract OCR on the sandbox output or crop.")
    _add_shared(p_ocr)
    p_ocr.add_argument("--crop", default=None, help="Optional crop rectangle 'x,y,w,h'.")
    p_ocr.add_argument("--psm", type=int, default=6, help="Tesseract page segmentation mode (default: 6).")
    p_ocr.add_argument("--min-conf", type=float, default=25.0, help="Minimum OCR confidence threshold (default: 25.0).")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        dispatch = {
            "info": cmd_info,
            "screenshot": cmd_screenshot,
            "move": cmd_move,
            "click": cmd_click,
            "drag": cmd_drag,
            "scroll": cmd_scroll,
            "key": cmd_key,
            "type": cmd_type,
            "ocr": cmd_ocr,
        }
        out = dispatch[args.subcommand](args)
        print(json.dumps(out, indent=2))
        return 0
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
