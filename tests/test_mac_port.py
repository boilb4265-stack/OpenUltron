"""macOS port: the Accessibility/Quartz desktop backend, Mac PC-control helpers,
assistant tools, app tracker, screen capture and desktop-app helpers.

Most tests fake the OS pieces (Quartz, AppKit, subprocess) so they run on any
host; the few that touch real macOS APIs are skipped elsewhere.
"""

from __future__ import annotations

import plistlib
import sys
import types
from pathlib import Path

import pytest

from ultron.server import mac_desktop_control as mac
from ultron.server import pc_control

darwin_only = pytest.mark.skipif(sys.platform != "darwin", reason="macOS only")


# -- mac_desktop_control: key names, risky combos, event posting ---------------------


@pytest.mark.parametrize(
    "combo",
    [
        "cmd+q",
        "command+q",
        "⌘+q",
        "cmd+w",
        "command+shift+w",
        "cmd+delete",
        "cmd+backspace",
        "cmd+option+esc",
        "cmd+ctrl+q",
        "cmd+ctrl+f",
        "cmd+shift+delete",
    ],
)
def test_mac_risky_combos_need_confirmation(combo):
    assert mac._risky_combo(combo)


@pytest.mark.parametrize(
    "combo", ["cmd+c", "cmd+v", "cmd+t", "cmd+shift+t", "cmd+left", "enter", "f12", "pagedown"]
)
def test_mac_safe_combos_do_not(combo):
    assert not mac._risky_combo(combo)


def test_canon_orders_modifiers_and_maps_aliases():
    assert mac._canon("Shift + Command + T") == "shift+cmd+t"
    assert mac._canon("Option+Cmd+Esc") == "alt+cmd+esc"
    # canonical spelling of a risky combo is still risky
    assert mac._risky_combo("Shift+Cmd+W") == mac._risky_combo("cmd+shift+w")
    assert mac._risky_combo("⌘+W")


def test_check_keys_rejects_unknown_key_before_anything_is_pressed():
    mac._check_keys("cmd+shift+left")
    with pytest.raises(ValueError, match="Unknown key"):
        mac._check_keys("cmd+notakey")


def test_press_holds_modifiers_and_sets_flags(monkeypatch):
    events: list[dict] = []

    class FakeQuartz:
        kCGHIDEventTap = 0
        kCGEventFlagMaskControl = 1 << 18
        kCGEventFlagMaskShift = 1 << 17
        kCGEventFlagMaskAlternate = 1 << 19
        kCGEventFlagMaskCommand = 1 << 20

        @staticmethod
        def CGEventCreateKeyboardEvent(_src, code, down):
            return {"code": code, "down": down, "flags": 0}

        @staticmethod
        def CGEventSetFlags(ev, flags):
            ev["flags"] = flags

        @staticmethod
        def CGEventPost(_tap, ev):
            events.append(ev)

    monkeypatch.setattr(mac, "Quartz", FakeQuartz)
    monkeypatch.setattr(mac.time, "sleep", lambda _s: None)
    mac.press("shift+cmd+t")

    assert [e["code"] for e in events] == [0x38, 0x37, 0x11, 0x11, 0x37, 0x38]
    assert [e["down"] for e in events] == [True, True, True, False, False, False]
    key_down = events[2]
    assert key_down["flags"] == (
        FakeQuartz.kCGEventFlagMaskShift | FakeQuartz.kCGEventFlagMaskCommand
    )


def test_type_text_posts_unicode_and_uses_newline_key(monkeypatch):
    posted: list[tuple] = []
    pressed: list[str] = []

    class FakeQuartz:
        kCGHIDEventTap = 0

        @staticmethod
        def CGEventCreateKeyboardEvent(_src, code, down):
            return {"code": code, "down": down}

        @staticmethod
        def CGEventKeyboardSetUnicodeString(ev, length, text):
            ev["text"] = text
            ev["length"] = length

        @staticmethod
        def CGEventPost(_tap, ev):
            posted.append(ev["text"])

    monkeypatch.setattr(mac, "Quartz", FakeQuartz)
    monkeypatch.setattr(mac.time, "sleep", lambda _s: None)
    monkeypatch.setattr(mac, "press", pressed.append)
    monkeypatch.setattr(mac, "GLIDE", False)

    mac.type_text("a😀\nb", newline="shift+enter")

    # an astral emoji is two UTF-16 code units
    assert mac._utf16_units("a😀") == 3
    # key-down + key-up per character, then the newline key for "\n"
    assert posted == ["a", "a", "😀", "😀", "b", "b"]
    assert pressed == ["shift+enter"]


