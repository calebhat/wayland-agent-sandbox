#!/usr/bin/env python3
"""Isolated nested Sway Wayland compositor sandbox for GUI apps and desktop AI agents.

Launches any target GUI application inside a nested Sway Wayland compositor with:
  - Isolated virtual mouse input (`swaymsg seat - cursor`)
  - Isolated virtual keyboard input (`wtype` / private XWayland `XTest`)
  - Background screenshot capture (`grim`) even when on another workspace
  - Optional two-way Wayland clipboard sync (`wl-paste` / `wl-copy`)
  - Optional Hyprland background workspace placement and `render_unfocused` support
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from . import get_runtime_dir, get_state_dir, get_state_file

DEFAULT_FLOAT_PATTERNS: tuple[str, ...] = (
    r'(?i)(Open|Save|Export|Settings|Preferences|Dialog|Plugin)',
)


def derive_app_id(cmd: str | None, app_id: str | None = None) -> str:
    """Derive a normalized app identifier from explicit --app-id or --cmd."""
    if app_id:
        return app_id.strip()
    if not cmd:
        return ""
    try:
        tokens = shlex.split(cmd)
    except ValueError:
        tokens = cmd.split()
    if not tokens:
        return ""
    return Path(tokens[0]).name


def generate_sway_config(
    cursor_theme: str = "default",
    cursor_size: str = "24",
    kb_layout: str = "",
    kb_variant: str = "",
    kb_options: str = "",
    width: int | None = None,
    height: int | None = None,
    float_patterns: list[str] | tuple[str, ...] | None = None,
    *,
    headless: bool = False,
    preserve_alt_drag: bool = True,
) -> str:
    """Generate a clean nested (or offscreen headless) Sway configuration string."""
    lines: list[str] = [
        "default_border none",
        "default_floating_border none",
        "xwayland enable",
        "focus_follows_mouse yes",
        "seat * hide_cursor 0",
        f"seat * xcursor_theme {cursor_theme} {cursor_size}",
        "input type:pointer accel_profile flat",
        "input type:pointer pointer_accel 0",
    ]
    if preserve_alt_drag:
        # Never intercept Alt+Click/Drag (Mod1) — creative apps & DAWs use Alt+Drag for fine edits!
        lines.append("floating_modifier none")
    output_name = "HEADLESS-1" if headless else "WL-1"
    eff_w = width if (width and width > 0) else (1920 if headless else None)
    eff_h = height if (height and height > 0) else (1080 if headless else None)
    if eff_w and eff_h:
        lines.append(f"output {output_name} resolution {int(eff_w)}x{int(eff_h)}")
    if kb_layout:
        lines.append(f'input type:keyboard xkb_layout "{kb_layout}"')
    if kb_variant:
        lines.append(f'input type:keyboard xkb_variant "{kb_variant}"')
    if kb_options:
        lines.append(f'input type:keyboard xkb_options "{kb_options}"')

    lines.extend([
        'for_window [class=".*"] border none',
        'for_window [app_id=".*"] border none',
        'for_window [window_type="dialog"] floating enable, move position center',
        'for_window [window_type="utility"] floating enable',
        'for_window [window_type="menu"] floating enable',
        'for_window [window_type="popup_menu"] floating enable',
        'for_window [window_role="pop-up"] floating enable, move position center',
        'for_window [window_role="bubble"] floating enable',
    ])

    patterns = list(DEFAULT_FLOAT_PATTERNS) if float_patterns is None else list(float_patterns)
    for pat in patterns:
        cleaned = pat.strip()
        if cleaned:
            escaped = cleaned.replace('"', r'\"')
            lines.append(f'for_window [title="{escaped}"] floating enable, move position center')

    lines.append("")
    return "\n".join(lines)


def build_bwrap_cmd(
    command: str | list[str],
    *,
    sandbox_home: str | Path,
    extra_ro_binds: tuple[tuple[str, str], ...] = (),
    tmpfs_paths: tuple[str, ...] = (),
    env_overrides: dict[str, str] | None = None,
    die_with_parent: bool = True,
) -> list[str]:
    """Build a generic bubblewrap (`bwrap`) command with an isolated HOME and optional tmpfs mounts."""
    home_path = str(Path(sandbox_home).expanduser().resolve())
    real_home = str(Path.home())
    args: list[str] = [
        "bwrap",
        "--bind",
        "/",
        "/",
        "--dev-bind",
        "/dev",
        "/dev",
        "--proc",
        "/proc",
        "--bind",
        home_path,
        real_home,
    ]
    if die_with_parent:
        args.append("--die-with-parent")
    for src, dst in extra_ro_binds:
        args.extend(["--ro-bind", str(src), str(dst)])
    for tpath in tmpfs_paths:
        args.extend(["--tmpfs", str(tpath)])
    if env_overrides:
        for k, v in env_overrides.items():
            args.extend(["--setenv", str(k), str(v)])
    args.append("--")
    if isinstance(command, str):
        args.extend(shlex.split(command))
    else:
        args.extend(str(tok) for tok in command)
    return args


def generate_focus_bridge_script() -> str:
    """Generate a lightweight XWayland focus bridge that keeps X11 child windows synced with Sway focus."""
    return '''#!/usr/bin/env python3
"""Keep XWayland X11 input focus synchronized with Sway window focus events."""

import ctypes
import json
import os
import subprocess
import sys
import time


class _XWindowAttributes(ctypes.Structure):
    _fields_ = [
        ("x", ctypes.c_int), ("y", ctypes.c_int),
        ("width", ctypes.c_int), ("height", ctypes.c_int),
        ("border_width", ctypes.c_int), ("depth", ctypes.c_int),
        ("visual", ctypes.c_void_p), ("root", ctypes.c_ulong),
        ("c_class", ctypes.c_int), ("bit_gravity", ctypes.c_int),
        ("win_gravity", ctypes.c_int), ("backing_store", ctypes.c_int),
        ("backing_planes", ctypes.c_ulong), ("backing_pixel", ctypes.c_ulong),
        ("save_under", ctypes.c_int), ("colormap", ctypes.c_ulong),
        ("map_installed", ctypes.c_int), ("map_state", ctypes.c_int),
        ("all_event_masks", ctypes.c_long), ("your_event_mask", ctypes.c_long),
        ("do_not_propagate_mask", ctypes.c_long), ("override_redirect", ctypes.c_int),
        ("screen", ctypes.c_void_p),
    ]


def focus_xid(display_name: str, xid: int) -> bool:
    if not display_name or xid <= 0:
        return False
    try:
        lib = ctypes.CDLL("libX11.so.6")
        lib.XOpenDisplay.argtypes = [ctypes.c_char_p]
        lib.XOpenDisplay.restype = ctypes.c_void_p
        lib.XSetInputFocus.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        lib.XFlush.argtypes = [ctypes.c_void_p]
        lib.XCloseDisplay.argtypes = [ctypes.c_void_p]
        dpy = lib.XOpenDisplay(display_name.encode("utf-8"))
        if not dpy:
            return False
        try:
            lib.XSetInputFocus(dpy, int(xid), 1, 0)  # RevertToParent, CurrentTime
            lib.XFlush(dpy)
            return True
        finally:
            lib.XCloseDisplay(dpy)
    except Exception:
        return False


def main() -> int:
    if len(sys.argv) < 3:
        return 2
    swaysock, x11_disp = sys.argv[1], sys.argv[2]
    proc = subprocess.Popen(
        ["swaymsg", "-s", swaysock, "-m", "-t", "subscribe", '["window"]'],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    assert proc.stdout is not None
    for raw in proc.stdout:
        try:
            ev = json.loads(raw)
        except ValueError:
            continue
        if ev.get("change") != "focus":
            continue
        node = ev.get("container") or {}
        xid = int(node.get("window") or 0)
        if xid > 0:
            focus_xid(x11_disp, xid)
            time.sleep(0.01)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''


def write_focus_bridge_script(state_dir: Path) -> Path:
    """Write the executable XWayland focus bridge helper into state_dir."""
    state_dir.mkdir(parents=True, exist_ok=True)
    script_path = state_dir / "focus-bridge.py"
    script_path.write_text(generate_focus_bridge_script(), encoding="utf-8")
    os.chmod(script_path, 0o755)
    return script_path


def generate_clipboard_bridge_script() -> str:
    """Generate a standalone, event-driven two-way Wayland clipboard sync script."""
    return '''#!/usr/bin/env python3
"""Two-way Wayland clipboard bridge (host <-> nested Sway compositor)."""

import hashlib
import os
import signal
import subprocess
import sys
import time
from pathlib import Path


def _default_hash_file() -> Path:
    state_override = os.environ.get("WAYLAND_SANDBOX_STATE_DIR")
    if state_override:
        base = Path(state_override).expanduser()
    else:
        xdg = os.environ.get("XDG_STATE_HOME")
        root = Path(xdg).expanduser() if xdg else (Path.home() / ".local" / "state")
        base = root / "wayland-agent-sandbox"
    return base / "clip-bridge.sha256"


def _push(dst_wd: str, hash_file: Path) -> int:
    data = sys.stdin.buffer.read(262145)
    if not data or len(data) > 262144:
        return 0
    digest = hashlib.sha256(data).hexdigest()
    try:
        if hash_file.exists() and hash_file.read_text(encoding="utf-8").strip() == digest:
            return 0
    except OSError:
        pass
    try:
        hash_file.parent.mkdir(parents=True, exist_ok=True)
        hash_file.write_text(digest, encoding="utf-8")
    except OSError:
        pass
    env = os.environ.copy()
    env["WAYLAND_DISPLAY"] = dst_wd
    proc = subprocess.Popen(
        ["wl-copy", "--"],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
    )
    if proc.stdin is not None:
        proc.stdin.write(data)
        proc.stdin.close()
    try:
        proc.wait(timeout=1.5)
    except Exception:
        pass
    return 0


def main() -> int:
    if len(sys.argv) >= 3 and sys.argv[1] == "--push":
        dst_wd = sys.argv[2]
        hash_file = Path(sys.argv[3]) if len(sys.argv) >= 4 else _default_hash_file()
        return _push(dst_wd, hash_file)

    if len(sys.argv) < 3:
        return 2

    host_wd = sys.argv[1]
    sb_wd = sys.argv[2]
    hash_file = Path(sys.argv[3]) if len(sys.argv) >= 4 else _default_hash_file()
    script = str(Path(__file__).resolve())
    procs: list[subprocess.Popen] = []

    def _spawn(src_wd: str, dst_wd: str) -> subprocess.Popen:
        env = os.environ.copy()
        env["WAYLAND_DISPLAY"] = src_wd
        return subprocess.Popen(
            [
                "wl-paste",
                "--no-newline",
                "--watch",
                sys.executable,
                script,
                "--push",
                dst_wd,
                str(hash_file),
            ],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def _handle_sig(_signum, _frame):
        for pr in procs:
            try:
                pr.terminate()
            except Exception:
                pass
        sys.exit(0)

    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)

    procs.append(_spawn(host_wd, sb_wd))
    procs.append(_spawn(sb_wd, host_wd))
    while True:
        for idx, (src, dst) in enumerate(((host_wd, sb_wd), (sb_wd, host_wd))):
            if procs[idx].poll() is not None:
                procs[idx] = _spawn(src, dst)
        time.sleep(1.5)


if __name__ == "__main__":
    raise SystemExit(main())
'''


def write_clipboard_bridge_script(state_dir: Path) -> Path:
    """Write the executable clipboard bridge helper into state_dir."""
    state_dir.mkdir(parents=True, exist_ok=True)
    script_path = state_dir / "clip-bridge.py"
    script_path.write_text(generate_clipboard_bridge_script(), encoding="utf-8")
    os.chmod(script_path, 0o755)
    return script_path


def _start_clipboard_bridge(host_wd: str, sb_wd: str, env: dict[str, str], state_dir: Path) -> int:
    if not shutil.which("wl-paste") or not shutil.which("wl-copy"):
        return 0
    try:
        script_path = write_clipboard_bridge_script(state_dir)
        log_path = state_dir / "clip-bridge.log"
        hash_path = state_dir / "clip-bridge.sha256"
        log_f = open(log_path, "wb")
        proc = subprocess.Popen(
            [sys.executable, str(script_path), host_wd, sb_wd, str(hash_path)],
            env=env,
            stdout=log_f,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        return proc.pid
    except Exception:
        return 0


def hypr_env(runtime_dir: Path | None = None) -> dict[str, str]:
    """Return an environment dict populated with XDG_RUNTIME_DIR and HYPRLAND_INSTANCE_SIGNATURE."""
    rt = runtime_dir or get_runtime_dir()
    env = os.environ.copy()
    env.setdefault("XDG_RUNTIME_DIR", str(rt))
    env.setdefault("WAYLAND_DISPLAY", "wayland-1")
    if not env.get("HYPRLAND_INSTANCE_SIGNATURE"):
        hypr_dir = rt / "hypr"
        if hypr_dir.exists():
            dirs = sorted(
                (p for p in hypr_dir.iterdir() if p.is_dir()),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            if dirs:
                env["HYPRLAND_INSTANCE_SIGNATURE"] = dirs[0].name
    return env


def pid_alive(pid: int) -> bool:
    """Return True if a process with the given PID exists."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def save_sandbox_state(state: dict[str, Any], state_dir: Path | None = None) -> Path:
    """Persist sandbox metadata to sandbox.json."""
    target_dir = get_state_dir(state_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    state_file = get_state_file(target_dir)
    state_file.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    return state_file


def load_sandbox_state(
    state_dir: Path | None = None,
    runtime_dir: Path | None = None,
) -> dict[str, Any] | None:
    """Load sandbox state JSON if the nested Sway process and sockets are still live."""
    state_file = get_state_file(state_dir)
    if not state_file.exists():
        return None
    rt = runtime_dir or get_runtime_dir()
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
        pid = int(data.get("pid", 0))
        sock = Path(str(data.get("swaysock", "")))
        wd = str(data.get("wayland_display", ""))
        if pid_alive(pid) and wd and sock.exists() and (rt / wd).exists():
            return data
    except Exception:
        pass
    return None


def list_wayland_sockets(runtime_dir: Path | None = None) -> set[str]:
    """List active Wayland display socket names in XDG_RUNTIME_DIR."""
    rt = runtime_dir or get_runtime_dir()
    out: set[str] = set()
    if not rt.exists():
        return out
    for p in rt.glob("wayland-*"):
        if not p.name.endswith(".lock"):
            out.add(p.name)
    return out


def _hyprctl_available() -> bool:
    return shutil.which("hyprctl") is not None


def _detect_host_app(env: dict[str, str], app_id: str) -> dict[str, Any] | None:
    if not app_id or not _hyprctl_available():
        return None
    needle = app_id.lower()
    try:
        r = subprocess.run(
            ["hyprctl", "clients", "-j"],
            env=env,
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        if r.returncode != 0:
            return None
        for client in json.loads(r.stdout):
            cls = str(client.get("class") or "").lower()
            init_cls = str(client.get("initialClass") or "").lower()
            title = str(client.get("title") or "").lower()
            if (needle in cls or needle in init_cls or needle in title) and client.get("mapped", True):
                return client
    except Exception:
        pass
    return None


def _find_hypr_sandbox_window(
    env: dict[str, str],
    spid: int,
    hypr_addr: str = "",
) -> tuple[bool, int | None, str]:
    """Check whether the nested Sway container window exists in Hyprland."""
    if not _hyprctl_available():
        return True, None, hypr_addr
    try:
        r = subprocess.run(
            ["hyprctl", "clients", "-j"],
            env=env,
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        if r.returncode != 0:
            return False, None, ""
        for client in json.loads(r.stdout):
            c_pid = int(client.get("pid") or 0)
            c_addr = str(client.get("address") or "")
            if (spid > 0 and c_pid == spid) or (hypr_addr and c_addr == hypr_addr):
                ws = (client.get("workspace") or {}).get("id")
                return True, (int(ws) if isinstance(ws, int) else None), c_addr
    except Exception:
        pass
    return False, None, ""


def _focus_hypr_workspace(env: dict[str, str], workspace: int | str, hypr_addr: str = "") -> None:
    """Switch Hyprland cleanly to the sandbox workspace and focus its window."""
    if not _hyprctl_available():
        return
    r = subprocess.run(
        ["hyprctl", "eval", f'hl.dispatch(hl.dsp.workspace.focus("{workspace}"))'],
        env=env,
        capture_output=True,
        text=True,
        timeout=2.0,
        check=False,
    )
    if r.returncode != 0 or "error:" in (r.stdout + r.stderr).lower():
        subprocess.run(
            ["hyprctl", "dispatch", "workspace", str(workspace)],
            env=env,
            capture_output=True,
            timeout=2.0,
            check=False,
        )
    if hypr_addr:
        subprocess.run(
            ["hyprctl", "dispatch", "focuswindow", f"address:{hypr_addr}"],
            env=env,
            capture_output=True,
            timeout=2.0,
            check=False,
        )


def get_sway_output_size(swaysock: str) -> tuple[int, int]:
    """Query the nested Sway compositor's primary output width and height."""
    try:
        proc = subprocess.run(
            ["swaymsg", "-s", swaysock, "-t", "get_outputs"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError):
        return 0, 0
    if proc.returncode == 0:
        try:
            outs = json.loads(proc.stdout)
            if outs:
                rect = outs[0].get("rect") or outs[0].get("current_mode") or {}
                w = int(rect.get("width", 0))
                h = int(rect.get("height", 0))
                if w > 0 and h > 0:
                    return w, h
        except Exception:
            pass
    return 0, 0


def _read_hypr_kb_opt(env: dict[str, str], opt: str) -> str:
    if not _hyprctl_available():
        return ""
    try:
        r = subprocess.run(
            ["hyprctl", "getoption", opt, "-j"],
            env=env,
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        if r.returncode == 0:
            return str(json.loads(r.stdout).get("str") or "").strip()
    except Exception:
        pass
    return ""


def _find_sandbox_app_pids(sb: dict[str, Any] | None, app_id: str) -> list[int]:
    """Return PIDs scoped to this sandbox (matching WAYLAND_DISPLAY/SWAYSOCK or descendant of sandbox PID)."""
    if not sb or not app_id:
        return []
    needle = app_id.lower()
    want_wd = str(sb.get("wayland_display") or "").strip()
    want_sock = str(sb.get("swaysock") or "").strip()
    sb_pid = int(sb.get("pid") or 0)
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return []

    ppid_map: dict[int, int] = {}
    matched: list[int] = []
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == os.getpid():
            continue
        try:
            stat_txt = (entry / "stat").read_text(encoding="utf-8", errors="ignore")
            rp = stat_txt.rfind(")")
            if rp > 0:
                fields = stat_txt[rp + 2 :].split()
                if len(fields) >= 2:
                    ppid_map[pid] = int(fields[1])
            cmdline = (entry / "cmdline").read_bytes().replace(b"\x00", b" ").decode("utf-8", errors="ignore")
            if needle not in cmdline.lower():
                continue
            env_raw = (entry / "environ").read_bytes().decode("utf-8", errors="ignore")
            env_items = set(env_raw.split("\x00"))
            in_sb_env = (
                (want_wd and f"WAYLAND_DISPLAY={want_wd}" in env_items)
                or (want_sock and f"SWAYSOCK={want_sock}" in env_items)
            )
            if in_sb_env:
                matched.append(pid)
        except OSError:
            continue

    if matched or sb_pid <= 0:
        return sorted(set(matched))

    # Fallback: check process tree descendants of sb_pid whose cmdline matches app_id
    descendants: set[int] = set()
    frontier = [sb_pid]
    while frontier:
        cur = frontier.pop()
        for child, parent in ppid_map.items():
            if parent == cur and child not in descendants:
                descendants.add(child)
                frontier.append(child)
    for pid in sorted(descendants):
        try:
            cmdline = (proc_root / str(pid) / "cmdline").read_bytes().replace(b"\x00", b" ").decode("utf-8", errors="ignore")
            if needle in cmdline.lower():
                matched.append(pid)
        except OSError:
            continue
    return sorted(set(matched))


def _app_process_running(app_id: str, sb: dict[str, Any] | None = None) -> bool:
    if not app_id:
        return False
    if sb is not None:
        return bool(_find_sandbox_app_pids(sb, app_id))
    proc = subprocess.run(
        ["pgrep", "-fi", app_id],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=3.0,
        check=False,
    )
    return proc.returncode == 0


def cmd_start(args: argparse.Namespace) -> dict[str, Any]:
    state_dir = get_state_dir(args.state_dir)
    rt_dir = get_runtime_dir()
    env = hypr_env(rt_dir)

    existing = load_sandbox_state(state_dir, rt_dir)
    if existing:
        win_vis, _, live_addr = _find_hypr_sandbox_window(
            env,
            int(existing.get("pid") or 0),
            str(existing.get("hypr_address") or ""),
        )
        w, h = get_sway_output_size(existing["swaysock"]) if win_vis else (0, 0)
        if win_vis and w > 0 and h > 0:
            if live_addr and live_addr != existing.get("hypr_address"):
                existing["hypr_address"] = live_addr
                save_sandbox_state(existing, state_dir)
            return {
                "ok": True,
                "already_running": True,
                "window_visible": True,
                "sandbox": existing,
                "output": {"width": w, "height": h},
            }
        # Stale/closed window (headless zombie with 0 outputs): clean up before relaunching
        cmd_stop(args)

    app_cmd = (args.cmd or "").strip()
    app_id = derive_app_id(app_cmd, args.app_id)

    if args.close_existing and app_id:
        subprocess.run(["pkill", "-fi", app_id], check=False)
        for _ in range(30):
            if not _app_process_running(app_id):
                break
            time.sleep(0.2)

    state_dir.mkdir(parents=True, exist_ok=True)
    sway_conf = state_dir / "sway.conf"
    sway_log = state_dir / "sway.log"

    cursor_theme = env.get("XCURSOR_THEME") or env.get("HYPRCURSOR_THEME") or "default"
    cursor_size = env.get("XCURSOR_SIZE") or env.get("HYPRCURSOR_SIZE") or "24"
    kb_layout = _read_hypr_kb_opt(env, "input:kb_layout")
    kb_variant = _read_hypr_kb_opt(env, "input:kb_variant")
    kb_options = _read_hypr_kb_opt(env, "input:kb_options")

    is_headless = bool(getattr(args, "headless", False))
    bwrap_home = getattr(args, "bwrap_home", None)
    if bwrap_home and app_cmd:
        bh_path = Path(bwrap_home).expanduser().resolve()
        bh_path.mkdir(parents=True, exist_ok=True)
        app_cmd = shlex.join(build_bwrap_cmd(app_cmd, sandbox_home=bh_path))

    float_patterns = args.float_pattern if args.float_pattern is not None else list(DEFAULT_FLOAT_PATTERNS)
    sway_conf.write_text(
        generate_sway_config(
            cursor_theme=cursor_theme,
            cursor_size=cursor_size,
            kb_layout=kb_layout,
            kb_variant=kb_variant,
            kb_options=kb_options,
            width=args.width,
            height=args.height,
            float_patterns=float_patterns,
            headless=is_headless,
        ),
        encoding="utf-8",
    )

    before_sockets = list_wayland_sockets(rt_dir)
    sway_env = env.copy()
    if is_headless:
        sway_env["WLR_BACKENDS"] = "headless"
        sway_env["WLR_LIBINPUT_NO_DEVICES"] = "1"
        sway_env["WLR_HEADLESS_OUTPUTS"] = "1"
    else:
        sway_env["WLR_BACKENDS"] = "wayland"
        sway_env["WLR_WL_OUTPUTS"] = "1"
    sway_env.pop("SWAYSOCK", None)

    log_f = open(sway_log, "wb")
    proc = subprocess.Popen(
        ["sway", "-c", str(sway_conf)],
        env=sway_env,
        stdout=log_f,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    spid = proc.pid

    swaysock = rt_dir / f"sway-ipc.{os.getuid()}.{spid}.sock"
    child_wd = ""
    deadline = time.monotonic() + float(args.startup_timeout)
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"Nested sway exited prematurely (code {proc.returncode}). Check {sway_log}")
        after_sockets = list_wayland_sockets(rt_dir) - before_sockets
        if swaysock.exists() and after_sockets:
            child_wd = sorted(after_sockets)[-1]
            break
        time.sleep(0.1)

    if not swaysock.exists() or not child_wd:
        proc.terminate()
        raise RuntimeError(f"Timed out waiting for nested sway IPC/Wayland sockets. Check {sway_log}")

    # Move the nested Sway window silently to the requested Hyprland workspace when available
    hypr_addr = ""
    if _hyprctl_available() and args.workspace is not None and str(args.workspace).strip() != "":
        for _ in range(20):
            cproc = subprocess.run(
                ["hyprctl", "clients", "-j"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            if cproc.returncode == 0:
                try:
                    clients = json.loads(cproc.stdout)
                    match = next((c for c in clients if int(c.get("pid", 0)) == spid), None)
                    if match:
                        hypr_addr = str(match.get("address", ""))
                        break
                except Exception:
                    pass
            time.sleep(0.1)

        if hypr_addr:
            ws_str = str(args.workspace)
            r_rule = subprocess.run(
                [
                    "hyprctl",
                    "eval",
                    'hl.window_rule({ name = "wayland-agent-sandbox", match = { class = "^wlroots$" }, render_unfocused = true })',
                ],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            r_move = subprocess.run(
                [
                    "hyprctl",
                    "eval",
                    f'hl.dispatch(hl.dsp.window.move({{ workspace = "{ws_str}", follow = false, window = "address:{hypr_addr}" }}))',
                ],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            if r_move.returncode != 0 or "error:" in (r_move.stdout + r_move.stderr).lower():
                subprocess.run(
                    ["hyprctl", "dispatch", "movetoworkspacesilent", f"{ws_str},address:{hypr_addr}"],
                    env=env,
                    capture_output=True,
                    check=False,
                )
            if r_rule.returncode != 0 or "error:" in (r_rule.stdout + r_rule.stderr).lower():
                subprocess.run(
                    ["hyprctl", "dispatch", "setprop", f"address:{hypr_addr}", "renderunfocused", "1"],
                    env=env,
                    capture_output=True,
                    check=False,
                )
            time.sleep(0.3)

    clip_pid = 0
    if not args.no_clipboard:
        host_wd = str(env.get("WAYLAND_DISPLAY") or "wayland-1")
        clip_pid = _start_clipboard_bridge(host_wd, child_wd, env, state_dir)

    if app_cmd:
        subprocess.run(
            ["swaymsg", "-s", str(swaysock), "exec", app_cmd],
            capture_output=True,
            text=True,
            check=False,
        )

    w, h = get_sway_output_size(str(swaysock))
    state: dict[str, Any] = {
        "pid": spid,
        "clipboard_pid": clip_pid,
        "swaysock": str(swaysock),
        "wayland_display": child_wd,
        "hypr_address": hypr_addr,
        "workspace": args.workspace,
        "cmd": app_cmd,
        "app_id": app_id,
        "width": w or args.width or 0,
        "height": h or args.height or 0,
        "state_dir": str(state_dir),
        "started_at": time.time(),
    }
    save_sandbox_state(state, state_dir)
    return {"ok": True, "sandbox": state, "output": {"width": w, "height": h}}


def cmd_status(args: argparse.Namespace) -> dict[str, Any]:
    state_dir = get_state_dir(args.state_dir)
    rt_dir = get_runtime_dir()
    env = hypr_env(rt_dir)
    sb = load_sandbox_state(state_dir, rt_dir)
    app_id = derive_app_id(sb.get("cmd") if sb else None, args.app_id or (sb.get("app_id") if sb else None))
    host_client = _detect_host_app(env, app_id) if app_id else None
    host_detected = host_client is not None

    if not sb:
        app_running = _app_process_running(app_id) if app_id else False
        return {
            "ok": True,
            "running": False,
            "app_id": app_id,
            "app_running": app_running,
            "window_visible": host_detected,
            "headless_zombie": bool(app_running and not host_detected),
            "host_app_detected": host_detected,
            "mode": "host-hyprland" if host_detected else "stopped",
        }

    win_vis, live_ws, _ = _find_hypr_sandbox_window(
        env,
        int(sb.get("pid") or 0),
        str(sb.get("hypr_address") or ""),
    )
    w, h = get_sway_output_size(sb["swaysock"]) if win_vis else (0, 0)
    app_running = _app_process_running(app_id, sb=sb) if app_id else False
    clip_pid = int(sb.get("clipboard_pid") or 0)
    is_visible = bool(win_vis and w > 0 and h > 0)
    return {
        "ok": True,
        "running": True,
        "mode": "isolated-sandbox",
        "app_id": app_id,
        "app_running": app_running,
        "window_visible": is_visible,
        "headless_zombie": not is_visible,
        "live_workspace": live_ws,
        "host_app_detected": host_detected,
        "clipboard_bridge_alive": pid_alive(clip_pid),
        "sandbox": sb,
        "output": {"width": w, "height": h},
    }


def cmd_stop(args: argparse.Namespace) -> dict[str, Any]:
    state_dir = get_state_dir(args.state_dir)
    rt_dir = get_runtime_dir()
    sb = load_sandbox_state(state_dir, rt_dir)
    terminated_pids: list[int] = []
    if sb:
        for key in ("clipboard_pid", "pid"):
            pid = int(sb.get(key) or 0)
            if pid > 0:
                try:
                    os.kill(pid, signal.SIGTERM)
                    terminated_pids.append(pid)
                except OSError:
                    pass
    if getattr(args, "kill_app", False):
        app_id = derive_app_id(sb.get("cmd") if sb else None, getattr(args, "app_id", None) or (sb.get("app_id") if sb else None))
        if app_id:
            if sb:
                for apid in _find_sandbox_app_pids(sb, app_id):
                    try:
                        os.kill(apid, signal.SIGTERM)
                        terminated_pids.append(apid)
                    except OSError:
                        pass
            else:
                subprocess.run(["pkill", "-fi", app_id], timeout=3.0, check=False)
    get_state_file(state_dir).unlink(missing_ok=True)
    return {"ok": True, "stopped": True, "terminated_pids": terminated_pids}


def cmd_restore(args: argparse.Namespace) -> dict[str, Any]:
    """Focus visible sandbox window, or cleanly recover from a closed/zombie sandbox."""
    state_dir = get_state_dir(args.state_dir)
    rt_dir = get_runtime_dir()
    env = hypr_env(rt_dir)
    sb = load_sandbox_state(state_dir, rt_dir)
    app_cmd = args.cmd or (sb.get("cmd") if sb else "") or ""
    app_id = derive_app_id(app_cmd, args.app_id or (sb.get("app_id") if sb else None))

    if sb:
        win_vis, live_ws, live_addr = _find_hypr_sandbox_window(
            env,
            int(sb.get("pid") or 0),
            str(sb.get("hypr_address") or ""),
        )
        w, h = get_sway_output_size(sb["swaysock"]) if win_vis else (0, 0)
        app_ok = _app_process_running(app_id, sb=sb) if app_id else True
        if win_vis and w > 0 and h > 0 and app_ok:
            ws = live_ws if live_ws is not None else sb.get("workspace", args.workspace)
            if args.focus and ws is not None:
                _focus_hypr_workspace(env, ws, live_addr)
            return {"ok": True, "action": "focused", "workspace": ws, "window_visible": True, "sandbox": sb}

    host_client = _detect_host_app(env, app_id) if app_id else None
    if host_client:
        ws = (host_client.get("workspace") or {}).get("id")
        if args.focus and ws is not None:
            _focus_hypr_workspace(env, ws, str(host_client.get("address") or ""))
        return {"ok": True, "action": "focused-host", "workspace": ws, "window_visible": True}

    cmd_stop(args)
    start_ns = argparse.Namespace(
        state_dir=args.state_dir,
        cmd=app_cmd,
        app_id=app_id,
        workspace=args.workspace,
        width=args.width,
        height=args.height,
        close_existing=args.close_existing,
        no_clipboard=args.no_clipboard,
        float_pattern=args.float_pattern,
        startup_timeout=args.startup_timeout,
    )
    res = cmd_start(start_ns)
    if args.focus and res.get("ok"):
        sb_new = res.get("sandbox") or {}
        ws_new = sb_new.get("workspace", args.workspace)
        if ws_new is not None:
            _focus_hypr_workspace(env, ws_new, str(sb_new.get("hypr_address") or ""))
    res["action"] = "restarted"
    res["window_visible"] = True
    return res


def cmd_exec(args: argparse.Namespace) -> dict[str, Any]:
    """Run an arbitrary command inside an already-running sandbox."""
    state_dir = get_state_dir(args.state_dir)
    sb = load_sandbox_state(state_dir)
    if not sb:
        raise RuntimeError("No active sandbox found. Start one with `wayland-sandbox start`.")
    proc = subprocess.run(
        ["swaymsg", "-s", sb["swaysock"], "exec", args.command],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"swaymsg exec failed: {proc.stderr.strip() or proc.stdout.strip()}")
    return {"ok": True, "executed": args.command, "wayland_display": sb["wayland_display"]}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="wayland-sandbox",
        description="Manage an isolated nested Sway Wayland compositor sandbox for GUI apps and AI agents.",
    )
    parser.add_argument(
        "--state-dir",
        default=None,
        help="Override sandbox state directory (default: $XDG_STATE_HOME/wayland-agent-sandbox).",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    def _add_state_dir(p: argparse.ArgumentParser) -> None:
        p.add_argument("--state-dir", default=argparse.SUPPRESS, help="Override sandbox state directory.")

    p_start = sub.add_parser("start", help="Start nested Sway sandbox and optionally launch a target GUI app.")
    _add_state_dir(p_start)
    p_start.add_argument("--cmd", default="", help='Command to launch inside the sandbox (e.g. "bitwig-studio").')
    p_start.add_argument("--app-id", default=None, help="Application ID / process name for detection.")
    p_start.add_argument("--workspace", default="2", help="Hyprland workspace for sandbox placement (default: 2; empty to skip).")
    p_start.add_argument("--width", type=int, default=None, help="Optional nested output width in pixels.")
    p_start.add_argument("--height", type=int, default=None, help="Optional nested output height in pixels.")
    p_start.add_argument("--close-existing", action="store_true", help="Terminate existing matching host app processes before starting.")
    p_start.add_argument("--no-clipboard", action="store_true", help="Disable two-way Wayland clipboard sync.")
    p_start.add_argument("--headless", action="store_true", help="Run offscreen headless Sway (WLR_BACKENDS=headless) with zero host windows.")
    p_start.add_argument("--bwrap-home", default=None, help="Isolate --cmd inside bubblewrap with this directory mounted as HOME.")
    p_start.add_argument("--float-pattern", action="append", default=None, help="Regex for floating dialog/helper window titles (repeatable).")
    p_start.add_argument("--startup-timeout", type=float, default=8.0, help="Seconds to wait for nested Sway sockets (default: 8.0).")

    p_status = sub.add_parser("status", help="Show sandbox status and output geometry.")
    _add_state_dir(p_status)
    p_status.add_argument("--app-id", default=None, help="Optional app ID to check host/process status.")

    p_stop = sub.add_parser("stop", help="Stop the nested Sway sandbox and clipboard bridge.")
    _add_state_dir(p_stop)
    p_stop.add_argument("--kill-app", action="store_true", help="Also terminate processes matching the sandbox app_id.")
    p_stop.add_argument("--app-id", default=None, help="Optional app ID to terminate when --kill-app is set.")

    p_restore = sub.add_parser("restore", help="Focus visible sandbox or relaunch cleanly if closed.")
    _add_state_dir(p_restore)
    p_restore.add_argument("--cmd", default="", help="Command to launch if restarting the sandbox.")
    p_restore.add_argument("--app-id", default=None, help="Application ID / window class substring.")
    p_restore.add_argument("--workspace", default="2", help="Hyprland workspace for sandbox placement (default: 2).")
    p_restore.add_argument("--width", type=int, default=None, help="Optional nested output width in pixels.")
    p_restore.add_argument("--height", type=int, default=None, help="Optional nested output height in pixels.")
    p_restore.add_argument("--focus", action="store_true", help="Switch Hyprland focus to the sandbox workspace.")
    p_restore.add_argument("--close-existing", action="store_true", help="Terminate existing matching app before relaunching.")
    p_restore.add_argument("--no-clipboard", action="store_true", help="Disable clipboard bridge on relaunch.")
    p_restore.add_argument("--float-pattern", action="append", default=None, help="Floating title regexes on relaunch.")
    p_restore.add_argument("--startup-timeout", type=float, default=8.0, help="Startup wait timeout in seconds.")

    p_exec = sub.add_parser("exec", help="Execute a command inside the active sandbox.")
    _add_state_dir(p_exec)
    p_exec.add_argument("command", help="Command string to run via `swaymsg exec`.")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.subcommand == "start":
            out = cmd_start(args)
        elif args.subcommand == "status":
            out = cmd_status(args)
        elif args.subcommand == "stop":
            out = cmd_stop(args)
        elif args.subcommand == "restore":
            out = cmd_restore(args)
        elif args.subcommand == "exec":
            out = cmd_exec(args)
        else:
            raise ValueError(f"Unknown subcommand: {args.subcommand}")
        print(json.dumps(out, indent=2))
        return 0
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
