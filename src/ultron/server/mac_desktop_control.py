"""Ultron desktop control (macOS): real mouse clicks and key presses in any Mac app.

Same idea as the Windows backend (``desktop_control.py``): Ultron reads the
controls of a window through the OS accessibility tree — on a Mac that is the
Accessibility API (AXUIElement), the tree VoiceOver uses: every button's name,
role and on-screen rectangle — then moves the real pointer there and clicks,
like a person would. It works in native apps and in a browser's web content.

Safety (OWASP LLM06) is shared with Windows (``desktop_common``): clicking
anything that sounds destructive or outbound (delete, send, buy, install, ...)
and risky key combos (Cmd+Q, Cmd+W, Shift+Delete, ...) are only *prepared*
(``{"confirm": ...}``) and run after the user's "yes". Secure password fields
(``AXSecureTextField``) are never typed into.

macOS asks for permission once: System Settings > Privacy & Security >
Accessibility must include the app that runs Ultron (Terminal, iTerm, or the
Python in .venv); Screen Recording is needed for ``desktop_point``, which
photographs the window.
"""

from __future__ import annotations

import functools
import math
import os
import re
import subprocess
import tempfile
import time
from typing import Any, NamedTuple

import psutil

# TOOLS and NAMES are re-exported: ultron_brain collects every backend's
# TOOLS/NAMES (the same interface as desktop_control.py).
from ultron.server.desktop_common import (
    _KEY_ALIASES,
    _OUTBOUND,
    _RISKY,
    _RISKY_KEYS,
    _SEARCH_BOX,
    _TEXT_BOXES,
    NAMES,  # noqa: F401 - re-exported for ultron_brain
    TOOLS,  # noqa: F401 - re-exported for ultron_brain
    risky_combo,
)

try:  # only present on macOS
    import AppKit
    import ApplicationServices as AS
    import Quartz
except Exception:  # pragma: no cover - non-macOS hosts, tests
    AppKit = None  # type: ignore[assignment]
    AS = None  # type: ignore[assignment]
    Quartz = None  # type: ignore[assignment]


# -- key names / safety ---------------------------------------------------------------

# Spelling variants the model or the user may write, mapped to our canonical names.
_MAC_KEY_ALIASES = {
    **_KEY_ALIASES,
    "command": "cmd",
    "meta": "cmd",
    "super": "cmd",
    "win": "cmd",
    "option": "alt",
    "opt": "alt",
    "return": "enter",
    "escape": "esc",
    "⌘": "cmd",
    "⌥": "alt",
    "⇧": "shift",
    "⌃": "ctrl",
}
_MAC_MODIFIERS = ("ctrl", "shift", "alt", "cmd")
# Cmd+Q quits, Cmd+W closes a tab/window, Cmd+Option+Esc opens Force Quit, and
# Delete/Shift+Delete/Forward Delete can destroy things — all need a yes first.
# Canonical spelling: modifiers in _MAC_MODIFIERS order (ctrl, shift, alt, cmd).
_MAC_RISKY_KEYS = _RISKY_KEYS | {
    "cmd+q",
    "cmd+w",
    "shift+cmd+w",
    "cmd+delete",
    "cmd+backspace",
    "alt+cmd+esc",
    "ctrl+cmd+q",
    "ctrl+cmd+f",
    "shift+cmd+delete",
}
_MAC_SUBMIT_KEYS = {"enter", "ctrl+enter", "cmd+enter"}


def _tokens(combo: str) -> list[str]:
    """'Cmd + Shift + T' -> ['cmd', 'shift', 't'] (aliases mapped, empties dropped)."""
    out = []
    for raw in str(combo).lower().replace(" ", "").split("+"):
        k = raw.strip()
        if k:
            out.append(_MAC_KEY_ALIASES.get(k, k))
    return out


def _canon(combo: str) -> str:
    """Canonical spelling: modifiers first in a fixed order, then the key(s)."""
    keys = _tokens(combo)
    mods = sorted((k for k in keys if k in _MAC_MODIFIERS), key=_MAC_MODIFIERS.index)
    rest = [k for k in keys if k not in _MAC_MODIFIERS]
    return "+".join(mods + rest)


def _risky_combo(combo: str) -> bool:
    """Is this a key combo that needs the user's yes? (Policy in desktop_common.)"""
    return risky_combo(combo, _MAC_RISKY_KEYS, _MAC_KEY_ALIASES, _MAC_MODIFIERS)


# macOS virtual key codes (Carbon kVK_*): letters are scattered, not alphabetical.
_KEYCODES: dict[str, int] = {
    "a": 0x00, "s": 0x01, "d": 0x02, "f": 0x03, "h": 0x04, "g": 0x05, "z": 0x06,
    "x": 0x07, "c": 0x08, "v": 0x09, "b": 0x0B, "q": 0x0C, "w": 0x0D, "e": 0x0E,
    "r": 0x0F, "y": 0x10, "t": 0x11, "1": 0x12, "2": 0x13, "3": 0x14, "4": 0x15,
    "6": 0x16, "5": 0x17, "=": 0x18, "equal": 0x18, "9": 0x19, "7": 0x1A, "-": 0x1B,
    "minus": 0x1B, "8": 0x1C, "0": 0x1D, "]": 0x1E, "o": 0x1F, "u": 0x20, "[": 0x21,
    "i": 0x22, "p": 0x23, "l": 0x25, "j": 0x26, "'": 0x27, "k": 0x28, ";": 0x29,
    "\\": 0x2A, ",": 0x2B, "/": 0x2C, "n": 0x2D, "m": 0x2E, ".": 0x2F,
    "tab": 0x30, "space": 0x31, "`": 0x32, "backspace": 0x33, "delete": 0x33,
    "esc": 0x35, "capslock": 0x39, "f17": 0x40, "f18": 0x4F, "f19": 0x50,
    "f20": 0x5A, "f5": 0x60, "f6": 0x61, "f7": 0x62, "f3": 0x63, "f8": 0x64,
    "f9": 0x65, "f11": 0x67, "f13": 0x69, "f16": 0x6A, "f14": 0x6B, "f10": 0x6D,
    "f12": 0x6F, "f15": 0x71, "help": 0x72, "home": 0x73, "pageup": 0x74,
    "forwarddelete": 0x75, "f4": 0x76, "end": 0x77, "f2": 0x78, "pagedown": 0x79,
    "f1": 0x7A, "left": 0x7B, "right": 0x7C, "down": 0x7D, "up": 0x7E,
    "enter": 0x24, "printscreen": 0x69,
}
_MOD_KEYCODES = {"ctrl": 0x3B, "shift": 0x38, "alt": 0x3A, "cmd": 0x37}
_MOD_FLAGS = {
    "ctrl": "kCGEventFlagMaskControl",
    "shift": "kCGEventFlagMaskShift",
    "alt": "kCGEventFlagMaskAlternate",
    "cmd": "kCGEventFlagMaskCommand",
}


