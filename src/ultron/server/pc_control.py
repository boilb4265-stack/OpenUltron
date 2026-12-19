"""Ultron PC control (Windows and macOS): open/close apps, system status, temp
cleanup, startup apps.

Safety model (OWASP LLM06 "excessive agency"): read-only and low-risk actions
run directly. Anything that closes, deletes or changes settings is only
*prepared* here and returned as {"confirm": ...}; the brain holds it and runs
``execute()`` only after the user's next message is a clear yes. Websites the
user didn't name themselves also need a yes, so injected text can't use the
browser to leak data to an attacker's URL.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import webbrowser
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus, urlparse

import psutil

from ultron.core.utils import open_path

_MAC = sys.platform == "darwin"
_OS_NAME = "macOS" if _MAC else "Windows"
_OWN_BROWSER = "Chrome" if _MAC else "Edge"


def _desktop():
    """The desktop-control backend for this OS (UI Automation / Accessibility)."""
    if _MAC:
        from ultron.server import mac_desktop_control as mod

        return mod
    from ultron.server import desktop_control as mod

    return mod

# site -> when open_website last opened it. ponytail: time only; a tab closed
# within 3 minutes is "still open" until then.
_OPENED: dict[str, float] = {}


def _running(app: str) -> Any:
    try:
        return _desktop().app_window(app)
    except Exception:  # no desktop backend / no permission
        return None


def _switch_to_tab(site: str) -> bool:
    try:
        return bool(_desktop().switch_to_tab(site))
    except Exception:  # no desktop backend / no permission
        return False


def _showing(site: str) -> bool:
    """A window of the user's (not Ultron's) already shows this site, e.g. "GitHub - Edge"."""
    name = site.split(".")[0]
    try:
        desktop = _desktop()
        if _MAC:
            desktop._WINS.pop(name, None)
            return len(name) > 2 and desktop._find_window(name, name) is not None
        desktop._HWNDS.pop(name, None)  # the tab may have changed since: look again
        return len(name) > 2 and desktop._find_hwnd(name, name) is not None
    except Exception:  # no desktop backend / no permission
        return False


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "open_app",
            "description": (
                "Open/launch an app on the user's computer by name (e.g. Chrome, Safari, Edge, "
                "TextEdit, VS Code, Spotify, Calculator, Finder, System Settings)."
                if _MAC
                else "Open/launch an app on the user's PC by name (e.g. Chrome, Edge, Notepad, VS Code, Spotify, Calculator, File Explorer, Settings)."
            ),
            "parameters": {
                "type": "object",
                "properties": {"name": {"type": "string"}},
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "open_website",
            "description": (
                f"Open a website in the USER'S OWN everyday browser ({_OWN_BROWSER}/Safari, where they are signed in), or search "
                "Google when given plain words. To read or click on that page afterwards, use desktop_elements and "
                f"desktop_click with app '{_OWN_BROWSER}' (or 'Safari'). Never call this again for a site already open."
            ),
            "parameters": {
                "type": "object",
                "properties": {"url_or_search": {"type": "string"}},
                "required": ["url_or_search"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "system_status",
            "description": "Current CPU, RAM and disk usage plus the apps using the most memory/CPU.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "close_app",
            "description": "Close a running app by name (asks the user to confirm first; unsaved work may be lost).",
            "parameters": {
                "type": "object",
                "properties": {"name": {"type": "string"}},
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "clean_temp_files",
            "description": "Free disk space by deleting temporary files older than a day (shows the size and asks the user to confirm first).",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "startup_apps",
            "description": f"List apps that start automatically with {_OS_NAME} and whether each is enabled.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_startup_app",
            "description": f"Enable or disable an app starting with {_OS_NAME} (asks the user to confirm first).",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "enabled": {"type": "boolean"},
                },
                "required": ["name", "enabled"],
            },
        },
    },
]
NAMES = {t["function"]["name"] for t in TOOLS}

# Never offered for closing: killing these breaks Windows or Ultron itself.
_PROTECTED = {
    "system",
    "registry",
    "smss",
    "csrss",
    "wininit",
    "winlogon",
    "services",
    "lsass",
    "svchost",
    "dwm",
    "explorer",
    "fontdrvhost",
    "sihost",
    "ctfmon",
    "conhost",
    "audiodg",
    "memory compression",
    "python",
    "pythonw",
    "node",
    "uv",
    "ollama",
    "ollama app",
    "llama-server",
    "ultron",
    "msmpeng",
}

# macOS spelling -> installed app name (matched against /Applications/*.app).
_MAC_ALIASES = {
    "chrome": "google chrome",
    "google chrome": "google chrome",
    "edge": "microsoft edge",
    "microsoft edge": "microsoft edge",
    "safari": "safari",
    "firefox": "firefox",
    "brave": "brave browser",
    "notepad": "textedit",
    "textedit": "textedit",
    "note": "notes",
    "notes": "notes",
    "calculator": "calculator",
    "calc": "calculator",
    "paint": "preview",
    "preview": "preview",
    "file explorer": "finder",
    "explorer": "finder",
    "files": "finder",
    "finder": "finder",
    "settings": "system settings",
    "system settings": "system settings",
    "task manager": "activity monitor",
    "activity monitor": "activity monitor",
    "terminal": "terminal",
    "cmd": "terminal",
    "command prompt": "terminal",
    "powershell": "terminal",
    "vs code": "visual studio code",
    "vscode": "visual studio code",
    "visual studio code": "visual studio code",
    "control panel": "system settings",
    "music": "music",
    "mail": "mail",
    "messages": "messages",
    "calendar": "calendar",
    "reminders": "reminders",
    "photos": "photos",
}

# Never closed on macOS: the system's own processes and anything Ultron runs on.
_MAC_PROTECTED = {
    "finder",
    "dock",
    "systemuiserver",
    "windowserver",
    "loginwindow",
    "controlcenter",
    "control center",
    "spotlight",
    "notification center",
    "screencaptureui",
    "textinputmenuagent",
    "python",
    "python3",
    "pythonw",
    "node",
    "uv",
    "ollama",
    "ollama app",
    "llama-server",
    "ultron",
}

_ALIASES = {
    "chrome": "chrome",
    "google chrome": "chrome",
    "edge": "msedge",
    "microsoft edge": "msedge",
    "notepad": "notepad",
    "calculator": "calc",
    "calc": "calc",
    "paint": "mspaint",
    "file explorer": "explorer",
    "explorer": "explorer",
    "files": "explorer",
    "settings": "ms-settings:",
    "task manager": "taskmgr",
    "terminal": "wt",
    "cmd": "cmd",
    "command prompt": "cmd",
    "powershell": "powershell",
    "vs code": "code",
    "vscode": "code",
    "visual studio code": "code",
    "control panel": "control",
}


# -- helpers -------------------------------------------------------------------


def _app_dirs() -> list[Path]:
    """Where macOS keeps apps: the Start Menu's equivalent."""
    return [
        Path("/Applications"),
        Path("/System/Applications"),
        Path("/Applications/Utilities"),
        Path.home() / "Applications",
    ]