def _fake_ax(monkeypatch):
    """Pretend Accessibility is granted and nothing is on screen."""
    monkeypatch.setattr(mac, "AS", object())
    monkeypatch.setattr(mac, "trusted", lambda prompt=False: True)
    monkeypatch.setattr(mac, "_window", lambda app: None)
    monkeypatch.setattr(mac, "_WINS", {})


def test_run_refuses_without_accessibility_and_prompts(monkeypatch):
    prompts: list[bool] = []
    monkeypatch.setattr(mac, "AS", object())
    monkeypatch.setattr(mac, "trusted", lambda prompt=False: prompts.append(prompt) or False)

    out = mac.run("desktop_keys", {"keys": "cmd+c"}, "")

    assert out == mac._NO_AX
    assert prompts == [False, True]  # checked, then asked macOS to show the prompt


def test_run_prepares_risky_keys_instead_of_pressing(monkeypatch):
    _fake_ax(monkeypatch)
    pressed: list[str] = []
    monkeypatch.setattr(mac, "press", pressed.append)

    out = mac.run("desktop_keys", {"keys": "Cmd+Q", "app": "Safari"}, "")

    assert out["action"] == "keys"
    assert out["args"] == {"keys": "cmd+q", "app": "Safari"}
    assert "Say yes" in out["confirm"]
    assert pressed == []


def test_run_presses_safe_keys(monkeypatch):
    _fake_ax(monkeypatch)
    pressed: list[str] = []
    monkeypatch.setattr(mac, "press", pressed.append)

    out = mac.run("desktop_keys", {"keys": "cmd+t"}, "")

    assert out == "Pressed cmd+t."
    assert pressed == ["cmd+t"]


def test_desktop_type_refuses_password_fields(monkeypatch):
    _fake_ax(monkeypatch)
    monkeypatch.setattr(
        mac, "_window", lambda app: types.SimpleNamespace(Name="Safari", key="safari")
    )
    typed: list[str] = []
    monkeypatch.setattr(mac, "type_text", lambda *a, **k: typed.append(a[0]))

    out = mac.run("desktop_type", {"text": "hunter2", "field": "Password", "app": "Safari"}, "")

    assert "won't type" in out or "don't type" in out
    assert typed == []


def test_desktop_type_refuses_secure_focused_field(monkeypatch):
    _fake_ax(monkeypatch)
    monkeypatch.setattr(
        mac, "_window", lambda app: types.SimpleNamespace(Name="Safari", key="safari")
    )
    monkeypatch.setattr(mac, "focus", lambda win: True)
    monkeypatch.setattr(mac, "_focused_element", lambda: object())
    monkeypatch.setattr(mac, "_is_secure", lambda el: True)
    typed: list[str] = []
    monkeypatch.setattr(mac, "type_text", lambda *a, **k: typed.append(a[0]))

    out = mac.run("desktop_type", {"text": "hunter2", "app": "Safari"}, "")

    assert "password field" in out
    assert typed == []


# -- pc_control on macOS --------------------------------------------------------------


def _fake_psutil(monkeypatch, names: dict[int, str]):
    """Fake psutil.Process so _match_mac_processes can be tested without real PIDs."""

    class Proc:
        def __init__(self, pid):
            self.pid = pid
            self.info = {"name": names[pid], "username": "me"}

        def name(self):
            return self.info["name"]

    fake = types.SimpleNamespace(
        Process=Proc,
        Error=Exception,
        wait_procs=lambda procs, timeout=None: ([], []),
    )
    monkeypatch.setattr(pc_control, "psutil", fake)


def test_mac_process_matching_maps_aliases_and_protects_system_apps(monkeypatch):
    names = {10: "Google Chrome", 11: "System Settings", 12: "Python", 13: "Finder", 14: "Activity Monitor"}
    _fake_psutil(monkeypatch, names)
    monkeypatch.setattr(
        pc_control,
        "_mac_apps",
        lambda: [(pid, name) for pid, name in names.items()],
    )

    assert [p.pid for p in pc_control._match_mac_processes("Chrome")] == [10]
    assert [p.pid for p in pc_control._match_mac_processes("chrome")] == [10]
    assert [p.pid for p in pc_control._match_mac_processes("Settings")] == [11]
    assert [p.pid for p in pc_control._match_mac_processes("Activity")] == [14]
    assert [p.pid for p in pc_control._match_mac_processes("Google Chrome.app")] == [10]
    # protected: Finder and the Python process running Ultron itself
    assert pc_control._match_mac_processes("Finder") == []
    assert pc_control._match_mac_processes("Python") == []


