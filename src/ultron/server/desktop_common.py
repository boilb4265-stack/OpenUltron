"""Shared pieces of Ultron's desktop control (all platforms).

The tool schema the brain sees, and the safety rules that decide when a click or
a key combo needs the user's "yes" first. The platform backends
(``desktop_control`` on Windows, ``mac_desktop_control`` on macOS) implement the
actual reading of windows and sending of mouse/keyboard events; this module
keeps the policy in one place so the two can't drift apart.
"""

from __future__ import annotations

import re

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "desktop_elements",
            "description": "List the buttons, links, menus, fields and section headings visible in a desktop app window "
            "(any app, incl. the browser's own prompts), numbered in page order. Use before desktop_click. The numbers are only ids: "
            "'the first result/video' is the first one under the matching heading, not #1.",
            "parameters": {
                "type": "object",
                "properties": {
                    "app": {
                        "type": "string",
                        "description": "App name, e.g. Edge, File Explorer, Settings, Notepad; empty = the active window",
                    }
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "desktop_click",
            "description": "Really click (with the mouse) an item in a desktop app window: its number "
            "from desktop_elements (id, preferred: exact) or its visible name.",
            "parameters": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "name": {"type": "string"},
                    "app": {"type": "string"},
                    "double": {"type": "boolean"},
                    "right": {"type": "boolean"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "desktop_point",
            "description": "Last resort, by sight: when what you need isn't in desktop_elements (an icon "
            "without a name, a picture, something only visible) or clicks there do nothing, describe "
            "it and Ultron looks at the window and clicks it.",
            "parameters": {
                "type": "object",
                "properties": {
                    "target": {
                        "type": "string",
                        "description": "What it looks like and where, e.g. 'the heart icon under the video'",
                    },
                    "app": {"type": "string"},
                    "double": {"type": "boolean"},
                    "right": {"type": "boolean"},
                },
                "required": ["target"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "desktop_type",
            "description": "Type text with the real keyboard into a field (its number from desktop_elements "
            "as id, or its name) or the focused field of a desktop app.",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                    "id": {"type": "integer"},
                    "field": {"type": "string"},
                    "app": {"type": "string"},
                },
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "desktop_keys",
            "description": "Press a real key or shortcut in a desktop app, e.g. 'f12', 'cmd+s' (Command) or 'ctrl+s' (Control), 'enter', 'cmd+tab', 'pagedown'. On a Mac use cmd for the Command key and option for Option.",
            "parameters": {
                "type": "object",
                "properties": {"keys": {"type": "string"}, "app": {"type": "string"}},
                "required": ["keys"],
            },
        },
    },
]
NAMES = {t["function"]["name"] for t in TOOLS}

_RISKY = re.compile(
    r"\b(delete|remove|erase|format|uninstall|install|send|post|publish|submit|buy|pay|purchase|order|"
    r"transfer|empty recycle|empty trash|reset|sign out|log ?out|shut ?down|restart|turn off|allow|grant|accept|agree)\b"
    r"|^close( tab| window)?$",  # the browser's own Close shuts every tab
    re.I,
)
_TEXT_BOXES = {"Edit", "TextField", "TextArea", "Document", "ComboBox"}
# Windows combos that need a yes (kept as the original set; tests pin them).
_RISKY_KEYS = {
    "alt+f4",
    "ctrl+w",
    "ctrl+shift+w",
    "shift+delete",
    "delete",
    "ctrl+shift+delete",
    "ctrl+alt+delete",
    "win+l",
}
# Enter in a message or post box sends it (Ctrl+Enter on X, Enter in chats and comment
# boxes), so the "say yes before Send/Post" rule must cover the keys too, not only
# clicks on a button named Send. Enter elsewhere (Calculator, a search box) stays free.
_SUBMIT_KEYS = {"enter", "return", "ctrl+enter", "ctrl+return", "cmd+enter", "cmd+return"}
_OUTBOUND = re.compile(
    r"\b(send|post|publish|submit|reply|tweet|comment|share|buy|pay|purchase|"
    r"place order|checkout|check out|transfer)\b",
    re.I,
)
_SEARCH_BOX = re.compile(r"search|address|find|filter|url|go to", re.I)

# Spellings press() treats as the same key, so the approval check sees them too.
_KEY_ALIASES = {"control": "ctrl", "del": "delete"}
_MODIFIERS = ("ctrl", "shift", "alt", "win")


def risky_combo(
    combo: str,
    risky_keys: set[str] = _RISKY_KEYS,
    aliases: dict[str, str] = _KEY_ALIASES,
    modifiers: tuple[str, ...] = _MODIFIERS,
) -> bool:
    """Is this a key combo that needs the user's yes? The combo is normalized
    first (aliases like 'control'/'del', modifier order, empty parts), because
    press() accepts 'f4+alt', 'control+w' or 'shift+del' just like the canonical
    spelling, and an exact string match let those skip the confirmation."""
    keys = [
        aliases.get(k.strip().lower(), k.strip().lower())
        for k in str(combo).split("+")
        if k.strip()
    ]
    mods = sorted((k for k in keys if k in modifiers), key=modifiers.index)
    rest = [k for k in keys if k not in modifiers]
    return "+".join(mods + rest) in risky_keys
