#!/usr/bin/env python3
"""
webmon_gui.py - Web-based GUI for the webmon dark web page monitor.

One code base for prod and dev. Which one this is, the port, and where the
config / state / snapshots live all come from environment variables (normally
set in .env next to this file and loaded by the systemd service):

  WEBMON_ENV        prod (default) or dev. dev shows a DEV badge in the UI.
  WEBMON_PORT       default 5000
  WEBMON_HOST       default 0.0.0.0
  WEBMON_CONFIG     default ~/webmon_gui_config.json
  WEBMON_STATE      default ~/webmon_gui_state.json
  WEBMON_SNAPSHOTS  default ~/webmon_snapshots
  WEBMON_AUTOSTART  1 (default) starts monitoring on launch; 0 waits for the button
  WEBMON_DISCORD_STATE  default: next to WEBMON_STATE, ending _discord.json
  WEBMON_DEADLINES      default: next to WEBMON_STATE, ending _deadlines.json
  WEBMON_RLIVE_STATE    default: next to WEBMON_STATE, ending _rlive.json

Discord (1.6): webhook alerts need nothing extra. pillow (screenshot previews)
and discord.py (optional slash-command bot) are in requirements.txt. Setup
walkthrough: DISCORD_SETUP.md.

2.5.0: the code lives in the webmon/ package next to this file (one module
per job, see webmon/__init__.py) and the page in templates/index.html.
This file just starts it.

Install / update: see install.sh and update.sh. Requirements: requirements.txt,
then `playwright install chromium`.
"""

from webmon.web import main

if __name__ == "__main__":
    main()