def _keycode(key: str) -> int:
    k = _MAC_KEY_ALIASES.get(key, key)
    if k in _KEYCODES:
        return _KEYCODES[k]
    if len(k) == 1 and k.isalnum():
        return _KEYCODES[k.lower()]
    raise ValueError(f"Unknown key: {key}")


def _flags(mods: list[str]) -> int:
    flags = 0
    for m in mods:
        flags |= getattr(Quartz, _MOD_FLAGS[m])
    return int(flags)


# -- permissions ------------------------------------------------------------------------


def trusted(prompt: bool = False) -> bool:
    """Has the user granted Accessibility permission to the process running Ultron?"""
    if AS is None:
        return False
    try:
        if prompt:
            return bool(
                AS.AXIsProcessTrustedWithOptions({"AXTrustedCheckOptionPrompt": True})
            )
        return bool(AS.AXIsProcessTrusted())
    except Exception:  # noqa: BLE001
        return False


_NO_AX = (
    "I need Accessibility permission to do that on this Mac. Open System Settings > "
    "Privacy & Security > Accessibility, switch on the app that runs Ultron "
    "(Terminal, or Python), then ask me again."
)
_NO_SCREEN = (
    "I need Screen Recording permission to look at the window on this Mac. Open System "
    "Settings > Privacy & Security > Screen Recording, switch on the app that runs "
    "Ultron (Terminal, or Python), then ask me again."
)


# -- real input (Quartz events) ----------------------------------------------------------


def _cursor_pos() -> tuple[int, int]:
    loc = Quartz.CGEventGetLocation(Quartz.CGEventCreate(None))
    return int(loc.x), int(loc.y)


def _post(ev: Any) -> None:
    Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)


def press(combo: str) -> None:
    """Press e.g. 'f12', 'cmd+shift+t', 'ctrl+c' with real key events."""
    keys = _tokens(combo)
    mods = [k for k in keys if k in _MAC_MODIFIERS]
    rest = [k for k in keys if k not in _MAC_MODIFIERS]
    flags = _flags(mods)
    if not rest:  # a lone modifier: tap it
        rest = mods or [""]
        mods = []
        flags = 0
    codes = [_keycode(k) for k in rest]

    def event(code: int, down: bool) -> None:
        _post(Quartz.CGEventCreateKeyboardEvent(None, code, down))

    for m in mods:  # hold the modifiers down so apps see them too
        event(_MOD_KEYCODES[m], True)
    for code in codes:
        down = Quartz.CGEventCreateKeyboardEvent(None, code, True)
        Quartz.CGEventSetFlags(down, flags)
        _post(down)
        up = Quartz.CGEventCreateKeyboardEvent(None, code, False)
        Quartz.CGEventSetFlags(up, flags)
        _post(up)
        time.sleep(0.01)
    for m in reversed(mods):
        event(_MOD_KEYCODES[m], False)


def _utf16_units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def type_text(text: str, newline: str = "enter") -> None:
    """Type any Unicode text with real key events (no clipboard involved).
    *newline* is the key a line break becomes: shift+enter where Enter would send."""
    for ch in text:
        if GLIDE:  # Pilot's status shows the text as it goes in
            CURSOR.update(state="typing", typed=CURSOR["typed"] + ch)
        if ch == "\n":
            press(newline)
            continue
        for down in (True, False):
            ev = Quartz.CGEventCreateKeyboardEvent(None, 0, down)
            Quartz.CGEventKeyboardSetUnicodeString(ev, _utf16_units(ch), ch)
            _post(ev)
        time.sleep(0.006)


GLIDE = (
    False  # Pilot mode: the pointer flies to its target so the user sees where it acts
)

# Pilot's floating cursor state: where it is and what it shows (same shape as the
# Windows backend so pilot_mode and the events endpoint read it unchanged).
CURSOR: dict[str, Any] = {
    "x": 0.0,
    "y": 0.0,
    "state": "idle",
    "verb": "",
    "label": "",
    "step": 0,
    "typed": "",
    "target": None,
    "target_t": 0.0,
    "click_t": 0.0,
    "hidden": False,
    "linger": 0.0,
}

CLICKABLE = {
    "Button",
    "Link",
    "MenuItem",
    "RadioButton",
    "CheckBox",
    "PopUpButton",
    "MenuButton",
    "Disclosure",
    "Slider",
    "Incrementor",
    "ColorWell",
    "TextField",
    "TextArea",
    "ComboBox",
}
_POINT = (
    "Small numbered red tags mark the clickable things in this screenshot of a window. "
    'Which tag number is on: "{t}"? Reply with only the number, or NONE if it isn\'t there.'
)


def aim(el: Any) -> None:
    """Pilot: lock the cursor's brackets onto a control before acting on it."""
    if GLIDE and el.w and el.h:
        CURSOR.update(
            target=(
                el.x - el.w / 2,
                el.y - el.h / 2,
                el.x + el.w / 2,
                el.y + el.h / 2,
            ),
            target_t=time.time(),
        )


