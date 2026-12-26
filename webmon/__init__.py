"""webmon: the DKrypt dark web page monitor, split into modules in 2.5.0.

Start it with `python3 webmon_gui.py` (the systemd service does).

Modules:
  core              config, state, paths, version, logging, shared helpers
  engine            fetch / render pages, blocks, diff, the check loop
  telegram          Telegram, keyword matching, escalation, Home Assistant
  discord_out       Discord webhook alerts, status board, digest, tests
  deadlines         entry registry, deadline reminders, #deadlines board
  rlive             ransomware.live API, keyword watch, all-claims, country feed
  discord_channels  bot-made channels and "Set up Discord for me"
  records           victim records, facts, change types, crops, cards
  discord_bot       the optional discord.py bot: commands and buttons
  brief             2.6 morning brief
  race              2.6 head start (webmon vs ransomware.live), claims log
  board             2.8 live board for one group (#2027-board) and batch alerts
  backup            2.10 a second address, checked when the first one fails
  clients           2.15 Client Watch, watched posts and #client-watch
  incpost           2.16 a single INC post and its file list
  moves             2.9 change a site's address, keeping its data
  web               Flask dashboard, routes, in-app updater, main()
"""

# core first: every other module reads core's settings while it loads.
from webmon import core  # noqa: F401