def _start_menu_shortcuts() -> dict[str, Path]:
    """App name -> what opens it: Start Menu shortcuts on Windows, installed apps on macOS."""
    if _MAC:
        # One level only: an .app bundle nests its own helper apps.
        found: dict[str, Path] = {}
        for root in _app_dirs():
            for app in root.glob("*.app"):
                found.setdefault(app.stem.lower(), app)
        return found
    roots = [
        Path(os.environ.get("ProgramData", r"C:\ProgramData"))
        / r"Microsoft\Windows\Start Menu\Programs",
        Path(os.environ.get("APPDATA", "")) / r"Microsoft\Windows\Start Menu\Programs",
    ]
    found: dict[str, Path] = {}
    for root in roots:
        if root.exists():
            for lnk in root.rglob("*.lnk"):
                found.setdefault(lnk.stem.lower(), lnk)
    return found


def _proc_name(p: psutil.Process) -> str:
    """A process's display name, with or without the psutil ``info`` cache."""
    try:
        return str(p.info.get("name") or "")
    except (AttributeError, KeyError):
        pass
    try:
        return p.name()
    except psutil.Error:
        return ""


def _mac_apps() -> list[tuple[int, str]]:
    """(pid, display name) of the regular (Dock) apps running now."""
    try:
        import AppKit

        ws = AppKit.NSWorkspace.sharedWorkspace()
        out: list[tuple[int, str]] = []
        for a in ws.runningApplications():
            try:
                if a.activationPolicy() != 0 or a.isTerminated():
                    continue
                out.append((int(a.processIdentifier()), str(a.localizedName() or "")))
            except Exception:  # noqa: BLE001 - app quit mid-loop
                continue
        return out
    except Exception:  # noqa: BLE001 - not on macOS / AppKit missing
        return []