def _glide(x: int, y: int) -> None:
    """Fly the pointer to (x, y) on a short arc: 250-450 ms."""
    from ultron.cursor_render import flight

    p0 = _cursor_pos()
    ms = 250 + min(200, math.dist(p0, (x, y)) / 5)
    CURSOR["state"] = "flying"
    steps = 30
    for i in range(1, steps + 1):
        px, py = flight(p0, (x, y), i / steps)
        CURSOR.update(x=px, y=py)
        ev = Quartz.CGEventCreateMouseEvent(
            None, Quartz.kCGEventMouseMoved, (px, py), Quartz.kCGMouseButtonLeft
        )
        _post(ev)
        time.sleep(ms / 1000 / steps)


def click_at(x: int, y: int, *, double: bool = False, right: bool = False) -> None:
    """Move the real mouse to screen point (x, y) and click."""
    if GLIDE:
        _glide(int(x), int(y))
        CURSOR.update(x=x, y=y, state="click", click_t=time.time())
    move = Quartz.CGEventCreateMouseEvent(
        None, Quartz.kCGEventMouseMoved, (x, y), Quartz.kCGMouseButtonLeft
    )
    _post(move)
    time.sleep(0.05)
    button = Quartz.kCGMouseButtonRight if right else Quartz.kCGMouseButtonLeft
    down_t = Quartz.kCGEventRightMouseDown if right else Quartz.kCGEventLeftMouseDown
    up_t = Quartz.kCGEventRightMouseUp if right else Quartz.kCGEventLeftMouseUp
    for i in range(2 if double else 1):
        for kind in (down_t, up_t):
            ev = Quartz.CGEventCreateMouseEvent(None, kind, (x, y), button)
            Quartz.CGEventSetIntegerValueField(
                ev, Quartz.kCGMouseEventClickState, i + 1
            )
            _post(ev)
        time.sleep(0.06)


# -- Accessibility (AX) primitives --------------------------------------------------------


def _ax_attr(el: Any, attr: str) -> Any:
    """One AX attribute, or None if the app doesn't expose it (or timed out)."""
    if el is None or AS is None:
        return None
    try:
        err, val = AS.AXUIElementCopyAttributeValue(el, attr, None)
    except Exception:  # noqa: BLE001 - a closing window raises
        return None
    return val if err == 0 else None


def _ax_value(value: Any, kind: int) -> Any:
    if value is None:
        return None
    try:
        res = AS.AXValueGetValue(value, kind, None)
    except Exception:  # noqa: BLE001
        return None
    if isinstance(res, tuple) and len(res) == 2:
        return res[1] if res[0] else None
    return res


def _ax_frame(el: Any) -> tuple[float, float, float, float] | None:
    """(x, y, w, h) in screen points, top-left origin; None if it has no frame."""
    pos = _ax_value(_ax_attr(el, "AXPosition"), AS.kAXValueCGPointType)
    size = _ax_value(_ax_attr(el, "AXSize"), AS.kAXValueCGSizeType)
    if pos is None or size is None:
        return None
    return float(pos.x), float(pos.y), float(size.width), float(size.height)


def _app_by_pid(pid: int) -> Any:
    app = AS.AXUIElementCreateApplication(pid)
    try:
        AS.AXUIElementSetMessagingTimeout(app, 1.5)
    except Exception:  # noqa: BLE001
        pass
    return app


@functools.lru_cache(maxsize=64)
def _automated(pid: int) -> bool:
    """A browser Ultron drives itself (Playwright starts it with a debugging pipe)."""
    try:
        return "--remote-debugging-pipe" in " ".join(psutil.Process(pid).cmdline())
    except psutil.Error:
        return False


def _gui_apps() -> list[tuple[int, str]]:
    """Running regular (Dock) apps, frontmost first, excluding us."""
    ws = AppKit.NSWorkspace.sharedWorkspace()
    me = os.getpid()
    out: list[tuple[int, str]] = []
    for a in ws.runningApplications():
        try:
            if a.activationPolicy() != 0 or a.isTerminated():  # Regular only
                continue
            pid = int(a.processIdentifier())
            if pid == me or _automated(pid):
                continue
            out.append((pid, str(a.localizedName() or "")))
        except Exception:  # noqa: BLE001 - app quit mid-loop
            continue
    return out


def _app_name(pid: int) -> str:
    for p, name in _gui_apps():
        if p == pid:
            return name
    running = AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
    return str(running.localizedName() or "") if running is not None else ""


class _Win(NamedTuple):
    """A top-level window of another app. Looks enough like a window handle for
    the shared callers (pc_control) and carries its own frame for Pilot."""

    pid: int
    app: str  # app name, e.g. "Google Chrome"
    title: str
    index: int  # position in the app's AXWindows list
    x: float
    y: float
    w: float
    h: float
    focused: bool = False

    @property
    def key(self) -> str:
        return f"{self.pid}:{self.index}"

    @property
    def NativeWindowHandle(self) -> str:  # Windows-style alias used by shared code
        return self.key

    @property
    def Name(self) -> str:
        return self.title or self.app

    @property
    def ClassName(self) -> str:
        return self.app

    @property
    def is_browser(self) -> bool:
        low = self.app.lower()
        return any(
            b in low
            for b in (
                "safari",
                "chrome",
                "firefox",
                "brave",
                "edge",
                "arc",
                "opera",
                "vivaldi",
                "orion",
                "chromium",
            )
        )


def _windows_of_pid(
    pid: int, app_name: str, skip_hud: bool = False
) -> list[_Win]:
    app = _app_by_pid(pid)
    wins = _ax_attr(app, "AXWindows") or []
    focused = _ax_attr(app, "AXFocusedWindow")
    out: list[_Win] = []
    for i, w in enumerate(wins):
        f = _ax_frame(w)
        if f is None or f[2] < 60 or f[3] < 40:  # tooltips, tiny panels
            continue
        title = str(_ax_attr(w, "AXTitle") or "")
        if skip_hud and title == "Ultron":  # Ultron's own HUD window
            continue
        try:
            is_focus = bool(focused is not None and w == focused)
        except Exception:  # noqa: BLE001
            is_focus = False
        out.append(_Win(pid, app_name, title, i, *f, is_focus))
    return out


