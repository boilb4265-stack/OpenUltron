# macOS Install

```bash
curl -fsSL https://codeWithNitish01.github.io/OpenUltron/install.sh | bash
```

Works on Intel and Apple Silicon. The installer auto-detects your CPU/GPU.

## Prerequisites

If you've never run `git` or `curl` on this Mac, macOS will prompt you to install the Xcode Command Line Tools the first time you run them. Accept the prompt; that gives you both.

If you'd rather pre-install:

```bash
xcode-select --install
```

## Apple Silicon notes

- The installer picks `mlx` as the recommended engine via the standard hardware-detect path, but the foreground default is still Ollama for compatibility. Switch later with `ultron init --force` and pick `mlx` if you've installed `mlx-lm`.
- Unified memory is reported as "VRAM" by the installer — that's intentional; on Apple Silicon, system RAM is what GPU-accelerated models can use.

## Desktop app (menu-bar icon, floating orb, HUD, Pilot)

The same desktop app that Windows runs works on macOS:

```bash
uv sync --locked --extra desktop --extra voice --extra ultron-desktop --extra browser
cd frontend && npm ci && cd ..
.venv/bin/python -m ultron.ultron_desktop --open
```

Or double-click **`Start Ultron.command`** in the repository root. A menu-bar
icon and the floating orb appear; right-click either for options (mute mic,
private offline voice, start with the Mac, quit). **Pilot mode** works on
macOS through the Accessibility API: say *"Ultron, pilot mode. Open Calculator
and add 12 and 30."*

macOS privacy permissions (attributed to Terminal/Python when running from
source) are needed for some features:

| Feature | Permission |
|---|---|
| Wake word, speech-to-text, voice ID | Microphone |
| Pilot mode, reading/clicking controls in other apps | Accessibility |
| "What's on my screen?", reading window contents | Screen Recording |
| Quitting apps politely, lock/restart via System Events | Automation |

Find them in **System Settings → Privacy & Security**. More detail on the
desktop app, its LaunchAgent login item and the differences from Windows is in
[`deploy/macos/README.md`](../../deploy/macos/README.md).

## See also

- [Full installer reference](install.md)