def _match_mac_processes(name: str) -> list[psutil.Process]:
    """Running Mac apps whose name matches *name* (exact, whole word, then substring)."""
    want = name.lower().strip()
    for suffix in (".app", ".exe"):
        want = want.removesuffix(suffix)
    want = _MAC_ALIASES.get(want, want)
    if not want or want in _MAC_PROTECTED or want.startswith("python"):
        return []
    apps = _mac_apps()
    if apps:
        hits = [(pid, n) for pid, n in apps if n.lower() == want]
        if not hits:
            hits = [
                (pid, n)
                for pid, n in apps
                if re.search(rf"\b{re.escape(want)}\b", n.lower())
            ]
        if not hits and len(want) >= 4:
            hits = [(pid, n) for pid, n in apps if want in n.lower()]
        procs: list[psutil.Process] = []
        for pid, _n in hits:
            try:
                p = psutil.Process(pid)
                pname = _proc_name(p).lower()
                if (
                    pname in _MAC_PROTECTED
                    or pname.startswith("python")
                    or _MAC_ALIASES.get(_n.lower(), _n.lower()) in _MAC_PROTECTED
                ):
                    continue
                procs.append(p)
            except psutil.Error:
                pass
        return procs
    # AppKit missing (tests): match by process name only.
    procs = []
    for p in psutil.process_iter(["name", "username"]):
        exe = (_proc_name(p) or "").lower().removesuffix(".exe")
        if not exe or exe in _MAC_PROTECTED or not p.info.get("username"):
            continue
        if exe == want or (len(want) >= 4 and want in exe):
            procs.append(p)
    return procs


def _mac_quit_apps(procs: list[psutil.Process]) -> None:
    """Ask each Mac app to quit the polite way; ``terminate()`` is the fallback."""
    for name in {_proc_name(p) for p in procs}:
        if not name or name.lower() in _MAC_PROTECTED:
            continue
        try:
            subprocess.run(
                ["osascript", "-e", f'tell application "{name}" to quit'],
                capture_output=True,
                timeout=8,
            )
        except Exception:  # noqa: BLE001 - no Automation permission / osascript missing
            pass
    psutil.wait_procs(procs, timeout=4)


def _match_processes(name: str) -> list[psutil.Process]:
    """Running user apps whose exe or friendly name matches *name*."""
    if _MAC:
        return _match_mac_processes(name)
    from ultron.server.app_tracker import _NAMES

    want = name.lower().strip().removesuffix(".exe")
    exe_targets = {k for k, v in _NAMES.items() if want in v.lower() or want == k}
    exe_targets.add(_ALIASES.get(want, want))
    procs = []
    for p in psutil.process_iter(["name", "username"]):
        exe = (p.info["name"] or "").lower().removesuffix(".exe")
        if exe in _PROTECTED or not p.info.get("username"):
            continue
        if exe in exe_targets or (len(want) >= 4 and want in exe):
            procs.append(p)
    return procs


def _dir_size(path: Path, older_than: float) -> tuple[int, int]:
    size = count = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                st = os.stat(os.path.join(root, f))
                if st.st_mtime < older_than:
                    size += st.st_size
                    count += 1
            except OSError:
                pass
    return size, count


def _temp_dirs() -> list[Path]:
    if _MAC:
        # Per-user temp ($TMPDIR, e.g. /var/folders/.../T/): safe to clean own files.
        dirs = [Path(tempfile.gettempdir())]
        return [d for d in dict.fromkeys(dirs) if str(d) and d.exists()]
    dirs = [Path(os.environ.get("TEMP", "")), Path(r"C:\Windows\Temp")]
    return [d for d in dict.fromkeys(dirs) if str(d) and d.exists()]