# Window names remembered per app name: cheap re-use, like the Windows backend.
_WINS: dict[str, _Win] = {}


def _app_rank(app_l: str, want: str, alias: str) -> int:
    for a in {want, alias}:
        if a and (app_l == a or re.search(rf"\b{re.escape(a)}\b", app_l)):
            return 2
    for a in {want, alias}:
        if a and a in app_l:
            return 1
    return 0


def _find_window(want: str, alias: str, min_rank: int = 1) -> _Win | None:
    cached = _WINS.get(want) if min_rank == 1 else None
    if cached is not None:
        # reuse only if that window still exists
        if any(w.key == cached.key for w in _windows_of_pid(cached.pid, cached.app)):
            return cached
    best: list[tuple[int, _Win]] = []
    for pid, name in _gui_apps():
        ar = _app_rank(name.lower(), want, alias)
        if ar == 0:
            continue
        for w in _windows_of_pid(pid, name, skip_hud=True):
            title = w.title.lower()
            ar2 = _app_rank(name.lower(), want, alias)
            rank = (
                4
                if ar2 == 2 and want in title
                else 3
                if title == want
                else 2
                if ar2 == 2
                else 1
                if want in title
                else 0
            )
            if rank >= min_rank and (
                not best
                or rank > best[0][0]
                or (rank == best[0][0] and w.focused)
            ):
                best[:] = [(rank, w)]
    if best:
        if min_rank == 1:
            _WINS[want] = best[0][1]
        return best[0][1]
    return None


def _front_window() -> _Win | None:
    """The window in front, skipping Ultron's own (its HUD, or this process)."""
    fg = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
    if fg is not None:
        pid = int(fg.processIdentifier())
        if pid != os.getpid() and not _automated(pid):
            ws = _windows_of_pid(pid, str(fg.localizedName() or ""), skip_hud=True)
            if ws:
                return next((w for w in ws if w.focused), ws[0])
    # Frontmost is Ultron's own HUD (Chrome opened with --app): walk z-order.
    try:
        infos = Quartz.CGWindowListCopyWindowInfo(
            Quartz.kCGWindowListOptionOnScreenOnly
            | Quartz.kCGWindowListExcludeDesktopElements,
            Quartz.kCGNullWindowID,
        )
    except Exception:  # noqa: BLE001
        infos = []
    skip = {
        "window server",
        "dock",
        "control center",
        "spotlight",
        "notification center",
        "systemuiserver",
        "wallpaper",
        "loginwindow",
        "screencaptureui",
        "textinputmenuagent",
        "opencode",
    }
    for info in infos or []:
        try:
            if int(info.get("kCGWindowLayer", 0)) != 0:
                continue
            b = info.get("kCGWindowBounds") or {}
            if float(b.get("Width", 0)) * float(b.get("Height", 0)) < 40000:
                continue
            pid = int(info.get("kCGWindowOwnerPID", 0))
            owner = str(info.get("kCGWindowOwnerName", ""))
        except Exception:  # noqa: BLE001
            continue
        if pid == os.getpid() or _automated(pid) or owner.lower() in skip:
            continue
        name = _app_name(pid)
        if not name:
            continue
        ws = _windows_of_pid(pid, name, skip_hud=True)
        if ws:
            return next((w for w in ws if w.focused), ws[0])
    return None


_APPS = {
    "chrome": "google chrome",
    "google chrome": "google chrome",
    "safari": "safari",
    "firefox": "firefox",
    "brave": "brave browser",
    "edge": "microsoft edge",
    "microsoft edge": "microsoft edge",
    "calculator": "calculator",
    "notes": "notes",
    "settings": "system settings",
    "system settings": "system settings",
    "vs code": "visual studio code",
    "vscode": "visual studio code",
    "terminal": "terminal",
    "messages": "messages",
    "mail": "mail",
    "music": "music",
    "finder": "finder",
    "whatsapp": "whatsapp",
    "telegram": "telegram",
    "slack": "slack",
    "spotify": "spotify",
    "reminders": "reminders",
    "calendar": "calendar",
    "preview": "preview",
    "textedit": "textedit",
}


def _window(app: str) -> _Win | None:
    """Top-level window for *app* (app or title match), or the active one."""
    want = (app or "").lower().strip()
    if want.endswith(".app"):
        want = want[:-4]
    if not want or want in {"active", "current", "this"}:
        return _front_window()
    return _find_window(want, _APPS.get(want, want))


def app_window(app: str) -> _Win | None:
    """The app's own window if it is already open (never a browser tab that only
    mentions it), so "open Calculator" can reuse it instead of starting another."""
    want = (app or "").lower().strip()
    if want.endswith(".app"):
        want = want[:-4]
    if not want:
        return None
    return _find_window(want, _APPS.get(want, want), min_rank=2)


def focus(win: Any) -> bool:
    """Bring a window to the front reliably (activate the app + AXRaise)."""
    if win is None:
        return False
    if isinstance(win, str):
        try:
            pid, idx = int(win.split(":")[0]), int(win.split(":")[1])
        except (ValueError, IndexError):
            return False
        win = _Win(pid, "", "", idx, 0, 0, 0, 0)
    pid = getattr(win, "pid", None)
    if pid is None:
        return False
    running = AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
    if running is None:
        return False
    try:
        running.activateWithOptions_(1 << 1)  # NSApplicationActivateIgnoringOtherApps
    except Exception:  # noqa: BLE001
        pass
    app = _app_by_pid(pid)
    wins = _ax_attr(app, "AXWindows") or []
    idx = getattr(win, "index", 0)
    if isinstance(wins, (list, tuple)) and 0 <= idx < len(wins):
        AS.AXUIElementPerformAction(wins[idx], "AXRaise")
    time.sleep(0.2)
    fg = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
    return fg is not None and int(fg.processIdentifier()) == pid