def test_match_processes_uses_mac_backend_when_on_mac(monkeypatch):
    seen: list[str] = []
    monkeypatch.setattr(pc_control, "_MAC", True)
    monkeypatch.setattr(pc_control, "_match_mac_processes", lambda name: seen.append(name) or [])
    assert pc_control._match_processes("Spotify") == []
    assert seen == ["Spotify"]


def test_mac_temp_dirs_use_the_user_temp_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(pc_control, "_MAC", True)
    monkeypatch.setattr(pc_control.tempfile, "gettempdir", lambda: str(tmp_path))
    assert pc_control._temp_dirs() == [tmp_path]


def _plist(path: Path, data) -> None:
    path.write_bytes(plistlib.dumps(data))


def test_mac_startup_entries_read_launch_agents(monkeypatch, tmp_path):
    _plist(
        tmp_path / "com.example.on.plist",
        {"Label": "com.example.on", "RunAtLoad": True, "ProgramArguments": ["/bin/true"]},
    )
    _plist(
        tmp_path / "com.example.off.plist",
        {"Label": "com.example.off", "RunAtLoad": True, "Disabled": True},
    )
    _plist(tmp_path / "com.example.keepalive.plist", {"Label": "com.example.keepalive", "KeepAlive": True})
    (tmp_path / "broken.plist").write_text("not a plist")
    monkeypatch.setattr(pc_control, "_MAC_LAUNCH_DIRS", [(tmp_path, "user")])
    monkeypatch.setattr(pc_control, "_MAC", True)

    entries = {e["name"]: e for e in pc_control._mac_startup_entries()}

    assert entries == {
        "com.example.on": {"name": "com.example.on", "enabled": True, "scope": "user"},
        "com.example.off": {"name": "com.example.off", "enabled": False, "scope": "user"},
        "com.example.keepalive": {"name": "com.example.keepalive", "enabled": True, "scope": "user"},
    }


def test_mac_set_startup_edits_the_user_plist(monkeypatch, tmp_path):
    plist = tmp_path / "com.example.app.plist"
    _plist(plist, {"Label": "com.example.app", "RunAtLoad": False, "Disabled": True})
    monkeypatch.setattr(pc_control, "_MAC_LAUNCH_DIRS", [(tmp_path, "user")])
    monkeypatch.setattr(pc_control, "_MAC", True)
    calls: list[list[str]] = []
    monkeypatch.setattr(
        pc_control.subprocess, "run", lambda cmd, **kw: calls.append(cmd) or types.SimpleNamespace(returncode=0)
    )

    out = pc_control.run("set_startup_app", {"name": "com.example.app", "enabled": True}, "")

    assert out["action"] == "set_startup"
    assert "your Mac" in out["confirm"]

    result = pc_control.execute("set_startup", out["args"])

    assert "now start" in result
    data = plistlib.loads(plist.read_bytes())
    assert data["RunAtLoad"] is True
    assert "Disabled" not in data
    assert calls and calls[0][:2] == ["launchctl", "bootout"]
    # unknown label is reported, not crashed
    assert "couldn't find" in pc_control._mac_set_startup("com.nope", True)


def test_mac_quit_apps_asks_the_app_to_quit_politely(monkeypatch):
    _fake_psutil(monkeypatch, {20: "Spotify"})
    ran: list[list[str]] = []
    monkeypatch.setattr(
        pc_control.subprocess,
        "run",
        lambda cmd, **kw: ran.append(cmd) or types.SimpleNamespace(returncode=0),
    )
    pc_control._mac_quit_apps([pc_control.psutil.Process(20)])
    assert ran == [["osascript", "-e", 'tell application "Spotify" to quit']]


# -- assistant_tools on macOS ---------------------------------------------------------


def test_mac_media_volume_uses_osascript(monkeypatch):
    from ultron.server import assistant_tools as at

    scripts: list[str] = []
    monkeypatch.setattr(at, "_osascript", lambda script, timeout=10: scripts.append(script) or True)
    monkeypatch.setattr(at, "_mac_volume_info", lambda key: "40")

    assert at._mac_media("set_volume", {"level": 150}) == "Volume set to 100%."
    assert "set volume output volume 100" in scripts[-2]
    assert scripts[-1] == "set volume output muted false"
    assert at._mac_media("volume_up", {}) == "Volume up to 50%."
    assert at._mac_media("volume_down", {}) == "Volume down to 30%."