_RUN_KEYS = [
    ("HKCU", r"Software\Microsoft\Windows\CurrentVersion\Run"),
    ("HKLM", r"Software\Microsoft\Windows\CurrentVersion\Run"),
]
_APPROVED = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"


# Only login items a person can manage: own LaunchAgents and third-party ones in
# /Library. Apple's own system agents (hundreds) are left out.
_MAC_LAUNCH_DIRS = [
    (Path.home() / "Library" / "LaunchAgents", "user"),
    (Path("/Library/LaunchAgents"), "all users"),
    (Path("/Library/LaunchDaemons"), "all users"),
]


def _mac_startup_entries() -> list[dict[str, Any]]:
    """Login items / launch agents on macOS: one entry per LaunchAgent plist.

    ``RunAtLoad`` (or ``KeepAlive``) means launchd starts it at login; ``Disabled``
    (legacy key) turns it off. System and /Library entries are listed read-only."""
    import plistlib

    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for root, scope in _MAC_LAUNCH_DIRS:
        try:
            files = sorted(root.glob("*.plist")) if root.is_dir() else []
        except OSError:
            continue
        for plist in files:
            try:
                data = plistlib.loads(plist.read_bytes())
            except Exception:  # noqa: BLE001 - unreadable/binary plists are skipped
                continue
            if not isinstance(data, dict):
                continue
            label = str(data.get("Label") or plist.stem)
            if label in seen:
                continue
            seen.add(label)
            enabled = (
                bool(data.get("RunAtLoad") or data.get("KeepAlive"))
                and not bool(data.get("Disabled"))
            )
            out.append({"name": label, "enabled": enabled, "scope": scope})
    return out


def _mac_set_startup(label: str, enable: bool) -> str:
    """Turn a user LaunchAgent's RunAtLoad on/off in its plist."""
    import plistlib

    root = _MAC_LAUNCH_DIRS[0][0]  # ~/Library/LaunchAgents
    hit: tuple[Path, dict[str, Any]] | None = None
    if root.is_dir():
        for plist in root.glob("*.plist"):
            try:
                data = plistlib.loads(plist.read_bytes())
            except Exception:  # noqa: BLE001
                continue
            if isinstance(data, dict) and str(data.get("Label") or plist.stem) == label:
                hit = (plist, data)
                break
    if hit is None:
        return f"I couldn't find {label} in your login items."
    plist, data = hit
    data["RunAtLoad"] = enable
    data.pop("Disabled", None)
    plist.write_bytes(plistlib.dumps(data))
    # Reload launchd's view for this session; the plist takes effect at next login.
    subprocess.run(
        ["launchctl", "bootout", f"gui/{os.getuid()}", str(plist)],
        capture_output=True,
    )
    return f"{label} will {'now' if enable else 'no longer'} start with your Mac."


def _startup_entries() -> list[dict[str, Any]]:
    if _MAC:
        return _mac_startup_entries()
    import winreg

    out = []
    for hive_name, key in _RUN_KEYS:
        hive = (
            winreg.HKEY_CURRENT_USER
            if hive_name == "HKCU"
            else winreg.HKEY_LOCAL_MACHINE
        )
        try:
            with winreg.OpenKey(hive, key) as k:
                i = 0
                while True:
                    try:
                        name, _cmd, _ = winreg.EnumValue(k, i)
                    except OSError:
                        break
                    i += 1
                    enabled = True
                    try:  # Task Manager's on/off flag: first byte 0x03 = disabled
                        with winreg.OpenKey(hive, _APPROVED) as a:
                            enabled = winreg.QueryValueEx(a, name)[0][0] != 3
                    except OSError:
                        pass
                    out.append({"name": name, "enabled": enabled, "scope": hive_name})
        except OSError:
            pass
    return out


# -- tools (called by the brain) ------------------------------------------------