def switch_to_tab(site: str) -> bool:
    """Bring forward a browser tab already showing *site* ("github.com" -> a tab named
    "... GitHub"); False if none. Matches the tab's accessibility name, not its URL."""
    name = site.lower().removeprefix("www.").split(".")[0]
    if len(name) < 3:
        return False
    for pid, app in _gui_apps():
        if not any(
            b in app.lower() for b in ("chrome", "safari", "firefox", "brave", "edge", "arc")
        ):
            continue
        for w in _windows_of_pid(pid, app, skip_hud=True):
            for e in _snapshot(w, fresh=True):
                if e.type == "RadioButton" and name in e.name.lower():
                    focus(w)
                    click_at(e.x, e.y)
                    return True
    return False


def _showing(site: str) -> bool:
    """True when a window already shows this site (e.g. a tab named "GitHub - ...")."""
    name = site.lower().removeprefix("www.").split(".")[0]
    if len(name) <= 2:
        return False
    want = name
    _WINS.pop(want, None)
    return _find_window(want, want) is not None


# -- the accessibility tree ----------------------------------------------------------------


class _El(NamedTuple):
    name: str
    type: str
    x: int  # screen point to click (centre of the control)
    y: int
    password: bool
    w: int = 0  # size, for the numbered tag drawn in its corner
    h: int = 0


_AX_TYPE = {
    "AXButton": "Button",
    "AXLink": "Link",
    "AXMenuItem": "MenuItem",
    "AXMenuBarItem": "MenuItem",
    "AXCheckBox": "CheckBox",
    "AXRadioButton": "RadioButton",
    "AXPopUpButton": "PopUpButton",
    "AXMenuButton": "MenuButton",
    "AXDisclosureTriangle": "Disclosure",
    "AXSlider": "Slider",
    "AXIncrementor": "Incrementor",
    "AXColorWell": "ColorWell",
    "AXTextField": "TextField",
    "AXTextArea": "TextArea",
    "AXComboBox": "ComboBox",
    "AXHeading": "Heading",
    "AXStaticText": "Text",
    "AXRow": "Row",
    "AXCell": "Cell",
}
# Roles that are worth clicking and have a name: collected into the list.
_COLLECT = {
    "AXButton",
    "AXLink",
    "AXMenuItem",
    "AXMenuBarItem",
    "AXCheckBox",
    "AXRadioButton",
    "AXPopUpButton",
    "AXMenuButton",
    "AXDisclosureTriangle",
    "AXSlider",
    "AXTextField",
    "AXTextArea",
    "AXComboBox",
    "AXHeading",
}
_VALUE_NAME_ROLES = {"AXStaticText", "AXTextField", "AXTextArea", "AXComboBox", "AXHeading", "AXMenuItem"}
_SKIP_ROLES = {"AXMenuBar", "AXMenu", "AXScrollBar", "AXValueIndicator", "AXSplitter", "AXGrowArea", "AXRuler", "AXBrowser"}

_CACHE: dict[str, tuple[float, list[_El]]] = {}
_TTL_S = 15
_SHOWN: dict[str, list[_El]] = {}


def _name_of(el: Any, role: str, title: Any = None, desc: Any = None, value: Any = None) -> str:
    for v in (title, desc):
        if isinstance(v, str) and v.strip():
            return " ".join(v.split())
    if role in _VALUE_NAME_ROLES and isinstance(value, str) and value.strip():
        return " ".join(value.split())
    return ""


def _screen_bounds() -> tuple[float, float, float, float]:
    """Union of all screens' frames in top-left-origin screen points."""
    try:
        screens = AppKit.NSScreen.screens()
        primary_h = float(AppKit.NSScreen.screens()[0].frame().size.height)
        boxes = []
        for s in screens:
            f = s.frame()
            boxes.append(
                (
                    float(f.origin.x),
                    primary_h - (float(f.origin.y) + float(f.size.height)),
                    float(f.size.width),
                    float(f.size.height),
                )
            )
        left = min(b[0] for b in boxes)
        top = min(b[1] for b in boxes)
        right = max(b[0] + b[2] for b in boxes)
        bottom = max(b[1] + b[3] for b in boxes)
        return left, top, right, bottom
    except Exception:  # noqa: BLE001
        return 0.0, 0.0, 100000.0, 100000.0


def _children_of(el: Any, role: str) -> list[Any]:
    kids = _ax_attr(el, "AXChildren")
    if kids is None and role in ("AXWebArea", "AXScrollArea", "AXList", "AXOutline", "AXTable"):
        kids = _ax_attr(el, "AXContents")
    if kids is None:
        return []
    try:
        return list(kids)
    except TypeError:
        return []