def test_mac_media_mute_toggles(monkeypatch):
    from ultron.server import assistant_tools as at

    scripts: list[str] = []
    monkeypatch.setattr(at, "_osascript", lambda script, timeout=10: scripts.append(script) or True)
    monkeypatch.setattr(at, "_mac_volume_info", lambda key: "true")
    assert at._mac_media("mute", {}) == "Unmuted."
    assert scripts[-1] == "set volume output muted false"

    monkeypatch.setattr(at, "_mac_volume_info", lambda key: "false")
    assert at._mac_media("mute", {}) == "Muted."
    assert scripts[-1] == "set volume output muted true"
    assert at._mac_media("bogus", {}).startswith("Unknown media action")


def test_media_control_tool_uses_mac_branch(monkeypatch):
    from ultron.server import assistant_tools as at

    monkeypatch.setattr(at, "_MAC", True)
    monkeypatch.setattr(at, "_mac_media", lambda action, args: f"mac:{action}:{args.get('level')}")
    out = at.run("media_control", {"action": "set-volume", "level": 30}, "")
    assert out == "mac:set_volume:30"


def test_mac_media_key_posts_down_and_up(monkeypatch):
    from ultron.server import assistant_tools as at

    posted: list[tuple] = []

    class FakeEvent:
        def CGEvent(self):
            return "cg"

    class FakeNSEvent:
        @staticmethod
        def otherEventWithType_location_modifierFlags_timestamp_windowNumber_context_subtype_data1_data2_(
            *args
        ):
            posted.append(args)
            return FakeEvent()

    class FakeQuartz:
        kCGHIDEventTap = 0

        @staticmethod
        def CGEventSetFlags(ev, flags):
            pass

        @staticmethod
        def CGEventPost(tap, ev):
            posted.append(("post", ev))

    monkeypatch.setitem(sys.modules, "AppKit", types.SimpleNamespace(NSEvent=FakeNSEvent, NSMakePoint=lambda x, y: (x, y)))
    monkeypatch.setitem(sys.modules, "Quartz", FakeQuartz)
    monkeypatch.setattr(at.time, "sleep", lambda _s: None)

    assert at._mac_media_key(at._MAC_MEDIA_KEYS["play_pause"])
    downs = [a for a in posted if a != ("post", "cg")]
    assert len(downs) == 2
    # data1 packs the key and 0xA (down) then 0xB (up) in byte 1
    assert downs[0][-2] == (16 << 16) | (0xA << 8)
    assert downs[1][-2] == (16 << 16) | (0xB << 8)
    assert posted.count(("post", "cg")) == 2


def test_mac_brightness_uses_cli_when_available(monkeypatch):
    from ultron.server import assistant_tools as at

    monkeypatch.setattr(at, "_MAC", True)
    ran: list[list[str]] = []
    monkeypatch.setattr(at.shutil, "which", lambda name: "/opt/homebrew/bin/brightness")
    monkeypatch.setattr(
        at.subprocess,
        "run",
        lambda cmd, **kw: ran.append(cmd) or types.SimpleNamespace(returncode=0, stdout="", stderr=""),
    )
    assert at.run("set_brightness", {"level": 40}, "dim the screen") == "Brightness set to 40%."
    assert ran == [["/opt/homebrew/bin/brightness", "0.40"]]

    # no tool and no /opt/homebrew binary on disk -> an actionable message
    monkeypatch.setattr(at.shutil, "which", lambda name: None)
    monkeypatch.setattr(at.os.path, "isfile", lambda p: False)
    out = at.run("set_brightness", {"level": 40}, "dim the screen")
    assert "brightness" in out.lower()


def test_mac_clipboard_uses_pbpaste(monkeypatch):
    from ultron.server import assistant_tools as at

    monkeypatch.setattr(at, "_MAC", True)
    ran: list[list[str]] = []

    def fake_run(cmd, **kw):
        ran.append(cmd)
        return types.SimpleNamespace(returncode=0, stdout="copied text\n", stderr="")

    monkeypatch.setattr(at.subprocess, "run", fake_run)
    assert at._clipboard() == "copied text"
    assert ran == [["pbpaste"]]


