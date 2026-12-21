# macOS deployment: the Ultron desktop app

On Windows the desktop app is started by `Start Ultron.cmd`. On macOS there are
two equivalents:

## Start it

Double-click **`Start Ultron.command`** in the repository root (the first time,
Finder may ask you to confirm opening a script downloaded from the internet:
right-click → Open), or from a terminal:

```bash
.venv/bin/python -m ultron.ultron_desktop --open
```

That starts OmniRoute and the Ultron server in the background, shows the
**menu-bar icon** and the **floating orb**, and opens the HUD in its own
browser window (Chrome/Edge/Brave/Chromium/Arc if installed, otherwise your
default browser). Right-click the orb or the menu-bar icon for the same options
as on Windows: mute mic, private offline voice, start with the Mac, quit.

## Ultron.app and the release DMG

`Ultron.app` is a menu-bar accessory bundle (no Dock icon) that launches this
desktop app. Download `Ultron-<version>-macOS.dmg` from GitHub Releases, drag
**Ultron.app** to Applications, and open it. The bundle does not embed the
Python environment or Node modules; it runs the checkout you set up with
`uv sync ...` and `npm install` in the README.

- On first launch Ultron.app looks for `~/OpenUltron`, `~/Documents/OpenUltron`
  and a few other common clone locations, then asks you to choose the folder
  (the folder containing `Start Ultron.command`) and saves it in
  `~/.openjarvis/ultron-app-home`. Set `ULTRON_HOME` to skip the chooser.
- It adds `/opt/homebrew/bin`, `/usr/local/bin`, `~/.local/bin` and the latest
  nvm Node bin folder to `PATH` before starting, because Finder launches apps
  with a minimal `PATH`.
- Permissions (Microphone, Accessibility, Screen Recording, Automation) are
  attributed to **Ultron** when launched from the bundle, so grant them to
  Ultron in System Settings → Privacy & Security.
- If setup is missing it shows a dialog with the commands to run; its log is
  `~/.openjarvis/app-launch.log`.
- **Quit Ultron** in the menu-bar menu stops the server, HUD, microphone and
  the app cleanly (fixed in 1.2.0; earlier builds crashed in the audio thread
  and the watchdog reopened them).

Build the bundle and DMG locally (the output goes to `dist/`, which is
git-ignored):

```bash
./deploy/macos/build_app.sh            # -> dist/Ultron-1.2.0-macOS.dmg
```

The bundle is ad-hoc signed (`codesign --sign -`), not notarized; on another
Mac the first launch may need right-click → **Open**.

## Start at login

Right-click the orb or menu-bar icon → **Start with the Mac**. Ultron writes
`~/Library/LaunchAgents/com.openultron.desktop.plist` (the plist lives in this
folder as a template) and removes it again when you untick the option. It is
deliberately not loaded right away: the app you clicked it in is already
running, and `RunAtLoad` would start a second copy at the next login.

To install the template by hand, replace `__ROOT__`, `__PYTHON__` and
`__HOME__`, copy it to `~/Library/LaunchAgents/`, and run
`launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.openultron.desktop.plist`.
The launch log is `~/.openjarvis/desktop-launch.log`.

(The older `deploy/launchd/com.openjarvis.plist` is for the headless
`ultron serve` API server, not the desktop app.)

## Permissions (TCC)

macOS asks for each privacy permission the first time a feature needs it, and
attributes the grant to the *host* process. Running from source that is your
terminal app (Terminal, iTerm, VS Code…) or `Python`; if you launch by
double-clicking `Start Ultron.command`, it is Terminal.

| Feature | Permission | Where |
|---|---|---|
| Wake word, speech-to-text, dictation | **Microphone** | System Settings → Privacy & Security → Microphone |
| Pilot mode, driving apps, reading controls | **Accessibility** | System Settings → Privacy & Security → Accessibility |
| Reading the screen ("what's on my screen?"), reading other apps' UI | **Screen Recording** | System Settings → Privacy & Security → Screen Recording |
| Quitting apps politely, `System Events` lock/restart | **Automation** | System Settings → Privacy & Security → Automation |
| Thinking aloud, open/close apps, network | none | — |

If Pilot answers "needs desktop control", grant Accessibility to the terminal
or Python app, then restart Ultron. Without Screen Recording, `screencapture`
produces a black or empty image; without Automation, Ultron falls back to
`terminate()` when closing apps.

## What is different from Windows

- The orb and menu-bar item are native AppKit (`ultron_mac_ui.py`), not Tk + pystray.
- Pilot drives apps through the **Accessibility API + Quartz events**
  (`mac_desktop_control.py`) instead of Windows UI Automation.
- The floating "AI cursor" overlay is Windows-only; on macOS Pilot shows its
  status pill and otherwise moves the real pointer.
- Pilot stops on **Esc twice** (a global key-state poll) or when you move the
  mouse, exactly like on Windows.
- Offline spoken replies use the built-in `say` command (`ULTRON_SAY_VOICE`
  picks a voice); online replies still use Edge TTS.
- The HUD opens as a Chromium `--app` window (or a normal browser tab as a
  fallback); "float HUD" resizes it through the Accessibility API.
- Single-instance lock: `~/.openjarvis/desktop.lock` (`flock`), instead of a
  named Windows mutex.
- Launch-at-login is a LoginAgent plist in `~/Library/LaunchAgents`, instead
  of the `Run` registry key.
