#!/usr/bin/env python3
"""PipeWire virtual sink & Hyprland workspace auto-follow audio router.

Creates and manages a dedicated PipeWire virtual null sink (default `agent_sandbox`,
configurable via `--sink-name` or `WAYLAND_SANDBOX_SINK`) so an isolated GUI app's
audio can be routed cleanly between:
  - `sandbox`: virtual null sink ONLY (silent on speakers; pure monitor tap at `<sink>.monitor`)
  - `speakers`: physical default speakers + simultaneous virtual monitor tap
  - `sync` / `auto`: automatic Hyprland workspace follow (speakers when viewing sandbox workspace,
    isolated virtual sink when working on any other workspace)
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from . import get_runtime_dir, get_state_dir, get_state_file

DEFAULT_SINK_NAME = "agent_sandbox"


def resolve_sink_name(override: str | None = None) -> str:
    """Resolve the virtual sink name (CLI override > WAYLAND_SANDBOX_SINK > default)."""
    if override and override.strip():
        return override.strip()
    env_sink = os.environ.get("WAYLAND_SANDBOX_SINK", "").strip()
    return env_sink or DEFAULT_SINK_NAME


def default_sink_description(sink_name: str) -> str:
    """Generate a PipeWire device.description value for a virtual sink."""
    safe = "".join(ch if (ch.isalnum() or ch in ("_", "-")) else "_" for ch in sink_name)
    return f"{safe}_Virtual_Sink"


def hypr_env(runtime_dir: Path | None = None) -> dict[str, str]:
    """Return environment with HYPRLAND_INSTANCE_SIGNATURE populated when available."""
    rt = runtime_dir or get_runtime_dir()
    env = os.environ.copy()
    if not env.get("HYPRLAND_INSTANCE_SIGNATURE"):
        hypr_dir = rt / "hypr"
        if hypr_dir.exists():
            cands = sorted(
                (p for p in hypr_dir.iterdir() if p.is_dir() and (p / ".socket.sock").exists()),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            if cands:
                env["HYPRLAND_INSTANCE_SIGNATURE"] = cands[0].name
    return env


def run_cmd(cmd: list[str], env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)


def parse_pactl_sinks(stdout: str) -> list[str]:
    """Parse `pactl list short sinks` output into sink names."""
    out: list[str] = []
    for line in stdout.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2 and parts[1].strip():
            out.append(parts[1].strip())
    return out


def list_pactl_sinks() -> list[str]:
    proc = run_cmd(["pactl", "list", "short", "sinks"])
    if proc.returncode != 0:
        return []
    return parse_pactl_sinks(proc.stdout)


def ensure_virtual_sink(sink_name: str, sink_desc: str | None = None) -> bool:
    """Create the PipeWire virtual null sink via pactl if it does not already exist."""
    if sink_name in list_pactl_sinks():
        return True
    desc = sink_desc or default_sink_description(sink_name)
    proc = run_cmd([
        "pactl",
        "load-module",
        "module-null-sink",
        f"sink_name={sink_name}",
        f"sink_properties=device.description={desc}",
        "rate=48000",
        "channels=2",
        "channel_map=front-left,front-right",
    ])
    if proc.returncode != 0:
        return False
    for _ in range(20):
        if sink_name in list_pactl_sinks():
            return True
        time.sleep(0.05)
    return sink_name in list_pactl_sinks()


def get_pw_ports() -> tuple[list[str], list[str]]:
    outs = [line.strip() for line in run_cmd(["pw-link", "-o"]).stdout.splitlines() if line.strip()]
    ins = [line.strip() for line in run_cmd(["pw-link", "-i"]).stdout.splitlines() if line.strip()]
    return outs, ins


def parse_pw_links(stdout: str) -> dict[str, list[str]]:
    """Parse `pw-link -l` output into {output_port: [connected_input_ports]}."""
    links: dict[str, list[str]] = {}
    cur: str | None = None
    for raw in stdout.splitlines():
        if not raw.strip():
            continue
        if not raw.startswith(" "):
            cur = raw.strip()
            links.setdefault(cur, [])
        elif cur and "|->" in raw:
            dst = raw.split("|->", 1)[1].strip()
            links[cur].append(dst)
    return links


def get_pw_links() -> dict[str, list[str]]:
    proc = run_cmd(["pw-link", "-l"])
    if proc.returncode != 0:
        return {}
    return parse_pw_links(proc.stdout)


def get_app_out_ports(app_node: str, out_ports: list[str]) -> tuple[str | None, str | None]:
    """Locate stereo output ports for a target PipeWire application node."""
    needle = app_node.strip().lower()
    if not needle:
        return None, None

    # Match exact node name first, then substring match on the node portion before ':'
    exact: list[str] = []
    partial: list[str] = []
    for port in out_ports:
        if ":" not in port:
            continue
        node, _ = port.split(":", 1)
        node_l = node.lower()
        if node_l == needle:
            exact.append(port)
        elif needle in node_l:
            partial.append(port)

    cands = exact or partial
    if not cands:
        return None, None

    preferred_pairs = (
        (":out1", ":out2"),
        (":output_FL", ":output_FR"),
        (":output_1", ":output_2"),
        (":out_1", ":out_2"),
    )
    for left_suf, right_suf in preferred_pairs:
        p_l = next((p for p in cands if p.endswith(left_suf)), None)
        p_r = next((p for p in cands if p.endswith(right_suf)), None)
        if p_l and p_r:
            return p_l, p_r

    out_like = [p for p in cands if ":out" in p.lower() or ":output" in p.lower()]
    pool = out_like if len(out_like) >= 2 else cands
    if len(pool) >= 2:
        return pool[0], pool[1]
    return pool[0], None


def get_sink_input_ports(sink_name: str, in_ports: list[str]) -> tuple[str | None, str | None]:
    """Locate stereo playback input ports for a PipeWire sink."""
    prefix = f"{sink_name}:"
    cands = [p for p in in_ports if p.startswith(prefix) and ":playback_" in p]
    if not cands:
        return None, None
    for left_suf, right_suf in ((":playback_FL", ":playback_FR"), (":playback_AUX0", ":playback_AUX1")):
        p_l = next((p for p in cands if p.endswith(left_suf)), None)
        p_r = next((p for p in cands if p.endswith(right_suf)), None)
        if p_l and p_r:
            return p_l, p_r
    return (cands[0], cands[1]) if len(cands) >= 2 else (cands[0], None)


def get_physical_sink(virtual_sink: str, preferred_sink: str | None = None) -> str | None:
    """Resolve the physical output sink (explicit override > default sink > first non-virtual sink)."""
    excluded = {virtual_sink, "auto_null"}
    sinks = [s for s in list_pactl_sinks() if s not in excluded]
    if preferred_sink and preferred_sink in sinks:
        return preferred_sink
    default_sink = run_cmd(["pactl", "get-default-sink"]).stdout.strip()
    if default_sink and default_sink not in excluded and default_sink in sinks:
        return default_sink
    return sinks[0] if sinks else None


def get_active_workspace() -> str | None:
    """Return the active Hyprland workspace ID as a string, or None if unavailable."""
    if not shutil.which("hyprctl"):
        return None
    proc = run_cmd(["hyprctl", "activeworkspace", "-j"], env=hypr_env())
    if proc.returncode != 0:
        return None
    try:
        ws_id = json.loads(proc.stdout).get("id")
        return str(ws_id) if ws_id is not None else None
    except Exception:
        return None


def _resolve_app_node(app_node: str | None, state_dir: Path | None) -> str:
    if app_node and app_node.strip():
        return app_node.strip()
    env_node = os.environ.get("WAYLAND_SANDBOX_APP_NODE", "").strip()
    if env_node:
        return env_node
    state_file = get_state_file(state_dir)
    if state_file.exists():
        try:
            sb = json.loads(state_file.read_text(encoding="utf-8"))
            if sb.get("app_id"):
                return str(sb["app_id"])
        except Exception:
            pass
    return ""


def get_sandbox_workspace(
    state_dir: Path | None = None,
    app_class: str | None = None,
) -> str | None:
    """Determine which Hyprland workspace hosts the sandbox or target application."""
    state_file = get_state_file(state_dir)
    if state_file.exists():
        try:
            sb = json.loads(state_file.read_text(encoding="utf-8"))
            pid = int(sb.get("pid", 0))
            if pid > 0:
                os.kill(pid, 0)
                addr = sb.get("hypr_address")
                if addr and shutil.which("hyprctl"):
                    proc = run_cmd(["hyprctl", "clients", "-j"], env=hypr_env())
                    if proc.returncode == 0:
                        for client in json.loads(proc.stdout):
                            if client.get("address") == addr:
                                ws_id = (client.get("workspace") or {}).get("id")
                                if ws_id is not None:
                                    return str(ws_id)
                ws = sb.get("workspace")
                if ws is not None and str(ws).strip():
                    return str(ws)
        except Exception:
            pass

    if app_class and shutil.which("hyprctl"):
        needle = app_class.lower()
        proc = run_cmd(["hyprctl", "clients", "-j"], env=hypr_env())
        if proc.returncode == 0:
            try:
                for client in json.loads(proc.stdout):
                    cls = str(client.get("class") or "").lower()
                    if needle in cls:
                        ws_id = (client.get("workspace") or {}).get("id")
                        if ws_id is not None:
                            return str(ws_id)
            except Exception:
                pass
    return None


def get_status(
    sink_name: str,
    app_node: str,
    physical_sink: str | None = None,
    state_dir: Path | None = None,
    app_class: str | None = None,
) -> dict[str, Any]:
    """Inspect current PipeWire virtual sink and routing state."""
    sinks = list_pactl_sinks()
    sink_ready = sink_name in sinks
    out_ports, _in_ports = get_pw_ports()
    links = get_pw_links()
    app_l, app_r = get_app_out_ports(app_node, out_ports)
    phys_sink = get_physical_sink(sink_name, preferred_sink=physical_sink)

    l_dsts = links.get(app_l, []) if app_l else []
    r_dsts = links.get(app_r, []) if app_r else []
    all_dsts = l_dsts + r_dsts
    to_sandbox = any(d.startswith(f"{sink_name}:") for d in all_dsts)
    to_speakers = any(not d.startswith(f"{sink_name}:") for d in all_dsts)

    active_ws = get_active_workspace()
    sb_ws = get_sandbox_workspace(state_dir=state_dir, app_class=app_class or app_node)

    if not app_l:
        target = "disconnected"
    elif to_speakers:
        target = "speakers"
    elif to_sandbox:
        target = "sandbox"
    else:
        target = "unlinked"

    return {
        "ok": True,
        "target": target,
        "sink_name": sink_name,
        "monitor_source": f"{sink_name}.monitor",
        "sink_ready": sink_ready,
        "physical_sink": phys_sink,
        "app_node": app_node,
        "app_audio_active": bool(app_l and app_r),
        "connected_to_sandbox": to_sandbox,
        "connected_to_speakers": to_speakers,
        "app_links": {"left": l_dsts, "right": r_dsts},
        "active_workspace": active_ws,
        "sandbox_workspace": sb_ws,
    }


def apply_route(
    target: str,
    sink_name: str,
    app_node: str,
    physical_sink: str | None = None,
    state_dir: Path | None = None,
    app_class: str | None = None,
    sink_desc: str | None = None,
) -> dict[str, Any]:
    """Route target app output ports to `sandbox` (isolated) or `speakers` (speakers + monitor tap)."""
    if target not in ("sandbox", "speakers"):
        raise ValueError(f"Invalid target: {target!r} (expected 'sandbox' or 'speakers')")

    sink_ok = ensure_virtual_sink(sink_name, sink_desc=sink_desc)
    out_ports, in_ports = get_pw_ports()
    links = get_pw_links()
    app_l, app_r = get_app_out_ports(app_node, out_ports)
    phys_sink = get_physical_sink(sink_name, preferred_sink=physical_sink)
    virt_l, virt_r = get_sink_input_ports(sink_name, in_ports)
    phys_l, phys_r = get_sink_input_ports(phys_sink, in_ports) if phys_sink else (None, None)

    actions: list[str] = []
    if app_l and app_r:
        cur_l = set(links.get(app_l, []))
        cur_r = set(links.get(app_r, []))

        # Keep the target app tapped into the virtual sink so the monitor source always carries clean app audio
        if virt_l and virt_l not in cur_l:
            run_cmd(["pw-link", app_l, virt_l])
            actions.append(f"link {app_l} -> {virt_l}")
        if virt_r and virt_r not in cur_r:
            run_cmd(["pw-link", app_r, virt_r])
            actions.append(f"link {app_r} -> {virt_r}")

        if target == "sandbox":
            for dst in list(cur_l):
                if not dst.startswith(f"{sink_name}:"):
                    run_cmd(["pw-link", "-d", app_l, dst])
                    actions.append(f"unlink {app_l} -> {dst}")
            for dst in list(cur_r):
                if not dst.startswith(f"{sink_name}:"):
                    run_cmd(["pw-link", "-d", app_r, dst])
                    actions.append(f"unlink {app_r} -> {dst}")
        else:
            if phys_l and phys_l not in cur_l:
                run_cmd(["pw-link", app_l, phys_l])
                actions.append(f"link {app_l} -> {phys_l}")
            if phys_r and phys_r not in cur_r:
                run_cmd(["pw-link", app_r, phys_r])
                actions.append(f"link {app_r} -> {phys_r}")

    status = get_status(
        sink_name=sink_name,
        app_node=app_node,
        physical_sink=physical_sink,
        state_dir=state_dir,
        app_class=app_class,
    )
    status["requested_target"] = target
    status["actions"] = actions
    status["sink_ready"] = sink_ok
    return status


def decide_workspace_target(active_ws: str | None, sandbox_ws: str | None) -> str:
    """Choose `speakers` when viewing the sandbox workspace or when workspace state is indeterminate."""
    if active_ws is not None and sandbox_ws is not None:
        return "speakers" if str(active_ws) == str(sandbox_ws) else "sandbox"
    return "speakers"


def sync_route(
    sink_name: str,
    app_node: str,
    physical_sink: str | None = None,
    state_dir: Path | None = None,
    app_class: str | None = None,
    sink_desc: str | None = None,
) -> dict[str, Any]:
    """Perform a single workspace-aware routing sync."""
    active_ws = get_active_workspace()
    sb_ws = get_sandbox_workspace(state_dir=state_dir, app_class=app_class or app_node)
    target = decide_workspace_target(active_ws, sb_ws)
    res = apply_route(
        target=target,
        sink_name=sink_name,
        app_node=app_node,
        physical_sink=physical_sink,
        state_dir=state_dir,
        app_class=app_class,
        sink_desc=sink_desc,
    )
    res["auto_decision"] = f"active_ws={active_ws} vs sandbox_ws={sb_ws} -> {target}"
    return res


def run_auto_loop(
    sink_name: str,
    app_node: str,
    interval: float = 0.5,
    once: bool = False,
    physical_sink: str | None = None,
    state_dir: Path | None = None,
    app_class: str | None = None,
    sink_desc: str | None = None,
) -> dict[str, Any]:
    """Continuously follow Hyprland workspace switches and adjust PipeWire routing."""
    last_decision: str | None = None
    while True:
        res = sync_route(
            sink_name=sink_name,
            app_node=app_node,
            physical_sink=physical_sink,
            state_dir=state_dir,
            app_class=app_class,
            sink_desc=sink_desc,
        )
        decision = str(res.get("auto_decision", ""))
        if once:
            return res
        if decision != last_decision or res.get("actions"):
            print(json.dumps(res), flush=True)
            last_decision = decision
        time.sleep(max(0.1, interval))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="wayland-audio-route",
        description="Manage a dedicated PipeWire virtual null sink and workspace-aware app audio routing.",
    )
    parser.add_argument(
        "--sink-name",
        default=None,
        help=f"PipeWire virtual sink name (default: $WAYLAND_SANDBOX_SINK or {DEFAULT_SINK_NAME!r}).",
    )
    parser.add_argument("--sink-desc", default=None, help="PipeWire device.description for the virtual sink.")
    parser.add_argument(
        "--app-node",
        default=None,
        help="PipeWire output node name/prefix to route (default: $WAYLAND_SANDBOX_APP_NODE or sandbox app_id).",
    )
    parser.add_argument("--app-class", default=None, help="Hyprland window class substring for workspace detection.")
    parser.add_argument("--physical-sink", default=None, help="Explicit physical PipeWire sink name override.")
    parser.add_argument("--state-dir", default=None, help="Override sandbox state directory.")

    sub = parser.add_subparsers(dest="subcommand", required=True)

    def _add_shared(p: argparse.ArgumentParser) -> None:
        p.add_argument("--sink-name", default=argparse.SUPPRESS)
        p.add_argument("--sink-desc", default=argparse.SUPPRESS)
        p.add_argument("--app-node", default=argparse.SUPPRESS)
        p.add_argument("--app-class", default=argparse.SUPPRESS)
        p.add_argument("--physical-sink", default=argparse.SUPPRESS)
        p.add_argument("--state-dir", default=argparse.SUPPRESS)

    _add_shared(sub.add_parser("status", help="Show virtual sink, active links, and workspace routing state."))
    _add_shared(sub.add_parser("ensure-sink", help="Create the PipeWire virtual null sink if missing."))
    _add_shared(sub.add_parser("sandbox", help="Route target app streams ONLY to the isolated virtual sink."))
    _add_shared(sub.add_parser("speakers", help="Route target app streams to physical speakers (+ virtual monitor tap)."))
    _add_shared(sub.add_parser("sync", help="One-shot Hyprland workspace auto-follow routing sync."))

    p_auto = sub.add_parser("auto", help="Continuously auto-follow Hyprland workspace changes.")
    _add_shared(p_auto)
    p_auto.add_argument("--interval", type=float, default=0.5, help="Polling interval in seconds (default: 0.5).")
    p_auto.add_argument("--once", action="store_true", help="Run a single sync iteration and exit.")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    state_dir = get_state_dir(args.state_dir)
    sink_name = resolve_sink_name(args.sink_name)
    app_node = _resolve_app_node(args.app_node, state_dir)

    try:
        if args.subcommand == "ensure-sink":
            ok = ensure_virtual_sink(sink_name, sink_desc=args.sink_desc)
            print(json.dumps({"ok": ok, "sink_name": sink_name, "monitor_source": f"{sink_name}.monitor"}, indent=2))
            return 0 if ok else 1

        if args.subcommand == "status":
            res = get_status(
                sink_name=sink_name,
                app_node=app_node,
                physical_sink=args.physical_sink,
                state_dir=state_dir,
                app_class=args.app_class,
            )
            print(json.dumps(res, indent=2))
            return 0

        if args.subcommand in ("sandbox", "speakers"):
            res = apply_route(
                target=args.subcommand,
                sink_name=sink_name,
                app_node=app_node,
                physical_sink=args.physical_sink,
                state_dir=state_dir,
                app_class=args.app_class,
                sink_desc=args.sink_desc,
            )
            print(json.dumps(res, indent=2))
            return 0

        if args.subcommand == "sync":
            res = sync_route(
                sink_name=sink_name,
                app_node=app_node,
                physical_sink=args.physical_sink,
                state_dir=state_dir,
                app_class=args.app_class,
                sink_desc=args.sink_desc,
            )
            print(json.dumps(res, indent=2))
            return 0

        if args.subcommand == "auto":
            try:
                res = run_auto_loop(
                    sink_name=sink_name,
                    app_node=app_node,
                    interval=args.interval,
                    once=args.once,
                    physical_sink=args.physical_sink,
                    state_dir=state_dir,
                    app_class=args.app_class,
                    sink_desc=args.sink_desc,
                )
                print(json.dumps(res, indent=2))
                return 0
            except KeyboardInterrupt:
                return 0

        raise ValueError(f"Unknown subcommand: {args.subcommand}")
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