def _walk(win: _Win, unnamed: bool = False) -> tuple[list[_El], list[str], bool]:
    """One depth-first pass over the window's accessibility tree.

    Returns (controls in page order, short texts shown, whether it has web content).
    Only what's on screen inside the window is kept. Untrusted names are returned
    as data to the model, never interpreted here."""
    root_app = _app_by_pid(win.pid)
    ax_wins = _ax_attr(root_app, "AXWindows") or []
    if not isinstance(ax_wins, (list, tuple)) or not (0 <= win.index < len(ax_wins)):
        return [], [], False
    root = ax_wins[win.index]
    box = (win.x, win.y, win.x + win.w, win.y + win.h)
    sl, st, sr, sb = _screen_bounds()
    browser = win.is_browser
    els: list[_El] = []
    web: list[_El] = []
    texts: list[str] = []
    has_web = False
    nodes = 0
    stack: list[tuple[Any, bool, int]] = [(root, False, 0)]
    seen: set[int] = set()
    while stack and len(els) + len(web) < 400 and nodes < 1500:
        el, in_page, depth = stack.pop()
        nodes += 1
        role = str(_ax_attr(el, "AXRole") or "")
        if not role or role in _SKIP_ROLES:
            continue
        if depth > 40:
            continue
        frame = _ax_frame(el)
        on_screen = True
        if frame is not None and frame[2] > 0 and frame[3] > 0:
            x, y, w, h = frame
            cx, cy = x + w / 2, y + h / 2
            in_window = box[0] <= cx <= box[2] and box[1] <= cy <= box[3]
            on_screen = in_window and sl <= cx <= sr and st <= cy <= sb
            if not on_screen and role not in ("AXScrollArea", "AXWebArea", "AXList", "AXOutline", "AXTable", "AXGroup"):
                # wholly outside the window: its subtree is too (long web pages)
                if x + w < box[0] or x > box[2] or y + h < box[1] or y > box[3]:
                    continue
        if role == "AXWebArea":
            has_web = True
            in_page = on_screen or in_page
        title = _ax_attr(el, "AXTitle")
        desc = _ax_attr(el, "AXDescription")
        value = _ax_attr(el, "AXValue")
        subrole = str(_ax_attr(el, "AXSubrole") or "")
        if role == "AXHeading" and not title and not desc and isinstance(value, str):
            pass  # handled by _name_of
        name = _name_of(el, role, title, desc, value)
        heading = role == "AXHeading"
        secure = role == "AXTextField" and subrole == "AXSecureTextField"
        if role == "AXStaticText":
            txt = str(value or title or desc or "").strip()
            if 0 < len(txt) <= 120 and any(c.isalnum() for c in txt) and txt not in texts and len(texts) < 15:
                texts.append(txt)
        if role in _COLLECT and on_screen and frame is not None:
            if heading or name:
                rtype = "Heading" if heading else _AX_TYPE.get(role, role)
                into = web if in_page else els
                ex, ey, ew, eh = frame
                el_ = _El(
                    name,
                    rtype,
                    int(ex + ew / 2),
                    int(ey + eh / 2),
                    secure,
                    int(ew),
                    int(eh),
                )
                if not name or not (into and into[-1].name == name):
                    into.append(el_)
                elif not heading:  # a list item, then its own link: keep the link
                    into[-1] = el_
        kids = _children_of(el, role)
        if kids:
            for k in reversed(kids):
                try:
                    kid = id(k)
                except Exception:  # noqa: BLE001
                    kid = 0
                if kid in seen:
                    continue
                seen.add(kid)
                stack.append((k, in_page, depth + 1))
    out = web + els
    return (out, texts, has_web or browser)


def _snapshot(win: _Win, fresh: bool = False, unnamed: bool = False) -> list[_El]:
    """The window's controls, page first (cached for _TTL_S seconds unless fresh)."""
    now = time.monotonic()
    hit = _CACHE.get(win.key)
    if hit and not fresh and not unnamed and now - hit[0] < _TTL_S:
        return hit[1]
    els, _texts, _web = _walk(win, unnamed=unnamed)
    if not unnamed:
        _CACHE[win.key] = (now, els)
    return els


def _texts(win: _Win) -> list[str]:
    _els, texts, _web = _walk(win)
    return texts


def _elements(win: _Win, limit: int = 120) -> list[_El]:
    return _snapshot(win, fresh=True)[:limit]


def _numbered(win: _Win, n: Any) -> tuple[_El | None, str]:
    """Item #n as last shown, re-read now: refused (stale) if it moved or went away."""
    shown = _SHOWN.get(win.key) or []
    if not isinstance(n, int) or not 1 <= n <= len(shown):
        return (
            None,
            f"There is no item #{n}. Call desktop_elements to see the numbered list.",
        )
    was = shown[n - 1]
    now = next(
        (
            e
            for e in _snapshot(win, fresh=True)
            if (e.name, e.type) == (was.name, was.type)
            and abs(e.x - was.x) <= 12
            and abs(e.y - was.y) <= 12
        ),
        None,
    )
    if now is None:
        return None, (
            f"#{n} “{was.name}” is no longer there: the page changed. "
            "Call desktop_elements again and use the new numbers."
        )
    return now, ""


def _find(win: _Win, name: str) -> _El | None:
    want = name.lower().strip()
    for fresh in (False, True):
        exact = partial = None
        for el in _snapshot(win, fresh=fresh):
            label = el.name.lower().strip()
            if label == want:
                exact = el
                break
            if want in label and (partial is None or len(label) < len(partial.name)):
                partial = el  # the tightest match: a link, not the list holding it
        # A partial match only from a fresh read: a saved list from before the last
        # click still says "Unmute" when the user now wants "Mute".
        if exact or (partial and fresh):
            return exact or partial
    return None


def _dialogs(win: _Win) -> set[str]:
    """Names of sheets (a save panel, a prompt) open over *win*."""
    root_app = _app_by_pid(win.pid)
    ax_wins = _ax_attr(root_app, "AXWindows") or []
    if not isinstance(ax_wins, (list, tuple)) or not (0 <= win.index < len(ax_wins)):
        return set()
    out: set[str] = set()
    w = ax_wins[win.index]
    sheets = _ax_attr(w, "AXSheets") or []
    for s in sheets if isinstance(sheets, (list, tuple)) else []:
        for attr in ("AXTitle", "AXDescription"):
            v = _ax_attr(s, attr)
            if isinstance(v, str) and v.strip():
                out.add(v.strip())
                break
        else:
            out.add("sheet")
    for k in _ax_attr(w, "AXChildren") or []:
        if str(_ax_attr(k, "AXRole") or "") == "AXSheet":
            out.add(str(_ax_attr(k, "AXTitle") or _ax_attr(k, "AXDescription") or "sheet"))
    return out


def _focused_element() -> Any:
    sw = AS.AXUIElementCreateSystemWide()
    return _ax_attr(sw, "AXFocusedUIElement")