def run(name: str, args: dict[str, Any], said: str) -> Any:
    """Run a tool. Returns a result, or {"confirm": text, "action": ..., "args": ...}."""
    if name == "open_app":
        target = str(args.get("name", "")).strip()
        # "the Edge browser", "Calculator app" -> "edge", "calculator"
        key = re.sub(
            r"^(the|my)\s+|\s+(browser|app|application|program)$", "", target.lower()
        ).strip()
        # Already open? Bring it forward rather than start one more copy each time.
        if _MAC:
            key = _MAC_ALIASES.get(key, key)
        if not re.search(r"\bnew\b|\banother\b", said, re.I) and (
            hwnd := _running(key)
        ):
            try:
                _desktop().focus(hwnd)
            except Exception:  # noqa: BLE001
                pass
            return f"{target} was already open; I brought it to the front."
        if key in _ALIASES and not _MAC:  # the list holds Windows targets
            open_path(_ALIASES[key])  # a fixed allow-list target
            return f"Opened {target}."
        lnks = _start_menu_shortcuts()
        hit = lnks.get(key)
        if hit is None:
            partial = [p for n, p in lnks.items() if key in n]
            if _MAC:  # whole words first, then the shortest name: "codex" -> Codex, not CodexBar
                partial.sort(
                    key=lambda p: (
                        not re.search(rf"\b{re.escape(key)}\b", p.stem.lower()),
                        len(p.stem),
                    )
                )
            hit = partial[0] if partial else None
        if hit:
            open_path(str(hit))  # noqa: S606 -- a Start Menu shortcut / installed app
            return f"Opened {hit.stem}."
        return f"I couldn't find an app called {target} on this {'Mac' if _MAC else 'PC'}."

    if name == "open_website":
        raw = str(args.get("url_or_search", "")).strip()[:300]
        if not raw:
            return "Nothing to open."
        looks_url = "." in raw.split()[0] and " " not in raw
        if not looks_url:
            webbrowser.open(f"https://www.google.com/search?q={quote_plus(raw)}")
            return f"Searching Google for {raw}."
        url = raw if raw.startswith(("http://", "https://")) else f"https://{raw}"
        host = (urlparse(url).hostname or "").lower()
        if urlparse(url).scheme not in ("http", "https") or not host:
            return "That isn't a web address I can open."
        base = host.removeprefix("www.")
        # The site in a tab already (any browser window): switch to it, no new tab.
        # Only for the bare site: "github.com/x/y" may be another page of it.
        if urlparse(url).path in ("", "/") and _switch_to_tab(base):
            return f"{host} was already open; I switched to its tab."
        if time.monotonic() - _OPENED.get(base, -1e9) < 180 or _showing(
            base
        ):  # no duplicate tabs
            return (
                f"{host} is already open in the user's browser. Use desktop_elements and "
                f"desktop_click with app '{_OWN_BROWSER}' to read or click on it."
            )
        if base.split(".")[0] in said.lower() or base in said.lower():
            webbrowser.open(url)
            _OPENED[base] = time.monotonic()
            return f"Opened {host}."
        # Not named by the user: could be injected (data exfiltration via URL).
        return {
            "confirm": f"I'd like to open {host}. Say yes to open it, or cancel.",
            "action": "open_url",
            "args": {"url": url},
        }

    if name == "system_status":
        disk = shutil.disk_usage("/" if _MAC else "C:\\")
        mem = psutil.virtual_memory()
        # ponytail: rank by memory only; timing CPU per process took ~10 s on
        # this laptop. Overall CPU % is still reported.
        heavy: dict[str, float] = {}
        for p in psutil.process_iter(["name", "memory_info"]):
            try:
                n = (p.info["name"] or "?").removesuffix(".exe")
                heavy[n] = heavy.get(n, 0.0) + p.info["memory_info"].rss / 2**20
            except (psutil.Error, AttributeError):
                pass
        top = sorted(heavy.items(), key=lambda kv: -kv[1])[:6]
        return {
            "cpu_pct": psutil.cpu_percent(0.3),
            "ram_used_pct": mem.percent,
            "ram_free_gb": round(mem.available / 2**30, 1),
            "disk_c_free_gb": round(disk.free / 2**30, 1),
            "disk_c_used_pct": round(disk.used / disk.total * 100),
            "top_apps_by_memory": [{"app": n, "ram_mb": round(m)} for n, m in top],
        }

    if name == "close_app":
        target = str(args.get("name", "")).strip()
        procs = _match_processes(target)
        if not procs:
            return f"{target} isn't running (or it's a protected system app I won't close)."
        exe = _proc_name(procs[0]).removesuffix(".exe")
        return {
            "confirm": f"I'm about to close {exe} ({len(procs)} process{'es' if len(procs) > 1 else ''}). "
            "Unsaved work there may be lost. Say yes to close it, or cancel.",
            "action": "close_app",
            "args": {"name": target},
        }

    if name == "clean_temp_files":
        cutoff = time.time() - 86400
        total = count = 0
        for d in _temp_dirs():
            s, c = _dir_size(d, cutoff)
            total, count = total + s, count + c
        if not count:
            return "There are no old temp files to clean."
        return {
            "confirm": f"I can delete {count} temp files older than a day, freeing about {total / 2**20:.0f} MB. "
            "Say yes to clean them, or cancel.",
            "action": "clean_temp",
            "args": {},
        }

    if name == "startup_apps":
        return {"startup_apps": _startup_entries()}

    if name == "set_startup_app":
        target = str(args.get("name", "")).strip().lower()
        enable = bool(args.get("enabled"))
        hit = next(
            (e for e in _startup_entries() if target and target in e["name"].lower()),
            None,
        )
        if hit is None:
            return f"No startup app matches {target}."
        if hit["scope"] == "HKLM":
            return f"{hit['name']} is set for all users; changing it needs administrator rights, so use Task Manager > Startup apps."
        if _MAC and hit["scope"] != "user":
            return (
                f"{hit['name']} is a {hit['scope']} login item; changing it needs administrator "
                "rights, so use System Settings > General > Login Items."
            )
        verb = "enable" if enable else "disable"
        os_label = "your Mac" if _MAC else "Windows"
        return {
            "confirm": f"I'm about to {verb} {hit['name']} starting with {os_label}. Say yes to confirm, or cancel.",
            "action": "set_startup",
            "args": {"name": hit["name"], "enabled": enable},
        }

    return f"Unknown PC tool {name}"