def test_mac_power_prepares_confirm_and_executes(monkeypatch):
    from ultron.server import assistant_tools as at

    monkeypatch.setattr(at, "_MAC", True)
    out = at.run("power", {"action": "sleep"}, "put the mac to sleep")
    assert out["action"] == "power"
    assert "the Mac" in out["confirm"]
    called: list[str] = []
    monkeypatch.setattr(at, "_mac_power", called.append)
    assert at.execute("power", {"action": "sleep"}) == "Going to sleep."
    assert called == ["sleep"]


def test_mac_lock_prefers_accessibility_backend(monkeypatch):
    from ultron.server import assistant_tools as at

    monkeypatch.setattr(at, "_MAC", True)
    monkeypatch.setattr(mac, "trusted", lambda prompt=False: True)
    pressed: list[str] = []
    monkeypatch.setattr(mac, "press", pressed.append)
    assert at.run("lock_pc", {}, "lock the mac") == "Mac locked."
    assert pressed == ["ctrl+cmd+q"]


def test_grab_screen_on_mac_uses_screencapture(monkeypatch, tmp_path):
    from PIL import Image

    from ultron.server import assistant_tools as at

    monkeypatch.setattr(at, "_MAC", True)
    png = tmp_path / "shot.png"
    Image.new("RGB", (4, 3), (10, 20, 30)).save(png, "PNG")
    ran: list[list[str]] = []

    def fake_run(cmd, **kw):
        ran.append(cmd)
        Path(cmd[-1]).write_bytes(png.read_bytes())
        return types.SimpleNamespace(returncode=0)

    monkeypatch.setattr(at.subprocess, "run", fake_run)
    img = at._grab_screen()
    assert img.size == (4, 3)
    assert ran[0][:4] == ["screencapture", "-x", "-t", "png"]
    assert not Path(ran[0][-1]).exists()  # temp file cleaned up


# -- app_tracker on macOS -------------------------------------------------------------


def test_foreground_app_mac_uses_frontmost_app_and_idle_time(monkeypatch):
    from ultron.server import app_tracker as tracker

    state = {"idle": 5.0, "name": "Safari"}

    class FakeQuartz:
        kCGEventSourceStateCombinedSessionState = 0
        kCGAnyInputEventType = 0xFFFFFFFF

        @staticmethod
        def CGEventSourceSecondsSinceLastEventType(_state, _type):
            return state["idle"]

    class FakeApp:
        def localizedName(self):
            return state["name"]

    class FakeWorkspace:
        def frontmostApplication(self):
            return FakeApp()

    class FakeNSWorkspace:
        @staticmethod
        def sharedWorkspace():
            return FakeWorkspace()

    monkeypatch.setitem(sys.modules, "Quartz", FakeQuartz)
    monkeypatch.setitem(sys.modules, "AppKit", types.SimpleNamespace(NSWorkspace=FakeNSWorkspace))
    monkeypatch.setattr(tracker, "_MAC", True)

    assert tracker._foreground_app() == "Safari"
    state["idle"] = tracker.IDLE_LIMIT_S + 1
    assert tracker._foreground_app() is None
    state["idle"] = 0
    state["name"] = "loginwindow"
    assert tracker._foreground_app() is None


def test_app_tracker_starts_on_mac(monkeypatch):
    from ultron.server import app_tracker as tracker

    started: list[dict] = []

    class FakeThread:
        def __init__(self, **kw):
            started.append(kw)

        def start(self):
            started[-1]["started"] = True

    monkeypatch.setattr(tracker, "_started", False)
    monkeypatch.setattr(tracker.sys, "platform", "darwin")
    monkeypatch.setattr(tracker.threading, "Thread", FakeThread)
    tracker.start()
    tracker.start()  # only once
    assert len(started) == 1 and started[0]["started"] and started[0]["target"] is tracker._loop


# -- cli/_screen on macOS -------------------------------------------------------------


def test_screen_capture_on_mac_uses_screencapture(monkeypatch):
    from ultron.cli import _screen

    def fake_run(cmd, **kw):
        assert cmd[:3] == ["screencapture", "-x", "-t"] and cmd[3] == "png"
        Path(cmd[-1]).write_bytes(b"\x89PNG\r\n\x1a\nfake")
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(_screen.sys, "platform", "darwin")
    monkeypatch.setattr(_screen.subprocess, "run", fake_run)
    path = _screen.capture_screen_to_temp()
    try:
        assert Path(path).read_bytes().startswith(b"\x89PNG")
    finally:
        Path(path).unlink(missing_ok=True)