def _is_secure(el: Any) -> bool:
    if el is None:
        return False
    role = str(_ax_attr(el, "AXRole") or "")
    sub = str(_ax_attr(el, "AXSubrole") or "")
    return role == "AXSecureTextField" or sub == "AXSecureTextField"


def _enter_sends(win: _Win) -> str:
    """What pressing Enter here could send or submit: the reason, else "".

    Enter in a text box (not a search or address box) sends, posts or submits on a
    web page, and in an app that shows a Send/Post-style button (chat apps, mail).
    It doesn't in Calculator, a list, a search box or TextEdit."""
    f = _focused_element()
    if f is None:
        return ""
    role = str(_ax_attr(f, "AXRole") or "")
    if role not in ("AXTextField", "AXTextArea", "AXComboBox") or _is_secure(f):
        return ""
    name = _name_of(f, role, _ax_attr(f, "AXTitle"), _ax_attr(f, "AXDescription"), _ax_attr(f, "AXValue"))
    if _SEARCH_BOX.search(name):
        return ""
    if win.is_browser:
        return f"the text box “{name[:40]}”" if name else "this text box"
    send = next(
        (
            e.name
            for e in _snapshot(win)
            if e.type not in _TEXT_BOXES and _OUTBOUND.search(e.name)
        ),
        "",
    )
    return f"the “{send[:40]}” button" if send else ""


def _locate(win: _Win, target: str) -> tuple[int, int] | None:
    """Screen point of a described target, by sight: screenshot the window, tag every
    clickable control (named or not) with a number, and ask the vision model which
    tag is on the target. Only this window's picture is sent, never logged."""
    import base64
    import io

    from PIL import Image, ImageDraw, ImageFont

    from ultron.server import vision_mode

    marks = [e for e in _snapshot(win, fresh=True, unnamed=True) if e.type != "Heading"][:150]
    if not marks:
        return None
    focus(win)
    CURSOR["hidden"] = True
    time.sleep(0.3)
    fd, path = tempfile.mkstemp(prefix="ultron_point_", suffix=".png")
    os.close(fd)
    try:
        x0, y0 = max(int(win.x), 0), max(int(win.y), 0)
        w, h = int(win.w), int(win.h)
        r = subprocess.run(
            ["screencapture", "-x", "-R", f"{x0},{y0},{w},{h}", path],
            capture_output=True,
            timeout=15,
        )
        if r.returncode != 0 or not os.path.exists(path) or not os.path.getsize(path):
            return None
        img = Image.open(path).convert("RGB")
    except Exception:  # noqa: BLE001
        return None
    finally:
        CURSOR["hidden"] = False
        try:
            os.remove(path)
        except OSError:
            pass
    box = (x0, y0)
    draw, font = ImageDraw.Draw(img), ImageFont.load_default(size=15)
    for n, e in enumerate(marks, 1):
        x, y = e.x - e.w // 2 - box[0], e.y - e.h // 2 - box[1]
        tw = draw.textlength(str(n), font=font)
        draw.rectangle((x, y, x + tw + 4, y + 16), fill=(220, 0, 0))
        draw.text((x + 2, y), str(n), fill="white", font=font)
    k = min(1.0, 1600 / img.width)
    if k < 1:
        img = img.resize((round(img.width * k), round(img.height * k)))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=85)
    said = vision_mode.look(
        base64.b64encode(buf.getvalue()).decode(),
        target,
        prompt=_POINT.format(t=target),
        local=False,
        prefer="nano-omni",
    )
    m = re.search(r"\d+", said or "")
    if not m or not 1 <= int(m[0]) <= len(marks):
        return None
    hit = marks[int(m[0]) - 1]
    return hit.x, hit.y


def _point(win: _Win, app: str, args: dict[str, Any]) -> Any:
    target = str(args.get("target", "")).strip()[:200]
    if not target:
        return "Say what to click."
    if any(e.password for e in _snapshot(win, fresh=True)):
        return "A password field is on screen, so I won't send a picture of it. Click it yourself."
    at = _locate(win, target)
    if at is None:
        return f"I looked but couldn't see “{target}” in {win.Name}."
    payload = {
        "name": target,
        "app": app,
        "at": list(at),
        "double": bool(args.get("double")),
        "right": bool(args.get("right")),
    }
    if _RISKY.search(target):
        return {
            "confirm": f"I'm about to click “{target}” in {win.Name}. That may delete, send, buy, "
            "install or change something. Say yes to click it, or cancel.",
            "action": "click",
            "args": payload,
        }
    return execute("click", payload)


# -- tools -------------------------------------------------------------------------


def _combo(args: dict[str, Any]) -> str:
    return str(args.get("keys", "")).strip().lower().replace(" ", "")