def execute(action: str, args: dict[str, Any]) -> str:
    """Run a user-approved action prepared by run()."""
    if action == "open_url":
        webbrowser.open(args["url"])
        return f"Opened {urlparse(args['url']).hostname}."

    if action == "close_app":
        procs = _match_processes(args["name"])
        if _MAC and procs:
            _mac_quit_apps(procs)
        for p in procs:
            try:
                p.terminate()
            except psutil.Error:
                pass
        _gone, alive = psutil.wait_procs(procs, timeout=5)
        return (
            f"Closed {args['name']}."
            if not alive
            else f"Asked {args['name']} to close; {len(alive)} process(es) are still running."
        )

    if action == "clean_temp":
        cutoff = time.time() - 86400
        freed = deleted = 0
        for d in _temp_dirs():
            for root, _dirs, files in os.walk(d):
                for f in files:
                    path = os.path.join(root, f)
                    try:
                        st = os.stat(path)
                        if st.st_mtime < cutoff:
                            os.remove(path)
                            freed += st.st_size
                            deleted += 1
                    except OSError:
                        pass  # in use or protected: skip
        return f"Done. Deleted {deleted} temp files and freed about {freed / 2**20:.0f} MB. Files in use were skipped."

    if action == "set_startup":
        if _MAC:
            return _mac_set_startup(args["name"], bool(args["enabled"]))
        import winreg

        flag = (b"\x02" if args["enabled"] else b"\x03") + b"\x00" * 11
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, _APPROVED) as k:
            winreg.SetValueEx(k, args["name"], 0, winreg.REG_BINARY, flag)
        return f"{args['name']} will {'now' if args['enabled'] else 'no longer'} start with Windows."

    return f"Unknown action {action}"


if __name__ == "__main__":  # read-only self-check
    import json

    print(json.dumps(run("system_status", {}, ""), indent=1)[:600])
    print(run("startup_apps", {}, ""))
    print(
        "chrome procs:",
        len(_match_processes("chrome")),
        "| explorer protected:",
        _match_processes("explorer") == [],
    )
    print(
        "unnamed site:",
        run(
            "open_website", {"url_or_search": "evil.example/steal?x=1"}, "open my mail"
        )["action"],
    )
