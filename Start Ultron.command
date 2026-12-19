#!/bin/bash
# macOS launcher: double-click in Finder (or run from Terminal).
# Starts the background app if it is not running: menu-bar icon + floating orb
# (right-click either for options), then opens the HUD.
cd "$(dirname "$0")" || exit 1
if [ ! -x ".venv/bin/python" ]; then
  echo "Ultron is not installed yet. Run the setup steps in README.md first"
  echo "(uv sync --extra desktop --extra voice --extra ultron-desktop --extra browser)."
  read -r -p "Press Return to close..." _
  exit 1
fi
exec ".venv/bin/python" -m ultron.ultron_desktop --open