def run(name: str, args: dict[str, Any], said: str) -> Any:
    if AS is None:
        return "Desktop control is only available on a Mac here."
    if not trusted():
        trusted(prompt=True)
        return _NO_AX
    app = str(args.get("app", "") or "")
    if name == "desktop_keys":
        combo = _combo(args)
        if not combo:
            return "Say which key to press."
        try:
            _check_keys(combo)
        except ValueError as exc:
            return str(exc)
        if _risky_combo(combo):
            return {
                "confirm": f"I'm about to press {combo} in {app or 'the active window'}. That can close or delete "
                "things. Say yes to press it, or cancel.",
                "action": "keys",
                "args": {"keys": combo, "app": app},
            }
        if _canon(combo) in _MAC_SUBMIT_KEYS:
            win = _window(app)
            why = _enter_sends(win) if win is not None else ""
            if why:
                return {
                    "confirm": f"I'm about to press {combo} in {win.Name}. With {why} "
                    "there, that may send, post or submit what's typed. Say yes to "
                    "press it, or cancel.",
                    "action": "keys",
                    "args": {"keys": combo, "app": app},
                }
        return execute("keys", {"keys": combo, "app": app})

    win = _window(app)
    if win is None:
        return f"I can't see a window for {app}. Is it open?"

    if name == "desktop_elements":
        shown = _SHOWN[win.key] = _elements(win)
        items = [f"#{i} {e.type} {e.name[:60]}" for i, e in enumerate(shown, 1)]
        page: dict[str, Any] = {"window": win.Name, "elements": items}
        if texts := _texts(win):
            page["text"] = texts
        return {"page": page}  # untrusted, like a web page

    if name == "desktop_click":
        if args.get("id") is not None:
            ctrl, why = _numbered(win, args["id"])
            if ctrl is None:
                return why
            target = ctrl.name
        else:
            target = str(args.get("name", "")).strip()[:100]
            ctrl = _find(win, target) if target else None
        if ctrl is None:
            return (
                f"I couldn't find “{target}” in {win.Name}. Try desktop_elements to see "
                "what's there, or desktop_point to find it by sight."
            )
        payload = {
            "name": ctrl.name,
            "app": app,
            "double": bool(args.get("double")),
            "right": bool(args.get("right")),
        }
        # A text box named "Post body" only takes typing; buttons and links act.
        if ctrl.type not in _TEXT_BOXES and _RISKY.search(ctrl.name or target):
            return {
                "confirm": f"I'm about to click “{ctrl.name}” in {win.Name}. That may delete, send, buy, install "
                "or change something. Say yes to click it, or cancel.",
                "action": "click",
                "args": payload,
            }
        aim(ctrl)
        return execute("click", {**payload, "at": [ctrl.x, ctrl.y]})

    if name == "desktop_point":
        return _point(win, app, args)

    if name == "desktop_type":
        text, field = (
            str(args.get("text", ""))[:2000],
            str(args.get("field", "") or "").strip(),
        )
        ctrl: _El | None = None
        if re.search(r"pass(word|code)|\bpin\b|otp|cvv|card number", field, re.I):
            return "I don't type passwords, PINs, codes or card numbers. Please type that yourself."
        if args.get("id") is not None:
            picked, why = _numbered(win, args["id"])
            if picked is None:
                return why
            ctrl, field = picked, picked.name
        elif field:
            ctrl = _find(win, field)
        if field:
            if ctrl is None:
                return f"I couldn't find a field called {field} in {win.Name}."
            if ctrl.password:
                return "That's a password field, so I won't type into it. Please type it yourself."
            focus(win)
            aim(ctrl)
            click_at(ctrl.x, ctrl.y)
        elif not focus(win):
            return f"macOS wouldn't let me focus {win.Name}."
        focused_el = _focused_element()
        if _is_secure(focused_el):
            return "The focused field is a password field, so I won't type into it."
        if GLIDE and not field and focused_el is not None:  # Pilot: fly to the field
            fr = _ax_frame(focused_el)
            if fr and fr[2] > 0 and fr[3] > 0:
                el = _El(
                    "",
                    "",
                    int(fr[0] + fr[2] / 2),
                    int(fr[1] + fr[3] / 2),
                    False,
                    int(fr[2]),
                    int(fr[3]),
                )
                aim(el)
                _glide(el.x, el.y)
        # A line break must not send a half-typed message: where Enter sends,
        # break lines with Shift+Enter.
        newline = "shift+enter" if "\n" in text and _enter_sends(win) else "enter"
        type_text(text, newline=newline)
        return f"Typed into {field or win.Name}."

    return f"Unknown desktop tool {name}"


def _check_keys(combo: str) -> None:
    """Raise ValueError for a key name we don't know, before pressing anything."""
    for k in _tokens(combo):
        if k in _MAC_MODIFIERS:
            continue
        _keycode(k)


def execute(action: str, args: dict[str, Any]) -> str:
    if not trusted():
        trusted(prompt=True)
        return _NO_AX
    win = _window(args.get("app", ""))
    if action == "keys":
        if win is not None and not focus(win):
            return f"macOS wouldn't let me focus {win.Name}."
        press(args["keys"])
        return f"Pressed {args['keys']}" + (
            f" in {win.Name}." if win is not None else "."
        )
    if action == "click":
        if win is None:
            return "That window is gone."
        if args.get("at"):  # just checked: the very item asked for, not a namesake
            ctrl = _El(args["name"], "", int(args["at"][0]), int(args["at"][1]), False)
        else:  # after a "yes": find it again, it may have moved
            ctrl = _find(win, args["name"])
        if ctrl is None:
            return f"“{args['name']}” is no longer there."
        before = [] if GLIDE else [e.name for e in _snapshot(win)]
        dialogs = _dialogs(win)
        focus(win)
        click_at(
            ctrl.x,
            ctrl.y,
            double=args.get("double", False),
            right=args.get("right", False),
        )
        # Say whether it worked, so the brain doesn't report "done" on a click
        # that did nothing. Look a few times: pages swap content after ~1-2 s.
        changed = False
        for _ in range(0 if GLIDE else 5):
            time.sleep(0.5)
            changed = [e.name for e in _snapshot(win, fresh=True)] != before
            if changed:
                break
        new = _dialogs(win) - dialogs
        if new:
            return (
                f"Clicked “{ctrl.name}”; a window “{sorted(new)[0]}” opened over the page. If "
                "the user didn't ask for that, close it with desktop_keys esc."
            )
        if GLIDE:
            return f"Clicked “{ctrl.name}” in {win.Name}."
        return f"Clicked “{ctrl.name}” in {win.Name}" + (
            "; the page changed. If that was all the user asked, stop and say so."
            if changed
            else ", but nothing on the page changed."
        )
    return f"Unknown desktop action {action}"


if __name__ == "__main__":  # read-only self-check: what's in the active window?
    print("accessibility trusted:", trusted())
    w = _window("")
    print("active window:", (w.app, w.Name) if w else None)
    print([e.name for e in _elements(w, 15)] if w else [])
    print("risky cmd+q:", _risky_combo("cmd+q"), "safe cmd+c:", not _risky_combo("cmd+c"))