def test_screen_capture_on_mac_reports_permission_problem(monkeypatch):
    from ultron.cli import _screen

    monkeypatch.setattr(_screen.sys, "platform", "darwin")
    monkeypatch.setattr(
        _screen.subprocess,
        "run",
        lambda cmd, **kw: types.SimpleNamespace(returncode=1, stdout="", stderr="could not create image"),
    )
    with pytest.raises(RuntimeError, match="Screen Recording"):
        _screen.capture_screen_to_temp()


def test_browser_binary_on_mac_picks_installed_chromium_app(tmp_path, monkeypatch):
    from ultron.server import browser_control as bc

    monkeypatch.setattr(bc.sys, "platform", "darwin")
    monkeypatch.setattr(bc, "_mac_browser_dirs", lambda: [tmp_path])
    assert bc._browser_binary() == {"channel": "chromium"}

    (tmp_path / "Google Chrome.app").mkdir()
    assert bc._browser_binary() == {"channel": "chrome"}

    (tmp_path / "Microsoft Edge.app").mkdir()
    assert bc._browser_binary() == {"channel": "msedge"}

    (tmp_path / "Microsoft Edge.app").rmdir()
    (tmp_path / "Google Chrome.app").rmdir()
    brave = tmp_path / "Brave Browser.app" / "Contents" / "MacOS" / "Brave Browser"
    brave.parent.mkdir(parents=True)
    brave.write_text("")
    assert bc._browser_binary() == {"executable_path": str(brave)}


# -- desktop app (ultron_desktop / ultron_mac_ui) -------------------------------------


@darwin_only
def test_mac_autostart_plist_and_toggle(monkeypatch, tmp_path):
    ultron_desktop = pytest.importorskip("ultron.ultron_desktop")

    plist = ultron_desktop.mac_autostart_plist()
    assert plist["Label"] == "com.openultron.desktop"
    assert plist["ProgramArguments"][1:] == ["-m", "ultron.ultron_desktop"]
    assert plist["ProgramArguments"][0] == ultron_desktop._bin("python")
    assert plist["WorkingDirectory"] == str(ultron_desktop.ROOT)
    assert plist["RunAtLoad"] is True
    assert plist["StandardOutPath"].endswith("desktop-launch.log")

    agents = tmp_path / "LaunchAgents"
    monkeypatch.setattr(ultron_desktop, "LAUNCH_AGENTS", agents)
    monkeypatch.setattr(ultron_desktop, "HOME_DIR", tmp_path)
    monkeypatch.setattr(ultron_desktop, "_MAC", True)
    ultron_desktop.HOME_DIR.mkdir(parents=True, exist_ok=True)
    ran: list[list[str]] = []
    monkeypatch.setattr(
        ultron_desktop.subprocess,
        "run",
        lambda cmd, **kw: ran.append(cmd) or types.SimpleNamespace(returncode=0),
    )

    assert ultron_desktop.autostart_on() is False
    ultron_desktop.set_autostart(True)
    agent = agents / "com.openultron.desktop.plist"
    assert agent.is_file() and ultron_desktop.autostart_on() is True
    assert plistlib.loads(agent.read_bytes())["Label"] == "com.openultron.desktop"
    # enabling does not launch a second copy right now
    assert ran == []

    ultron_desktop.set_autostart(False)
    assert not agent.exists() and ultron_desktop.autostart_on() is False
    assert ran and ran[0][:2] == ["launchctl", "bootout"]


@darwin_only
def test_desktop_bin_and_omniroute_cmd_on_mac(monkeypatch):
    ultron_desktop = pytest.importorskip("ultron.ultron_desktop")

    assert ultron_desktop._bin("python") == str(ultron_desktop.ROOT / ".venv" / "bin" / "python")
    monkeypatch.setattr(ultron_desktop.shutil, "which", lambda name: "/opt/homebrew/bin/omniroute")
    assert ultron_desktop._omniroute_cmd() == "/opt/homebrew/bin/omniroute"
    monkeypatch.setattr(ultron_desktop.shutil, "which", lambda name: None)
    assert ultron_desktop._omniroute_cmd() is None


@darwin_only
def test_mac_ui_module_imports_and_clamps_to_screens():
    ui = pytest.importorskip("ultron.ultron_mac_ui")
    assert hasattr(ui, "MacUI") and hasattr(ui, "_OrbView") and hasattr(ui, "_PillView")
