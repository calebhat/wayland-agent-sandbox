"""Unit tests for wayland-agent-sandbox (all external Wayland/PipeWire calls mocked)."""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path
from unittest import mock

import pytest

from wayland_agent_sandbox import get_state_dir, get_state_file
from wayland_agent_sandbox import audio_route, gui_input, sandbox


# ---------------------------------------------------------------------------
# State directory & JSON state handling
# ---------------------------------------------------------------------------


def test_get_state_dir_precedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WAYLAND_SANDBOX_STATE_DIR", raising=False)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    assert get_state_dir() == tmp_path / "xdg" / "wayland-agent-sandbox"

    monkeypatch.setenv("WAYLAND_SANDBOX_STATE_DIR", str(tmp_path / "env-override"))
    assert get_state_dir() == tmp_path / "env-override"

    assert get_state_dir(tmp_path / "cli-override") == tmp_path / "cli-override"


def test_save_and_load_sandbox_state_live_and_stale(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    rt_dir = tmp_path / "runtime"
    rt_dir.mkdir()

    sock = rt_dir / "sway-ipc.1000.1234.sock"
    sock.write_text("", encoding="utf-8")
    wd = rt_dir / "wayland-2"
    wd.write_text("", encoding="utf-8")

    payload = {
        "pid": os.getpid(),
        "clipboard_pid": 0,
        "swaysock": str(sock),
        "wayland_display": "wayland-2",
        "workspace": "2",
        "cmd": "bitwig-studio",
        "app_id": "bitwig-studio",
    }
    saved_path = sandbox.save_sandbox_state(payload, state_dir)
    assert saved_path == get_state_file(state_dir)

    loaded = sandbox.load_sandbox_state(state_dir=state_dir, runtime_dir=rt_dir)
    assert loaded is not None
    assert loaded["wayland_display"] == "wayland-2"
    assert loaded["app_id"] == "bitwig-studio"

    # Removing the Wayland socket marks state stale
    wd.unlink()
    assert sandbox.load_sandbox_state(state_dir=state_dir, runtime_dir=rt_dir) is None

    # Non-existent PID marks state stale even if sockets exist
    wd.write_text("", encoding="utf-8")
    payload["pid"] = 999_999_999
    sandbox.save_sandbox_state(payload, state_dir)
    with mock.patch.object(sandbox, "pid_alive", return_value=False):
        assert sandbox.load_sandbox_state(state_dir=state_dir, runtime_dir=rt_dir) is None


# ---------------------------------------------------------------------------
# Sway config & clipboard bridge script generation
# ---------------------------------------------------------------------------


def test_generate_sway_config_defaults_and_options() -> None:
    cfg = sandbox.generate_sway_config(
        cursor_theme="Adwaita",
        cursor_size="28",
        kb_layout="us",
        kb_variant="intl",
        kb_options="ctrl:nocaps",
        width=1920,
        height=1080,
        float_patterns=["(?i)Settings", "(?i)Plugin"],
    )
    assert "xwayland enable" in cfg
    assert "seat * xcursor_theme Adwaita 28" in cfg
    assert "output WL-1 resolution 1920x1080" in cfg
    assert 'input type:keyboard xkb_layout "us"' in cfg
    assert 'input type:keyboard xkb_variant "intl"' in cfg
    assert 'input type:keyboard xkb_options "ctrl:nocaps"' in cfg
    assert 'for_window [window_type="dialog"] floating enable, move position center' in cfg
    assert 'for_window [title="(?i)Settings"] floating enable, move position center' in cfg
    assert 'for_window [title="(?i)Plugin"] floating enable, move position center' in cfg


def test_generate_sway_config_without_resolution() -> None:
    cfg = sandbox.generate_sway_config()
    assert "output WL-1 resolution" not in cfg
    assert "default_border none" in cfg


def test_generate_and_write_clipboard_bridge_script(tmp_path: Path) -> None:
    script_text = sandbox.generate_clipboard_bridge_script()
    # Must be valid Python and free of user-specific hardcoded paths
    compile(script_text, "clip-bridge.py", "exec")
    assert "wl-paste" in script_text
    assert "wl-copy" in script_text
    assert "hashlib.sha256" in script_text
    assert "wayland-agent-sandbox" in script_text

    path = sandbox.write_clipboard_bridge_script(tmp_path)
    assert path.exists()
    mode = stat.S_IMODE(path.stat().st_mode)
    assert mode & 0o111


# ---------------------------------------------------------------------------
# CLI argument parsing
# ---------------------------------------------------------------------------


def test_sandbox_cli_parsing() -> None:
    parser = sandbox.build_parser()
    args = parser.parse_args([
        "start",
        "--cmd",
        "bitwig-studio",
        "--app-id",
        "BitwigStudio",
        "--workspace",
        "3",
        "--width",
        "1920",
        "--height",
        "1080",
        "--state-dir",
        "/tmp/custom-sb",
        "--no-clipboard",
    ])
    assert args.subcommand == "start"
    assert args.cmd == "bitwig-studio"
    assert args.app_id == "BitwigStudio"
    assert args.workspace == "3"
    assert args.width == 1920
    assert args.height == 1080
    assert args.state_dir == "/tmp/custom-sb"
    assert args.no_clipboard is True

    # Global --state-dir before subcommand also works
    args_pre = parser.parse_args(["--state-dir", "/tmp/pre", "status"])
    assert args_pre.subcommand == "status"
    assert args_pre.state_dir == "/tmp/pre"


def test_audio_route_cli_parsing_and_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WAYLAND_SANDBOX_SINK", "custom_env_sink")
    assert audio_route.resolve_sink_name(None) == "custom_env_sink"
    assert audio_route.resolve_sink_name("cli_sink") == "cli_sink"

    monkeypatch.delenv("WAYLAND_SANDBOX_SINK", raising=False)
    assert audio_route.resolve_sink_name(None) == "agent_sandbox"

    parser = audio_route.build_parser()
    for subcmd in ("status", "ensure-sink", "sandbox", "speakers", "sync"):
        parsed = parser.parse_args([subcmd, "--sink-name", "daw_sink", "--app-node", "Bitwig Studio"])
        assert parsed.subcommand == subcmd
        assert parsed.sink_name == "daw_sink"
        assert parsed.app_node == "Bitwig Studio"

    parsed_auto = parser.parse_args(["auto", "--interval", "0.25", "--once"])
    assert parsed_auto.subcommand == "auto"
    assert parsed_auto.interval == 0.25
    assert parsed_auto.once is True


def test_gui_input_cli_parsing() -> None:
    parser = gui_input.build_parser()

    s = parser.parse_args(["screenshot", "--crop", "10,20,300,200", "-o", "/tmp/out.png"])
    assert s.subcommand == "screenshot"
    assert s.crop == "10,20,300,200"
    assert s.output == "/tmp/out.png"

    c = parser.parse_args(["click", "100", "200", "--button", "right", "--double"])
    assert c.subcommand == "click"
    assert (c.x, c.y, c.button, c.double) == (100, 200, "right", True)

    m = parser.parse_args(["move", "50", "75"])
    assert (m.subcommand, m.x, m.y) == ("move", 50, 75)

    k = parser.parse_args(["key", "ctrl+shift+s"])
    assert (k.subcommand, k.combo) == ("key", "ctrl+shift+s")

    t = parser.parse_args(["type", "hello world", "--select-all", "--enter"])
    assert (t.subcommand, t.text, t.select_all, t.enter) == ("type", "hello world", True, True)

    sc = parser.parse_args(["scroll", "400", "300", "-3"])
    assert (sc.subcommand, sc.x, sc.y, sc.delta) == ("scroll", 400, 300, -3)


# ---------------------------------------------------------------------------
# Sandbox start / stop mocked flow
# ---------------------------------------------------------------------------


def test_sandbox_start_and_stop_mocked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state_dir = tmp_path / "state"
    rt_dir = tmp_path / "runtime"
    rt_dir.mkdir()
    (rt_dir / "wayland-1").write_text("", encoding="utf-8")

    monkeypatch.setenv("XDG_RUNTIME_DIR", str(rt_dir))
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-1")

    fake_pid = 424242

    class FakePopen:
        def __init__(self, cmd, **kwargs):
            self.cmd = cmd
            self.pid = fake_pid
            self.returncode = None
            # Simulate Sway creating its IPC and Wayland sockets immediately
            (rt_dir / f"sway-ipc.{os.getuid()}.{fake_pid}.sock").write_text("", encoding="utf-8")
            (rt_dir / "wayland-2").write_text("", encoding="utf-8")

        def poll(self):
            return None

        def terminate(self):
            self.returncode = 0

    def fake_run(cmd, **kwargs):
        if cmd[0] == "swaymsg" and "-t" in cmd and "get_outputs" in cmd:
            return subprocess.CompletedProcess(
                cmd, 0, stdout=json.dumps([{"rect": {"width": 1920, "height": 1080}}]), stderr=""
            )
        if cmd[0] == "swaymsg" and "exec" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    parser = sandbox.build_parser()
    start_args = parser.parse_args([
        "start",
        "--cmd",
        "chromium --app=https://example.com",
        "--workspace",
        "",
        "--width",
        "1920",
        "--height",
        "1080",
        "--no-clipboard",
        "--state-dir",
        str(state_dir),
    ])

    with (
        mock.patch.object(sandbox.subprocess, "Popen", side_effect=FakePopen),
        mock.patch.object(sandbox.subprocess, "run", side_effect=fake_run),
        mock.patch.object(sandbox, "_hyprctl_available", return_value=False),
    ):
        res = sandbox.cmd_start(start_args)

    assert res["ok"] is True
    assert res["output"] == {"width": 1920, "height": 1080}
    assert res["sandbox"]["wayland_display"] == "wayland-2"
    assert res["sandbox"]["app_id"] == "chromium"
    assert (state_dir / "sway.conf").exists()
    assert get_state_file(state_dir).exists()

    # Now stop cleanly
    stop_args = parser.parse_args(["stop", "--state-dir", str(state_dir)])
    killed: list[tuple[int, int]] = []

    def fake_kill(pid: int, sig: int) -> None:
        if sig != 0:
            killed.append((pid, sig))

    with mock.patch.object(sandbox.os, "kill", side_effect=fake_kill):
        stop_res = sandbox.cmd_stop(stop_args)

    assert stop_res["ok"] is True
    assert stop_res["stopped"] is True
    assert any(pid == fake_pid for pid, _ in killed)
    assert not get_state_file(state_dir).exists()


# ---------------------------------------------------------------------------
# PipeWire parsing & audio routing logic
# ---------------------------------------------------------------------------


def test_pipewire_parsers_and_port_matching() -> None:
    pactl_out = (
        "42\talsa_output.usb-Audio_Interface.analog-stereo\tPipeWire\ts32le 2ch 48000Hz\tRUNNING\n"
        "58\tagent_sandbox\tPipeWire\tfloat32le 2ch 48000Hz\tIDLE\n"
    )
    assert audio_route.parse_pactl_sinks(pactl_out) == [
        "alsa_output.usb-Audio_Interface.analog-stereo",
        "agent_sandbox",
    ]

    links_out = (
        "Bitwig Studio:out1\n"
        "  |-> agent_sandbox:playback_FL\n"
        "  |-> alsa_output.usb-Audio_Interface.analog-stereo:playback_FL\n"
        "Bitwig Studio:out2\n"
        "  |-> agent_sandbox:playback_FR\n"
    )
    parsed = audio_route.parse_pw_links(links_out)
    assert parsed["Bitwig Studio:out1"] == [
        "agent_sandbox:playback_FL",
        "alsa_output.usb-Audio_Interface.analog-stereo:playback_FL",
    ]
    assert parsed["Bitwig Studio:out2"] == ["agent_sandbox:playback_FR"]

    out_ports = [
        "Bitwig Studio:out1",
        "Bitwig Studio:out2",
        "Chromium:output_FL",
        "Chromium:output_FR",
    ]
    assert audio_route.get_app_out_ports("Bitwig Studio", out_ports) == (
        "Bitwig Studio:out1",
        "Bitwig Studio:out2",
    )
    assert audio_route.get_app_out_ports("chromium", out_ports) == (
        "Chromium:output_FL",
        "Chromium:output_FR",
    )

    in_ports = [
        "agent_sandbox:playback_FL",
        "agent_sandbox:playback_FR",
        "hw_sink:playback_AUX0",
        "hw_sink:playback_AUX1",
    ]
    assert audio_route.get_sink_input_ports("agent_sandbox", in_ports) == (
        "agent_sandbox:playback_FL",
        "agent_sandbox:playback_FR",
    )
    assert audio_route.get_sink_input_ports("hw_sink", in_ports) == (
        "hw_sink:playback_AUX0",
        "hw_sink:playback_AUX1",
    )


def test_audio_route_sandbox_and_speakers_transitions() -> None:
    calls: list[list[str]] = []
    links_state = {
        "Bitwig Studio:out1": ["alsa_output.main:playback_FL"],
        "Bitwig Studio:out2": ["alsa_output.main:playback_FR"],
    }

    def fake_run_cmd(cmd: list[str], env=None):
        calls.append(cmd)
        if cmd[:3] == ["pactl", "list", "short"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout="1\talsa_output.main\tPipeWire\n2\tagent_sandbox\tPipeWire\n",
                stderr="",
            )
        if cmd[:2] == ["pactl", "get-default-sink"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="alsa_output.main\n", stderr="")
        if cmd == ["pw-link", "-o"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="Bitwig Studio:out1\nBitwig Studio:out2\n", stderr="")
        if cmd == ["pw-link", "-i"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=(
                    "agent_sandbox:playback_FL\n"
                    "agent_sandbox:playback_FR\n"
                    "alsa_output.main:playback_FL\n"
                    "alsa_output.main:playback_FR\n"
                ),
                stderr="",
            )
        if cmd == ["pw-link", "-l"]:
            lines: list[str] = []
            for src, dsts in links_state.items():
                lines.append(src)
                for dst in dsts:
                    lines.append(f"  |-> {dst}")
            return subprocess.CompletedProcess(cmd, 0, stdout="\n".join(lines) + "\n", stderr="")
        if cmd[0] == "pw-link" and cmd[1] == "-d":
            src, dst = cmd[2], cmd[3]
            if dst in links_state.get(src, []):
                links_state[src].remove(dst)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "pw-link" and len(cmd) == 3:
            src, dst = cmd[1], cmd[2]
            links_state.setdefault(src, [])
            if dst not in links_state[src]:
                links_state[src].append(dst)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with (
        mock.patch.object(audio_route, "run_cmd", side_effect=fake_run_cmd),
        mock.patch.object(audio_route, "get_active_workspace", return_value="1"),
        mock.patch.object(audio_route, "get_sandbox_workspace", return_value="2"),
    ):
        # Workspace 1 != Sandbox 2 -> sync routes exclusively to virtual sink
        res_sync = audio_route.sync_route(sink_name="agent_sandbox", app_node="Bitwig Studio")
        assert res_sync["requested_target"] == "sandbox"
        assert res_sync["target"] == "sandbox"
        assert res_sync["connected_to_sandbox"] is True
        assert res_sync["connected_to_speakers"] is False
        assert links_state["Bitwig Studio:out1"] == ["agent_sandbox:playback_FL"]

    with (
        mock.patch.object(audio_route, "run_cmd", side_effect=fake_run_cmd),
        mock.patch.object(audio_route, "get_active_workspace", return_value="2"),
        mock.patch.object(audio_route, "get_sandbox_workspace", return_value="2"),
    ):
        # Workspace 2 == Sandbox 2 -> sync connects speakers while keeping monitor tap
        res_spk = audio_route.sync_route(sink_name="agent_sandbox", app_node="Bitwig Studio")
        assert res_spk["requested_target"] == "speakers"
        assert res_spk["target"] == "speakers"
        assert res_spk["connected_to_sandbox"] is True
        assert res_spk["connected_to_speakers"] is True
        assert set(links_state["Bitwig Studio:out1"]) == {
            "agent_sandbox:playback_FL",
            "alsa_output.main:playback_FL",
        }


def test_ensure_virtual_sink_creates_when_missing() -> None:
    created = {"ready": False}

    def fake_run_cmd(cmd: list[str], env=None):
        if cmd[:3] == ["pactl", "list", "short"]:
            out = "9\tmy_sink\tPipeWire\n" if created["ready"] else "1\thw_sink\tPipeWire\n"
            return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")
        if cmd[:3] == ["pactl", "load-module", "module-null-sink"]:
            assert "sink_name=my_sink" in cmd
            created["ready"] = True
            return subprocess.CompletedProcess(cmd, 0, stdout="99\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with mock.patch.object(audio_route, "run_cmd", side_effect=fake_run_cmd):
        assert audio_route.ensure_virtual_sink("my_sink") is True
    assert created["ready"] is True


# ---------------------------------------------------------------------------
# GUI input & screenshot primitives
# ---------------------------------------------------------------------------


def test_gui_bounds_crop_and_wtype_cmd() -> None:
    gui_input.validate_bounds(1920, 1080, 0, 0)
    gui_input.validate_bounds(1920, 1080, 1919, 1079)
    with pytest.raises(ValueError):
        gui_input.validate_bounds(1920, 1080, 1920, 100)
    with pytest.raises(ValueError):
        gui_input.validate_bounds(1920, 1080, -1, 10)

    assert gui_input.parse_crop("10,20,500,400", 1920, 1080) == (10, 20, 500, 400)
    assert gui_input.parse_crop("1900,1000,500,500", 1920, 1080) == (1900, 1000, 20, 80)

    assert gui_input.build_wtype_key_cmd("ctrl+shift+s") == [
        "wtype", "-M", "ctrl", "-M", "shift", "-k", "s", "-m", "shift", "-m", "ctrl"
    ]
    assert gui_input.build_wtype_key_cmd("esc") == ["wtype", "-k", "Escape"]


def test_gui_screenshot_click_and_key_mocked(tmp_path: Path) -> None:
    fake_sb = {
        "pid": 123,
        "swaysock": "/run/user/1000/sway-ipc.sock",
        "wayland_display": "wayland-2",
        "width": 1280,
        "height": 720,
    }
    sway_calls: list[str] = []
    wtype_calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        if cmd[0] == "grim":
            # Create the expected screenshot file
            Path(cmd[-1]).write_bytes(b"\x89PNG\r\n\x1a\n")
            assert kwargs["env"]["WAYLAND_DISPLAY"] == "wayland-2"
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "swaymsg":
            sway_calls.append(cmd[-1])
            return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")
        if cmd[0] == "wtype":
            wtype_calls.append(cmd)
            assert kwargs["env"]["WAYLAND_DISPLAY"] == "wayland-2"
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    parser = gui_input.build_parser()
    out_png = tmp_path / "shot.png"

    with (
        mock.patch.object(gui_input, "get_active_sandbox", return_value=fake_sb),
        mock.patch.object(gui_input.subprocess, "run", side_effect=fake_run),
        mock.patch.object(gui_input.shutil, "which", return_value="/usr/bin/wtype"),
    ):
        shot_res = gui_input.cmd_screenshot(parser.parse_args(["screenshot", "-o", str(out_png), "--crop", "0,0,640,360"]))
        assert shot_res["ok"] is True
        assert out_png.exists()
        assert shot_res["region"] == {"x": 0, "y": 0, "width": 640, "height": 360}

        click_res = gui_input.cmd_click(parser.parse_args(["click", "320", "180", "--button", "left"]))
        assert click_res["ok"] is True
        assert "seat - cursor set 320 180" in sway_calls
        assert "seat - cursor press button1" in sway_calls
        assert "seat - cursor release button1" in sway_calls

        key_res = gui_input.cmd_key(parser.parse_args(["key", "ctrl+s"]))
        assert key_res["ok"] is True
        assert key_res["backend"] == "wtype"
        assert wtype_calls[0] == ["wtype", "-M", "ctrl", "-k", "s", "-m", "ctrl"]


def test_headless_bwrap_alt_drag_focus_bridge_and_ocr(tmp_path: Path) -> None:
    cfg = sandbox.generate_sway_config(headless=True, width=1600, height=900)
    assert "floating_modifier none" in cfg
    assert "output HEADLESS-1 resolution 1600x900" in cfg

    bwrap_cmd = sandbox.build_bwrap_cmd(
        "myapp --demo",
        sandbox_home=tmp_path / "fake-home",
        tmpfs_paths=("/opt/audio-blocked",),
        env_overrides={"APP_MODE": "sandbox"},
    )
    assert bwrap_cmd[0] == "bwrap"
    assert "--tmpfs" in bwrap_cmd and "/opt/audio-blocked" in bwrap_cmd
    assert bwrap_cmd[-2:] == ["myapp", "--demo"]

    fb = sandbox.write_focus_bridge_script(tmp_path / "st")
    assert fb.is_file() and os.access(fb, os.X_OK)
    assert "XSetInputFocus" in fb.read_text(encoding="utf-8")

    # UInputPointer coordinate scaling helper
    assert gui_input.UInputPointer.scale_abs(0, 1920) == 0
    assert gui_input.UInputPointer.scale_abs(1919, 1920) == 65535

    # OCR TSV parser + CLI parser
    tsv = (
        "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
        "5\t1\t1\t1\t1\t1\t100\t40\t60\t20\t92.5\tPlay\n"
        "5\t1\t1\t1\t1\t2\t170\t40\t50\t20\t88.0\tStop\n"
        "5\t1\t1\t1\t1\t3\t230\t40\t30\t20\t10.0\tnoise\n"
    )
    lines, words = gui_input.parse_tesseract_tsv(tsv, offset_x=10, offset_y=20, scale=2, min_conf=25.0)
    assert lines == ["Play Stop"]
    assert len(words) == 2
    assert words[0]["text"] == "Play"
    assert words[0]["box"] == [60, 40, 30, 10]

    ocr_args = gui_input.build_parser().parse_args(["ocr", "--crop", "10,20,300,100", "--psm", "7"])
    assert (ocr_args.subcommand, ocr_args.crop, ocr_args.psm) == ("ocr", "10,20,300,100", 7)


def test_audio_route_excludes_auto_null_and_defaults_speakers() -> None:
    def fake_run_cmd(cmd: list[str], env=None):
        if cmd[:3] == ["pactl", "list", "short"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout="1\tagent_sandbox\tPipeWire\n2\tauto_null\tPipeWire\n3\talsa_output.speakers\tPipeWire\n",
                stderr="",
            )
        if cmd[:2] == ["pactl", "get-default-sink"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="auto_null\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with mock.patch.object(audio_route, "run_cmd", side_effect=fake_run_cmd):
        assert audio_route.get_physical_sink("agent_sandbox") == "alsa_output.speakers"

    assert audio_route.decide_workspace_target(None, "2") == "speakers"
    assert audio_route.decide_workspace_target("1", None) == "speakers"
    assert audio_route.decide_workspace_target("1", "2") == "sandbox"
    assert audio_route.decide_workspace_target("2", "2") == "speakers"


def test_sandbox_scoped_process_check_and_safe_stop(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    rt_dir = tmp_path / "runtime"
    rt_dir.mkdir()
    swaysock = rt_dir / "sway-ipc.1000.5555.sock"
    swaysock.write_text("", encoding="utf-8")
    (rt_dir / "wayland-9").write_text("", encoding="utf-8")
    sb = {
        "pid": os.getpid(),
        "clipboard_pid": 0,
        "swaysock": str(swaysock),
        "wayland_display": "wayland-9",
        "workspace": "2",
        "cmd": "my-daw",
        "app_id": "my-daw",
    }
    sandbox.save_sandbox_state(sb, state_dir)

    with (
        mock.patch.object(sandbox, "_find_sandbox_app_pids", return_value=[]) as scoped_mock,
        mock.patch.object(sandbox.subprocess, "run") as run_mock,
    ):
        assert sandbox._app_process_running("my-daw", sb=sb) is False
        scoped_mock.assert_called_once_with(sb, "my-daw")
        run_mock.assert_not_called()

    # cmd_stop --kill-app uses sandbox-scoped PIDs rather than global pkill
    killed: list[tuple[int, int]] = []
    args = sandbox.build_parser().parse_args(["stop", "--kill-app", "--state-dir", str(state_dir)])
    with (
        mock.patch.object(sandbox, "load_sandbox_state", return_value=sb),
        mock.patch.object(sandbox, "_find_sandbox_app_pids", return_value=[7777]),
        mock.patch.object(sandbox.os, "kill", side_effect=lambda p, s: killed.append((p, s))),
        mock.patch.object(sandbox.subprocess, "run") as run_mock,
    ):
        out = sandbox.cmd_stop(args)
    assert out["ok"] is True
    assert (7777, sandbox.signal.SIGTERM) in killed
    run_mock.assert_not_called()
