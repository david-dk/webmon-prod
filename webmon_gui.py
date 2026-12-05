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

Install / update: see install.sh and update.sh. Requirements: requirements.txt,
then `playwright install chromium`.
"""

import asyncio
import base64
import copy
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import unquote, urlparse

import requests
from bs4 import BeautifulSoup
from flask import Flask, jsonify, render_template_string, request

# ─────────────────────────────────────────────
# CONFIG & STATE
# ─────────────────────────────────────────────

# Version lives IN the script so the number can never disagree with the code
# that's actually running. Bump this when shipping a new build; version.txt is
# no longer read.
APP_VERSION = "2.4.1"

BASE_DIR = Path(__file__).resolve().parent


def _env(name, default):
    v = (os.environ.get(name) or "").strip()
    return v if v else default


ENV_NAME = _env("WEBMON_ENV", "prod").lower()
IS_DEV = ENV_NAME == "dev"
PORT = int(_env("WEBMON_PORT", "5000"))
HOST = _env("WEBMON_HOST", "0.0.0.0")
AUTOSTART = _env("WEBMON_AUTOSTART", "1") not in ("0", "false", "no", "off")
CONFIG_FILE = os.path.expanduser(_env("WEBMON_CONFIG", "~/webmon_gui_config.json"))
STATE_FILE = os.path.expanduser(_env("WEBMON_STATE", "~/webmon_gui_state.json"))
SNAPSHOT_DIR = os.path.expanduser(_env("WEBMON_SNAPSHOTS", "~/webmon_snapshots"))
# 1.6: Discord bookkeeping (forum thread IDs, status-board message ID, last
# digest date). Defaults to sit next to the state file, so a test copy run with
# its own WEBMON_STATE can never post into the live install's threads.
DISCORD_STATE_FILE = os.path.expanduser(_env(
    "WEBMON_DISCORD_STATE", os.path.splitext(STATE_FILE)[0] + "_discord.json"))
APP_LABEL = "DKrypt webmon [DEV]" if IS_DEV else "DKrypt webmon"
LOG_LINES = deque(maxlen=500)

os.makedirs(SNAPSHOT_DIR, exist_ok=True)

# NOTE: the on-disk config keeps "urls" as a plain list of strings so this
# dev build stays fully compatible with the production config format.
# Nicknames and pause state live in their own keys, so production (which
# merges DEFAULT_CONFIG with the file and ignores unknown keys) keeps working
# unchanged if you move this config over.
DEFAULT_CONFIG = {
    "urls": [],
    "nicknames": {},        # { url: "Nickname" }  - additive, optional
    "paused_urls": [],       # [ url, ... ]          - additive, optional
    "interval_seconds": 1800,
    "tor_proxy": "socks5h://127.0.0.1:9050",
    "text_only": True,
    "watch_selectors": [],
    # dev 1.39: .Toastify is INC's transient popup ("Success: got announcements.").
    # It appears or not depending on render timing, so it flapped in and out of
    # every diff. Killed globally; no other monitored site uses Toastify.
    "ignore_selectors": [".Toastify"],
    "telegram_enabled": False,
    "telegram_bot_token": "",
    "telegram_chat_id": "",
    # Keyword watch: high-priority alerts to a SEPARATE chat you don't mute.
    # Matched case-insensitively against newly-added content on active sites.
    "keyword_alerts_enabled": False,
    "keyword_chat_id": "",
    "keywords": [],
    # dev 1.38: wake-me-up path. On a keyword match, POST the hit to a Home
    # Assistant webhook so an automation can turn lights on / blast a speaker.
    # URL looks like: http://homeassistant.local:8123/api/webhook/<webhook_id>
    # (use the HA box's IP instead of .local if mDNS doesn't resolve here).
    "ha_webhook_enabled": False,
    "ha_webhook_url": "",
    # 1.6: seizure / takedown detection: phrases that appear on law-enforcement
    # seizure banners. Checked BEFORE the collapse guard, because a seizure
    # page is tiny and would otherwise be written off as a failed render.
    "ignore_paged_out": True,             # 2.4.1: oldest entries pushed to page 2 aren't "removed"
    "seizure_detection": True,
    "seizure_phrases": [
        "this hidden site has been seized",
        "this site has been seized",
        "this domain has been seized",
        "has been seized by",
        "seized as part of",
        "law enforcement operation",
        "operation cronos",
        "now under the control of",
    ],
    # ── 1.6: Discord (webhooks: no extra dependencies) ─────────────────────────
    "discord_enabled": False,
    "discord_webhook_url": "",            # main alerts (text channel OR forum channel)
    "discord_forum_threads": False,       # main webhook is a Forum channel: one thread per site
    "discord_group_channels": False,      # 1.8: ALSO post each alert to a bot-made channel per group
    "discord_channel_icons": True,        # 1.9: 🟢 active / ⏸ paused at the start of channel + thread names
    "discord_channel_down_icon": True,    # 1.9: 🔴 while a site is down (renames are rate-limited by Discord)
    "discord_deadline_channel": True,     # 1.9: bot makes #deadlines with a countdown board
    "discord_keyword_webhook_url": "",    # optional loud channel for keyword + seizure hits
    "discord_keyword_mention": "",        # role ID to ping, or "everyone" / "here"
    "discord_ops_webhook_url": "",        # optional: health / Tor / monitor alerts
    "discord_status_webhook_url": "",     # optional: live status board message
    "discord_digest_webhook_url": "",     # 2.3: optional: daily digest channel
    "discord_username": "DKrypt webmon",
    "discord_avatar_url": "",
    "discord_screenshots": True,          # cropped preview in the alert embed
    "discord_attach_full_screenshot": True,
    "discord_victim_cards": True,         # one card per new entry
    "discord_smart_alerts": True,         # 2.0: one card per victim, facts, change types, cropped screenshots
    "discord_alert_removals": True,       # alert when entries only disappear
    "discord_health_alerts": True,        # site down / recovered
    "discord_health_threshold": 3,        # failed checks in a row before "down"
    "discord_partial_load_notices": False,  # quiet note when the collapse guard skips a check
    "discord_monitor_state_alerts": True,  # monitor started / stopped
    "discord_tor_alerts": True,           # Tor went down / came back
    "discord_status_board": True,         # one message that is edited every cycle
    "discord_digest_enabled": False,      # daily summary
    "discord_digest_hour": 8,             # local hour (0-23) to send the digest
    # ── Discord bot (optional: pip install discord.py) ───────────────────
    "discord_bot_enabled": False,
    "discord_bot_token": "",
    "discord_bot_guild_id": "",           # your server ID: commands appear instantly
    "discord_bot_role_id": "",            # optional: only this role may use commands
    "discord_bot_alerts": True,           # 1.7: bot posts alerts itself, with buttons
    "discord_deadline_webhook_url": "",   # 1.7: optional channel for deadline reminders
    # ── 1.7: ransomware.live PRO API (free key from my.ransomware.live) ──
    "rlive_enabled": False,
    "rlive_api_key": "",
    "rlive_enrich": True,                 # "also on ransomware.live" lines on new-entry cards
    "rlive_keyword_watch": True,          # your Keyword Watch list, checked across every group
    "rlive_watch_keywords": [],           # 1.8: extra list just for the ransomware.live feed (/rlwatch)
    "rlive_poll_minutes": 30,             # 1.8: how often ransomware.live is checked (1-30)
    "rlive_country_feed": False,          # 1.8: post new victims in these countries to their own channel
    "rlive_global_feed": False,           # 2.1: every new claim on ransomware.live -> #all-claims
    "rlive_countries": "AU",
    "discord_country_webhook_url": "",    # used only if the bot can't create the country channel
    # dev 1.39: PRIORITY sites. Second, independent escalation path. Keywords
    # fire when a watched NAME appears anywhere; priority fires on ANY change to
    # a specific page you've flagged. Both land in the keyword chat + HA webhook.
    # Unlike keywords, priority has no fire-once: every update escalates.
    # Set per site (cfg["sites"][url]["priority"]) via the GUI button.
    "priority": False,
    # dev 1.39: JSON API mode. If a site sets "api_url", webmon fetches that
    # endpoint over Tor and diffs the decoded JSON instead of rendering the page
    # in a browser. For SPA leak sites this removes the whole class of spinner /
    # half-render false positives: there is no DOM to get lucky or unlucky with.
    "api_url": "",
    # Fields never included in the diff. "visits" ticks on every fetch, so it
    # would alert forever; the rest are ids, hashes and internals with no signal.
    "api_ignore_fields": ["visits", "password", "__v", "_id", "logo", "id"],
    # dev 1.3: render pages in a headless browser so JS / React sites
    # (e.g. INC disclosures) are seen. Falls back to plain requests on failure.
    "use_browser": True,
    "render_wait_selector": "",               # CSS selector to wait for before hashing (SPA sites)
    "render_wait_count_selector": "",         # repeating ROW selector; wait until N of these exist
    "render_wait_count": 0,                   # how many rows prove the list is populated (0 = off)
    "block_selectors": [],                    # per-site: each match = one content block (replaces leaf heuristic)
    "render_wait_until": "domcontentloaded",  # SPA-safe; use 'commit' if Tor is very slow
    "render_wait_timeout_ms": 45000,          # how long to wait for render_wait_selector
    "render_delay_ms": 1500,                  # extra settle time after render for client-side JS
    "screenshot_settle_timeout_ms": 15000,    # bounded network-idle wait before hashing/screenshot
    "render_stabilize_timeout_ms": 30000,     # wait for DOM to stop mutating (handles SPA spinners)
    "goto_timeout_ms": 120000,                # hard cap on the initial page navigation
    "render_attempts": 1,                     # how many times to retry a render before giving up
    "render_retry_delay_ms": 5000,            # wait between render attempts
    "render_min_blocks": 0,                   # absolute floor for "fully loaded" (0 = derive from baseline)
    "new_circuit_between_attempts": False,    # ask Tor for a fresh circuit between retries (needs control port)
    "tor_control_port": 9051,                 # Tor control port (for fresh circuits)
    "tor_control_password": "",               # control password, or "" to try cookie auth
    "wait_until_overrides": {},               # legacy per-site wait override (superseded by "sites")
    # Global ignore list (generic UI furniture). Site-specific noise lives under
    # "sites" so it can't affect other actors. Case-insensitive, trimmed.
    "ignore_text": [
        "Proof", "Encrypted", "Load more", "Views",
    ],
    # ── Per-site overrides ───────────────────────────────────────────────
    # Each key is a monitored URL. Any of these may be set per site and will
    # override the global value for THAT site only:
    #   wait_until, render_wait_selector, render_wait_count_selector,
    #   render_wait_count, block_selectors, render_wait_timeout_ms, render_delay_ms,
    #   render_stabilize_timeout_ms, goto_timeout_ms, screenshot_settle_timeout_ms,
    #   watch_selectors, text_only, and (extends the global) ignore_text /
    #   ignore_selectors.
    "sites": {
        # ── INC Ransom disclosures LIST (1.2: API mode) ─────────────────────
        # The page is a React SPA whose list arrives by XHR from a separate
        # API host (incbacg…). Rendering it over Tor was a lottery, and the UI
        # only shows 15 rows, so a new post pushed the oldest one onto page 2,
        # which read as a removal. 1.2 reads the API directly and asks for
        # 1000 rows (there were 879 on 13/11/2026), one block per victim.
        # Same endpoint ransomware.live's INC parser uses.
        # api_format "inc_list" keeps only name, country, publish status,
        # categories and the start of the write-up. View counts and other
        # volatile fields never reach the diff.
        "http://incblog6qu4y4mm4zvw5nrmue6qbwtgjsxpw6b7ixzssu36tsajldoad.onion/blog/disclosures": {
            "api_url": "http://incbacg6bfwtrlzwdbqc55gsfl763s3twdtwhp27dzuik6s6rwdcityd.onion"
                       "/api/v1/blog/get/announcements?page=1&perPage=1000",
            "api_format": "inc_list",
            "render_min_blocks": 100,   # a real response has hundreds; fewer = bad fetch
        },
        # ── PARTNERED HEALTH disclosure page ────────────────────────────────
        # Single post via the same API. Confirmed still live 13/11/2026 (row
        # 75 of 879, last touched 29/08/2026). updatedAt is the backstop: it
        # moves whenever INC touches the record. Priority: every change
        # escalates to the keyword channel + HA webhook.
        "http://incblog6qu4y4mm4zvw5nrmue6qbwtgjsxpw6b7ixzssu36tsajldoad.onion/blog/disclosures/6a6b75a95ae71db30c8b0b19": {
            "api_url": "http://incbacg6bfwtrlzwdbqc55gsfl763s3twdtwhp27dzuik6s6rwdcityd.onion"
                       "/api/v1/blog/get/announcement/6a6b75a95ae71db30c8b0b19",
            "priority": True,
        },
        # The NEW INC site ("INC | Blog", Next.js, post cards) needs no entry
        # here: it is recognised from the page itself. See SITE_PROFILES.
        # Interlock: server-rendered PHP, no JS list to wait for; commit is enough.
        # The "INTERLOCK" heading block flickers in/out between renders, so it
        # is ignored (exact whole-block match only; victim entries still show).
        "http://ebhmkoohccl45qesdbvrjqtyro2hmhkmh6vkyfyjjzfllm3ix72aqaid.onion/leaks.php": {
            "wait_until": "commit",
            "ignore_text": ["INTERLOCK"],
        },
        # Qilin: server-rendered PHP (Yii), names present in initial HTML, so no
        # count-wait/retry needed. But the victim NAME is <a class="item_box-title">
        # while the generic leaf heuristic grabs the sibling <p class="item_box-info">
        # (the INDUSTRY) instead, and it also picks up the per-victim file/size
        # stats ("0 files", "0.00 KB") that tick on re-uploads. Selecting the title
        # anchor fixes both: names become the content, stats drop out of the hash.
        "http://ijzn3sicrcy7guixkzjkib4ukbiilwc3xhnmby4mcbccnsd7j2rekvqd.onion/": {
            # Server-rendered PHP: names are in the initial HTML, so the browser
            # adds nothing but a 120s render timeout that logs a WARN every check.
            # Skip it and fetch directly. Trade-off: no screenshot for Qilin.
            "use_browser": False,
            "block_selectors": [
                "a.item_box-title",
            ],
        },
    },
}

# How many timestamped change entries to keep per site
HISTORY_LIMIT = 25
# 1.5: how many recent check results (up/down) to keep per site for the
# uptime strip on the Monitored Sites list.
UPTIME_CHECKS = 20
# Cap on number of changed blocks surfaced per diff (keeps alerts readable)
MAX_DIFF_BLOCKS = 40
# Cap on characters shown per changed block
MAX_BLOCK_CHARS = 600
# 1.6: keyword / priority hits remembered per site (feeds the Discord digest)
KEYWORD_LOG_LIMIT = 50

monitor_thread = None
monitor_running = False
monitor_lock = threading.Lock()
_next_check_at = None   # 1.6: epoch seconds of the next scheduled cycle (status board)

# Guard so the same URL isn't checked by two threads at once (a scheduled
# cycle overlapping a manual "Check Now" makes both fight over Tor and fail).
_inflight = set()
_inflight_lock = threading.Lock()


def _acquire_check(url):
    with _inflight_lock:
        if url in _inflight:
            return False
        _inflight.add(url)
        return True


def _release_check(url):
    with _inflight_lock:
        _inflight.discard(url)


# 1.2: keyword re-arm. The monitor loop holds its own copy of the state for a
# whole cycle and writes it back at the end, so a reset written straight to
# disk mid-cycle would be overwritten. Resets are written to disk now AND
# queued, and the queue is re-applied to any in-memory copy before it's saved.
_kw_resets = []          # [(time, keyword_lower or None for all, url or None for all)]
_kw_resets_lock = threading.Lock()


def _apply_kw_reset(state, kw, url):
    """Remove kw (None = every keyword) from keywords_fired on url (None =
    every site). Returns how many site entries changed."""
    changed = 0
    for u, entry in state.items():
        if url and u != url:
            continue
        fired = entry.get("keywords_fired") or []
        keep = [] if kw is None else [f for f in fired if f.strip().lower() != kw]
        if len(keep) != len(fired):
            entry["keywords_fired"] = keep
            changed += 1
    return changed


def apply_pending_kw_resets(state, loaded_at):
    """Re-apply resets made AFTER this state copy was loaded (older ones are
    already in it, and re-applying them could wipe a keyword that fired again
    since). Entries older than a day are dropped."""
    with _kw_resets_lock:
        _kw_resets[:] = [r for r in _kw_resets if r[0] > time.time() - 86400]
        pending = [r for r in _kw_resets if r[0] >= loaded_at]
    for _, kw, url in pending:
        _apply_kw_reset(state, kw, url)


def reset_keyword(kw=None, url=None):
    """Re-arm a fired keyword (or all of them) so it can alert again."""
    kwl = kw.strip().lower() if kw else None
    with _kw_resets_lock:
        _kw_resets.append((time.time(), kwl, url))
    state = load_state()
    n = _apply_kw_reset(state, kwl, url)
    save_state(state)
    return n


def tor_new_circuit(cfg):
    """Best-effort: ask Tor for fresh circuits via the control port so the next
    render doesn't reuse a stuck/slow circuit. Returns True on success. No-op
    (False) if the control port isn't enabled/reachable — retries then just
    reuse the current circuit, as before.
    """
    import socket
    host = "127.0.0.1"
    port = int(cfg.get("tor_control_port", 9051))
    password = cfg.get("tor_control_password", "")
    try:
        s = socket.create_connection((host, port), timeout=5)
        s.settimeout(5)

        def cmd(line):
            s.sendall((line + "\r\n").encode())
            return s.recv(2048).decode(errors="replace")

        if password:
            resp = cmd(f'AUTHENTICATE "{password}"')
        else:
            cookie_hex = ""
            for path in ("/run/tor/control.authcookie", "/var/run/tor/control.authcookie"):
                try:
                    with open(path, "rb") as fh:
                        cookie_hex = fh.read().hex()
                    break
                except Exception:
                    continue
            resp = cmd(f"AUTHENTICATE {cookie_hex}" if cookie_hex else "AUTHENTICATE")

        if not resp.startswith("250"):
            s.close()
            return False
        resp = cmd("SIGNAL NEWNYM")
        s.close()
        return resp.startswith("250")
    except Exception:
        return False


def read_version():
    return APP_VERSION


def add_log(level, msg):
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    entry = {"ts": ts, "level": level, "msg": msg}
    LOG_LINES.append(entry)
    print(f"[{ts}] [{level}] {msg}")


def _safe(fn, *args, **kwargs):
    """1.6: run a side-job (Discord alerts, status board) without letting it
    break a check."""
    try:
        return fn(*args, **kwargs)
    except Exception as e:
        add_log("WARN", f"{getattr(fn, '__name__', 'task')} failed: {e}")
        return None


def _in_background(fn, *args, **kwargs):
    threading.Thread(target=_safe, args=(fn, *args), kwargs=kwargs, daemon=True).start()


def load_config():
    if Path(CONFIG_FILE).exists():
        with open(CONFIG_FILE) as f:
            cfg = json.load(f)
        # 1.6: deepcopy so list/dict defaults are never shared (and mutated) across calls
        merged = {**copy.deepcopy(DEFAULT_CONFIG), **cfg}
        # Deep-merge the per-site block: start from the default settings for
        # each known site, then layer the user's saved overrides on top. This
        # lets new per-site defaults (e.g. INC's retry settings) reach an
        # existing config, while anything the user customised still wins.
        merged_sites = {}
        user_sites = cfg.get("sites") or {}
        for u, dflt in (DEFAULT_CONFIG.get("sites") or {}).items():
            merged_sites[u] = {**copy.deepcopy(dflt), **(user_sites.get(u) or {})}
        for u, uconf in user_sites.items():
            if u not in merged_sites:
                merged_sites[u] = uconf
        merged["sites"] = merged_sites
        # Defensive defaults for the additive keys
        merged.setdefault("nicknames", {})
        merged.setdefault("paused_urls", [])
        return merged
    return copy.deepcopy(DEFAULT_CONFIG)


def save_config(cfg):
    with open(CONFIG_FILE, "w") as f:
        json.dump(cfg, f, indent=2)


def load_state():
    if Path(STATE_FILE).exists():
        with open(STATE_FILE) as f:
            return json.load(f)
    return {}


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)


def nickname_for(cfg, url):
    return (cfg.get("nicknames", {}) or {}).get(url) or url


def url_to_filename(url):
    return hashlib.md5(url.encode()).hexdigest()


_SITE_EXTEND_KEYS = ("ignore_text", "ignore_selectors")


def effective_cfg(cfg, url):
    """Return the global config with this site's per-site overrides applied.

    Per-site scalar values (selectors, timeouts, wait mode) REPLACE the global
    default; per-site ignore lists EXTEND the global lists. This is what keeps a
    tweak for one threat-actor site from affecting the others: site-specific
    settings live under cfg["sites"][url], not in the shared globals.
    """
    site = (cfg.get("sites") or {}).get(url) or {}
    merged = dict(cfg)

    for k, v in site.items():
        if k in _SITE_EXTEND_KEYS:
            merged[k] = list(cfg.get(k, [])) + list(v)
        elif k == "wait_until":
            merged["render_wait_until"] = v
        else:
            merged[k] = v

    # Legacy: a URL listed in the old global wait_until_overrides still works,
    # unless the site block already set its own wait_until.
    if "wait_until" not in site:
        legacy = (cfg.get("wait_until_overrides") or {}).get(url)
        if legacy:
            merged["render_wait_until"] = legacy

    # A content-wait selector only makes sense per site; never inherit a global
    # one, or every other site would sit and wait for an element it never has.
    if "render_wait_selector" not in site:
        merged["render_wait_selector"] = ""

    # Same rule for the count wait: row selectors are site-specific by nature,
    # so a stray global value must never make other sites wait for INC's rows.
    if "render_wait_count_selector" not in site:
        merged["render_wait_count_selector"] = ""
        merged["render_wait_count"] = 0

    # Block selectors are also site-specific: a global one would replace the
    # generic leaf-block extraction on every site and silently blind them.
    if "block_selectors" not in site:
        merged["block_selectors"] = []

    # dev 1.39: api_url and priority are per-site by definition. A stray global
    # api_url would point every site at one endpoint; a global priority would
    # escalate every change on every site to the wake-me-up channel.
    if "api_url" not in site:
        merged["api_url"] = ""
    if "priority" not in site:
        merged["priority"] = False

    # 1.2: more per-site-only keys. A global value for any of these would
    # reshape every other site's extraction.
    for k, empty in (("api_format", ""), ("block_fields", []),
                     ("block_exclude_selectors", []), ("profile", "")):
        if k not in site:
            merged[k] = empty

    # An explicit profile on the site layers the profile's settings UNDER the
    # site's own overrides (site still wins).
    prof = SITE_PROFILES.get(site.get("profile") or "")
    if prof:
        for k, v in prof["settings"].items():
            if k not in site:
                merged[k] = v

    return merged


def render_page(url, cfg, screenshot_path=None):
    """Load a page in a headless browser so JavaScript-rendered content
    (React SPAs like the INC disclosures list) is present, and optionally
    save a full-page screenshot in the same pass. Returns the rendered HTML.

    Raises on failure so callers can fall back to a plain requests fetch.
    """
    from playwright.sync_api import sync_playwright
    # Use the proxy from config (dev 1.1 fix). Playwright wants socks5://,
    # not socks5h://, so normalise it.
    proxy = cfg.get("tor_proxy", "socks5h://127.0.0.1:9050").replace("socks5h", "socks5")
    launch_args = [f"--proxy-server={proxy}"] if is_onion(url) else []
    if is_onion(url):
        try:
            requests.get(url, proxies={"http": cfg["tor_proxy"], "https": cfg["tor_proxy"]},
                         timeout=120, headers={"User-Agent": "Mozilla/5.0"})
        except Exception:
            pass
    with sync_playwright() as p:
        browser = p.chromium.launch(args=launch_args)
        try:
            # Present as Tor Browser (Firefox ESR) rather than headless Chromium;
            # some onion apps / their data APIs behave differently otherwise.
            page = browser.new_page(
                viewport={"width": 1280, "height": 900},
                user_agent="Mozilla/5.0 (Windows NT 10.0; rv:115.0) Gecko/20100101 Firefox/115.0",
            )
            wait_until = cfg.get("render_wait_until", "domcontentloaded")
            page.goto(url, timeout=int(cfg.get("goto_timeout_ms", 120000)), wait_until=wait_until)

            # SPA sites (React/Vite, like INC) only render after their JS runs,
            # so waiting for 'load' can time out over Tor while assets hang.
            # Wait for the actual content selector instead when one is set;
            # that's what proves the page is really rendered.
            wait_sel = (cfg.get("render_wait_selector") or "").strip()
            if wait_sel:
                try:
                    page.wait_for_selector(wait_sel, timeout=int(cfg.get("render_wait_timeout_ms", 45000)))
                except Exception:
                    pass  # selector absent is expected on non-SPA sites; DOM-settle handles readiness

            # Count wait: existence of one element isn't proof the list loaded
            # (on INC, .announcement__container sits on EVERY row, so the wait
            # above fires on the first row while the rest are still streaming).
            # When a row selector + count are set for this site, poll until at
            # least that many rows exist before hashing / screenshotting.
            count_sel = (cfg.get("render_wait_count_selector") or "").strip()
            count_n = int(cfg.get("render_wait_count", 0) or 0)
            if count_sel and count_n > 0:
                try:
                    page.wait_for_function(
                        "([sel, n]) => document.querySelectorAll(sel).length >= n",
                        arg=[count_sel, count_n],
                        timeout=int(cfg.get("render_wait_timeout_ms", 45000)),
                    )
                except Exception:
                    pass  # bounded; the retry loop + collapse guard still protect the check
            page.wait_for_timeout(int(cfg.get("render_delay_ms", 1500)))

            # Let late content / lazy images finish before we hash and shoot.
            # Bounded on purpose: networkidle rarely fully settles over Tor, so
            # cap the wait and proceed regardless once the timeout is hit.
            try:
                page.wait_for_load_state(
                    "networkidle",
                    timeout=int(cfg.get("screenshot_settle_timeout_ms", 15000)),
                )
            except Exception:
                pass

            # Wait for the DOM to stop mutating. This is what handles the INC
            # spinner: when the loading ring is replaced by real rows, the
            # element count jumps, then settles. Selector-agnostic so it works
            # across sites. Bounded so a live-updating page can't hang it.
            try:
                cap = int(cfg.get("render_stabilize_timeout_ms", 30000))
                interval, need_stable, waited, stable, prev = 700, 2, 0, 0, -1
                while waited < cap:
                    count = page.evaluate("document.querySelectorAll('*').length")
                    if count == prev:
                        stable += 1
                        if stable >= need_stable:
                            break
                    else:
                        stable = 0
                    prev = count
                    page.wait_for_timeout(interval)
                    waited += interval
            except Exception:
                pass

            # 1.2: profile wait. A site with no count wait of its own may still
            # be a known layout (e.g. INC's new blog, added by URL in the GUI).
            # Its loading skeleton is static, so the DOM-settle above can finish
            # before any post arrives. If the page matches a profile and has
            # fewer than the profile's rows, wait for them now.
            if not count_sel:
                for pname, prof in SITE_PROFILES.items():
                    pset = prof["settings"]
                    psel = pset.get("render_wait_count_selector")
                    pn = int(pset.get("render_wait_count", 0) or 0)
                    if not psel or pn <= 0:
                        continue
                    try:
                        if not page.query_selector(prof["detect"]):
                            continue
                        page.wait_for_function(
                            "([sel, n]) => document.querySelectorAll(sel).length >= n",
                            arg=[psel, pn],
                            timeout=int(pset.get("render_wait_timeout_ms", 60000)),
                        )
                        page.wait_for_timeout(1500)   # let the rest of the list land
                    except Exception:
                        pass   # bounded; the retry loop + min-blocks guard handle it
                    break

            html = page.content()

            if screenshot_path:
                # This site pins content in a position:fixed, fixed-height,
                # overflow:scroll wrapper, so the document stays one screen
                # tall and full_page only grabs the frame. Return the wrapper
                # to normal flow so full_page captures everything.
                try:
                    page.add_style_tag(content="""
                        .container-wrapper {
                            position: static !important;
                            height: auto !important;
                            max-height: none !important;
                            overflow: visible !important;
                        }
                        html, body { height: auto !important; overflow: visible !important; }
                    """)
                    page.wait_for_timeout(800)   # let layout reflow / lazy images load
                except Exception:
                    pass
                page.screenshot(path=screenshot_path, full_page=True)
                save_boxes(page, screenshot_path)   # 2.0: where each line sits, for per-victim crops

            return html
        finally:
            browser.close()


def save_snapshot(url, html, cfg, do_screenshot=True):
    """Save HTML, extracted text, and (optionally) a screenshot for a URL.

    do_screenshot=False when the caller already rendered the page in the
    browser this cycle, so we don't launch a second browser pass.
    """
    fname = url_to_filename(url)
    # Save HTML
    with open(os.path.join(SNAPSHOT_DIR, fname + ".html"), "w", encoding="utf-8") as f:
        f.write(html)
    # Save extracted text so we can diff against it next time
    try:
        text = "\n".join(content_blocks(html, cfg))
        with open(os.path.join(SNAPSHOT_DIR, fname + ".txt"), "w", encoding="utf-8") as f:
            f.write(text)
    except Exception as e:
        add_log("WARN", f"Could not store text snapshot for {url}: {e}")
    # Take screenshot with Playwright (optional). API-mode sites have no page
    # to shoot, so never launch a browser for them.
    if do_screenshot and not cfg.get("api_url"):
        try:
            render_page(url, cfg, screenshot_path=os.path.join(SNAPSHOT_DIR, fname + ".png"))
            add_log("INFO", f"Screenshot saved for {nickname_label(url)}")
        except Exception as e:
            add_log("WARN", f"Screenshot failed (HTML still saved): {e}")


def nickname_label(url):
    """Small helper for log lines: 'Nickname (url)' or just url."""
    cfg = load_config()
    nick = (cfg.get("nicknames", {}) or {}).get(url)
    return f"{nick} ({url})" if nick else url


def load_snapshot(url):
    path = os.path.join(SNAPSHOT_DIR, url_to_filename(url) + ".html")
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            return f.read()
    return None


def load_text_snapshot(url):
    path = os.path.join(SNAPSHOT_DIR, url_to_filename(url) + ".txt")
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            return f.read()
    return None


def screenshot_path(url):
    return os.path.join(SNAPSHOT_DIR, url_to_filename(url) + ".png")


def has_screenshot(url):
    return os.path.exists(os.path.join(SNAPSHOT_DIR, url_to_filename(url) + ".png"))


# 1.5.6: keep the screenshots from the last few changes per site, so a change
# can be compared visually as well as by text. Oldest are purged as new ones
# arrive. Stored under SNAPSHOT_DIR/history/<site hash>/<timestamp>.png.
SHOT_HISTORY = 3
_SHOT_NAME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}\.png$")


def shot_history_dir(url):
    return os.path.join(SNAPSHOT_DIR, "history", url_to_filename(url))


def archive_screenshot(url, ts):
    """Copy the current screenshot into this site's history and purge old ones.

    Skips a screenshot that wasn't taken this check (a failed render leaves the
    previous image in place), so a history entry is never a stale picture.
    """
    src = os.path.join(SNAPSHOT_DIR, url_to_filename(url) + ".png")
    try:
        if not os.path.exists(src) or time.time() - os.path.getmtime(src) > 900:
            return
        d = shot_history_dir(url)
        os.makedirs(d, exist_ok=True)
        shutil.copy2(src, os.path.join(d, ts.replace(":", "-") + ".png"))
        for old in sorted(f for f in os.listdir(d) if _SHOT_NAME_RE.match(f))[:-SHOT_HISTORY]:
            os.remove(os.path.join(d, old))
    except Exception as e:
        add_log("WARN", f"Could not keep screenshot history for {url}: {e}")


def list_shot_history(url):
    """Newest first: [{"file": name, "ts": iso timestamp}]."""
    d = shot_history_dir(url)
    if not os.path.isdir(d):
        return []
    out = []
    for f in sorted((f for f in os.listdir(d) if _SHOT_NAME_RE.match(f)), reverse=True):
        day, clock = f[:-4].split("T")
        out.append({"file": f, "ts": f"{day}T{clock.replace('-', ':')}"})
    return out[:SHOT_HISTORY]


# ─────────────────────────────────────────────
# MONITOR ENGINE
# ─────────────────────────────────────────────

def is_onion(url):
    try:
        return urlparse(url).hostname.endswith(".onion")
    except Exception:
        return False


def fetch_url(url, cfg):
    proxies = {}
    if is_onion(url):
        proxies = {"http": cfg["tor_proxy"], "https": cfg["tor_proxy"]}
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; rv:109.0) Gecko/20100101 Firefox/115.0"}
    resp = requests.get(url, headers=headers, proxies=proxies, timeout=120)
    resp.raise_for_status()
    return resp.text


# Elements that change on every fetch on common leak-site templates but carry
# no real signal: the "time till publication" countdown and the page view
# counter. These are ALWAYS stripped before hashing/diffing so the monitor only
# fires on genuine updates (e.g. data actually being posted). Add your own here.
ALWAYS_IGNORE_SELECTORS = [
    ".timer_publicated",   # whole "Time till publication:" row (label + timer)
    ".countdown-timer",    # the "2h : 22m" countdown itself (fallback)
    # 1.2 backstop for INC's new blog if its profile ever stops matching:
    ".lc-views",                    # "348 views" counter on each post card
    '[class*="PostCard__Views"]',
    '[class*="PhotoGallery__Counter"]',   # "1 / 21" image counter
]


def strip_volatile(soup):
    """Remove known volatile, no-signal elements before hashing/diffing."""
    for sel in ALWAYS_IGNORE_SELECTORS:
        for tag in soup.select(sel):
            tag.decompose()
    # View counter: the number sits as loose text next to an eye icon, so it
    # can't be hit by a plain CSS selector. Find the block via its icon image.
    for img in soup.select("img.item_box__icon"):
        if "eye.png" in (img.get("src") or "").lower():
            parent = img.find_parent(class_="item_box-info__item")
            if parent:
                parent.decompose()
    # CSRF tokens regenerate on every request (only matters in full-HTML mode)
    for sel in ('meta[name="csrf-token"]', 'meta[name="csrf-param"]'):
        for tag in soup.select(sel):
            tag.decompose()
    return soup


# ─────────────────────────────────────────────
# JSON API MODE (dev 1.39)
# ─────────────────────────────────────────────
# Some leak sites are React SPAs whose content arrives by XHR. Rendering them is
# a lottery: a slow circuit gives you an empty shell, the shell gets stored as
# the baseline, and the next good render looks like the whole page was just
# added. Fetching the site's own JSON endpoint instead removes the lottery.
# The request either returns data or raises, and there is no half-loaded state.

_BOXDRAW_RE = re.compile(r"^[\s\u2500-\u257F\u2580-\u259F\u25A0-\u25FF=_*~^-]+$")


def fetch_api(url, cfg):
    """GET a JSON endpoint (over Tor for .onion) and return the parsed object."""
    proxies = {}
    if is_onion(url):
        proxies = {"http": cfg["tor_proxy"], "https": cfg["tor_proxy"]}
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; rv:115.0) Gecko/20100101 Firefox/115.0",
        "Accept": "application/json",
    }
    resp = requests.get(url, headers=headers, proxies=proxies,
                        timeout=int(cfg.get("goto_timeout_ms", 120000)) / 1000)
    resp.raise_for_status()
    return resp.text


def _api_decode(value):
    """These APIs return percent-encoded text ("PARTNERED%20HEALTH%20GROUP").
    Decode it so alerts are readable, and fall back to the raw string if it
    isn't actually encoded."""
    try:
        return unquote(str(value)).replace("\r", "").strip()
    except Exception:
        return str(value).strip()


def _api_scalar(key, value):
    """Render one leaf value. Epoch-millisecond timestamps become readable
    dates, which matters because updatedAt is the backstop signal: it moves
    whenever the actor touches the record, whatever else they changed."""
    if isinstance(value, bool) or value is None:
        return str(value)
    if isinstance(value, int) and key.lower().endswith("at") and value > 10**11:
        try:
            return datetime.fromtimestamp(value / 1000).strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            return str(value)
    if isinstance(value, (int, float)):
        return str(value)
    return _api_decode(value)


def _api_flatten(node, path, ignore, out):
    """Flatten JSON into "field: value" strings, one per leaf.

    Lists are deliberately NOT indexed. If items were keyed by position, adding
    one entry at the top would shift every index and the whole list would read
    as changed. Without indices, an insert anywhere is exactly one added block,
    which is what makes "they added one file" show up as one line in Telegram.
    """
    if isinstance(node, dict):
        for k, v in node.items():
            if k.lower() in ignore:
                continue
            _api_flatten(v, f"{path}.{k}" if path else k, ignore, out)
    elif isinstance(node, list):
        for v in node:
            if isinstance(v, (dict, list)):
                parts = []
                _api_flatten(v, "", ignore, parts)
                if parts:
                    out.append(f"{path}: " + " | ".join(parts))
            else:
                out.append(f"{path}: {_api_scalar(path, v)}")
    else:
        out.append(f"{path}: {_api_scalar(path.split('.')[-1], node)}")


def _inc_date(ms):
    """INC's leakAt. Real dates are epoch ms; unpublished posts carry a
    placeholder in year 1111/1112, which reads as 'date not set'."""
    try:
        d = datetime.fromtimestamp(int(ms) / 1000)
    except Exception:
        return "date not set"
    return "date not set" if d.year < 2000 else f"published {d:%Y-%m-%d}"


def inc_list_blocks(payload):
    """One block per INC victim from /announcements:
    "Name (CC) | published 2026-11-12 | Encrypted, Proof | first 300 chars".
    Name first so keyword matches and alerts read naturally. Deliberately
    leaves out views, ids, revenue, updatedAt and the total count, so only a
    new post, a removal, or an edit to what's shown counts as a change. A post
    going from 'date not set' to 'published' shows as that row changing."""
    rows = payload.get("announcements") if isinstance(payload, dict) else payload
    blocks, seen = [], set()
    for a in rows or []:
        if not isinstance(a, dict):
            continue
        comp = a.get("company") or {}
        name = _api_decode(comp.get("company_name") or "").strip() or "(no name)"
        cc = _api_decode(comp.get("country") or "").strip()
        cats = ", ".join(_api_decode(c) for c in (a.get("categories") or []))
        desc = a.get("description") or ""
        if isinstance(desc, list):
            desc = " ".join(_api_decode(x) for x in desc)
        else:
            desc = _api_decode(desc)
        desc = _WS_RE.sub(" ", desc).strip()
        if len(desc) > 300:
            desc = desc[:300] + "…"
        parts = [f"{name} ({cc})" if cc else name, _inc_date(a.get("leakAt"))]
        if cats:
            parts.append(cats)
        if desc:
            parts.append(desc)
        b = " | ".join(parts)
        if b not in seen:
            seen.add(b)
            blocks.append(b)
    return blocks


def api_blocks(raw, cfg):
    """Turn a stored JSON response into diffable content blocks."""
    if not raw:
        return []
    if raw.lstrip()[:1] not in ("{", "["):
        return []   # a stored HTML snapshot from before API mode: no blocks
    try:
        data = json.loads(raw)
    except Exception as e:
        add_log("WARN", f"API response was not valid JSON: {e}")
        return []
    # Unwrap the usual envelope so the API's own status line ("Success: got
    # announcement.") never enters the diff. That message was the single
    # biggest source of phantom changes before 1.39.
    if isinstance(data, dict) and "payload" in data:
        data = data["payload"]

    if cfg.get("api_format") == "inc_list":
        return inc_list_blocks(data)

    ignore = {str(k).lower() for k in cfg.get("api_ignore_fields", [])}
    ignore_text = {s.strip().lower() for s in cfg.get("ignore_text", []) if s.strip()}

    raw_blocks = []
    _api_flatten(data, "", ignore, raw_blocks)

    blocks, seen = [], set()
    for b in raw_blocks:
        b = _WS_RE.sub(" ", b).strip()
        body = b.split(":", 1)[-1].strip()
        # Drop empty fields, ASCII-art rules from the write-up, and anything on
        # the ignore list. Keeps the diff to lines a human would call content.
        # ignore_text is matched against the WHOLE block ("field: value"), not
        # the bare value. The global list exists for HTML page furniture, and
        # it contains "Proof" - matching on the value alone would silently
        # swallow this site's categories field, which is real signal.
        if (len(b) < 3 or not body or _BOXDRAW_RE.match(body)
                or b.lower() in ignore_text or b in seen):
            continue
        seen.add(b)
        blocks.append(b)
    return blocks


def content_blocks(raw, cfg):
    """Blocks for a stored response: JSON in API mode, HTML otherwise."""
    if cfg.get("api_url"):
        return api_blocks(raw, cfg)
    return segment_blocks(raw, with_profile(cfg, raw))


def extract_content(html, cfg):
    """Flat text used for the change hash (preserves original detection behaviour)."""
    # API mode: hash exactly the blocks the diff compares, so volatile fields
    # (visits) can't move the hash and re-fire a check with an empty diff.
    if cfg.get("api_url"):
        return "\n".join(api_blocks(html, cfg))
    cfg = with_profile(cfg, html)
    # When a site defines block_selectors, the blocks ARE the content: hash
    # exactly what the diff compares. This keeps the hash stable against page
    # furniture (e.g. INC's per-row view counters) that plain get_text includes.
    if cfg.get("block_selectors"):
        return "\n".join(segment_blocks(html, cfg))
    soup = BeautifulSoup(html, "html.parser")
    for sel in cfg.get("ignore_selectors", []):
        for tag in soup.select(sel):
            tag.decompose()
    strip_volatile(soup)
    selectors = cfg.get("watch_selectors", [])
    if selectors:
        parts = []
        for sel in selectors:
            for tag in soup.select(sel):
                parts.append(tag.get_text(separator=" ", strip=True) if cfg["text_only"] else str(tag))
        return "\n".join(parts)
    if cfg["text_only"]:
        return soup.get_text(separator=" ", strip=True)
    return str(soup)


# Block-level segmentation + smart diff
# ─────────────────────────────────────────────
BLOCK_TAGS = [
    "p", "li", "tr", "td", "article", "section", "blockquote",
    "h1", "h2", "h3", "h4", "h5", "h6", "dd", "dt", "figcaption", "div",
]
_NOISE_RE = re.compile(r"^[\s\d:.\-/|,]+$")  # pure numbers / dates / separators
_REL_TIME_RE = re.compile(
    r"\b\d+\s+(second|minute|hour|day|week|month|year)s?\s+ago\b", re.I
)
# City-clock widgets. Some sites render the city and the time as ONE block
# ("New York 01:03 am"); others split them into two blocks ("New York" +
# "06:11 am"). Catch both: the combined form, and a standalone time.
_CLOCK_RE = re.compile(r"^[A-Za-z .'/-]+\s+\d{1,2}:\d{2}\s*(am|pm)?$", re.I)
_TIME_ONLY_RE = re.compile(r"^\d{1,2}:\d{2}(:\d{2})?\s*(am|pm)?$", re.I)
# Per-entry view counters ("Views 1698") tick on every fetch on leak-site
# templates and would otherwise flag as changes forever.
_VIEWS_RE = re.compile(
    r"^("
    r"views?\s*[:\-]?\s*[\d.,]+\s*[km]?"                 # "Views 1698", "views: 1.2k"
    r"|[\d.,]+\s*[km]?\s*views?"                          # "1698 views", "1.2k views"
    r"|[\U0001F440\U0001F441\u2764\U0001F525]\ufe0f?\s*[\d.,]+\s*[km]?"  # eye/heart/fire icon + number
    r")$",
    re.I,
)
_WS_RE = re.compile(r"\s+")


def _is_noise_block(text):
    return bool(
        _NOISE_RE.match(text)
        or _REL_TIME_RE.search(text)
        or _CLOCK_RE.match(text)
        or _TIME_ONLY_RE.match(text)
        or _VIEWS_RE.match(text)
    )


# ─────────────────────────────────────────────
# SITE PROFILES (1.2)
# ─────────────────────────────────────────────
# A profile is a bundle of per-site settings for a known site LAYOUT,
# recognised from the page itself rather than from its URL. That way a site
# that moves to a new onion address keeps working, and you can add it in the
# GUI without editing any config.
#
# Applied automatically when the page matches "detect" and the site has no
# explicit block_selectors / api_url of its own. Can also be forced with
# "profile": "<name>" in that site's entry under "sites".
SITE_PROFILES = {
    # INC's new blog ("INC | Blog", Next.js + styled-components, Nov 2026).
    # Each post is <a class="PostCard__Card-…"> with a title (victim name),
    # an excerpt, and a footer with the date and a view counter. The view
    # counter ticks on every visit, which is what made the generic extractor
    # report "changes" every check. Only title + excerpt are compared, joined
    # into ONE block per post, so a new post is one added line. Class names
    # carry a build hash suffix (PostCard__Title-sc-4cca6cad-3), so selectors
    # match the stable prefix only and survive a redeploy.
    "inc_news": {
        "label": "INC blog (post cards)",
        "hint": 'aria-label="Incorporated"',
        "detect": 'nav[class*="SiteHeader__Nav"] span[aria-label="Incorporated"]',
        "settings": {
            "block_selectors": ['a[class*="PostCard__Card"]'],
            "block_fields": ['[class*="PostCard__Title"]', '[class*="PostCard__Excerpt"]'],
            "render_wait_count_selector": 'a[class*="PostCard__Card"]',
            "render_wait_count": 5,
            "render_wait_timeout_ms": 60000,
            "render_min_blocks": 5,      # the loading skeleton has 0 cards
            "render_attempts": 3,
            "render_retry_delay_ms": 12000,
            "new_circuit_between_attempts": True,
        },
    },
}


def detect_profile(html):
    """Name of the SITE_PROFILES entry this page matches, or ""."""
    if not html or html.lstrip()[:1] in ("{", "["):
        return ""
    candidates = [n for n, p in SITE_PROFILES.items() if p["hint"] in html]
    if not candidates:
        return ""
    soup = BeautifulSoup(html, "html.parser")
    for n in candidates:
        if soup.select_one(SITE_PROFILES[n]["detect"]):
            return n
    return ""


def with_profile(cfg, html):
    """cfg with an auto-detected profile applied, if the site doesn't already
    define its own extraction."""
    if cfg.get("api_url") or cfg.get("block_selectors") or cfg.get("profile"):
        return cfg
    name = detect_profile(html)
    if not name:
        return cfg
    return {**cfg, **SITE_PROFILES[name]["settings"], "profile": name}


def format_signature(cfg):
    """Fingerprint of HOW a site's content is extracted. When it changes (API
    mode switched on, a profile detected, new selectors) the old baseline is in
    a different block format, and diffing across it would report the whole
    page as changed. process_url re-baselines quietly instead."""
    parts = [cfg.get("api_url") or "", cfg.get("api_format") or "",
             cfg.get("profile") or "",
             json.dumps(cfg.get("block_selectors") or []),
             json.dumps(cfg.get("block_fields") or [])]
    return hashlib.sha1("\x1f".join(parts).encode()).hexdigest()[:12]


def segment_blocks(html, cfg):
    """Break a page into meaningful text blocks (posts, rows, paragraphs).

    A new forum post / listing is typically one block, so comparing block
    sets between checks surfaces genuinely new content instead of a wall of
    text. Respects ignore_selectors and watch_selectors when present.
    """
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    for sel in cfg.get("ignore_selectors", []):
        for t in soup.select(sel):
            t.decompose()
    strip_volatile(soup)

    roots = []
    for sel in cfg.get("watch_selectors", []):
        roots.extend(soup.select(sel))
    if not roots:
        roots = [soup]

    ignore_text = {s.strip().lower() for s in cfg.get("ignore_text", []) if s.strip()}

    # Per-site explicit blocks: each matched element is one block. This replaces
    # the generic leaf-div heuristic for sites whose real content lives in
    # elements the heuristic can't reach (e.g. INC's victim names are plain
    # <span>s inside divs that also hold category icons, so no leaf div ever
    # contains them). No line-split fallback on purpose: an empty result here
    # means the list didn't render, which is exactly what the retry loop and
    # collapse guard need to see.
    block_sels = cfg.get("block_selectors") or []
    if block_sels:
        fields = cfg.get("block_fields") or []
        excludes = cfg.get("block_exclude_selectors") or []
        blocks, seen = [], set()
        for sel in block_sels:
            for el in soup.select(sel):
                for ex in excludes:
                    for t in el.select(ex):
                        t.decompose()
                if fields:
                    # 1.2: build the block from named parts only (e.g. title +
                    # excerpt), so footers like view counters never get in.
                    parts = []
                    for f in fields:
                        sub = el.select_one(f)
                        if sub:
                            t = _WS_RE.sub(" ", sub.get_text(separator=" ", strip=True)).strip()
                            if t:
                                parts.append(t)
                    text = " | ".join(parts)
                else:
                    text = _WS_RE.sub(" ", el.get_text(separator=" ", strip=True)).strip()
                if (len(text) < 3 or _is_noise_block(text)
                        or text.lower() in ignore_text or text in seen):
                    continue
                seen.add(text)
                blocks.append(text)
        return blocks

    blocks = []
    seen = set()
    for root in roots:
        for el in root.find_all(BLOCK_TAGS):
            # Only keep leaf-ish blocks (no nested block children) to avoid
            # counting a post and its container as two separate items.
            if el.find(BLOCK_TAGS):
                continue
            text = _WS_RE.sub(" ", el.get_text(separator=" ", strip=True)).strip()
            if (len(text) < 3 or _is_noise_block(text)
                    or text.lower() in ignore_text or text in seen):
                continue
            seen.add(text)
            blocks.append(text)

    # Fallback: nothing structural found, split on lines
    if not blocks:
        flat = soup.get_text(separator="\n", strip=True)
        for line in flat.split("\n"):
            line = _WS_RE.sub(" ", line).strip()
            if (len(line) >= 3 and not _is_noise_block(line)
                    and line.lower() not in ignore_text and line not in seen):
                seen.add(line)
                blocks.append(line)
    return blocks


# 1.6.2: live countdown timers ("Time remaining: 0d 17h 51m 55s", "17h 51m",
# "02:14:09") tick on every check, so the same line looked new every time.
# They're masked for COMPARISON only: the block text shown in alerts is
# unchanged, and a real change elsewhere in the line (e.g. a new publication
# deadline date) still counts as a change.
_DUR = r"(?:{n}\s*(?:d|days?)\b[\s:,]*)?(?:{n}\s*(?:h|hrs?|hours?)\b[\s:,]*)?(?:{n}\s*(?:m|mins?|minutes?)\b[\s:,]*)?(?:{n}\s*(?:s|secs?|seconds?)\b)?".format(n=r"\d+")
_COUNTDOWN_RE = re.compile(
    r"(?<![\w:])(?=\d+\s*(?:d|days?|h|hrs?|hours?|m|mins?|minutes?)\b[\s:,]*\d)" + _DUR  # 0d 17h 51m 55s
    + r"|\b\d{1,3}:\d{2}:\d{2}\b",                                                     # 17:51:55 style
    re.I,
)


def _normalize(block):
    block = _REL_TIME_RE.sub("<time> ago", block)
    block = _COUNTDOWN_RE.sub("<countdown>", block)
    return block.strip().lower()


def _clip(text):
    return text if len(text) <= MAX_BLOCK_CHARS else text[:MAX_BLOCK_CHARS] + " …"


def compute_change(old_blocks, new_blocks):
    """Return {added, removed, truncated} comparing two block lists."""
    old_norm = {_normalize(b) for b in old_blocks}
    new_seen = {}
    for b in new_blocks:
        new_seen.setdefault(_normalize(b), b)
    old_seen = {}
    for b in old_blocks:
        old_seen.setdefault(_normalize(b), b)

    added = [orig for norm, orig in new_seen.items() if norm not in old_norm]
    removed = [orig for norm, orig in old_seen.items() if norm not in new_seen]

    truncated = False
    if len(added) > MAX_DIFF_BLOCKS:
        added = added[:MAX_DIFF_BLOCKS]
        truncated = True
    if len(removed) > MAX_DIFF_BLOCKS:
        removed = removed[:MAX_DIFF_BLOCKS]
        truncated = True

    return {
        "added": [_clip(b) for b in added],
        "removed": [_clip(b) for b in removed],
        "truncated": truncated,
    }


def content_hash(content):
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def detect_seizure(cfg, old_blocks, new_blocks):
    """Look for law-enforcement seizure banner phrases.

    Returns (new_hits, present): phrases that are on the page now but were not
    before, and whether any phrase is on the page at all (used to re-arm).
    """
    phrases = [p.strip().lower() for p in cfg.get("seizure_phrases", []) if p and p.strip()]
    if not phrases:
        return [], False
    new_text = "\n".join(new_blocks).lower()
    old_text = "\n".join(old_blocks).lower()
    present = [p for p in phrases if p in new_text]
    new_hits = [p for p in present if p not in old_text]
    return new_hits, bool(present)


# ─────────────────────────────────────────────
# TELEGRAM
# ─────────────────────────────────────────────

def _tg_escape(s):
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def send_telegram(cfg, message, chat_id=None):
    """Send a text message. chat_id defaults to the normal alert chat; pass one
    explicitly to route somewhere else (e.g. the keyword-alert channel)."""
    target = chat_id or cfg.get("telegram_chat_id")
    if not cfg.get("telegram_enabled") or not cfg.get("telegram_bot_token") or not target:
        return False, "Telegram not configured"
    token = cfg["telegram_bot_token"]
    chat_id = target
    api_url = f"https://api.telegram.org/bot{token}/sendMessage"
    try:
        r = requests.post(api_url, json={"chat_id": chat_id, "text": message, "parse_mode": "HTML"}, timeout=15)
        data = r.json()
        if data.get("ok"):
            return True, "Message sent"
        return False, data.get("description", "Unknown error")
    except Exception as e:
        return False, str(e)


def _png_dimensions(path):
    """Read (width, height) from a PNG header. Avoids needing PIL."""
    try:
        with open(path, "rb") as f:
            head = f.read(24)
        if len(head) < 24 or head[:8] != b"\x89PNG\r\n\x1a\n":
            return None
        return int.from_bytes(head[16:20], "big"), int.from_bytes(head[20:24], "big")
    except Exception:
        return None


def _tg_upload(cfg, method, field, caption, path):
    """POST an image file to a Telegram method (sendPhoto or sendDocument)."""
    token = cfg["telegram_bot_token"]
    chat_id = cfg["telegram_chat_id"]
    api_url = f"https://api.telegram.org/bot{token}/{method}"
    try:
        with open(path, "rb") as fh:
            r = requests.post(
                api_url,
                data={"chat_id": chat_id, "caption": caption[:1024], "parse_mode": "HTML"},
                files={field: ("screenshot.png", fh, "image/png")},
                timeout=60,
            )
        data = r.json()
        if data.get("ok"):
            return True, "sent"
        return False, data.get("description", "Unknown error")
    except Exception as e:
        return False, str(e)


def send_telegram_photo(cfg, caption, url):
    """Send the screenshot to Telegram. Very tall or very wide screenshots
    (full-page leak-site captures) exceed Telegram's sendPhoto limits
    (width + height must be < 10000, aspect ratio < ~20:1), which returns
    PHOTO_INVALID_DIMENSIONS. Those are sent as a document instead, which has
    no dimension limit, so the image still arrives. Caption is short by design
    (Telegram caps captions ~1024 chars); the change text goes as a separate
    message so long diffs are not truncated.
    """
    if not cfg.get("telegram_enabled") or not cfg.get("telegram_bot_token") or not cfg.get("telegram_chat_id"):
        return False, "Telegram not configured"
    path = os.path.join(SNAPSHOT_DIR, url_to_filename(url) + ".png")
    if not os.path.exists(path):
        return send_telegram(cfg, caption)

    # Decide up front whether the image is within photo limits.
    dims = _png_dimensions(path)
    as_photo = True
    if dims:
        w, h = dims
        ratio = max(w, h) / max(1, min(w, h))
        if (w + h) > 10000 or ratio > 20:
            as_photo = False

    if as_photo:
        ok, detail = _tg_upload(cfg, "sendPhoto", "photo", caption, path)
        if ok:
            return True, "Photo sent"
        # If Telegram rejected the dimensions, fall through and retry as a
        # document. For any other error we also try a document as a last resort.

    ok, detail = _tg_upload(cfg, "sendDocument", "document", caption, path)
    if ok:
        return True, "Document sent (screenshot too large for photo)"
    return False, detail


def format_diff_for_telegram(name, url, diff):
    """Build a readable, escaped, length-capped change message."""
    lines = [f"🔔 <b>Change detected: {_tg_escape(name)}</b>", f"URL: {_tg_escape(url)}",
             f"Time: {datetime.now().isoformat(timespec='seconds')}", ""]
    if diff["added"]:
        lines.append("<b>New content:</b>")
        for b in diff["added"]:
            lines.append("+ " + _tg_escape(b))
        lines.append("")
    if diff["removed"]:
        lines.append("<b>Removed:</b>")
        for b in diff["removed"]:
            lines.append("- " + _tg_escape(b))
    if diff["truncated"]:
        lines.append("")
        lines.append("(change list truncated)")
    msg = "\n".join(lines)
    return msg[:3900]


def match_keywords(blocks, keywords):
    """Return [(keyword, block)] for every keyword found in the given blocks.

    Case-insensitive substring match, so "partnered health" matches
    "Partnered Health LLC" and "partneredhealth" matches
    "www.partneredhealth.com". Matches run over NEW blocks only, so an alert
    means "this just appeared", not "this is still on the page".
    """
    hits = []
    for kw in keywords:
        k = (kw or "").strip().lower()
        if not k:
            continue
        for b in blocks:
            if k in (b or "").lower():
                hits.append((kw, b))
                break   # one hit per keyword is enough
    return hits


def notify_escalation(cfg, url, diff, hits, reason):
    """Send ONE high-priority alert to the dedicated keyword chat.

    dev 1.39: two independent things can escalate a change.
      "keyword"  - a watched name appeared in new content on any site
      "priority" - any change at all on a site flagged priority
    If both fire on the same check the alert is still sent once, labelled with
    both, so a priority page that also matches a keyword can't double-ping you.
    """
    chat = (cfg.get("keyword_chat_id") or "").strip()
    if not chat:
        return False, "No keyword chat configured"
    name = nickname_for(cfg, url)
    kw_list = ", ".join(sorted({h[0] for h in hits})) if hits else ""

    if reason == "keyword":
        header = f"🚨🚨 <b>KEYWORD MATCH: {_tg_escape(kw_list)}</b>"
    elif reason == "priority":
        header = f"🚨🚨 <b>PRIORITY SITE UPDATED: {_tg_escape(name)}</b>"
    else:
        header = (f"🚨🚨 <b>PRIORITY SITE UPDATED + KEYWORD MATCH: "
                  f"{_tg_escape(kw_list)}</b>")

    lines = [
        header, "",
        f"Site: <b>{_tg_escape(name)}</b>",
        f"URL: {_tg_escape(url)}",
        f"Time: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        "",
    ]
    if hits:
        lines.append("<b>Matched in new content:</b>")
        for kw, block in hits:
            lines.append(f"• {_tg_escape(block)}")
        lines.append("")
    if diff and diff.get("added"):
        lines.append("<b>New content:</b>")
        for b in diff["added"]:
            lines.append("+ " + _tg_escape(b))
        lines.append("")
    if diff and diff.get("removed"):
        lines.append("<b>Removed:</b>")
        for b in diff["removed"]:
            lines.append("- " + _tg_escape(b))
    msg = "\n".join(lines)[:3900]
    return send_telegram(cfg, msg, chat_id=chat)


def notify_ha_webhook(cfg, url, hits, test=False, reason="keyword_match", diff=None):
    """POST a keyword hit to the Home Assistant webhook (wake-me-up path).

    HA webhooks need no auth token, the webhook id IS the secret, so keep the
    URL private. Sent as JSON so the automation can read trigger.json fields.
    Plain LAN request, deliberately not routed through Tor.
    """
    if not cfg.get("ha_webhook_enabled") and not test:
        return False, "HA webhook disabled"
    ha_url = (cfg.get("ha_webhook_url") or "").strip()
    if not ha_url:
        return False, "No HA webhook URL configured"
    name = nickname_for(cfg, url) if url else "webmon"
    payload = {
        "event": "test" if test else reason,
        "site": name,
        "url": url or "",
        "keywords": sorted({k for k, _ in hits}) if hits else [],
        "matches": [{"keyword": k, "block": b} for k, b in (hits or [])],
        # dev 1.39: priority sites escalate with no keyword, so the automation
        # needs the change itself to have something to announce out loud.
        "added": (diff or {}).get("added", []),
        "removed": (diff or {}).get("removed", []),
        "time": datetime.now().isoformat(timespec="seconds"),
    }
    try:
        r = requests.post(ha_url, json=payload, timeout=10)
        if r.status_code == 200:
            return True, "HA webhook fired"
        return False, f"HA returned HTTP {r.status_code}"
    except Exception as e:
        return False, str(e)


def notify_change(cfg, url, diff):
    """Send screenshot + named change text to Telegram."""
    name = nickname_for(cfg, url)
    caption = f"🔔 <b>Change detected: {_tg_escape(name)}</b>\nURL: {_tg_escape(url)}"
    ok, detail = send_telegram_photo(cfg, caption, url)
    # Send the change details as a follow-up text message (handles long diffs)
    if diff["added"] or diff["removed"]:
        send_telegram(cfg, format_diff_for_telegram(name, url, diff))
    return ok, detail


# ─────────────────────────────────────────────
# DISCORD (webhooks)
# ─────────────────────────────────────────────
# Everything here is plain HTTPS via requests: no extra dependency.
# Webhook roles (all optional except the main one):
#   main     -> change alerts. Can be a normal text channel, or a FORUM channel
#               (turn on "forum mode") to get one thread per monitored site.
#   keyword  -> keyword hits + seizure alerts, with a role ping. Falls back to main.
#   ops      -> site down/up, Tor down/up, monitor started/stopped. Falls back to main.
#   status   -> one live status-board message edited every cycle. Falls back to ops, then main.

DC_GREEN = 0x00FF88
DC_AMBER = 0xFFAA00
DC_RED = 0xFF3366
DC_BLUE = 0x00AAFF
DC_PURPLE = 0xAA66FF
DC_GREY = 0x6A6A80
DC_POLICE = 0x3355FF

DC_FILE_LIMIT = 9_500_000      # keep total uploads under Discord's 10 MB cap (non-boosted servers)
DC_EMBED_BUDGET = 5800         # Discord caps all embeds in one message at 6000 characters
DC_MAX_CARDS = 9               # 10 embeds per message: 1 summary + 9 entry cards

_DC_HOOK_RE = re.compile(
    r"^https://(?:(?:ptb|canary)\.)?discord(?:app)?\.com/api/(?:v\d+/)?webhooks/\d+/[\w-]+/?$"
)
_dc_lock = threading.RLock()

STATUS_EMOJI = {
    "ok": "🟢", "changed": "🟡", "error": "🔴", "baseline": "🔵",
    "pending": "⚪", "paused": "⏸️",
}


def dc_valid_hook(url):
    return bool(_DC_HOOK_RE.match((url or "").strip()))


def _dc_enabled(cfg):
    return bool(cfg.get("discord_enabled") and dc_valid_hook(cfg.get("discord_webhook_url")))


def _dc_load_rt():
    try:
        with open(DISCORD_STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def _dc_save_rt(rt):
    with open(DISCORD_STATE_FILE, "w") as f:
        json.dump(rt, f, indent=2)


def _now_epoch():
    return int(time.time())


def _epoch(iso):
    try:
        return int(datetime.fromisoformat(iso).timestamp())
    except Exception:
        return None


def _rel(iso, empty="never"):
    """Discord timestamp markup: renders as '5 minutes ago' in each viewer's own timezone."""
    e = _epoch(iso) if iso else None
    return f"<t:{e}:R>" if e else empty


def _utc_iso():
    return datetime.now(timezone.utc).isoformat()


def _trim(s, n):
    s = str(s or "")
    return s if len(s) <= n else s[: max(0, n - 1)] + "…"


_MD_RE = re.compile(r"([\\*_`~|>#\[\]])")


def _md(s):
    """Escape Discord markdown so leak-site text can't break formatting."""
    return _MD_RE.sub(r"\\\1", str(s or ""))


def _footer():
    return {"text": f"DKrypt webmon v{read_version()}"}


def _site_thread(cfg, url):
    nick = (cfg.get("nicknames", {}) or {}).get(url)
    if not nick:
        host = urlparse(url).hostname or url
        nick = host if len(host) <= 30 else host[:24] + "…" + host[-6:]
    return f"site:{url_to_filename(url)}", _trim(nick, 100)


def _dc_hook(cfg, kind):
    """Resolve which webhook a message kind goes to (with fallbacks)."""
    main = (cfg.get("discord_webhook_url") or "").strip()
    kw = (cfg.get("discord_keyword_webhook_url") or "").strip()
    ops = (cfg.get("discord_ops_webhook_url") or "").strip()
    status = (cfg.get("discord_status_webhook_url") or "").strip()
    order = {
        "site": [main],
        "keyword": [kw, main],
        "ops": [ops, main],
        "status": [status, ops, main],
        "digest": [(cfg.get("discord_digest_webhook_url") or "").strip(), main],
        "deadline": [(cfg.get("discord_deadline_webhook_url") or "").strip(), kw, main],
    }.get(kind, [main])
    for h in order:
        if dc_valid_hook(h):
            return h.rstrip("/")
    return None


def _dc_is_forum(cfg, hook):
    main = (cfg.get("discord_webhook_url") or "").strip().rstrip("/")
    return bool(cfg.get("discord_forum_threads")) and hook == main


def _dc_request(method, url, payload=None, files=None, params=None, headers=None, give_up_over=None):
    """Call the Discord API. Returns (json_or_{}, None) or (None, error_text).
    Retries on rate limits (429) using Discord's retry_after."""
    for _ in range(4):
        try:
            if files:
                multipart = {"payload_json": (None, json.dumps(payload or {}), "application/json")}
                for i, (fname, data, mime) in enumerate(files):
                    multipart[f"files[{i}]"] = (fname, data, mime)
                r = requests.request(method, url, params=params, files=multipart, timeout=90, headers=headers)
            elif method == "GET":
                r = requests.request(method, url, params=params, timeout=20, headers=headers)
            else:
                r = requests.request(method, url, params=params, json=payload or {}, timeout=20, headers=headers)
        except Exception as e:
            return None, str(e)
        if r.status_code == 429:
            try:
                wait = float(r.json().get("retry_after", 1))
            except Exception:
                wait = 1.0
            if give_up_over is not None and wait > give_up_over:
                return None, f"Discord rate limit: retry in {int(wait)}s"
            time.sleep(min(wait, 15) + 0.25)
            continue
        if r.status_code >= 400:
            try:
                err = r.json()
            except Exception:
                err = {"message": (r.text or "")[:200]}
            code = err.get("code", "?")
            msg = f"HTTP {r.status_code}: {err.get('message', err)} (code {code})"
            if str(code) == "220001":
                msg += " - this webhook is in a Forum channel: tick 'Forum mode' under ⚙ › Discord"
            if str(code) == "220003":
                msg += " - 'Forum mode' is on but this webhook is a normal text channel: untick it under ⚙ › Discord"
            if r.status_code == 404 and str(code) == "10015":
                msg += " - the webhook was deleted in Discord; create a new one"
            return None, msg
        try:
            return (r.json() if r.content else {}), None
        except Exception:
            return {}, None
    return None, "Discord rate limit: gave up after retries"


_THREAD_GONE_CODES = ("code 10003)", "code 50083)", "code 160005)")


def dc_send(cfg, kind, payload, files=None, thread_key=None, thread_name=None, components=None):
    """Post a message to the right webhook. In forum mode, routes into (and
    creates on first use) a thread per thread_key. Returns (message_json, err).

    1.7: when buttons are passed and the bot is online, the bot posts it (same
    channel / thread) so the buttons work; otherwise the webhook posts it
    without buttons."""
    hook = _dc_hook(cfg, kind)
    if not hook:
        return None, "Discord webhook not configured"
    payload = dict(payload)
    if components and _bot_can_post(cfg):
        with _dc_lock:
            msg, err = _bot_send(cfg, hook, payload, files, thread_key, thread_name,
                                 components, _dc_is_forum(cfg, hook))
        if msg is not None:
            return msg, None
        add_log("WARN", f"Bot couldn't post this alert ({err}); sent by webhook without buttons. "
                        f"Re-invite the bot from ⚙ › Discord Bot if it lacks permissions.")
    payload.setdefault("username", (cfg.get("discord_username") or "DKrypt webmon")[:80])
    if (cfg.get("discord_avatar_url") or "").startswith("http"):
        payload.setdefault("avatar_url", cfg["discord_avatar_url"])
    payload.setdefault("allowed_mentions", {"parse": []})
    params = {"wait": "true"}

    with _dc_lock:   # serialise posts: respects rate limits, avoids duplicate threads
        if not _dc_is_forum(cfg, hook):
            return _dc_request("POST", hook, payload, files, params)

        key = thread_key or "general"
        rt = _dc_load_rt()
        tid = (rt.get("threads") or {}).get(key)
        if tid:
            msg, err = _dc_request("POST", hook, payload, files, {**params, "thread_id": tid})
            if msg is not None:
                return msg, None
            if not any(c in err for c in _THREAD_GONE_CODES):
                return None, err
            # Thread was deleted / archived / locked: start a fresh one below.
        payload["thread_name"] = _trim(thread_name or key, 100)
        msg, err = _dc_request("POST", hook, payload, files, params)
        if msg is not None and msg.get("channel_id"):
            rt = _dc_load_rt()
            rt.setdefault("threads", {})[key] = msg["channel_id"]
            _dc_save_rt(rt)
        return msg, err


def dc_edit(hook, msg_id, payload, thread_id=None):
    params = {"thread_id": thread_id} if thread_id else None
    return _dc_request("PATCH", f"{hook}/messages/{msg_id}", payload, None, params)


# ── Screenshots ──────────────────────────────

def _dc_screenshot_files(cfg, url, include_full=None):
    """Return (files, image_ref). Full-page leak-site captures are very tall, so
    (with Pillow installed) a top-of-page preview is cropped for the embed and
    the full PNG is attached too when it fits under the upload cap."""
    path = screenshot_path(url)
    if not os.path.exists(path):
        return [], None
    if include_full is None:
        include_full = cfg.get("discord_attach_full_screenshot", True)
    with open(path, "rb") as fh:
        full = fh.read()

    preview, pname, pmime = None, "preview.png", "image/png"
    try:
        from PIL import Image
        with Image.open(io.BytesIO(full)) as im:
            w, h = im.size
            max_h = max(900, int(w * 1.4))
            crop = im.crop((0, 0, w, max_h)) if h > max_h else im.copy()
            if crop.width > 1400:
                crop = crop.resize((1400, int(crop.height * 1400 / crop.width)))
            crop = crop.convert("RGB")
            buf = io.BytesIO()
            crop.save(buf, "PNG", optimize=True)
            preview = buf.getvalue()
            if len(preview) > 3_000_000:
                buf = io.BytesIO()
                crop.save(buf, "JPEG", quality=82)
                preview, pname, pmime = buf.getvalue(), "preview.jpg", "image/jpeg"
    except Exception:
        preview = None   # Pillow not installed or unreadable image

    files, ref, total = [], None, 0
    if preview:
        files.append((pname, preview, pmime))
        ref, total = f"attachment://{pname}", len(preview)
        if include_full and total + len(full) <= DC_FILE_LIMIT:
            files.append(("full-page.png", full, "image/png"))
    elif len(full) <= DC_FILE_LIMIT:
        files.append(("screenshot.png", full, "image/png"))
        ref = "attachment://screenshot.png"
    return files, ref


# ── Change alerts ────────────────────────────

def _embed_len(e):
    n = len(e.get("title", "")) + len(e.get("description", ""))
    n += len((e.get("footer") or {}).get("text", ""))
    for f in e.get("fields", []):
        n += len(f.get("name", "")) + len(f.get("value", ""))
    return n


def _codeblock(lines, limit):
    """Fit as many diff lines as possible in a ```diff block. Returns (text, shown)."""
    out, used = [], len("```diff\n\n```")
    for i, line in enumerate(lines):
        line = line.replace("```", "'''")
        if used + len(line) + 1 > limit:
            return ("```diff\n" + "\n".join(out) + "\n```" if out else ""), i
        out.append(line)
        used += len(line) + 1
    return ("```diff\n" + "\n".join(out) + "\n```" if out else ""), len(lines)


def build_change_embeds(cfg, url, diff, when_iso=None, history=None, image_ref=None, test=False, enrich=None):
    """Build the change alert. Returns (embeds, overflow_text_or_None)."""
    name = nickname_for(cfg, url)
    added = list(diff.get("added") or [])
    removed = list(diff.get("removed") or [])
    epoch = _epoch(when_iso) if when_iso else None
    epoch = epoch or _now_epoch()
    kws = [k.strip().lower() for k in cfg.get("keywords", []) if k and k.strip()]

    if added:
        color = DC_GREEN
        headline = f"🆕 {len(added)} new" + (f" · 🗑️ {len(removed)} removed" if removed else "")
    else:
        color = DC_AMBER
        headline = f"🗑️ {len(removed)} removed"
    title = _trim(f"{'[TEST] ' if test else ''}{headline} | {name}", 256)

    # One card per new entry (up to 9). Entries containing a watched keyword are red.
    cards, card_budget = [], 3000
    if cfg.get("discord_victim_cards", True) and added:
        for b in added[:DC_MAX_CARDS]:
            hit = any(k in b.lower() for k in kws)
            desc = ("🚨 " if hit else "🆕 ") + "**" + _md(_trim(b, 280)) + "**"
            found = (enrich or {}).get(b) or []
            if found:
                # 1.7: what ransomware.live knows about this victim (other claims, sector, country)
                desc += "\n🌐 " + "\n🌐 ".join(rl_victim_line(v) for v in found[:2])
                if len(found) > 2:
                    desc += f"\n🌐 …{len(found) - 2} more on ransomware.live"
            if card_budget - len(desc) < 0:
                break
            card_budget -= len(desc)
            cards.append({"description": desc, "color": DC_RED if hit else DC_GREEN})
    shown_as_cards = len(cards)

    diff_lines = [f"+ {b}" for b in added[shown_as_cards:]] + [f"- {b}" for b in removed]
    intro = f"**{_md(name)}** changed <t:{epoch}:R> · <t:{epoch}:f>"
    if removed and not added:
        intro += ("\n⚠️ Entries disappeared. That often means a ransom was paid, "
                  "a negotiation started, or the post was pulled.")
    if shown_as_cards:
        intro += f"\nNew entries are shown as cards below."

    fields = [{"name": "URL", "value": _trim(url, 1000), "inline": False}]
    hist = history or []
    if len(hist) > 1 and hist[1].get("ts"):
        fields.append({"name": "Previous change", "value": _rel(hist[1]["ts"]), "inline": True})
    fields.append({"name": "Changes logged", "value": str(max(len(hist), 1)), "inline": True})

    used = len(title) + len(_footer()["text"]) + sum(len(f["name"]) + len(f["value"]) for f in fields)
    used += sum(_embed_len(c) for c in cards)
    desc_limit = max(300, min(4000, DC_EMBED_BUDGET - used - len(intro) - 4))
    code, shown = _codeblock(diff_lines, desc_limit)
    desc = intro + ("\n" + code if code else "")
    overflow = None
    if shown < len(diff_lines) or diff.get("truncated"):
        hidden = len(diff_lines) - shown
        if hidden:
            desc += f"\n…and {hidden} more line(s) in **changes.txt**"
        overflow = "\n".join([f"+ {b}" for b in added] + [f"- {b}" for b in removed])
        if diff.get("truncated"):
            overflow += "\n\n(the monitor capped this change list)"

    main = {
        "title": title,
        "description": _trim(desc, 4096),
        "color": color,
        "fields": fields,
        "timestamp": _utc_iso(),
        "footer": _footer(),
    }
    if url.startswith("http"):
        main["url"] = url
    if image_ref:
        main["image"] = {"url": image_ref}
    return [main] + cards, overflow


def dc_notify_change(cfg, url, diff, entry=None, test=False):
    entry = entry or {}
    if entry.get("last_items") and cfg.get("discord_smart_alerts", True):
        return dc_notify_items(cfg, url, diff, entry, test)
    files, ref = ([], None)
    if cfg.get("discord_screenshots", True):
        files, ref = _dc_screenshot_files(cfg, url)
    enrich = _safe(rl_enrich_blocks, cfg, (diff.get("added") or [])[:DC_MAX_CARDS]) or {}
    embeds, overflow = build_change_embeds(
        cfg, url, diff, entry.get("last_changed"), entry.get("history"), ref, test, enrich)
    txt = [("changes.txt", overflow.encode("utf-8"), "text/plain")] if overflow else []
    name = nickname_for(cfg, url)
    n_add, n_rem = len(diff.get("added") or []), len(diff.get("removed") or [])
    content = (f"{'🧪 ' if test else ''}🆕 **{_md(_trim(name, 80))}**: {n_add} new entr{'y' if n_add == 1 else 'ies'}"
               if n_add else f"{'🧪 ' if test else ''}🗑️ **{_md(_trim(name, 80))}**: {n_rem} entr{'y' if n_rem == 1 else 'ies'} removed")
    payload = {"content": content, "embeds": embeds}
    tkey, tname = ("test", "🧪 Tests") if test else _site_thread(cfg, url)
    comps = _alert_buttons(cfg, url, diff.get("added") or [], entry.get("last_changed"))

    msg, err = dc_send(cfg, "site", payload, files + txt, tkey, tname, components=comps)
    if msg is None and err and err.startswith("HTTP 413"):
        # Upload too big for this server: drop the images, keep the text.
        for e in embeds:
            e.pop("image", None)
        files = []
        msg, err = dc_send(cfg, "site", payload, txt, tkey, tname, components=comps)
    if not test and cfg.get("discord_group_channels"):
        # 1.8: same alert, also in the group's own channel (forum/main still gets it)
        gmsg, gerr = _safe(dc_send_group_copy, cfg, url, payload, files + txt, comps) or (None, "error")
        if gmsg is None and gerr not in ("off",):
            add_log("WARN", f"Group channel copy not sent: {gerr}")
    return msg is not None, (err or "sent")


def dc_notify_items(cfg, url, diff, entry, test=False):
    """2.0: one card per victim, with facts, a change type and its own crop."""
    items = entry["last_items"]
    files, crop_refs = [], {}
    if cfg.get("discord_screenshots", True):
        for i, it in enumerate(items[:DC_MAX_CARDS - 1]):
            if it["type"] == "removed":
                continue
            png = crop_for(url, it.get("lines") or [])
            if png:
                name = f"victim-{i + 1}.png"
                files.append((name, png, "image/png"))
                crop_refs[i] = f"attachment://{name}"
        if not crop_refs:
            pf, ref = _dc_screenshot_files(cfg, url)
            files += pf
        elif cfg.get("discord_attach_full_screenshot", True) and has_screenshot(url):
            with open(screenshot_path(url), "rb") as fh:
                full = fh.read()
            if sum(len(f[1]) for f in files) + len(full) <= DC_FILE_LIMIT:
                files.append(("full-page.png", full, "image/png"))
    enrich = {}
    if rl_enabled(cfg) and cfg.get("rlive_enrich", True):
        for i, it in enumerate(items[:DC_MAX_CARDS]):
            if it.get("domain"):
                found, err = rl_search(cfg, it["domain"], 5)
                if found:
                    enrich[i] = found
                elif err:
                    break
    embeds, overflow = build_item_embeds(cfg, url, items, entry.get("last_changed"), entry.get("history"),
                                         enrich, crop_refs, test)
    if not crop_refs:
        ref = next((f"attachment://{n}" for n, _, _ in files if n.startswith(("preview", "screenshot"))), None)
        if ref:
            embeds[0]["image"] = {"url": ref}
    if overflow or diff.get("truncated"):
        full_txt = "\n".join([f"+ {b}" for b in diff.get("added") or []] + [f"- {b}" for b in diff.get("removed") or []])
        files.append(("changes.txt", full_txt.encode("utf-8"), "text/plain"))
    content = ("🧪 " if test else "") + change_headline(nickname_for(cfg, url), items)
    payload = {"content": content, "embeds": embeds}
    tkey, tname = ("test", "🧪 Tests") if test else _site_thread(cfg, url)
    trackable = [it for it in items if it["type"] != "removed"][:DC_MAX_CARDS]
    comps = _alert_buttons(cfg, url, [" · ".join(it.get("lines") or [it["name"]]) for it in trackable],
                           entry.get("last_changed"), [it["name"] for it in trackable])
    msg, err = dc_send(cfg, "site", payload, files, tkey, tname, components=comps)
    if msg is None and err and err.startswith("HTTP 413"):
        for e in embeds:
            e.pop("image", None)
        files = [f for f in files if f[0] == "changes.txt"]
        msg, err = dc_send(cfg, "site", payload, files, tkey, tname, components=comps)
    if not test and cfg.get("discord_group_channels"):
        gmsg, gerr = _safe(dc_send_group_copy, cfg, url, payload, files, comps) or (None, "error")
        if gmsg is None and gerr not in ("off",):
            add_log("WARN", f"Group channel copy not sent: {gerr}")
    return msg is not None, (err or "sent")


def _alert_buttons(cfg, url, new_blocks, seen_iso=None, labels=None):
    """1.7: ⏰ per new entry (up to 9), then ✅ Reviewed and ⏸ Pause site."""
    if not _bot_can_post(cfg):
        return None
    shown = list(new_blocks)[:DC_MAX_CARDS]
    keys = register_entries(url, shown, seen_iso)
    labels = list(labels or shown)
    btns = [_btn("⏰", f"{i + 1}. {labels[i]}" if len(shown) > 1 else "Track deadline", f"t:{k}")
            for i, k in enumerate(keys)]
    btns += [_btn("✅", "Reviewed", f"r:{url_to_filename(url)[:12]}", style=3),
             _btn("⏸️", "Pause site", f"p:{url_to_filename(url)[:12]}")]
    return _components(btns)


# ── Keyword + seizure alerts (loud) ──────────

def _dc_mention(cfg):
    m = (cfg.get("discord_keyword_mention") or "").strip()
    if not m:
        return "", {"parse": []}
    ml = m.lower().lstrip("@")
    if ml in ("everyone", "here"):
        return f"@{ml}", {"parse": ["everyone"]}
    digits = re.sub(r"\D", "", m)
    if digits:
        return f"<@&{digits}>", {"roles": [digits]}
    return "", {"parse": []}


def dc_notify_escalation(cfg, url, diff, hits, reason, test=False):
    """Loud alert (role ping) for the two escalation paths:
    "keyword" (watched name in new content), "priority" (any change on a
    priority site), or "keyword_and_priority". Mirrors notify_escalation()."""
    name = nickname_for(cfg, url)
    kw_list = ", ".join(sorted({k for k, _ in hits})) if hits else ""
    mention, allowed = _dc_mention(cfg)
    if reason == "keyword":
        head, short = f"🚨 KEYWORD MATCH: {kw_list}", f"Keyword match **{_md(_trim(kw_list, 200))}**"
    elif reason == "priority":
        head, short = f"🚨 PRIORITY SITE UPDATED | {name}", "Priority site updated"
    else:
        head, short = (f"🚨 PRIORITY SITE UPDATED + KEYWORD MATCH: {kw_list}",
                       f"Priority site updated + keyword **{_md(_trim(kw_list, 200))}**")
    parts = [f"🔎 **{_md(kw)}**\n> {_md(_trim(block, 500))}" for kw, block in (hits or [])]
    desc = f"On **{_md(name)}**"
    if parts:
        desc += "\n\n" + "\n\n".join(parts)
    diff = diff or {}
    if reason != "keyword" and (diff.get("added") or diff.get("removed")):
        lines = [f"+ {b}" for b in diff.get("added") or []] + [f"- {b}" for b in diff.get("removed") or []]
        code, _ = _codeblock(lines, max(300, 3800 - len(desc)))
        desc += "\n" + code
    embed = {
        "title": _trim(("[TEST] " if test else "") + head, 256),
        "description": _trim(desc, 4000),
        "color": DC_RED,
        "fields": [
            {"name": "Site", "value": _trim(name, 1024), "inline": True},
            {"name": "Detected", "value": f"<t:{_now_epoch()}:R>", "inline": True},
            {"name": "URL", "value": _trim(url, 1000), "inline": False},
        ],
        "timestamp": _utc_iso(),
        "footer": _footer(),
    }
    files, ref = (_dc_screenshot_files(cfg, url, include_full=False)
                  if cfg.get("discord_screenshots", True) else ([], None))
    if ref:
        embed["image"] = {"url": ref}
    content = f"{mention} 🚨 {short} on **{_md(_trim(name, 80))}**".strip()
    payload = {"content": content, "embeds": [embed], "allowed_mentions": allowed}
    tkey, tname = ("test", "🧪 Tests") if test else _site_thread(cfg, url)
    track = [b for _, b in (hits or [])] or list(diff.get("added") or [])
    msg, err = dc_send(cfg, "keyword", payload, files, tkey, tname,
                       components=_alert_buttons(cfg, url, track))
    return msg is not None, (err or "sent")


def dc_notify_keywords(cfg, url, hits, test=False):
    return dc_notify_escalation(cfg, url, None, hits, "keyword", test)


def notify_seizure(cfg, url, phrases, new_blocks):
    """Possible law-enforcement takedown: loud alert on Discord + Telegram."""
    name = nickname_for(cfg, url)
    lines = [b for b in new_blocks if any(p in b.lower() for p in phrases)][:5]
    if _dc_enabled(cfg):
        mention, allowed = _dc_mention(cfg)
        embed = {
            "title": _trim(f"🚔 POSSIBLE SEIZURE / TAKEDOWN | {name}", 256),
            "description": _trim(
                f"**{_md(name)}** now shows law-enforcement wording.\n\n"
                + "\n".join(f"> {_md(_trim(b, 400))}" for b in lines), 4000),
            "color": DC_POLICE,
            "fields": [
                {"name": "Matched", "value": _trim(", ".join(phrases), 1024), "inline": False},
                {"name": "URL", "value": _trim(url, 1000), "inline": False},
            ],
            "timestamp": _utc_iso(),
            "footer": _footer(),
        }
        files, ref = _dc_screenshot_files(cfg, url, include_full=False)
        if ref:
            embed["image"] = {"url": ref}
        payload = {"content": f"{mention} 🚔 Possible seizure of **{_md(_trim(name, 80))}**".strip(),
                   "embeds": [embed], "allowed_mentions": allowed}
        msg, err = dc_send(cfg, "keyword", payload, files, *_site_thread(cfg, url))
        add_log("INFO" if msg is not None else "ERROR",
                f"Seizure alert to Discord: {'sent' if msg is not None else err}")
    if cfg.get("ha_webhook_enabled"):
        hok, hdetail = notify_ha_webhook(cfg, url, [], reason="seizure",
                                         diff={"added": lines, "removed": []})
        add_log("INFO" if hok else "ERROR", f"Seizure alert to Home Assistant: {hdetail}")
    if cfg.get("telegram_enabled"):
        tmsg = "\n".join([
            f"🚔 <b>POSSIBLE SEIZURE / TAKEDOWN: {_tg_escape(name)}</b>",
            f"URL: {_tg_escape(url)}",
            f"Matched: {_tg_escape(', '.join(phrases))}", "",
        ] + [f"• {_tg_escape(_trim(b, 400))}" for b in lines])[:3900]
        send_telegram(cfg, tmsg)
        if (cfg.get("keyword_chat_id") or "").strip():
            send_telegram(cfg, tmsg, chat_id=cfg["keyword_chat_id"].strip())


# ── Ops alerts (health, Tor, monitor) ────────

def dc_ops(cfg, title, desc, color, fields=None, content=None):
    if not _dc_enabled(cfg):
        return False, "Discord disabled"
    embed = {"title": _trim(title, 256), "description": _trim(desc, 4000), "color": color,
             "timestamp": _utc_iso(), "footer": _footer()}
    if fields:
        embed["fields"] = fields
    payload = {"embeds": [embed]}
    if content:
        payload["content"] = content
    msg, err = dc_send(cfg, "ops", payload, None, "system", "⚙️ System")
    return msg is not None, (err or "sent")


def _fmt_duration(seconds):
    seconds = max(0, int(seconds))
    d, rem = divmod(seconds, 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    parts = [f"{d}d"] if d else []
    if h:
        parts.append(f"{h}h")
    if m or not parts:
        parts.append(f"{m}m")
    return " ".join(parts)


def _health_strip(entry, n=UPTIME_CHECKS):
    """1.6.1: the dashboard's uptime strip as emoji, oldest on the left.
    Returns (strip, ups, total)."""
    checks = list((entry or {}).get("checks") or [])[-n:]
    ups = sum(1 for c in checks if c.get("up"))
    strip = "⬛" * (n - len(checks)) + "".join("🟩" if c.get("up") else "🟥" for c in checks)
    return strip, ups, len(checks)


def _health_field(entry):
    strip, ups, total = _health_strip(entry)
    return {"name": f"Last {UPTIME_CHECKS} checks (oldest first)",
            "value": f"{strip}\n**{ups}/{total}** up" if total else f"{strip}\nNo checks yet",
            "inline": False}


def record_check_result(cfg, state, url, result, error_msg=None):
    """Track consecutive failures per site and send down / recovered alerts."""
    entry = state.setdefault(url, {})
    name = nickname_for(cfg, url)
    now = datetime.now().isoformat(timespec="seconds")
    if result == "error":
        entry["fail_streak"] = int(entry.get("fail_streak", 0)) + 1
        entry.setdefault("down_since", now)
        if error_msg:
            entry["last_error"] = _trim(error_msg, 300)
        thr = max(1, int(cfg.get("discord_health_threshold", 3) or 3))
        if (entry["fail_streak"] >= thr and not entry.get("down_alerted")
                and cfg.get("discord_health_alerts", True) and _dc_enabled(cfg)):
            ok, detail = dc_ops(
                cfg, f"🔴 {name} is not loading",
                f"**{_md(name)}** failed **{entry['fail_streak']}** checks in a row "
                f"(first failure {_rel(entry['down_since'])}).",
                DC_RED,
                [_health_field(entry),
                 {"name": "Last error", "value": _trim(entry.get("last_error") or "Page only partly loaded", 1000)},
                 {"name": "URL", "value": _trim(url, 1000)}])
            entry["down_alerted"] = True
            _in_background(refresh_discord_names, {u: dict(v) for u, v in state.items()})
            add_log("INFO" if ok else "ERROR", f"Site-down alert for {name}: {detail}")
    elif result in ("ok", "changed", "baseline"):
        if entry.get("down_alerted") and cfg.get("discord_health_alerts", True) and _dc_enabled(cfg):
            since = _epoch(entry.get("down_since") or now) or _now_epoch()
            ok, detail = dc_ops(
                cfg, f"🟢 {name} is back",
                f"**{_md(name)}** loaded again after about **{_fmt_duration(_now_epoch() - since)}** "
                f"({entry.get('fail_streak', 0)} failed checks).", DC_GREEN, [_health_field(entry)])
            add_log("INFO" if ok else "ERROR", f"Recovery alert for {name}: {detail}")
        was_down = entry.get("down_alerted")
        for k in ("fail_streak", "down_since", "down_alerted", "last_error"):
            entry.pop(k, None)
        if was_down:
            _in_background(refresh_discord_names, {u: dict(v) for u, v in state.items()})


def tor_is_active():
    """True / False from systemd, or None if it can't be determined."""
    try:
        r = subprocess.run(["systemctl", "is-active", "tor@default"],
                           capture_output=True, text=True, timeout=10)
        return r.stdout.strip() == "active"
    except Exception:
        return None


_tor_last = None


def watch_tor(cfg):
    global _tor_last
    now = tor_is_active()
    if now is None:
        return
    if cfg.get("discord_tor_alerts", True) and _dc_enabled(cfg):
        if now is False and _tor_last is not False:
            dc_ops(cfg, "🧅 Tor is down",
                   "The Tor service is not running, so .onion sites can't be checked. "
                   "Click the TOR badge in the dashboard to restart it.", DC_RED)
        elif now is True and _tor_last is False:
            dc_ops(cfg, "🧅 Tor is back", "The Tor service is running again.", DC_GREEN)
    _tor_last = now


def dc_monitor_state(running, source="dashboard"):
    cfg = load_config()
    if cfg.get("discord_monitor_state_alerts", True) and _dc_enabled(cfg):
        if running:
            dc_ops(cfg, "▶️ Monitoring started",
                   f"Started from {_md(source)}. Checking {len(cfg.get('urls', []))} site(s) "
                   f"every {int(cfg.get('interval_seconds', 1800)) // 60} min.", DC_BLUE)
        else:
            dc_ops(cfg, "⏹️ Monitoring stopped",
                   f"Stopped from {_md(source)}. No sites will be checked until it is started again.",
                   DC_AMBER)
    dc_update_status_board(cfg, load_state())


# ── Status board (one message, edited in place) ─

def _count_recent(hist, since, until=None):
    n = 0
    for h in hist or []:
        e = _epoch(h.get("ts"))
        if e and e >= since and (until is None or e < until):
            n += len(h.get("added") or [])
    return n


def build_status_embed(cfg, state):
    urls = cfg.get("urls", [])
    paused = set(cfg.get("paused_urls", []))
    tor = tor_is_active()
    day_ago = _now_epoch() - 86400

    head = [f"Monitor: {'🟢 **running**' if monitor_running else '🔴 **stopped**'}"
            f"  ·  Tor: {'🟢 up' if tor else ('🔴 down' if tor is False else '❔ unknown')}"]
    if monitor_running and _next_check_at:
        head.append(f"Next check <t:{_next_check_at}:R>")
    head.append(f"Updated <t:{_now_epoch()}:R>")

    fields, worst, overflow = [], "ok", []
    for i, u in enumerate(urls):
        s = state.get(u, {}) or {}
        status = "paused" if u in paused else (s.get("status") or "pending")
        if status == "error":
            worst = "error"
        elif status == "changed" and worst != "error":
            worst = "changed"
        new24 = _count_recent(s.get("history"), day_ago)
        prio = "🚨 " if ((cfg.get("sites") or {}).get(u) or {}).get("priority") else ""
        line = f"{STATUS_EMOJI.get(status, '⚪')} {prio}{nickname_for(cfg, u)}"
        if i >= 24:
            overflow.append(_trim(line, 80))
            continue
        strip, ups, total = _health_strip(s, 10)
        val = [strip + (f" {ups}/{total}" if total else ""),
               f"Checked {_rel(s.get('last_checked'))}", f"Changed {_rel(s.get('last_changed'), '-')}"]
        if new24:
            val.append(f"🆕 {new24} new in 24h")
        if s.get("fail_streak"):
            val.append(f"⚠️ {s['fail_streak']} failed in a row")
        fields.append({"name": _trim(line, 256), "value": _trim("\n".join(val), 1024), "inline": True})

    desc = "\n".join(head)
    if overflow:
        desc += "\n\n" + "\n".join(overflow)
    if not urls:
        desc += "\n\nNo sites configured yet."
    return {
        "title": "📡 DKrypt webmon status",
        "description": _trim(desc, 4000),
        "color": {"ok": DC_GREEN, "changed": DC_AMBER, "error": DC_RED}[worst],
        "fields": fields,
        "timestamp": _utc_iso(),
        "footer": {"text": f"Live board · edited after every check · v{read_version()}"},
    }


def dc_update_status_board(cfg, state, force_new=False):
    if not _dc_enabled(cfg) or not cfg.get("discord_status_board", True):
        return False, "status board off"
    hook = _dc_hook(cfg, "status")
    payload = {"embeds": [build_status_embed(cfg, state)]}
    hook_id = url_to_filename(hook)
    with _dc_lock:
        sb = (_dc_load_rt().get("status_board") or {})
        if not force_new and sb.get("hook") == hook_id and sb.get("id"):
            msg, err = dc_edit(hook, sb["id"], payload, sb.get("thread_id"))
            if msg is not None:
                return True, "updated"
        msg, err = dc_send(cfg, "status", payload, None, "status", "📊 Status board")
        if msg is None:
            return False, err
        rt = _dc_load_rt()
        rt["status_board"] = {
            "hook": hook_id, "id": msg.get("id"),
            "thread_id": msg.get("channel_id") if _dc_is_forum(cfg, hook) else None,
        }
        _dc_save_rt(rt)
        return True, "posted new board (pin it in Discord)"


# ── Daily digest ─────────────────────────────

def build_digest_embed(cfg, state, hours=24):
    now = _now_epoch()
    since, wk, prev_wk = now - hours * 3600, now - 7 * 86400, now - 14 * 86400
    paused = set(cfg.get("paused_urls", []))
    fields, total_new, total_rem, kw_hits, down = [], 0, 0, [], []
    for u in cfg.get("urls", []):
        s = state.get(u, {}) or {}
        hist = s.get("history") or []
        new_items, rem = [], 0
        for h in hist:
            e = _epoch(h.get("ts"))
            if e and e >= since:
                new_items.extend(h.get("added") or [])
                rem += len(h.get("removed") or [])
        c7, cprev = _count_recent(hist, wk), _count_recent(hist, prev_wk, wk)
        arrow = "📈" if c7 > cprev else ("📉" if c7 < cprev else "➖")
        total_new += len(new_items)
        total_rem += rem
        for k in s.get("keyword_log") or []:
            e = _epoch(k.get("ts"))
            if e and e >= since:
                kw_hits.append(f"🚨 **{_md(k.get('kw'))}** on {_md(nickname_for(cfg, u))}")
        status = "paused" if u in paused else (s.get("status") or "pending")
        if status == "error":
            down.append(nickname_for(cfg, u))
        val = [f"🆕 {len(new_items)} new · 🗑️ {rem} removed",
               f"7 days: {c7} {arrow} (week before: {cprev})"]
        val += [f"• {_md(_trim(b, 90))}" for b in new_items[:3]]
        if len(new_items) > 3:
            val.append(f"…and {len(new_items) - 3} more")
        if len(fields) < 24:
            fields.append({"name": _trim(f"{STATUS_EMOJI.get(status, '⚪')} {nickname_for(cfg, u)}", 256),
                           "value": _trim("\n".join(val), 1024), "inline": False})
    desc = [f"**{total_new}** new and **{total_rem}** removed entries across "
            f"**{len(cfg.get('urls', []))}** site(s) in the last {hours}h."]
    if kw_hits:
        desc += ["", "**Keyword hits**"] + kw_hits[:10]
    if down:
        desc += ["", "**Currently failing:** " + ", ".join(_md(d) for d in down)]
    emb = {
        "title": f"🗞️ Daily digest · {datetime.now().strftime('%a %d %b %Y')}",
        "description": _trim("\n".join(desc), 4000),
        "color": DC_RED if kw_hits else (DC_GREEN if total_new else DC_GREY),
        "fields": fields,
        "timestamp": _utc_iso(),
        "footer": _footer(),
    }
    # Keep inside the 6000-character message cap
    while _embed_len(emb) > DC_EMBED_BUDGET and emb["fields"]:
        emb["fields"].pop()
    return emb


def dc_send_digest(cfg, state=None):
    state = state if state is not None else load_state()
    msg, err = dc_send(cfg, "digest", {"embeds": [build_digest_embed(cfg, state)]},
                       None, "digest", "🗞️ Daily digest")
    return msg is not None, (err or "sent")


def maybe_send_digest(cfg):
    if not _dc_enabled(cfg) or not cfg.get("discord_digest_enabled"):
        return
    now = datetime.now()
    if now.hour < int(cfg.get("discord_digest_hour", 8) or 0):
        return
    today = now.date().isoformat()
    with _dc_lock:
        rt = _dc_load_rt()
        if rt.get("last_digest") == today:
            return
        rt["last_digest"] = today
        _dc_save_rt(rt)
    ok, detail = dc_send_digest(cfg)
    add_log("INFO" if ok else "ERROR", f"Daily digest: {detail}")


# ── Tests from the Discord card ──────────────

_DC_TARGETS = {
    "main": ("site", "discord_webhook_url", "Leak alerts from your sites land here."),
    "keyword": ("keyword", "discord_keyword_webhook_url", "Keyword, priority-site and seizure alerts land here, with your role ping."),
    "ops": ("ops", "discord_ops_webhook_url", "Site down / recovered, Tor and monitor start/stop alerts land here."),
    "status": ("status", "discord_status_webhook_url", "The live status board lives here."),
    "digest": ("digest", "discord_digest_webhook_url", "The daily digest lands here."),
}


def dc_test(cfg, target):
    if target not in _DC_TARGETS:
        return False, "Unknown target"
    kind, key, what = _DC_TARGETS[target]
    if not dc_valid_hook(cfg.get("discord_webhook_url")):
        return False, "Leak alerts webhook is missing or not a Discord webhook URL"
    note = ""
    if target != "main" and not dc_valid_hook(cfg.get(key)):
        names = {"keyword": "loud alerts", "ops": "health", "status": "status board", "digest": "daily digest"}
        note = f" (no {names.get(target, target)} webhook set, so it went to the leak alerts channel)"
    content, allowed = ("", {"parse": []})
    if target == "keyword":
        content, allowed = _dc_mention(cfg)
        content = (content + " ping test").strip() if content else ""
    embed = {"title": f"✅ Discord test: {target}", "description": what + note,
             "color": DC_GREEN, "timestamp": _utc_iso(), "footer": _footer()}
    payload = {"embeds": [embed], "allowed_mentions": allowed}
    if content:
        payload["content"] = content
    msg, err = dc_send(cfg, kind, payload, None, "test", "🧪 Tests")
    return (msg is not None), (err or f"Sent{note}")


def dc_sample(cfg):
    """Send a realistic sample change alert (plus a keyword alert if keywords exist)."""
    urls = cfg.get("urls", [])
    state = load_state()
    url = urls[0] if urls else "http://exampleleaksiteexampleleaksite.onion/blog"
    entry = state.get(url, {})
    diff = entry.get("last_diff") if (entry.get("last_diff") or {}).get("added") else {
        "added": ["Acme Logistics Pty Ltd · acmelogistics.com.au · 1.2 TB · Australia",
                  "Example Health Group · examplehealth.com · 640 GB · USA"],
        "removed": ["Old Victim Corp · oldvictim.com"],
        "truncated": False,
    }
    ok, detail = dc_notify_change(cfg, url, diff, entry, test=True)
    if ok and cfg.get("keywords"):
        kw = cfg["keywords"][0]
        dc_notify_keywords(cfg, url, [(kw, f"Sample entry mentioning {kw}")], test=True)
    return ok, detail


# ─────────────────────────────────────────────
# 1.7: BOT-SENT ALERTS (buttons) + DEADLINE TRACKER
# ─────────────────────────────────────────────
# When the Discord bot is online, change / keyword / deadline alerts are
# posted BY THE BOT (same look, same channels as the webhooks) so they can
# carry buttons: ⏰ Track deadline, ✅ Reviewed, ⏸ Pause site. If the bot is
# off or a post fails, the webhook sends it as before, just without buttons.
#
# Deadlines: you pick which victims to follow (⏰ in Discord or on the
# dashboard, or /track). webmon reads the publication deadline from the entry
# text, or asks for one, then sends reminders at 24h and 1h and when it passes.

DISCORD_API = "https://discord.com/api/v10"
DEADLINES_FILE = os.path.expanduser(_env(
    "WEBMON_DEADLINES", os.path.splitext(STATE_FILE)[0] + "_deadlines.json"))
_dl_lock = threading.RLock()
DEADLINE_STAGES = (("24h", 86400), ("1h", 3600), ("passed", 0))
ENTRY_REGISTRY_LIMIT = 3000

_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
_DT_ISO_RE = re.compile(
    r"\b(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?:[ T,]+(\d{1,2}):(\d{2})(?::(\d{2}))?)?\s*(UTC|GMT|Z)?", re.I)
_DT_DMY_RE = re.compile(
    r"\b(\d{1,2})[./](\d{1,2})[./](\d{4})(?:[ ,]+(\d{1,2}):(\d{2})(?::(\d{2}))?)?", re.I)
_DT_MON_RE = re.compile(
    r"\b(?:(\d{1,2})\s+)?(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(?:(\d{1,2}),?\s+)?(\d{4})"
    r"(?:[ ,]+(?:at\s+)?(\d{1,2}):(\d{2})(?::(\d{2}))?)?", re.I)
_DUR_PART_RE = re.compile(r"(\d+)\s*(d|days?|h|hrs?|hours?|m|mins?|minutes?|s|secs?|seconds?)\b", re.I)


def _utc_epoch(y, mo, d, h=0, mi=0, s=0):
    try:
        return int(datetime(int(y), int(mo), int(d), int(h or 0), int(mi or 0), int(s or 0),
                            tzinfo=timezone.utc).timestamp())
    except Exception:
        return None


def parse_deadline(text, seen_epoch=None):
    """Find a publication deadline in an entry's text. Leak sites almost always
    show UTC, so times without a zone are read as UTC. Falls back to a
    countdown ("2d 4h 10m") counted from when the entry was seen."""
    text = text or ""
    for rx, order in ((_DT_ISO_RE, "ymd"), (_DT_DMY_RE, "dmy")):
        m = rx.search(text)
        if m:
            g = m.groups()
            y, mo, d = (g[0], g[1], g[2]) if order == "ymd" else (g[2], g[1], g[0])
            e = _utc_epoch(y, mo, d, g[3], g[4], g[5])
            if e:
                return e
    m = _DT_MON_RE.search(text)
    if m:
        day = m.group(1) or m.group(3)
        if day:
            e = _utc_epoch(m.group(4), _MONTHS[m.group(2).lower()[:3]], day, m.group(5), m.group(6), m.group(7))
            if e:
                return e
    m = _COUNTDOWN_RE.search(text)
    if m:
        secs = 0
        for n, unit in _DUR_PART_RE.findall(m.group(0)):
            u = unit[0].lower()
            secs += int(n) * {"d": 86400, "h": 3600, "m": 60, "s": 1}[u]
        if not secs:
            hh = re.match(r"(\d+):(\d{2}):(\d{2})", m.group(0))
            if hh:
                secs = int(hh.group(1)) * 3600 + int(hh.group(2)) * 60 + int(hh.group(3))
        if secs:
            return int(seen_epoch or _now_epoch()) + secs
    return None


def parse_user_due(text):
    """A deadline typed by a person: '2026-12-05 03:55', '5 Dec 2026 14:00',
    or a duration like '2d 4h'. UTC unless stated."""
    t = (text or "").strip()
    return parse_deadline(t, _now_epoch()) if t else None


def _dl_load():
    try:
        with open(DEADLINES_FILE) as f:
            data = json.load(f)
    except Exception:
        data = {}
    data.setdefault("deadlines", [])
    data.setdefault("entries", {})
    return data


def _dl_save(data):
    with open(DEADLINES_FILE, "w") as f:
        json.dump(data, f, indent=2)


_LEFT_LABEL_RE = re.compile(
    r"[\s·|,;-]*\b(?:time\s+(?:remaining|left)|remaining|left|countdown|timer)\s*:?\s*\x00\.?", re.I)


def clean_label(text):
    """1.9.1: an entry's text without the site's own countdown ("Time remaining:
    0d 17h 51m 55s"), which is frozen at the moment it was seen. Deadlines show
    a live countdown instead."""
    raw = text or ""
    t = _COUNTDOWN_RE.sub("\x00", raw)
    t = _LEFT_LABEL_RE.sub("", t)          # "Time remaining: <countdown>" goes as a whole
    t = t.replace("\x00", "")
    t = re.sub(r"\s{2,}", " ", t)
    t = re.sub(r"(?:\s*[·|,;]\s*)+$", "", t).strip(" .·|,;-")
    return t or _COUNTDOWN_RE.sub("", raw).strip(" .·|,;-") or raw.strip()


def entry_key(url, block):
    return hashlib.sha1(f"{url}|{block}".encode("utf-8")).hexdigest()[:12]


def register_entries(url, blocks, seen_iso=None):
    """Remember new entries so a ⏰ button pressed later can find them."""
    if not blocks:
        return []
    keys = []
    with _dl_lock:
        data = _dl_load()
        ents = data["entries"]
        for b in blocks:
            k = entry_key(url, b)
            keys.append(k)
            ents.setdefault(k, {"url": url, "block": b, "ts": seen_iso or datetime.now().isoformat(timespec="seconds")})
        if len(ents) > ENTRY_REGISTRY_LIMIT:
            for k in sorted(ents, key=lambda k: ents[k].get("ts", ""))[: len(ents) - ENTRY_REGISTRY_LIMIT]:
                ents.pop(k, None)
        _dl_save(data)
    return keys


def get_entry(key):
    with _dl_lock:
        return _dl_load()["entries"].get(key)


def list_deadlines(include_done=True):
    with _dl_lock:
        dls = _dl_load()["deadlines"]
    dls = [d for d in dls if include_done or not d.get("done")]
    return sorted(dls, key=lambda d: (bool(d.get("done")), d.get("due", 0)))


def find_deadline(key):
    for d in list_deadlines():
        if d.get("key") == key and not d.get("done"):
            return d
    return None


def add_deadline(url, block, due=None, added_by="dashboard", seen_iso=None):
    """Track one entry. Returns (deadline, None) or (None, 'need_date')."""
    cfg = load_config()
    key = entry_key(url, block)
    existing = find_deadline(key)
    if existing and not due:
        return existing, None
    if not due:
        due = parse_deadline(block, _epoch(seen_iso) if seen_iso else None)
    if not due:
        return None, "need_date"
    left = due - _now_epoch()
    d = {
        "id": key + "-" + str(due), "key": key, "url": url,
        "site": nickname_for(cfg, url), "victim": _trim(clean_label(block), 300), "block": block,
        "due": int(due), "added_by": str(added_by)[:80],
        "added_at": datetime.now().isoformat(timespec="seconds"),
        # A stage you're already inside when you start tracking isn't re-announced.
        "sent": [name for name, thr in DEADLINE_STAGES[:2] if left <= thr],
        "done": False,
    }
    with _dl_lock:
        data = _dl_load()
        data["deadlines"] = [x for x in data["deadlines"] if not (x.get("key") == key and not x.get("done"))]
        data["deadlines"].append(d)
        _dl_save(data)
    register_entries(url, [block], seen_iso)
    _in_background(update_deadline_board)
    add_log("INFO", f"⏰ Tracking deadline for {_trim(block, 60)} on {d['site']} "
                    f"(due {datetime.fromtimestamp(d['due'], timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}, by {added_by})")
    return d, None


def remove_deadline(dl_id_or_key, by="dashboard"):
    with _dl_lock:
        data = _dl_load()
        gone = [d for d in data["deadlines"] if d.get("id") == dl_id_or_key or d.get("key") == dl_id_or_key]
        data["deadlines"] = [d for d in data["deadlines"] if d not in gone]
        _dl_save(data)
    for d in gone:
        add_log("INFO", f"⏰ Stopped tracking {_trim(d.get('victim'), 60)} ({by})")
    if gone:
        _in_background(update_deadline_board)
    return bool(gone)


def _fmt_left(secs):
    return _fmt_duration(secs) if secs > 0 else "now"


def send_deadline_reminder(cfg, d, stage):
    due, left = d["due"], d["due"] - _now_epoch()
    victim = clean_label(d.get("victim") or "")
    site = d.get("site") or nickname_for(cfg, d.get("url", ""))
    if stage == "passed":
        title = f"⌛ Deadline passed: {victim}"
        desc = (f"Publication deadline on **{_md(site)}** was <t:{due}:F> (<t:{due}:R>).\n"
                f"Check the site for a data dump.")
        color = DC_RED
    else:
        title = f"⏰ {'24 hours' if stage == '24h' else '1 hour'} left: {victim}"
        desc = f"Publication on **{_md(site)}** <t:{due}:R>, at <t:{due}:F>."
        color = DC_AMBER if stage == "24h" else DC_RED
    sent_any = False
    if _dc_enabled(cfg):
        mention, allowed = _dc_mention(cfg) if stage != "24h" else ("", {"parse": []})
        embed = {"title": _trim(title, 256), "description": desc, "color": color,
                 "fields": [{"name": "Entry", "value": _trim(_md(clean_label(d.get("block") or victim)), 1000)},
                            {"name": "URL", "value": _trim(d.get("url", ""), 1000)}],
                 "timestamp": _utc_iso(), "footer": {"text": f"Tracked by {d.get('added_by', '?')} · webmon v{read_version()}"}}
        payload = {"content": (f"{mention} " if mention else "") + f"⏰ **{_md(_trim(victim, 80))}**",
                   "embeds": [embed], "allowed_mentions": allowed}
        comps = _components([
            _btn("🔍", "Check site now", f"c:{url_to_filename(d.get('url', ''))[:12]}"),
            _btn("🗑️", "Stop tracking", f"u:{d['key']}"),
        ]) if stage != "passed" else _components([
            _btn("🔍", "Check site now", f"c:{url_to_filename(d.get('url', ''))[:12]}")])
        ch = _deadline_channel(cfg)
        if ch:
            m = _dc_post_to(cfg, ch, payload, comps)
            msg, err = (m, None) if m is not None else (None, "post to #deadlines failed")
        else:
            msg, err = dc_send(cfg, "deadline", payload, None, "deadlines", "⏰ Deadlines", components=comps)
        sent_any = msg is not None
        add_log("INFO" if sent_any else "ERROR", f"Deadline reminder ({stage}) for {_trim(victim, 50)}: {err or 'sent'}")
    if cfg.get("telegram_enabled"):
        tmsg = (f"⏰ <b>{_tg_escape(title)}</b>\nSite: {_tg_escape(site)}\n"
                f"Deadline: {datetime.fromtimestamp(due, timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}\n"
                f"URL: {_tg_escape(d.get('url', ''))}")
        ok, _ = send_telegram(cfg, tmsg)
        sent_any = sent_any or ok
    return sent_any


def check_deadlines(cfg=None):
    cfg = cfg or load_config()
    now = _now_epoch()
    due_now = []
    with _dl_lock:
        data = _dl_load()
        for d in data["deadlines"]:
            if d.get("done"):
                continue
            left = d["due"] - now
            stage = next((name for name, thr in reversed(DEADLINE_STAGES) if left <= thr), None)
            if stage and stage not in d.get("sent", []):
                due_now.append((d, stage))
                order = [n for n, _ in DEADLINE_STAGES]
                d["sent"] = sorted(set(d.get("sent", [])) | set(order[: order.index(stage) + 1]), key=order.index)
                if stage == "passed":
                    d["done"], d["done_at"] = True, now
        # Tidy: passed deadlines drop off a week later.
        data["deadlines"] = [d for d in data["deadlines"]
                             if not (d.get("done") and now - int(d.get("done_at", now)) > 7 * 86400)]
        _dl_save(data)
    for d, stage in due_now:
        _safe(send_deadline_reminder, cfg, d, stage)
    if any(stage == "passed" for _, stage in due_now):
        _safe(update_deadline_board, cfg)


def _deadline_loop():
    """Background jobs that run whether or not monitoring is started:
    deadline reminders (every 30 s) and the ransomware.live keyword watch
    (throttled to every 30 min inside rl_watch_keywords)."""
    last_sync = 0
    while True:
        _safe(check_deadlines)
        _safe(rl_watch_keywords)
        _safe(rl_country_feed)
        if time.time() - last_sync > 600:          # 1.8: keep group channels in step
            last_sync = time.time()
            cfg = load_config()
            if cfg.get("discord_group_channels") and _bot_can_manage(cfg):
                _safe(sync_group_channels, cfg)
            _safe(sync_thread_titles, cfg)
            _safe(ensure_country_channels, cfg)
            if list_deadlines(include_done=False):
                _safe(update_deadline_board, cfg)
        time.sleep(30)


def start_deadline_loop():
    threading.Thread(target=_deadline_loop, daemon=True, name="deadlines").start()


# ── Bot posting (REST, so it works from any thread) ──

def _btn(emoji, label, cid, style=2, disabled=False):
    b = {"type": 2, "style": style, "label": _trim(label, 80), "custom_id": f"wm:{cid}"[:100]}
    if emoji:
        b["emoji"] = {"name": emoji}
    if disabled:
        b["disabled"] = True
    return b


def _components(buttons):
    """Pack buttons into action rows (5 per row, 5 rows max)."""
    buttons = buttons[:25]
    return [{"type": 1, "components": buttons[i:i + 5]} for i in range(0, len(buttons), 5)]


def _bot_can_post(cfg):
    return bool(cfg.get("discord_bot_enabled") and cfg.get("discord_bot_alerts", True)
                and (cfg.get("discord_bot_token") or "").strip() and _bot.get("status") == "online")


def _hook_channel(hook):
    """The channel a webhook posts into (cached). Webhook URLs answer GET without auth."""
    hid = url_to_filename(hook)
    with _dc_lock:
        rt = _dc_load_rt()
        ch = (rt.get("hook_channels") or {}).get(hid)
    if ch:
        return ch, None
    info, err = _dc_request("GET", hook)
    if info is None or not info.get("channel_id"):
        return None, err or "webhook has no channel"
    with _dc_lock:
        rt = _dc_load_rt()
        rt.setdefault("hook_channels", {})[hid] = info["channel_id"]
        _dc_save_rt(rt)
    return info["channel_id"], None


def _bot_send(cfg, hook, payload, files, thread_key, thread_name, components, forum):
    token = (cfg.get("discord_bot_token") or "").strip()
    headers = {"Authorization": f"Bot {token}"}
    ch, err = _hook_channel(hook)
    if not ch:
        return None, err
    body = {k: v for k, v in payload.items() if k not in ("username", "avatar_url", "thread_name")}
    body["components"] = components
    if not forum:
        return _dc_request("POST", f"{DISCORD_API}/channels/{ch}/messages", body, files, None, headers)
    key = thread_key or "general"
    tid = ((_dc_load_rt().get("threads")) or {}).get(key)
    if tid:
        msg, err = _dc_request("POST", f"{DISCORD_API}/channels/{tid}/messages", body, files, None, headers)
        if msg is not None or not any(c in (err or "") for c in _THREAD_GONE_CODES):
            return msg, err
    thread, err = _dc_request("POST", f"{DISCORD_API}/channels/{ch}/threads",
                              {"name": _trim(thread_name or key, 100), "message": body}, files, None, headers)
    if thread is None:
        return None, err
    rt = _dc_load_rt()
    rt.setdefault("threads", {})[key] = thread["id"]
    _dc_save_rt(rt)
    first = thread.get("message") or {}
    return {"id": first.get("id", thread["id"]), "channel_id": thread["id"]}, None


# ─────────────────────────────────────────────
# 1.7: RANSOMWARE.LIVE (PRO API)
# ─────────────────────────────────────────────
# A Discord-only feed: nothing from ransomware.live is stored in webmon's
# sites, history or dashboard (webmon's own checks are faster), and its alerts
# go to Discord only, never Telegram or Home Assistant.
# Free key from my.ransomware.live, sent as X-API-KEY. Used for:
#   - /search and /group in Discord (every group ransomware.live tracks)
#   - "also claimed by" lines on new-entry cards (lookups by the entry's domain)
#   - keyword watch across ALL groups: /victims/recent is polled every 30 min
# Calls are cached and kept low (the free tier has a daily quota).
# ransomware.live's terms: commercial use needs the owner's permission.

RLIVE_API = "https://api-pro.ransomware.live"
RLIVE_STATE_FILE = os.path.expanduser(_env(
    "WEBMON_RLIVE_STATE", os.path.splitext(STATE_FILE)[0] + "_rlive.json"))
RLIVE_POLL_SECONDS = 1800   # default; see rl_interval()
RLIVE_FAIR_USE_MONTH = 500_000


def rl_interval(cfg):
    try:
        mins = int(cfg.get("rlive_poll_minutes") or 30)
    except Exception:
        mins = 30
    return max(1, min(mins, 60)) * 60


def rl_calls_estimate(cfg):
    """API calls per month at the chosen interval (keyword watch + country feed)."""
    per_poll = 0
    if cfg.get("rlive_keyword_watch", True) or cfg.get("rlive_watch_keywords") or cfg.get("rlive_global_feed"):
        per_poll += 1
    if cfg.get("rlive_country_feed"):
        per_poll += len(_countries(cfg))
    return int(per_poll * (30 * 86400 / rl_interval(cfg)))
_rl_cache = {}
_rl_lock = threading.RLock()
_DOMAIN_RE = re.compile(r"\b((?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+(?:[a-z]{2,24}))\b", re.I)
_NOT_DOMAINS = (".onion", ".png", ".jpg", ".jpeg", ".gif", ".pdf", ".zip", ".rar", ".7z", ".txt", ".html", ".php")


def rl_enabled(cfg):
    return bool(cfg.get("rlive_enabled") and (cfg.get("rlive_api_key") or "").strip())


def rl_get(cfg, path, params=None, ttl=600):
    """GET from the PRO API with a small cache. Returns (json, None) or (None, error)."""
    key = (cfg.get("rlive_api_key") or "").strip()
    if not key:
        return None, "No ransomware.live API key set"
    ck = path + "?" + json.dumps(params or {}, sort_keys=True)
    with _rl_lock:
        hit = _rl_cache.get(ck)
        if hit and time.time() - hit[0] < ttl:
            return hit[1], None
    try:
        r = requests.get(RLIVE_API + path, params=params, timeout=20,
                         headers={"X-API-KEY": key, "Accept": "application/json",
                                  "User-Agent": f"DKrypt-webmon/{read_version()}"})
    except Exception as e:
        return None, f"ransomware.live unreachable: {e}"
    if r.status_code in (401, 403):
        return None, "ransomware.live rejected the API key (check it at my.ransomware.live)"
    if r.status_code == 429:
        return None, "ransomware.live rate limit reached, try again later"
    if r.status_code == 404:
        return [], None
    if r.status_code >= 400:
        return None, f"ransomware.live HTTP {r.status_code}"
    try:
        data = r.json()
    except Exception:
        return None, "ransomware.live sent something that isn't JSON"
    with _rl_lock:
        _rl_cache[ck] = (time.time(), data)
        if len(_rl_cache) > 500:
            for k in sorted(_rl_cache, key=lambda k: _rl_cache[k][0])[:100]:
                _rl_cache.pop(k, None)
    return data, None


def _rl_list(data):
    """Victim lists come back bare or wrapped ({"victims": [...]} etc.)."""
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for k in ("victims", "results", "data", "items"):
            if isinstance(data.get(k), list):
                return data[k]
        for v in data.values():
            if isinstance(v, list) and v and isinstance(v[0], dict):
                return v
    return []


def rl_search(cfg, q, limit=10):
    data, err = rl_get(cfg, "/victims/search", {"q": q})
    if data is None:
        return None, err
    return _rl_list(data)[:limit], None


def rl_group(cfg, name):
    data, err = rl_get(cfg, f"/groups/{requests.utils.quote(name.strip().lower(), safe='')}", ttl=3600)
    if data is None:
        return None, err
    if isinstance(data, dict) and isinstance(data.get("group"), dict):
        data = data["group"]
    if isinstance(data, list):
        data = data[0] if data else {}
    return data or None, (None if data else "Group not found")


def rl_validate(cfg):
    data, err = rl_get(cfg, "/validate", ttl=0)
    if data is None:
        return False, err
    who = ""
    if isinstance(data, dict):
        who = data.get("client") or data.get("client_id") or data.get("name") or ""
    return True, f"Key works{(' (' + str(who) + ')') if who else ''}"


def _v(v, *keys, default=""):
    for k in keys:
        if isinstance(v, dict) and v.get(k):
            return v[k]
    return default


def rl_victim_line(v, with_link=True):
    name = _md(_trim(_v(v, "victim", "post_title"), 70))
    group = _md(_v(v, "group", "group_name"))
    when = str(_v(v, "discovered", "attackdate", "published"))[:10]
    bits = [b for b in (_v(v, "country"), _md(_v(v, "activity"))) if b]
    link = _v(v, "permalink")
    head = f"[{name}]({link})" if (with_link and link) else f"**{name}**"
    return f"{head} · **{group}** · {when}" + (f" · {' · '.join(bits)}" if bits else "")


def _domain_in(text):
    for m in _DOMAIN_RE.finditer(text or ""):
        d = m.group(1).lower().strip(".")
        if not d.endswith(_NOT_DOMAINS) and "." in d and not d.replace(".", "").isdigit():
            return d
    return None


def rl_enrich_blocks(cfg, blocks, max_lookups=9):
    """For new entries with a domain, look them up on ransomware.live.
    Returns {block: [victim, ...]} for the ones found."""
    if not rl_enabled(cfg) or not cfg.get("rlive_enrich", True):
        return {}
    out = {}
    for b in list(blocks)[:max_lookups]:
        dom = _domain_in(b)
        if not dom:
            continue
        found, err = rl_search(cfg, dom, limit=5)
        if found:
            out[b] = found
        elif err:
            add_log("WARN", f"ransomware.live lookup failed: {err}")
            break
    return out


def _rl_load():
    try:
        with open(RLIVE_STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def _rl_save(st):
    with open(RLIVE_STATE_FILE, "w") as f:
        json.dump(st, f, indent=2)


def rl_watch_keywords(cfg=None, force=False):
    """Keyword watch across every group ransomware.live tracks (not just your
    sites). Each victim alerts once per keyword."""
    cfg = cfg or load_config()
    main_on = cfg.get("rlive_keyword_watch", True) and cfg.get("keyword_alerts_enabled")
    watch = [k for k in cfg.get("rlive_watch_keywords", []) if (k or "").strip()]
    global_on = bool(cfg.get("rlive_global_feed"))
    if not rl_enabled(cfg) or not _dc_enabled(cfg) or not (main_on or watch or global_on):
        return 0
    st = _rl_load()
    if not force and time.time() - float(st.get("last_poll", 0)) < rl_interval(cfg) - 5:
        return 0
    data, err = rl_get(cfg, "/victims/recent", ttl=0)
    st["last_poll"] = time.time()
    if data is None:
        _rl_save(st)
        add_log("WARN", f"ransomware.live keyword watch: {err}")
        return 0
    seen = set(st.get("alerted", []))
    kws = [(k, "main") for k in cfg.get("keywords", []) if (k or "").strip()] if main_on else []
    kws += [(k, "watch") for k in watch if k.lower() not in {x.lower() for x, _ in kws}]
    fired = 0
    for v in _rl_list(data):
        text = f"{_v(v, 'victim', 'post_title')} {_v(v, 'website')} {_v(v, 'description')}"
        for kw, src in kws:
            tag = f"{_v(v, 'id') or text[:80]}|{kw.lower()}"
            if tag in seen or kw.strip().lower() not in text.lower():
                continue
            seen.add(tag)
            fired += 1
            _safe(rl_notify_keyword, cfg, kw, v, src)
    st["alerted"] = list(seen)[-5000:]
    _rl_save(st)
    if global_on:
        _safe(rl_global_feed, cfg, _rl_list(data))
    return fired


def rl_global_feed(cfg, victims):
    """2.1: every new claim ransomware.live lists, all groups and countries,
    posted to #all-claims. Shares the keyword watch's request (no extra calls).
    Starts from when it's switched on (no backlog)."""
    st = _rl_load()
    first_run = "global_seen" not in st
    seen = set(st.get("global_seen", []))
    fresh = []
    for v in victims:
        vid = str(_v(v, "id") or f"{_v(v, 'victim')}@{_v(v, 'group')}")
        if vid not in seen:
            seen.add(vid)
            fresh.append(v)
    st["global_seen"] = list(seen)[-6000:]
    _rl_save(st)
    if first_run:
        add_log("INFO", f"ransomware.live all-claims feed started: {len(fresh)} existing claims skipped (no backlog)")
        return 0
    if not fresh:
        return 0
    ch = rl_global_channel(cfg)
    if not ch:
        return 0
    fresh.sort(key=lambda v: str(_v(v, "discovered")))
    mine = set(_countries(cfg)) if cfg.get("rlive_country_feed") else set()
    kws = [k.strip().lower() for k in list(cfg.get("keywords", [])) + list(cfg.get("rlive_watch_keywords", [])) if k and k.strip()]
    state = load_state()
    embeds = []
    for v in fresh[:50]:
        name, group = _v(v, "victim", "post_title"), _v(v, "group", "group_name")
        cc = str(_v(v, "country")).upper()
        text = f"{name} {_v(v, 'website')}".lower()
        hit = any(k in text for k in kws)
        seen_w = _seen_by_webmon(state, cfg, v)
        bits = [f"**{_md(group)}**"]
        if _v(v, "activity"):
            bits.append(f"🏭 {_md(_v(v, 'activity'))}")
        if _v(v, "website"):
            bits.append(f"🌐 {_trim(_v(v, 'website'), 60)}")
        desc = " · ".join(bits)
        if hit:
            desc = "🚨 **Matches your keyword watch**\n" + desc
        if seen_w:
            desc += f"\n👁️ webmon saw this on **{_md(seen_w[0])}** {_rel(seen_w[1])}"
        e = {"title": _trim(f"{flag(cc)} {name}".strip(), 256), "description": _trim(desc, 600),
             "color": DC_RED if hit else (DC_AMBER if cc in mine else DC_BLUE)}
        if _v(v, "permalink"):
            e["url"] = _v(v, "permalink")
        if _v(v, "website"):
            e["thumbnail"] = {"url": _favicon(str(_v(v, "website")).replace("www.", ""))}
        embeds.append(e)
    # 10 cards per message, a short headline on each (what your phone shows)
    for i in range(0, len(embeds), 10):
        chunk = embeds[i:i + 10]
        groups = sorted({_v(v, "group", "group_name") for v in fresh[i:i + 10]})
        head = (f"🌐 {len(chunk)} new claim{'s' if len(chunk) != 1 else ''} on ransomware.live · "
                + ", ".join(groups[:4]) + (f" +{len(groups) - 4}" if len(groups) > 4 else ""))
        _dc_post_to(cfg, ch, {"content": _trim(head, 300), "embeds": chunk})
    if len(fresh) > 50:
        _dc_post_to(cfg, ch, {"content": f"…and {len(fresh) - 50} more. See https://www.ransomware.live"})
    return len(fresh)


def rl_global_channel(cfg):
    """#all-claims made by the bot in the ransomware.live category; else the fallback webhook."""
    ent = (_dc_load_rt().get("country_channels") or {}).get("_global")
    if ent and not ent.get("archived"):
        return ent
    if _bot_can_manage(cfg):
        gid, err = _guild_id(cfg)
        if gid:
            with _gc_lock:
                cat, err = _category(cfg, gid, COUNTRY_CATEGORY)
                if cat:
                    ent, err = _make_channel(cfg, gid, cat, "all-claims",
                                             "Every new claim ransomware.live lists, all groups and countries (webmon)",
                                             iconed("all-claims"))
                    if ent:
                        rt = _dc_load_rt()
                        rt.setdefault("country_channels", {})["_global"] = ent
                        _dc_save_rt(rt)
                        _dc_post_to(cfg, ent, {"content": "🌐 Every new claim on ransomware.live will post here, "
                                                          f"checked every {rl_interval(cfg) // 60} min. Starts with the "
                                                          "next new claim (no backlog). 🚨 = keyword match, amber = "
                                                          "your country channels, 👁️ = webmon already saw it."})
                        return ent
        add_log("WARN", f"Couldn't create #all-claims: {err}")
    hook = (cfg.get("discord_country_webhook_url") or "").strip()
    return {"webhook_url": hook} if dc_valid_hook(hook) else None


def rl_notify_keyword(cfg, kw, v, src="main"):
    name = _v(v, "victim", "post_title")
    group = _v(v, "group", "group_name")
    link = _v(v, "permalink")
    add_log("ALERT", f"🚨 KEYWORD MATCH on ransomware.live: {kw} ({name}, {group})")
    if _dc_enabled(cfg):
        mention, allowed = _dc_mention(cfg)
        embed = {
            "title": _trim(f"🚨 KEYWORD MATCH (ransomware.live): {kw}", 256),
            "description": _trim(f"Claimed by **{_md(group)}**, a group webmon may not be watching directly.\n\n"
                                 + rl_victim_line(v), 4000),
            "color": DC_RED, "timestamp": _utc_iso(), "footer": _footer(),
            "fields": [{"name": "Website", "value": _trim(_v(v, "website", default="-"), 1000), "inline": True},
                       {"name": "Discovered", "value": str(_v(v, "discovered", default="-"))[:19], "inline": True}],
        }
        if link:
            embed["url"] = link
        shot = _v(v, "screenshot")
        if str(shot).startswith("http"):
            embed["image"] = {"url": shot}
        payload = {"content": f"{mention} 🚨 Keyword **{_md(kw)}** claimed by **{_md(group)}** (ransomware.live)".strip(),
                   "embeds": [embed], "allowed_mentions": allowed}
        if src == "watch":
            # 1.8: the ransomware.live watch list has its own channel (#rl-watch)
            ch = rl_watch_channel(cfg)
            payload["embeds"][0]["title"] = _trim(f"👀 ransomware.live watch: {kw}", 256)
            msg = _dc_post_to(cfg, ch, {k: v2 for k, v2 in payload.items() if k != "allowed_mentions"}) if ch else None
            err = None if msg is not None else "no watch channel"
        else:
            msg, err = dc_send(cfg, "keyword", payload, None, "rlive", "🌐 ransomware.live")
        add_log("INFO" if msg is not None else "ERROR", f"ransomware.live keyword alert to Discord: {err or 'sent'}")


# ─────────────────────────────────────────────
# 1.8: A CHANNEL PER GROUP (bot) + COUNTRY FEED (ransomware.live)
# ─────────────────────────────────────────────
# Channel per group: the bot creates a text channel for each monitored group
# under a "Leak sites" category, with its own webhook, and every change alert
# is ALSO posted there (the main / forum channel keeps getting it too, so the
# two layouts can be compared). Sites that share a group name share a
# channel. Removed groups move to an "Archive" category; renamed ones follow.
#
# Country feed: every 30 min, new ransomware.live victims in the chosen
# countries are posted to a channel per country (e.g. #australia). Discord
# only, starts from when it's switched on (no backlog).

GROUP_CATEGORY = "Leak sites"
ARCHIVE_CATEGORY = "Archive"
COUNTRY_CATEGORY = "ransomware.live"
COUNTRY_NAMES = {
    "AU": "australia", "NZ": "new-zealand", "US": "united-states", "GB": "united-kingdom",
    "UK": "united-kingdom", "CA": "canada", "DE": "germany", "FR": "france", "IT": "italy",
    "ES": "spain", "JP": "japan", "IN": "india", "SG": "singapore", "BR": "brazil",
    "NL": "netherlands", "BE": "belgium", "CH": "switzerland", "SE": "sweden", "IE": "ireland",
}
_gc_lock = threading.RLock()


def _slug(name):
    s = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")
    return (s or "group")[:90]


def site_group(cfg, url):
    """The channel a site posts to: its group name (⚙ › Discord), else nickname."""
    g = (((cfg.get("sites") or {}).get(url) or {}).get("group") or "").strip()
    if g:
        return g
    nick = (cfg.get("nicknames", {}) or {}).get(url)
    return nick or (urlparse(url).hostname or url)


def _bot_headers(cfg):
    token = (cfg.get("discord_bot_token") or "").strip()
    return {"Authorization": f"Bot {token}"} if token else None


def _bot_can_manage(cfg):
    return bool(cfg.get("discord_bot_enabled") and _bot_headers(cfg))


def _guild_id(cfg):
    gid = (cfg.get("discord_bot_guild_id") or "").strip()
    if gid.isdigit():
        return gid, None
    hook = _dc_hook(cfg, "site")
    if not hook:
        return None, "Set the Server ID under ⚙ › Discord Bot"
    info, err = _dc_request("GET", hook)
    if info and info.get("guild_id"):
        return info["guild_id"], None
    return None, err or "Couldn't work out the server; set the Server ID under ⚙ › Discord Bot"


def _perm_hint(err):
    if err and ("50013" in err or "Missing Permissions" in err or "50001" in err):
        return err + " - give the bot Manage Channels + Manage Webhooks (click Invite bot again under ⚙ › Discord Bot)"
    return err


def _category(cfg, gid, name, channels=None):
    h = _bot_headers(cfg)
    if channels is None:
        channels, err = _dc_request("GET", f"{DISCORD_API}/guilds/{gid}/channels", headers=h)
        if channels is None:
            return None, _perm_hint(err)
    for c in channels:
        if c.get("type") == 4 and (c.get("name") or "").lower() == name.lower():
            return c["id"], None
    c, err = _dc_request("POST", f"{DISCORD_API}/guilds/{gid}/channels", {"name": name, "type": 4}, headers=h)
    return (c or {}).get("id"), _perm_hint(err)


def _make_channel(cfg, gid, cat_id, name, topic, display_name=None):
    """Text channel + its own webhook (so alerts still arrive if the bot is offline)."""
    h = _bot_headers(cfg)
    body = {"name": display_name or _slug(name), "type": 0, "topic": _trim(topic, 1000)}
    if cat_id:
        body["parent_id"] = cat_id
    ch, err = _dc_request("POST", f"{DISCORD_API}/guilds/{gid}/channels", body, headers=h)
    if ch is None:
        return None, _perm_hint(err)
    wh, err = _dc_request("POST", f"{DISCORD_API}/channels/{ch['id']}/webhooks",
                          {"name": (cfg.get("discord_username") or "DKrypt webmon")[:80]}, headers=h)
    hook = f"https://discord.com/api/webhooks/{wh['id']}/{wh['token']}" if wh and wh.get("token") else ""
    if not hook:
        add_log("WARN", f"Channel #{ch.get('name')} created, but no webhook: {_perm_hint(err)}")
    return {"channel_id": ch["id"], "webhook_url": hook, "name": ch.get("name") or _slug(name)}, None


def _repair_webhook(cfg, ent):
    """2.2: a bot-made channel's webhook was deleted: make a new one in the SAME
    channel (never a duplicate channel) and update every map that points at it."""
    if not (ent and ent.get("channel_id") and _bot_can_manage(cfg)):
        return None
    wh, err = _dc_request("POST", f"{DISCORD_API}/channels/{ent['channel_id']}/webhooks",
                          {"name": (cfg.get("discord_username") or "DKrypt webmon")[:80]}, headers=_bot_headers(cfg))
    if not (wh and wh.get("token")):
        add_log("WARN", f"Couldn't remake a webhook: {_perm_hint(err)}")
        return None
    hook = f"https://discord.com/api/webhooks/{wh['id']}/{wh['token']}"
    with _gc_lock:
        rt = _dc_load_rt()
        for mapname in ("group_channels", "country_channels"):
            for e in (rt.get(mapname) or {}).values():
                if e.get("channel_id") == ent["channel_id"]:
                    e["webhook_url"] = hook
        _dc_save_rt(rt)
    ent["webhook_url"] = hook
    add_log("INFO", "Remade a deleted Discord webhook for a bot channel")
    return hook


def _group_icon(cfg, urls, state):
    """🔴 if an active site in the group is down, 🟢 if any is active, ⏸ if all paused."""
    paused = set(cfg.get("paused_urls", []))
    active = [u for u in urls if u not in paused]
    if not active:
        return "⏸"
    if cfg.get("discord_channel_down_icon", True) and any((state.get(u) or {}).get("down_alerted") for u in active):
        return "🔴"
    return "🟢"


def _channel_name(cfg, key, urls, state):
    if not cfg.get("discord_channel_icons", True):
        return key
    return f"{_group_icon(cfg, urls, state)}┃{key}"


def sync_group_channels(cfg=None, state=None):
    """Create channels for new groups, rename, archive removed ones. Returns (ok, detail)."""
    cfg = cfg or load_config()
    if not cfg.get("discord_group_channels"):
        return False, "Channel per group is off"
    if not _bot_can_manage(cfg):
        return False, "Needs the Discord bot (⚙ › Discord Bot) to create channels"
    gid, err = _guild_id(cfg)
    if not gid:
        return False, err
    h = _bot_headers(cfg)
    with _gc_lock:
        channels, err = _dc_request("GET", f"{DISCORD_API}/guilds/{gid}/channels", headers=h)
        if channels is None:
            return False, _perm_hint(err)
        live = {c["id"]: c for c in channels}
        rt = _dc_load_rt()
        gmap = rt.setdefault("group_channels", {})
        state = state if state is not None else load_state()
        wanted = {}
        for u in cfg.get("urls", []):
            g = site_group(cfg, u)
            wanted.setdefault(_slug(g), {"label": g, "urls": []})["urls"].append(u)
        cat, err = _category(cfg, gid, GROUP_CATEGORY, channels)
        if not cat:
            return False, err
        made, renamed, archived, restored = 0, 0, 0, 0
        for key, w in wanted.items():
            ent = gmap.get(key)
            if not ent:
                # Renamed group: same site(s) as an existing channel -> rename that one,
                # so its history stays in one place.
                for k2, e2 in list(gmap.items()):
                    if k2 not in wanted and set(e2.get("urls") or []) & set(w["urls"]):
                        ent = gmap[key] = gmap.pop(k2)
                        break
            if ent and ent.get("channel_id") not in live:
                ent = None                       # channel was deleted in Discord: make a new one
            if not ent:
                topic = f"webmon alerts for {w['label']}: " + " · ".join(w["urls"])
                ent, err = _make_channel(cfg, gid, cat, w["label"], topic,
                                         _channel_name(cfg, key, w["urls"], state))
                if not ent:
                    _dc_save_rt(rt)
                    return False, err
                ent["applied"] = _channel_name(cfg, key, w["urls"], state)
                ent["urls"] = w["urls"]
                gmap[key] = ent
                made += 1
                continue
            ent["urls"] = w["urls"]
            c = live[ent["channel_id"]]
            patch = {}
            if c.get("parent_id") != cat:
                patch["parent_id"] = cat
                restored += 1
            want_name = _channel_name(cfg, key, w["urls"], state)
            # Compare with what we last set (Discord may tidy the name it stores),
            # so we never loop on renames.
            if ent.get("applied") != want_name:
                patch["name"] = want_name
                renamed += 1
            if patch:
                # Discord allows ~2 renames per channel per 10 min: if we're over,
                # leave it for the next sync rather than blocking.
                _, perr = _dc_request("PATCH", f"{DISCORD_API}/channels/{ent['channel_id']}", patch,
                                      headers=h, give_up_over=20)
                if not perr and "name" in patch:
                    ent["applied"] = want_name
                if perr and "rate limit" in perr:
                    add_log("INFO", f"#{key}: rename waiting on Discord's limit, will retry")
            ent.pop("archived", None)
        stale = [k for k in gmap if k not in wanted and not gmap[k].get("archived")]
        if stale:
            arch, err = _category(cfg, gid, ARCHIVE_CATEGORY, channels)
            for k in stale:
                if gmap[k].get("channel_id") in live and arch:
                    _dc_request("PATCH", f"{DISCORD_API}/channels/{gmap[k]['channel_id']}", {"parent_id": arch}, headers=h)
                gmap[k]["archived"] = True
                archived += 1
        _dc_save_rt(rt)
    detail = (f"{len(wanted)} group channel(s): {made} created, {renamed} renamed, "
              f"{archived} archived, {restored} restored")
    if made or renamed or archived or restored:
        add_log("INFO", f"Discord channels synced: {detail}")
    return True, detail


def _group_channel(cfg, url):
    key = _slug(site_group(cfg, url))
    ent = (_dc_load_rt().get("group_channels") or {}).get(key)
    if ent and not ent.get("archived"):
        return ent
    ok, _ = _safe(sync_group_channels, cfg) or (False, "")
    return ((_dc_load_rt().get("group_channels") or {}).get(key)) if ok else None


def dc_send_group_copy(cfg, url, payload, files=None, components=None):
    """Post the same alert to the site's group channel (bot with buttons, else its webhook)."""
    if not cfg.get("discord_group_channels") or not _dc_enabled(cfg):
        return None, "off"
    ent = _group_channel(cfg, url)
    if not ent:
        return None, "no group channel"
    body = {k: v for k, v in payload.items() if k != "thread_name"}
    body.setdefault("allowed_mentions", {"parse": []})
    if components and _bot_can_post(cfg):
        msg, err = _dc_request("POST", f"{DISCORD_API}/channels/{ent['channel_id']}/messages",
                               {**{k: v for k, v in body.items() if k not in ("username", "avatar_url")},
                                "components": components}, files, None, _bot_headers(cfg))
        if msg is not None:
            return msg, None
    if ent.get("webhook_url"):
        body.setdefault("username", (cfg.get("discord_username") or "DKrypt webmon")[:80])
        msg, err = _dc_request("POST", ent["webhook_url"], body, files, {"wait": "true"})
        if msg is not None:
            return msg, None
    else:
        err = "group channel has no webhook"
    if err and "10015" in err and _repair_webhook(cfg, ent):          # webhook deleted: remake it
        return _dc_request("POST", ent["webhook_url"], body, files, {"wait": "true"})
    if err and "10003" in err:                                       # channel deleted: rebuild next sync
        with _gc_lock:
            rt = _dc_load_rt()
            (rt.get("group_channels") or {}).pop(_slug(site_group(cfg, url)), None)
            _dc_save_rt(rt)
    return None, err


def sync_thread_titles(cfg=None, state=None):
    """1.9: the same 🟢 / ⏸ / 🔴 at the start of each site's forum thread title."""
    cfg = cfg or load_config()
    if not (cfg.get("discord_forum_threads") and cfg.get("discord_channel_icons", True) and _bot_can_manage(cfg)):
        return 0
    state, h = (state if state is not None else load_state()), _bot_headers(cfg)
    rt = _dc_load_rt()
    threads, titles = rt.get("threads") or {}, rt.setdefault("thread_titles", {})
    changed = 0
    for u in cfg.get("urls", []):
        key, name = _site_thread(cfg, u)
        tid = threads.get(key)
        if not tid:
            continue
        want = _trim(f"{_group_icon(cfg, [u], state)} {name}", 100)
        if titles.get(tid) == want:
            continue
        _, err = _dc_request("PATCH", f"{DISCORD_API}/channels/{tid}", {"name": want}, headers=h, give_up_over=20)
        if not err:
            titles[tid] = want
            changed += 1
        elif "50013" in err or "Missing Permissions" in err:
            add_log("WARN", "Can't rename forum threads: give the bot Manage Threads (Server Settings › Roles)")
            break
    _dc_save_rt(rt)
    return changed


def refresh_discord_names(state=None):
    """Run after pause / resume / a site going down or coming back. state: the
    live check state (the loop only saves it at the end of a cycle)."""
    cfg = load_config()
    if cfg.get("discord_group_channels") and _bot_can_manage(cfg):
        _safe(sync_group_channels, cfg, state)
    _safe(sync_thread_titles, cfg, state)


def _deadline_channel(cfg):
    """Where reminders + the board go: your webhook if set, else the bot's #deadlines."""
    hook = (cfg.get("discord_deadline_webhook_url") or "").strip()
    if dc_valid_hook(hook):
        return {"webhook_url": hook}
    if not (cfg.get("discord_deadline_channel", True) and _bot_can_manage(cfg)):
        return None
    ent = (_dc_load_rt().get("country_channels") or {}).get("_deadlines")
    if ent:
        return ent
    gid, err = _guild_id(cfg)
    if not gid:
        return None
    with _gc_lock:
        ent, err = _make_channel(cfg, gid, None, "deadlines",
                                 "Publication deadlines you're tracking in webmon (⏰), with reminders",
                                 iconed("deadlines"))
        if not ent:
            add_log("WARN", f"Couldn't create #deadlines: {err}")
            return None
        rt = _dc_load_rt()
        rt.setdefault("country_channels", {})["_deadlines"] = ent
        _dc_save_rt(rt)
    add_log("INFO", "Discord: created #deadlines")
    return ent


def build_deadline_board():
    now = _now_epoch()
    dls = list_deadlines()
    active = [d for d in dls if not d.get("done")]
    passed = [d for d in dls if d.get("done")][:10]
    lines = [f"⏰ <t:{d['due']}:R> · **{_md(_trim(clean_label(d['victim']), 70))}** · {_md(d['site'])} · <t:{d['due']}:f>"
             for d in active]
    if passed:
        lines += ["", "**Passed**"] + [f"⌛ ~~{_md(_trim(clean_label(d['victim']), 70))}~~ · {_md(d['site'])} · <t:{d['due']}:R>"
                                       for d in passed]
    soon = any(d["due"] - now < 3600 for d in active)
    return {
        "title": f"⏰ Tracked deadlines ({len(active)})",
        "description": _trim("\n".join(lines) or "Nothing tracked. Click ⏰ on a new entry in webmon or Discord.", 4000),
        "color": DC_RED if soon else (DC_AMBER if active else DC_GREY),
        "footer": {"text": "Countdowns update live · this message is edited when deadlines change"},
        "timestamp": _utc_iso(),
    }


def update_deadline_board(cfg=None):
    cfg = cfg or load_config()
    if not _dc_enabled(cfg):
        return False, "Discord off"
    ch = _deadline_channel(cfg)
    if not ch or not ch.get("webhook_url"):
        return False, "No deadlines channel (set a webhook or turn on the bot)"
    hook = ch["webhook_url"].rstrip("/")
    payload = {"embeds": [build_deadline_board()]}
    with _dc_lock:
        rt = _dc_load_rt()
        b = rt.get("deadline_board") or {}
        if b.get("hook") == url_to_filename(hook) and b.get("id"):
            msg, err = dc_edit(hook, b["id"], payload)
            if msg is not None:
                return True, "updated"
        msg, err = _dc_request("POST", hook, {**payload, "username": (cfg.get("discord_username") or "DKrypt webmon")[:80]},
                               None, {"wait": "true"})
        if msg is None:
            return False, err
        rt = _dc_load_rt()
        rt["deadline_board"] = {"hook": url_to_filename(hook), "id": msg.get("id")}
        _dc_save_rt(rt)
    # Pin it (needs Manage Messages; skipped quietly without it)
    if ch.get("channel_id") and _bot_headers(cfg):
        _dc_request("PUT", f"{DISCORD_API}/channels/{ch['channel_id']}/pins/{msg.get('id')}",
                    None, headers=_bot_headers(cfg), give_up_over=5)
    return True, "posted"


def ensure_country_channels(cfg=None):
    """1.9: make each country's channel as soon as it's switched on (with a hello),
    and move channels for countries you've removed into Archive."""
    cfg = cfg or load_config()
    if rl_enabled(cfg) and cfg.get("rlive_global_feed") and _dc_enabled(cfg):
        _safe(rl_global_channel, cfg)              # 2.1: #all-claims straight away
    if not (rl_enabled(cfg) and cfg.get("rlive_country_feed") and _dc_enabled(cfg)):
        return 0
    made = 0
    for cc in _countries(cfg):
        rt = _dc_load_rt()
        ent = (rt.get("country_channels") or {}).get(cc)
        if ent and not ent.get("archived"):
            continue
        if ent and ent.get("archived") and _bot_can_manage(cfg):
            gid, _ = _guild_id(cfg)
            cat, _ = _category(cfg, gid, COUNTRY_CATEGORY) if gid else (None, None)
            if cat:
                _dc_request("PATCH", f"{DISCORD_API}/channels/{ent['channel_id']}", {"parent_id": cat},
                            headers=_bot_headers(cfg), give_up_over=20)
            ent.pop("archived", None)
            rt["country_channels"][cc] = ent
            _dc_save_rt(rt)
            continue
        ch = _country_channel(cfg, cc)
        if ch and ch.get("channel_id"):
            made += 1
            name = COUNTRY_NAMES.get(cc, cc).replace("-", " ").title()
            _dc_post_to(cfg, ch, {"content": f"👀 Watching ransomware.live for new victims in **{name}** "
                                             f"({cc}). Checked every {rl_interval(cfg) // 60} min. "
                                             f"Posts start with the next new claim (no backlog)."})
    # Countries taken off the list -> Archive
    rt = _dc_load_rt()
    keep = set(_countries(cfg))
    gone = [cc for cc, e in (rt.get("country_channels") or {}).items()
            if not cc.startswith("_") and cc not in keep and not e.get("archived") and e.get("channel_id")]
    if gone and _bot_can_manage(cfg):
        gid, _ = _guild_id(cfg)
        arch, _ = _category(cfg, gid, ARCHIVE_CATEGORY) if gid else (None, None)
        for cc in gone:
            if arch:
                _dc_request("PATCH", f"{DISCORD_API}/channels/{rt['country_channels'][cc]['channel_id']}",
                            {"parent_id": arch}, headers=_bot_headers(cfg), give_up_over=20)
            rt["country_channels"][cc]["archived"] = True
        _dc_save_rt(rt)
    return made


SETUP_CATEGORY = "webmon"
CHANNEL_ICONS = {
    "leak-alerts": "🔔", "keyword-hits": "🚨", "system": "⚙️", "status-board": "📊",
    "daily-digest": "🗞️", "deadlines": "⏰", "all-claims": "🌐", "rl-watch": "👀",
}


def iconed(name, icon=None):
    """2.4: '🔔┃leak-alerts' style name (the same look as the group channels)."""
    icon = icon or CHANNEL_ICONS.get(name, "")
    return f"{icon}┃{name}" if icon else name
SETUP_CHANNELS = (
    # channel name, what it's for, settings it fills
    ("leak-alerts", "Victim cards from the sites webmon monitors", ("discord_webhook_url",)),
    ("keyword-hits", "Loud alerts: keyword matches, priority sites, seizures (keep unmuted)", ("discord_keyword_webhook_url",)),
    ("system", "webmon health: site down / back, Tor down / back, monitoring started / stopped",
     ("discord_ops_webhook_url",)),
    ("status-board", "One live message showing every site's status, edited after each check",
     ("discord_status_webhook_url",)),
    ("daily-digest", "The daily summary: new victims per group, trends, keyword hits",
     ("discord_digest_webhook_url",)),
    ("deadlines", "Publication deadlines you're tracking, with reminders and a countdown board", ()),
)


def _bare(name):
    """Channel name without a leading icon (🟢┃inc-ransom -> inc-ransom)."""
    return (name or "").split("┃")[-1].strip().lower()


def auto_setup_discord(cfg=None):
    """2.2: the bot creates (or reuses, by name) the core channels in a "webmon"
    category, makes a webhook in each and fills in every webhook box. Safe to
    click again: existing channels are reused, never duplicated."""
    cfg = cfg or load_config()
    if not _bot_can_manage(cfg):
        return False, "Turn the bot on first (⚙ › Discord Bot), then try again"
    gid, err = _guild_id(cfg)
    if not gid:
        return False, err
    h = _bot_headers(cfg)
    channels, err = _dc_request("GET", f"{DISCORD_API}/guilds/{gid}/channels", headers=h)
    if channels is None:
        return False, _perm_hint(err)
    cat, err = _category(cfg, gid, SETUP_CATEGORY, channels)
    if not cat:
        return False, err
    done, hooks = [], {}
    for name, topic, keys in SETUP_CHANNELS:
        existing = next((c for c in channels if c.get("type") == 0 and _bare(c.get("name")) == name), None)
        if existing:
            ch_id = existing["id"]
            patch = {}
            if existing.get("parent_id") != cat:
                patch["parent_id"] = cat
            if "┃" not in (existing.get("name") or ""):          # leave your own icons alone
                patch["name"] = iconed(name)
            if patch:
                _dc_request("PATCH", f"{DISCORD_API}/channels/{ch_id}", patch, headers=h, give_up_over=20)
            # Reuse a working webhook we already have for this channel (Discord caps a
            # channel at 15), else make one.
            hook = ""
            known = [cfg.get(k) for k in keys] + [((_dc_load_rt().get("country_channels") or {}).get("_deadlines") or {}).get("webhook_url")]
            for cand in known:
                if dc_valid_hook(cand):
                    info, _ = _dc_request("GET", cand)
                    if info and str(info.get("channel_id")) == str(ch_id):
                        hook = cand
                        break
            if not hook:
                wh, err = _dc_request("POST", f"{DISCORD_API}/channels/{ch_id}/webhooks",
                                      {"name": (cfg.get("discord_username") or "DKrypt webmon")[:80]}, headers=h)
                hook = f"https://discord.com/api/webhooks/{wh['id']}/{wh['token']}" if wh and wh.get("token") else ""
            ent = {"channel_id": ch_id, "webhook_url": hook, "name": existing.get("name")}
            done.append(f"#{name} (kept)")
        else:
            ent, err = _make_channel(cfg, gid, cat, name, topic, iconed(name))
            if not ent:
                return False, err
            done.append(f"#{name} (new)")
        if not ent.get("webhook_url"):
            return False, f"Couldn't make a webhook in #{name}: give the bot Manage Webhooks"
        for k in keys:
            hooks[k] = ent["webhook_url"]
        if name == "deadlines":
            rt = _dc_load_rt()
            rt.setdefault("country_channels", {})["_deadlines"] = ent
            rt.pop("deadline_board", None)
            _dc_save_rt(rt)
    by_id = {c["id"]: c for c in channels}
    for key, ent2 in (_dc_load_rt().get("country_channels") or {}).items():
        c = by_id.get(ent2.get("channel_id"))
        if not c or "┃" in (c.get("name") or "") or key == "_deadlines":
            continue
        icon = {"_global": CHANNEL_ICONS["all-claims"], "_watch": CHANNEL_ICONS["rl-watch"]}.get(key) or flag(key)
        if icon:
            _dc_request("PATCH", f"{DISCORD_API}/channels/{c['id']}", {"name": iconed(_bare(c["name"]), icon)},
                        headers=h, give_up_over=20)
    cfg = load_config()
    cfg.update(hooks)
    cfg.update(discord_enabled=True, discord_forum_threads=False, discord_deadline_webhook_url="",
               discord_deadline_channel=True)
    save_config(cfg)
    rt = _dc_load_rt()
    for k in ("threads", "status_board", "hook_channels"):
        rt.pop(k, None)                     # old forum threads / board belonged to the old webhooks
    _dc_save_rt(rt)
    add_log("INFO", "Discord set up automatically: " + ", ".join(done))
    _in_background(dc_update_status_board, load_config(), load_state())
    _in_background(update_deadline_board)
    for name, _, keys in SETUP_CHANNELS[:5]:
        _safe(_dc_request, "POST", hooks[keys[0]], {
            "username": (cfg.get("discord_username") or "DKrypt webmon")[:80],
            "content": f"✅ webmon is set up. This channel: {dict((n, t) for n, t, _ in SETUP_CHANNELS)[name]}."},
            None, {"wait": "true"})
    return True, "Done: " + ", ".join(done) + ". Every webhook box is filled in."


# ── Country feed ─────────────────────────────

def _countries(cfg):
    return [c.strip().upper() for c in re.split(r"[,\s]+", cfg.get("rlive_countries") or "") if c.strip()]


def _country_channel(cfg, cc):
    """Bot-made channel for a country (e.g. #australia), else the fallback webhook."""
    rt = _dc_load_rt()
    ent = (rt.get("country_channels") or {}).get(cc)
    if ent and not ent.get("archived"):
        return ent
    if _bot_can_manage(cfg):
        gid, err = _guild_id(cfg)
        if gid:
            with _gc_lock:
                cat, err = _category(cfg, gid, COUNTRY_CATEGORY)
                if cat:
                    ent, err = _make_channel(cfg, gid, cat, COUNTRY_NAMES.get(cc, f"country-{cc.lower()}"),
                                             f"New ransomware.live victims in {cc}, posted by webmon",
                                             iconed(COUNTRY_NAMES.get(cc, f"country-{cc.lower()}"), flag(cc)))
                    if ent:
                        rt = _dc_load_rt()
                        rt.setdefault("country_channels", {})[cc] = ent
                        _dc_save_rt(rt)
                        return ent
        add_log("WARN", f"Couldn't create the {cc} channel: {err}")
    hook = (cfg.get("discord_country_webhook_url") or "").strip()
    if dc_valid_hook(hook):
        return {"webhook_url": hook}
    return None


def _seen_by_webmon(state, cfg, v):
    """Did one of your own sites already report this victim? Returns (site, ts) or None."""
    name = str(_v(v, "victim", "post_title")).strip().lower()
    dom = str(_v(v, "website")).strip().lower().replace("www.", "")
    for u, s_ in (state or {}).items():
        for h in reversed((s_ or {}).get("history") or []):
            for b in h.get("added") or []:
                bl = b.lower()
                if (dom and dom in bl) or (len(name) >= 5 and name in bl):
                    return nickname_for(cfg, u), h.get("ts")
    return None


def rl_country_feed(cfg=None, force=False):
    cfg = cfg or load_config()
    if not (rl_enabled(cfg) and cfg.get("rlive_country_feed") and _dc_enabled(cfg)):
        return 0
    st = _rl_load()
    if not force and time.time() - float(st.get("country_last_poll", 0)) < rl_interval(cfg) - 5:
        return 0
    st["country_last_poll"] = time.time()
    seen_all = st.setdefault("country_seen", {})
    posted = 0
    now = datetime.now(timezone.utc)
    months = {(now.year, now.month)}
    if now.day <= 2:   # just after a month rolls over, also look at last month
        prev = now.replace(day=1) - timedelta(days=1)
        months.add((prev.year, prev.month))
    state = load_state()
    for cc in _countries(cfg):
        victims = []
        for y, m in sorted(months):
            data, err = rl_get(cfg, "/victims/", {"country": cc, "year": y, "month": m}, ttl=0)
            if data is None:
                add_log("WARN", f"ransomware.live {cc} feed: {err}")
                continue
            victims += _rl_list(data)
        seen = set(seen_all.get(cc, []))
        first_run = cc not in seen_all
        fresh = []
        for v in victims:
            vid = str(_v(v, "id") or f"{_v(v, 'victim')}@{_v(v, 'group')}")
            if vid not in seen:
                seen.add(vid)
                fresh.append(v)
        seen_all[cc] = list(seen)[-3000:]
        if first_run:
            add_log("INFO", f"ransomware.live {cc} feed started: {len(fresh)} existing victims skipped (no backlog)")
            continue
        fresh.sort(key=lambda v: str(_v(v, "discovered")))
        ch = _country_channel(cfg, cc) if fresh else None
        for v in fresh[:15]:
            if ch and _safe(_post_country_victim, cfg, cc, ch, v, state):
                posted += 1
        if len(fresh) > 15 and ch:
            _dc_post_to(cfg, ch, {"content": f"…and {len(fresh) - 15} more new {cc} victims on ransomware.live."})
    _rl_save(st)
    return posted


def _dc_post_to(cfg, ch, payload, components=None):
    if components and ch.get("channel_id") and _bot_can_post(cfg):
        msg, err = _dc_request("POST", f"{DISCORD_API}/channels/{ch['channel_id']}/messages",
                               {"allowed_mentions": {"parse": []}, **payload, "components": components},
                               None, None, _bot_headers(cfg))
        if msg is not None:
            return msg
    if ch.get("webhook_url"):
        body = {"allowed_mentions": {"parse": []}, **payload,
                "username": (cfg.get("discord_username") or "DKrypt webmon")[:80]}
        msg, err = _dc_request("POST", ch["webhook_url"], body, None, {"wait": "true"})
        if msg is None and err and "10015" in err and _repair_webhook(cfg, ch):
            msg, err = _dc_request("POST", ch["webhook_url"], body, None, {"wait": "true"})
        if msg is None:
            add_log("ERROR", f"Discord post failed: {err}")
        return msg
    return None


def _post_country_victim(cfg, cc, ch, v, state):
    name, group = _v(v, "victim", "post_title"), _v(v, "group", "group_name")
    link = _v(v, "permalink")
    seen = _seen_by_webmon(state, cfg, v)
    lines = [f"Claimed by **{_md(group)}**"]
    if seen:
        lines.append(f"👁️ Already reported by webmon on **{_md(seen[0])}** {_rel(seen[1])}")
    embed = {
        "title": _trim(f"🌐 {name}", 256), "color": DC_BLUE if seen else DC_AMBER,
        "description": "\n".join(lines), "timestamp": _utc_iso(),
        "fields": [f for f in (
            {"name": "Sector", "value": _trim(_md(_v(v, "activity")), 1024), "inline": True} if _v(v, "activity") else None,
            {"name": "Website", "value": _trim(_v(v, "website"), 1024), "inline": True} if _v(v, "website") else None,
            {"name": "Discovered", "value": str(_v(v, "discovered"))[:16], "inline": True} if _v(v, "discovered") else None,
        ) if f],
        "footer": {"text": f"ransomware.live · {cc} feed"},
    }
    if link:
        embed["url"] = link
    if str(_v(v, "screenshot")).startswith("http"):
        embed["image"] = {"url": _v(v, "screenshot")}
    comps = None
    if _bot_can_post(cfg):
        block = " · ".join(x for x in (name, _v(v, "website"), f"{group} (ransomware.live)") if x)
        key = register_entries(link or f"rlive:{group}", [block])[0]
        with _dl_lock:
            data = _dl_load()
            if key in data["entries"]:
                data["entries"][key]["site"] = f"{group} (ransomware.live)"
                _dl_save(data)
        comps = _components([_btn("⏰", "Track deadline", f"t:{key}")])
    return _dc_post_to(cfg, ch, {"embeds": [embed]}, comps) is not None


# ── ransomware.live watch list (its own keywords, its own channel) ──

def rl_watch_channel(cfg):
    """#rl-watch made by the bot; else the keyword webhook; else main."""
    ent = (_dc_load_rt().get("country_channels") or {}).get("_watch")
    if ent:
        return ent
    if _bot_can_manage(cfg):
        gid, err = _guild_id(cfg)
        if gid:
            with _gc_lock:
                cat, err = _category(cfg, gid, COUNTRY_CATEGORY)
                if cat:
                    ent, err = _make_channel(cfg, gid, cat, "rl-watch",
                                             "Hits for the ransomware.live watch list (/rlwatch), posted by webmon",
                                             iconed("rl-watch"))
                    if ent:
                        rt = _dc_load_rt()
                        rt.setdefault("country_channels", {})["_watch"] = ent
                        _dc_save_rt(rt)
                        return ent
    hook = _dc_hook(cfg, "keyword")
    return {"webhook_url": hook} if hook else None


# ─────────────────────────────────────────────
# 2.0: SMARTER ALERTS - victim records, facts, change types, crops
# ─────────────────────────────────────────────
# Detection is unchanged (blocks + diff). This layer only decides how a change
# is PRESENTED: lines that belong to one victim are grouped into a record,
# the useful facts are pulled out (name, website, size, country, deadline,
# published), and each record is labelled as new / data published / deadline
# moved / updated / removed. Discord then shows one card per victim with a
# screenshot cropped to that victim.

_SIZE_RE = re.compile(r"\b(\d+(?:[.,]\d+)?)\s*(TB|GB|MB|Tb|Gb|Mb|tb|gb|mb)\b")
_PUBLISHED_RE = re.compile(
    r"\b(?:data\s+(?:is\s+|was\s+|has\s+been\s+)?(?:published|leaked|released|available)|published|leaked|"
    r"download(?:able)?|full\s+dump|files?\s+(?:available|uploaded|published))\b", re.I)
_PENDING_RE = re.compile(
    r"\b(?:will\s+be\s+(?:published|leaked|released)|pending|time\s+(?:remaining|left)|countdown|"
    r"until\s+publication|publication\s+deadline|deadline|publish(?:es|ing)?\s+in|leaks?\s+in)\b", re.I)
_LABELISH_RE = re.compile(
    r"^(?:views?|visits?|size|data|status|country|industry|sector|revenue|employees|website|site|date|added|"
    r"published|updated|deadline|time\s+(?:remaining|left)|files?|description|more|read\s+more|details?|proof|"
    r"publication\s+deadline)\b\s*:?", re.I)
CC_NAMES = {
    "australia": "AU", "new zealand": "NZ", "united states": "US", "usa": "US", "canada": "CA",
    "united kingdom": "GB", "england": "GB", "germany": "DE", "france": "FR", "italy": "IT", "spain": "ES",
    "brazil": "BR", "india": "IN", "japan": "JP", "singapore": "SG", "netherlands": "NL", "belgium": "BE",
    "switzerland": "CH", "sweden": "SE", "ireland": "IE", "mexico": "MX", "israel": "IL", "south africa": "ZA",
    "austria": "AT", "poland": "PL", "portugal": "PT", "argentina": "AR", "colombia": "CO", "chile": "CL",
    "turkey": "TR", "taiwan": "TW", "thailand": "TH", "malaysia": "MY", "indonesia": "ID", "philippines": "PH",
    "south korea": "KR", "hong kong": "HK", "norway": "NO", "denmark": "DK", "finland": "FI",
    "czech republic": "CZ", "greece": "GR", "romania": "RO", "united arab emirates": "AE", "saudi arabia": "SA",
}
_CC_NAME_RE = re.compile(r"\b(" + "|".join(sorted(map(re.escape, CC_NAMES), key=len, reverse=True)) + r")\b", re.I)
_NOT_CC_TLDS = {"io", "ai", "me", "tv", "cc", "co", "ly", "gg", "fm", "to", "ws", "is", "it", "so", "sh", "la", "im"}
_TLD_FIX = {"UK": "GB"}
ITEM_ORDER = ("published", "new", "deadline_moved", "updated", "removed")
ITEM_STYLE = {
    "new": ("🆕", "New victim", DC_GREEN),
    "published": ("📂", "Data published", DC_PURPLE),
    "deadline_moved": ("⏰", "Deadline moved", DC_AMBER),
    "updated": ("✏️", "Updated", DC_BLUE),
    "removed": ("🗑️", "Removed", DC_AMBER),
}


def flag(cc):
    cc = (cc or "").upper()
    return "".join(chr(0x1F1E6 + ord(c) - 65) for c in cc) if len(cc) == 2 and cc.isalpha() else ""


def _country_of(text, domain):
    m = _CC_NAME_RE.search(text or "")
    if m:
        return CC_NAMES[m.group(1).lower()]
    if domain:
        tld = domain.rsplit(".", 1)[-1].lower()
        if len(tld) == 2 and tld not in _NOT_CC_TLDS:
            return _TLD_FIX.get(tld.upper(), tld.upper())
    return ""


def _alnum(s):
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


# ── Records: which lines belong to the same victim ──

def _sig(t):
    return (t.name, " ".join(sorted(t.get("class") or [])))


def extract_records(raw, cfg):
    """Group a page's blocks into victim records: [{"lines": [...], "blocks": [...]}].

    Sites with explicit blocks (profiles, block_selectors, API mode) already
    give one block per victim, so each block is a record split into its parts.
    Generic pages: each line's record is the highest REPEATED element above it
    (a card, row, list item) that holds 2-25 lines - that's how leak sites
    lay out one victim per card."""
    if not raw:
        return []
    cfg2 = cfg if cfg.get("api_url") else with_profile(cfg, raw)
    if cfg2.get("api_url") or cfg2.get("block_selectors"):
        return [{"lines": [p.strip() for p in b.split(" | ") if p.strip()] or [b], "blocks": [b], "sig": "block"}
                for b in content_blocks(raw, cfg2)]
    soup = BeautifulSoup(raw, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    for sel in cfg2.get("ignore_selectors", []):
        for t in soup.select(sel):
            t.decompose()
    strip_volatile(soup)
    roots = []
    for sel in cfg2.get("watch_selectors", []):
        roots.extend(soup.select(sel))
    roots = roots or [soup]
    ignore_text = {s.strip().lower() for s in cfg2.get("ignore_text", []) if s.strip()}
    leaves, seen = [], set()
    for root in roots:
        for el in root.find_all(BLOCK_TAGS):
            if el.find(BLOCK_TAGS):
                continue
            text = _WS_RE.sub(" ", el.get_text(separator=" ", strip=True)).strip()
            if len(text) < 3 or _is_noise_block(text) or text.lower() in ignore_text or text in seen:
                continue
            seen.add(text)
            leaves.append((text, el))
    if not leaves:
        return [{"lines": [b], "blocks": [b], "sig": "line"} for b in segment_blocks(raw, cfg2)]

    leaf_ids = {id(el) for _, el in leaves}
    n_leaves, n_text = {}, {}

    def leaf_count(a):
        k = id(a)
        if k not in n_leaves:
            n_leaves[k] = sum(1 for d in a.find_all(BLOCK_TAGS) if id(d) in leaf_ids) + (1 if k in leaf_ids else 0)
        return n_leaves[k]

    def text_len(a):
        k = id(a)
        if k not in n_text:
            n_text[k] = len(a.get_text(" ", strip=True))
        return n_text[k]

    def container(el):
        best, node = None, el
        for _ in range(10):
            parent = node.parent
            if parent is None or parent.name in (None, "[document]", "html", "body"):
                break
            grand = parent.parent
            if grand is not None and grand.name not in (None, "[document]"):
                sig = _sig(parent)
                same = sum(1 for s in grand.find_all(recursive=False) if _sig(s) == sig)
                if same >= 2 and 2 <= leaf_count(parent) <= 25 and text_len(parent) <= 1500:
                    best = parent
            node = parent
        return best

    groups, order, sigs = {}, [], {}
    for text, el in leaves:
        c = container(el)
        key = id(c) if c is not None else id(el)
        if key not in groups:
            groups[key] = []
            order.append(key)
            # layout signature: same for every victim card / row / list item on a page
            sigs[key] = repr(_sig(c)) if c is not None else repr(_sig(el)) + "<" + repr(_sig(el.parent))
        groups[key].append((text, el))
    out = []
    for k in order:
        texts = [t for t, _ in groups[k]]
        lines = texts
        if len(texts) == 1:
            # One block holding a whole card: split it back into its parts.
            sub = [_WS_RE.sub(" ", x).strip() for x in groups[k][0][1].get_text("\n", strip=True).split("\n")]
            sub = [x for x in sub if len(x) >= 2 and not _is_noise_block(x)]
            if len(sub) >= 2:
                lines = sub
        out.append({"lines": lines, "blocks": texts, "sig": sigs[k]})
    return out


# ── Facts ──

def record_facts(lines, site_url="", seen_epoch=None):
    text = " · ".join(lines)
    site_host = (urlparse(site_url).hostname or "").lower() if site_url else ""
    domain = None
    for m in _DOMAIN_RE.finditer(text):
        d = m.group(1).lower().strip(".")
        if (d.endswith(_NOT_DOMAINS) or d == site_host or d.replace(".", "").isdigit()
                or re.fullmatch(r"\d+(?:\.\d+)+\s*", d)):
            continue
        domain = d[4:] if d.startswith("www.") else d
        break
    size = None
    ms = _SIZE_RE.search(text)
    if ms:
        size = f"{ms.group(1)} {ms.group(2).upper()}"
    due = parse_deadline(text, seen_epoch)
    deadline = date = None
    if due:
        if due > _now_epoch() - 300 or _PENDING_RE.search(text):
            deadline = due
        else:
            date = due
    pending = bool(_PENDING_RE.search(text)) or bool(deadline and deadline > _now_epoch())
    published = bool(_PUBLISHED_RE.search(text)) and not pending

    name = ""
    for ln in lines:
        c = clean_label(ln).strip(" ·|-:")
        if not c or len(c) < 2:
            continue
        if _LABELISH_RE.match(c) or _SIZE_RE.fullmatch(c) or _COUNTDOWN_RE.fullmatch(c):
            continue
        if domain and _alnum(c) == _alnum(domain):
            continue
        if parse_deadline(c) and len(re.sub(r"[\d\-/.: ]|utc|gmt", "", c.lower())) < 4:
            continue        # a bare date
        name = c
        break
    if not name:
        name = domain or clean_label(lines[0] if lines else "")
    # "Theta Pty Ltd - theta.com.au - 1TB": the name is the first part that isn't
    # a website or a size (only splits on spaced separators, so "Coca-Cola" stays).
    parts = [p.strip() for p in re.split(r"\s+[-–|·,]\s+|\s*[·|]\s*", name) if p and p.strip()]
    if len(parts) > 1:
        keep = [p for p in parts
                if not (domain and domain in p.lower()) and not _DOMAIN_RE.fullmatch(p)
                and not _SIZE_RE.fullmatch(p) and len(_alnum(p)) >= 2]
        if keep:
            name = keep[0]
    name = _trim(re.sub(r"\s*[|·]\s*$", "", name), 120)

    used = {name}
    extra = []
    for ln in lines:
        c = clean_label(ln)
        if not c or c in used or c == name:
            continue
        if (domain and _alnum(c) == _alnum(domain)) or _SIZE_RE.fullmatch(c.strip()):
            continue
        # Lines that only restate a fact already shown as a field are dropped.
        rest = c
        if domain:
            rest = re.sub(re.escape(domain), "", rest, flags=re.I)
        rest = _SIZE_RE.sub("", rest)
        rest = _DT_ISO_RE.sub("", _DT_DMY_RE.sub("", _DT_MON_RE.sub("", rest)))
        rest = re.sub(r"\b(?:website|site|domain|url|size|data|publication\s+deadline|deadline|"
                      r"time\s+(?:remaining|left)|country|utc|gmt|www)\b|[:·|,;\-–]", " ", rest, flags=re.I)
        rest = re.sub(_CC_NAME_RE, " ", rest)
        if len(_alnum(rest)) < 4:
            continue
        extra.append(c)
    return {
        "name": name, "domain": domain or "", "size": size or "",
        "country": _country_of(text, domain), "deadline": deadline, "date": date,
        "published": published, "pending": pending,
        "extra": _trim(" · ".join(extra), 300), "lines": [_clip(x) for x in lines[:12]],
    }


def record_id(f):
    return f.get("domain") or _alnum(f.get("name"))[:60] or _alnum(" ".join(f.get("lines") or []))[:60]


def describe_change(old_raw, new_raw, cfg, diff, site_url, seen_iso=None):
    """Turn a block diff into labelled victim items (see ITEM_STYLE)."""
    seen = _epoch(seen_iso) if seen_iso else _now_epoch()
    added, removed = set(diff.get("added") or []), set(diff.get("removed") or [])
    # The diff clips long blocks; compare on the clipped form too.
    clip = lambda b: _clip(b)
    new_recs = extract_records(new_raw, cfg)
    old_recs = extract_records(old_raw, cfg) if old_raw else []
    facts_new = [(r, record_facts(r["lines"], site_url, seen)) for r in new_recs]
    facts_old = [(r, record_facts(r["lines"], site_url, seen)) for r in old_recs]
    old_by_id = {record_id(f): (r, f) for r, f in facts_old}
    new_by_id = {record_id(f): (r, f) for r, f in facts_new}
    items, done = [], set()

    for r, f in facts_new:
        plus = [b for b in r["blocks"] if clip(b) in added]
        if not plus:
            continue
        rid = record_id(f)
        if rid in done:
            continue
        done.add(rid)
        old = old_by_id.get(rid)
        if old is None:
            items.append({"type": "new", **f})
            continue
        o_r, of = old
        minus = [b for b in o_r["blocks"] if clip(b) in removed]
        if f["published"] and not of["published"]:
            items.append({"type": "published", **f})
        elif f["deadline"] and of["deadline"] and abs(f["deadline"] - of["deadline"]) > 3600:
            items.append({"type": "deadline_moved", **f, "old_deadline": of["deadline"]})
        else:
            items.append({"type": "updated", **f, "plus": [_clip(x) for x in plus][:6],
                          "minus": [_clip(x) for x in minus][:6]})

    for r, f in facts_old:
        minus = [b for b in r["blocks"] if clip(b) in removed]
        if not minus:
            continue
        rid = record_id(f)
        if rid in done:
            continue
        done.add(rid)
        if rid in new_by_id:
            items.append({"type": "updated", **new_by_id[rid][1], "plus": [], "minus": [_clip(x) for x in minus][:6]})
        else:
            items.append({"type": "removed", **f})

    items.sort(key=lambda it: ITEM_ORDER.index(it["type"]))
    return items[:40]


_FOOTERISH_RE = re.compile(
    r"^(?:«|»|‹|›|<|>|prev(?:ious)?|next|first|last|page\b|more\b|load\s+more|show\s+more|[\d\s.…|/-]+$)|"
    r"©|copyright|all\s+rights\s+reserved|powered\s+by", re.I)


def paged_out_blocks(old_raw, new_raw, cfg, diff, site_url=""):
    """2.4.1: a leak site's front page shows only the newest victims, so each
    new one pushes the oldest onto page 2. Returns the removed blocks that are
    just that: the entries that vanished are the LAST victims on the old page
    (ignoring unchanged footer/pagination after them) and at least as many new
    victims appeared. Anything else (a victim gone from the middle, or nothing
    new added) is still a real removal."""
    removed = set(diff.get("removed") or [])
    added = set(diff.get("added") or [])
    if not removed or not added:
        return []
    clip = _clip
    victimish = lambda r: (len(_alnum(" ".join(r["lines"]))) >= 4
                           and not _FOOTERISH_RE.search(" ".join(r["lines"]).strip()))
    old_v = [r for r in extract_records(old_raw, cfg) if victimish(r)]
    new_v = [r for r in extract_records(new_raw, cfg) if victimish(r)]
    gone = lambda r: any(clip(b) in removed for b in r["blocks"])
    rem = [r for r in old_v if gone(r)]
    if not rem:
        return []
    # Only entries laid out like the removed ones (same card / row / list-item
    # type) count, so headers, pagers and footers can't get in the way.
    sigs = {r.get("sig") for r in rem}
    if len(sigs) != 1:
        return []
    same = [r for r in old_v if r.get("sig") in sigs]
    if [id(r) for r in same[-len(rem):]] != [id(r) for r in rem]:
        return []                               # something other than the last ones went
    fresh = [r for r in new_v if r.get("sig") in sigs and any(clip(b) in added for b in r["blocks"])]
    if len(fresh) < len(rem):
        return []
    return [b for r in rem for b in r["blocks"] if clip(b) in removed]


def change_headline(site, items):
    """The first line of the message: what your phone's notification shows."""
    counts = {}
    for it in items:
        counts[it["type"]] = counts.get(it["type"], 0) + 1
    words = {"new": "new", "published": "data published", "deadline_moved": "deadline moved",
             "updated": "updated", "removed": "removed"}
    parts = [f"{counts[t]} {words[t]}" for t in ITEM_ORDER if t in counts]
    who = []
    for it in items[:3]:
        bits = [b for b in (flag(it.get("country")), it.get("size")) if b]
        who.append(f"{_md(_trim(it['name'], 50))}" + (f" ({', '.join(bits)})" if bits else ""))
    more = f" +{len(items) - 3}" if len(items) > 3 else ""
    emoji = ITEM_STYLE[items[0]["type"]][0] if items else "🔔"
    return _trim(f"{emoji} **{_md(site)}**: {' · '.join(parts)} · {', '.join(who)}{more}", 400)


# ── Screenshot crops ──

_BOXES_JS = """() => {
  const out = [];
  const sel = 'p,li,tr,td,article,section,blockquote,h1,h2,h3,h4,h5,h6,dd,dt,figcaption,div,span,a,strong,b';
  for (const el of document.querySelectorAll(sel)) {
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) continue;
    const t = (el.innerText || '').replace(/\\s+/g, ' ').trim();
    if (t.length < 3 || t.length > 600) continue;
    out.push([t.slice(0, 240), Math.round(r.left + window.scrollX), Math.round(r.top + window.scrollY),
              Math.round(r.width), Math.round(r.height)]);
    if (out.length > 8000) break;
  }
  return out;
}"""


def boxes_path(url):
    return os.path.join(SNAPSHOT_DIR, url_to_filename(url) + ".boxes.json")


def save_boxes(page, shot_path):
    """Called right after the full-page screenshot: where each piece of text sits."""
    try:
        boxes = page.evaluate(_BOXES_JS)
        with open(os.path.splitext(shot_path)[0] + ".boxes.json", "w") as f:
            json.dump(boxes, f)
    except Exception:
        pass


def crop_for(url, lines):
    """PNG bytes of the screenshot cropped to one victim, with a highlight box."""
    try:
        from PIL import Image, ImageDraw
        with open(boxes_path(url)) as f:
            boxes = json.load(f)
        keys = [_alnum(l)[:120] for l in lines if len(_alnum(l)) >= 4]
        hits = []
        for k in keys:
            cands = [b for b in boxes if _alnum(b[0])[:120] == k] or \
                    [b for b in boxes if k and k in _alnum(b[0]) and len(_alnum(b[0])) < len(k) * 3]
            if cands:
                hits.append(min(cands, key=lambda b: b[3] * b[4]))
        if not hits:
            return None
        x0 = min(b[1] for b in hits); y0 = min(b[2] for b in hits)
        x1 = max(b[1] + b[3] for b in hits); y1 = max(b[2] + b[4] for b in hits)
        with Image.open(screenshot_path(url)) as im:
            W, H = im.size
            pad = 24
            cx0, cy0 = max(0, x0 - pad), max(0, y0 - pad)
            cx1, cy1 = min(W, x1 + pad), min(H, y1 + pad)
            if cx1 - cx0 < 640:                       # widen thin rows to give context
                grow = (640 - (cx1 - cx0)) // 2
                cx0, cx1 = max(0, cx0 - grow), min(W, cx1 + grow)
            if cy1 - cy0 < 140:
                grow = (140 - (cy1 - cy0)) // 2
                cy0, cy1 = max(0, cy0 - grow), min(H, cy1 + grow)
            cy1 = min(cy1, cy0 + 1100)
            crop = im.crop((cx0, cy0, cx1, cy1)).convert("RGB")
            ImageDraw.Draw(crop).rectangle(
                (x0 - cx0 - 6, y0 - cy0 - 6, min(x1, cx1) - cx0 + 6, min(y1, cy1) - cy0 + 6),
                outline=(255, 170, 0), width=4)
            if crop.width > 1000:
                crop = crop.resize((1000, int(crop.height * 1000 / crop.width)))
            buf = io.BytesIO()
            crop.save(buf, "PNG", optimize=True)
            return buf.getvalue()
    except Exception:
        return None


# ── Discord cards ──

def _favicon(domain):
    return f"https://www.google.com/s2/favicons?domain={requests.utils.quote(domain)}&sz=128" if domain else None


def build_item_embeds(cfg, url, items, when_iso=None, history=None, enrich=None, crop_refs=None, test=False):
    """Summary embed + one card per victim item. Returns (embeds, overflow_lines)."""
    site = nickname_for(cfg, url)
    epoch = (_epoch(when_iso) if when_iso else None) or _now_epoch()
    kws = [k.strip().lower() for k in cfg.get("keywords", []) if k and k.strip()]
    crop_refs = crop_refs or {}
    enrich = enrich or {}
    counts = {}
    for it in items:
        counts[it["type"]] = counts.get(it["type"], 0) + 1
    words = {"new": "new", "published": "data published", "deadline_moved": "deadline moved",
             "updated": "updated", "removed": "removed"}
    title = f"{'[TEST] ' if test else ''}{site}: " + " · ".join(f"{counts[t]} {words[t]}" for t in ITEM_ORDER if t in counts)

    cards = []
    for i, it in enumerate(items[:DC_MAX_CARDS]):
        emoji, label, color = ITEM_STYLE[it["type"]]
        text_l = " ".join(it.get("lines") or []).lower()
        hit = any(k in text_l for k in kws)
        rl = enrich.get(i) or []
        sector = next((str(_v(v, "activity")) for v in rl if _v(v, "activity")), "")
        cc = it.get("country") or next((str(_v(v, "country")).upper() for v in rl if _v(v, "country")), "")
        head = f"{emoji} {it['name']}" + (f" {flag(cc)}" if flag(cc) else "")
        if it["type"] != "new":
            head = f"{emoji} {label}: {it['name']}" + (f" {flag(cc)}" if flag(cc) else "")
        facts = [x for x in (f"🌐 {it['domain']}" if it.get("domain") else "",
                             f"📦 {it['size']}" if it.get("size") else "",
                             f"🏭 {_md(sector)}" if sector else "") if x]
        desc = []
        if hit:
            desc.append("🚨 **Matches your keyword watch**")
        if facts:
            desc.append(" · ".join(facts))
        if it["type"] == "deadline_moved" and it.get("old_deadline"):
            desc.append(f"⏰ <t:{it['old_deadline']}:f> → **<t:{it['deadline']}:f>** (<t:{it['deadline']}:R>)")
        elif it.get("deadline") and it["deadline"] > _now_epoch() and it["type"] != "removed":
            desc.append(f"⏰ Publishes <t:{it['deadline']}:R> · <t:{it['deadline']}:f>")
        if it["type"] == "published" or (it.get("published") and it["type"] == "new"):
            desc.append("📂 **Data published**")
        if it["type"] == "removed":
            desc.append("Often means a ransom was paid, a negotiation started, or the post was pulled.")
        if it["type"] == "updated":
            dl = [f"+ {x}" for x in it.get("plus") or []] + [f"- {x}" for x in it.get("minus") or []]
            code, _ = _codeblock([clean_label(x) for x in dl], 500)
            if code:
                desc.append(code)
        elif it.get("extra"):
            desc.append("> " + _md(_trim(it["extra"], 220)))
        for v in rl[:2]:
            desc.append("🌐 ransomware.live: " + rl_victim_line(v))
        card = {"title": _trim(head, 256), "description": _trim("\n".join(desc) or " ", 700),
                "color": DC_RED if hit else color}
        if it.get("domain"):
            card["thumbnail"] = {"url": _favicon(it["domain"])}
        if i in crop_refs:
            card["image"] = {"url": crop_refs[i]}
        cards.append(card)

    summary_lines = []
    for it in items[:15]:
        emoji = ITEM_STYLE[it["type"]][0]
        bits = [b for b in (flag(it.get("country")), it.get("size")) if b]
        summary_lines.append(f"{emoji} **{_md(_trim(it['name'], 70))}**" + (f" · {' · '.join(bits)}" if bits else ""))
    if len(items) > 15:
        summary_lines.append(f"…and {len(items) - 15} more (see changes.txt)")
    hist = history or []
    fields = [{"name": "URL", "value": _trim(url, 1000), "inline": False}]
    if len(hist) > 1 and hist[1].get("ts"):
        fields.append({"name": "Previous change", "value": _rel(hist[1]["ts"]), "inline": True})
    main = {"title": _trim(title, 256),
            "description": _trim(f"Changed <t:{epoch}:R> · <t:{epoch}:f>\n" + "\n".join(summary_lines), 1500),
            "color": ITEM_STYLE[items[0]["type"]][2] if items else DC_GREEN,
            "fields": fields, "timestamp": _utc_iso(), "footer": _footer()}
    if url.startswith("http"):
        main["url"] = url
    if len(items) == 1 and len(cards) == 1:
        # One victim: a single card says it all (no summary box repeating it).
        card = cards[0]
        card["description"] = _trim(f"**{_md(site)}** · changed <t:{epoch}:R>\n" + card["description"], 1500)
        card["fields"] = fields
        card["timestamp"], card["footer"] = main["timestamp"], main["footer"]
        if url.startswith("http"):
            card["url"] = url
        return [card], False
    embeds = [main] + cards
    while sum(_embed_len(e) for e in embeds) > DC_EMBED_BUDGET and len(embeds) > 1:
        embeds.pop()
    overflow = len(items) > len(embeds) - 1
    return embeds, overflow


# ─────────────────────────────────────────────
# SHARED CHECK LOGIC (used by loop + manual check + Discord bot)
# ─────────────────────────────────────────────

def process_url(url, cfg, state, manual=False):
    """Check one URL, update its state entry in place. Returns short status."""
    tag = "[Manual] " if manual else ""
    label = nickname_for(cfg, url)
    add_log("INFO", f"{tag}Checking: {label}")

    old_html = load_snapshot(url)
    scfg = effective_cfg(cfg, url)   # global config + this site's overrides

    # Reliability: figure out how many content blocks a fully-loaded page should
    # have (based on the last good snapshot, plus an optional floor), then retry
    # the render until we get a complete page or run out of attempts. Each retry
    # is a fresh page load, so a transient Tor/render failure gets another shot
    # instead of the whole check being skipped.
    # 1.2: if the last snapshot was a known layout, use that profile's
    # settings (retries, floor) from the first attempt.
    if old_html and not scfg.get("api_url"):
        scfg = with_profile(scfg, old_html)
    baseline_n = len(content_blocks(old_html, scfg)) if old_html else 0
    floor = int(scfg.get("render_min_blocks", 0))
    expected = max(floor, baseline_n // 2)
    attempts = max(1, int(scfg.get("render_attempts", 1)))
    shot = screenshot_path(url)

    html = None
    rendered = False

    # dev 1.39: API mode short-circuits the whole render ladder. No browser, no
    # wait selectors, no partial-load guessing. Note the screenshot gallery tile
    # for these sites stays stale by design; detection was the priority.
    api_url = (scfg.get("api_url") or "").strip()
    if api_url:
        html = fetch_api(api_url, scfg)
        rendered = True   # nothing to screenshot; don't launch a browser pass
        add_log("INFO", f"{label}: fetched JSON API "
                        f"({len(content_blocks(html, scfg))} fields)")

    attempt = 0
    while not api_url and attempt < attempts:
        attempt += 1
        rendered = False
        if scfg.get("use_browser", True):
            try:
                html = render_page(url, scfg, screenshot_path=shot)
                rendered = True
            except Exception as e:
                add_log("WARN", f"Browser render failed for {label} "
                                f"(attempt {attempt}/{attempts}): {e} - using plain fetch")
                html = fetch_url(url, scfg)
        else:
            html = fetch_url(url, scfg)

        # 1.2: first time a known layout is seen (new site added in the GUI),
        # pick up its profile so retries and the floor apply to this check.
        pcfg = with_profile(scfg, html)
        if pcfg is not scfg:
            scfg = pcfg
            floor = int(scfg.get("render_min_blocks", 0))
            expected = max(floor, baseline_n // 2)
            attempts = max(attempts, int(scfg.get("render_attempts", 1)))
            add_log("INFO", f"{label}: recognised layout "
                            f"'{SITE_PROFILES[scfg['profile']]['label']}'")

        got = len(content_blocks(html, scfg))
        # Good enough, or out of attempts, or no baseline to compare against.
        if got >= expected or expected <= 0 or attempt >= attempts:
            if attempts > 1 and attempt > 1 and expected > 0 and got >= expected:
                add_log("INFO", f"{label}: page loaded fully on attempt {attempt} ({got} items)")
            break
        add_log("INFO", f"{label}: page only partly loaded ({got} of ~{expected} expected) "
                        f"on attempt {attempt}/{attempts} - waiting, then retrying…")
        if scfg.get("new_circuit_between_attempts") and is_onion(url):
            if tor_new_circuit(scfg):
                add_log("INFO", f"{label}: switched to a fresh Tor circuit for the next try")
        time.sleep(max(0, int(scfg.get("render_retry_delay_ms", 5000))) / 1000)

    content = extract_content(html, scfg)
    h = content_hash(content)
    prev = state.get(url) or {}
    fmt = format_signature(scfg)

    now = datetime.now().isoformat(timespec="seconds")

    # 1.2: minimum-content guard. A site with a floor (render_min_blocks) that
    # came back below it is a failed load: the INC skeleton with no cards, an
    # API error page, a Tor timeout. Never baseline it and never diff it. This
    # also covers the FIRST check, which the collapse guard can't (it needs an
    # existing baseline), so a half-loaded first visit can't become the
    # baseline and turn the next good load into "53 new posts".
    got = len(content_blocks(html, scfg))

    # 1.6: seizure / takedown check runs BEFORE the load guards below. A
    # seizure banner is a tiny page, so they would otherwise write it off as a
    # failed load and you'd never hear about it. Fires once per site, re-arms
    # when the wording disappears again.
    if cfg.get("seizure_detection", True) and prev.get("hash"):
        sz_new, sz_present = detect_seizure(
            cfg, content_blocks(old_html, scfg) if old_html else [], content_blocks(html, scfg))
        if sz_new and not prev.get("seizure_alerted"):
            add_log("ALERT", f"🚔 POSSIBLE SEIZURE on {label}: {', '.join(sz_new)}")
            _safe(notify_seizure, cfg, url, sz_new, content_blocks(html, scfg))
            prev = {**prev, "seizure_alerted": now}
        elif not sz_present and prev.get("seizure_alerted"):
            prev = {k: v for k, v in prev.items() if k != "seizure_alerted"}

    if floor > 0 and got < floor:
        add_log("WARN", f"{label}: page didn't load fully ({got} items, need at least "
                        f"{floor}) - skipped this check"
                        + (" and kept the last good copy" if prev.get("hash") else ""))
        state[url] = {**prev, "last_checked": now, "status": "error"}
        return "error"

    # 1.2: extraction format changed since the stored baseline (API mode
    # switched on, a layout profile recognised, new selectors). Diffing across
    # formats would flag every line, so store a fresh baseline quietly.
    if prev.get("hash") and prev.get("fmt") != fmt:
        save_snapshot(url, html, scfg, do_screenshot=not rendered)
        state[url] = {**prev, "hash": h, "fmt": fmt, "last_checked": now, "status": "baseline"}
        add_log("INFO", f"{label}: how this site is read has changed, so a fresh baseline "
                        f"was stored without alerting ({got} items)")
        return "baseline"

    if not prev or "hash" not in prev:
        save_snapshot(url, html, scfg, do_screenshot=not rendered)
        state[url] = {
            "hash": h, "fmt": fmt, "last_checked": now, "status": "baseline",
            "history": prev.get("history", []),
            "last_diff": prev.get("last_diff"),
            "last_changed": prev.get("last_changed"),
            "keywords_fired": prev.get("keywords_fired", []),
            "checks": prev.get("checks", []),
        }
        archive_screenshot(url, now)
        add_log("INFO", f"Baseline stored for {label} (hash: {h[:12]}…)")
        return "baseline"

    if prev["hash"] != h:
        old_blocks = content_blocks(old_html, scfg) if old_html else []
        new_blocks = content_blocks(html, scfg)
        diff = compute_change(old_blocks, new_blocks)

        # 2.4.1: entries that only slid onto the next page aren't "removed".
        if cfg.get("ignore_paged_out", True) and diff["removed"] and diff["added"]:
            drop = set(_safe(paged_out_blocks, old_html, html, scfg, diff, url) or [])
            if drop:
                diff["paged_out"] = [b for b in diff["removed"] if b in drop]
                diff["removed"] = [b for b in diff["removed"] if b not in drop]
                n_po = len(diff["paged_out"])
                add_log("INFO", f"{label}: {n_po} older entr{'y' if n_po == 1 else 'ies'} moved to the next "
                                f"page - not reported as removed")

        # Hash moved but the meaningful block diff is empty: whitespace,
        # attribute noise, volatile bits not caught by the flat hash, or
        # render-to-render reflow. Update the stored hash + snapshot so it
        # stops re-firing, but do NOT alert.
        if not diff["added"] and not diff["removed"]:
            save_snapshot(url, html, scfg, do_screenshot=False)
            add_log("INFO", f"No real change for {label} (only page furniture shifted) - not alerting")
            state[url] = {**prev, "hash": h, "fmt": fmt, "last_checked": now, "status": "ok"}
            return "ok"

        # Collapse guard: the rendered content dropped to almost nothing while
        # the baseline had substantial content. Almost always a failed or
        # half-finished render (empty SPA shell, spinner, dropped Tor
        # connection, requests fallback showing only a title) rather than a
        # real mass-deletion. Fires even if the shell left one stray block
        # (e.g. just "Lynx"). Keep the baseline, don't alert, don't overwrite.
        if (old_blocks and len(old_blocks) >= 4
                and len(new_blocks) <= max(1, len(old_blocks) // 3)):
            add_log("WARN", f"{label}: page didn't load fully this time "
                            f"(only {len(new_blocks)} of ~{len(old_blocks)} items came through) - "
                            f"skipped this check and kept the last good copy")
            state[url] = {**prev, "last_checked": now, "status": "error",
                          "last_error": f"Page only partly loaded ({len(new_blocks)} of ~{len(old_blocks)} items)"}
            if cfg.get("discord_partial_load_notices") and _dc_enabled(cfg):
                _safe(dc_ops, cfg, f"🌫️ {label}: partial load skipped",
                      f"Only {len(new_blocks)} of ~{len(old_blocks)} items came through, so this check "
                      f"was skipped and the last good copy kept.", DC_GREY)
            return "error"

        save_snapshot(url, html, scfg, do_screenshot=not rendered)
        archive_screenshot(url, now)

        history = list(prev.get("history", []))
        history.insert(0, {"ts": now, "added": diff["added"],
                           "removed": diff["removed"], "truncated": diff["truncated"]})
        history = history[:HISTORY_LIMIT]

        n_add, n_rem = len(diff["added"]), len(diff["removed"])
        add_log("ALERT", f"⚡ CHANGE: {label}  (+{n_add} new, -{n_rem} removed)")

        # Keyword watch: fire a separate high-priority alert if a watched name
        # appears in the NEW content. Fires once per keyword per site (tracked
        # in state), so you're told the moment it drops without being spammed
        # on every later check. This is an EXTRA alert; the normal change alert
        # below still goes out regardless.
        fired = list(prev.get("keywords_fired", []))
        klog = list(prev.get("keyword_log", []))
        hits = []
        if cfg.get("keyword_alerts_enabled") and diff["added"]:
            watch = [k for k in cfg.get("keywords", []) if k.strip().lower() not in
                     {f.strip().lower() for f in fired}]
            hits = match_keywords(diff["added"], watch)

        # dev 1.39: the second escalation path. A priority site escalates on
        # EVERY change with no keyword involved and no fire-once, because for a
        # page you're deliberately watching, the second update matters as much
        # as the first. Keywords stay fire-once so they can't spam you.
        is_priority = bool(scfg.get("priority"))

        reason = None
        if hits and is_priority:
            reason = "keyword_and_priority"
        elif hits:
            reason = "keyword"
        elif is_priority:
            reason = "priority"

        if reason:
            kw_names = ", ".join(sorted({k for k, _ in hits})) if hits else ""
            if hits:
                add_log("ALERT", f"🚨 KEYWORD MATCH on {label}: {kw_names}")
            if is_priority:
                add_log("ALERT", f"🚨 PRIORITY SITE UPDATED: {label}")
            # One Telegram alert covering whichever path(s) fired.
            kok, kdetail = notify_escalation(cfg, url, diff, hits, reason)
            if kok:
                add_log("INFO", f"Priority alert sent to keyword channel ({reason})")
            else:
                add_log("ERROR", f"Priority alert FAILED ({reason}): {kdetail}")
            # Wake-me-up: fire the Home Assistant webhook too. Independent of
            # the Telegram result, so a Telegram outage can't stop the lights,
            # and a dead HA can't stop the Telegram alert.
            if cfg.get("ha_webhook_enabled"):
                hok, hdetail = notify_ha_webhook(cfg, url, hits, reason=reason, diff=diff)
                if hok:
                    add_log("INFO", f"Home Assistant webhook fired ({reason})")
                else:
                    add_log("ERROR", f"Home Assistant webhook FAILED: {hdetail}")
            # 1.6: same escalation to the loud Discord channel (role ping).
            if _dc_enabled(cfg):
                dok, ddetail = _safe(dc_notify_escalation, cfg, url, diff, hits, reason) or (False, "error")
                add_log("INFO" if dok else "ERROR",
                        f"Discord escalation {'sent' if dok else 'FAILED'} ({reason}): {ddetail}")
            fired.extend(k for k, _ in hits)
            for k, b in hits:
                klog.insert(0, {"ts": now, "kw": k, "block": _clip(b)})
            if is_priority:
                klog.insert(0, {"ts": now, "kw": "priority update", "block": ""})
            klog = klog[:KEYWORD_LOG_LIMIT]

        # 2.0: what the change means, victim by victim (presentation only)
        items = []
        if cfg.get("discord_smart_alerts", True):
            items = _safe(describe_change, old_html, html, scfg, diff, url, now) or []
        state[url] = {
            **prev,   # 1.6: keep health / seizure bookkeeping across changes
            "hash": h, "fmt": fmt, "last_checked": now, "last_changed": now,
            "status": "changed", "last_diff": diff, "history": history,
            "keywords_fired": fired, "keyword_log": klog,
            "checks": prev.get("checks", []),
            "last_items": items,
        }
        ok, detail = notify_change(cfg, url, diff)
        if ok:
            add_log("INFO", "Telegram notification + screenshot sent")
        elif cfg.get("telegram_enabled"):
            add_log("ERROR", f"Telegram failed: {detail}")
        if _dc_enabled(cfg) and (diff["added"] or cfg.get("discord_alert_removals", True)):
            dok, ddetail = _safe(dc_notify_change, cfg, url, diff, state[url]) or (False, "error")
            add_log("INFO" if dok else "ERROR",
                    f"Discord alert {'sent' if dok else 'FAILED'}: {ddetail}")
        return "changed"

    # No change
    add_log("INFO", f"No change: {label} (hash: {h[:12]}…)")
    state[url] = {**prev, "last_checked": now, "status": "ok"}
    return "ok"


def record_check(state, url, up):
    """1.5: append one up/down result to the site's recent-checks strip."""
    entry = state.get(url) or {}
    checks = list(entry.get("checks", []))
    checks.append({"ts": datetime.now().isoformat(timespec="seconds"), "up": bool(up)})
    entry["checks"] = checks[-UPTIME_CHECKS:]
    state[url] = entry


def _check_one(url, cfg, state, manual=False):
    """Check one site: in-flight guard, uptime strip, error capture, and (1.6)
    the Discord site-down / recovered tracking. Shared by the scheduled loop,
    CHECK NOW and the Discord bot."""
    label = nickname_for(cfg, url)
    tag = "[Manual] " if manual else ""
    try:
        if not _acquire_check(url):
            add_log("INFO", f"{tag}{label}: a check is already running, skipping this one")
            return "busy"
        try:
            result = process_url(url, cfg, state, manual=manual)
            record_check(state, url, result != "error")
        finally:
            _release_check(url)
    except Exception as e:
        add_log("ERROR", f"Error checking {label}: {e}")
        entry = state.get(url, {})
        entry["status"] = "error"
        entry["last_checked"] = datetime.now().isoformat(timespec="seconds")
        state[url] = entry
        record_check(state, url, False)
        _safe(record_check_result, cfg, state, url, "error", str(e))
        return "error"
    _safe(record_check_result, cfg, state, url, result)
    return result


def monitor_loop():
    global monitor_running, _next_check_at
    while monitor_running:
        cfg = load_config()
        loaded_at = time.time()
        state = load_state()
        paused = set(cfg.get("paused_urls", []))
        _safe(watch_tor, cfg)

        if not cfg["urls"]:
            add_log("WARN", "No URLs configured, sleeping…")
        else:
            for url in cfg["urls"]:
                if url in paused:
                    add_log("INFO", f"Skipping paused site: {nickname_for(cfg, url)}")
                    continue
                _check_one(url, cfg, state, manual=False)
            apply_pending_kw_resets(state, loaded_at)
            save_state(state)

        interval = cfg.get("interval_seconds", 1800)
        _next_check_at = _now_epoch() + int(interval)
        _safe(dc_update_status_board, cfg, state)
        add_log("INFO", f"Next check in {interval}s ({interval // 60} min)")
        for i in range(interval):
            if not monitor_running:
                break
            if i % 60 == 0:
                _safe(maybe_send_digest, load_config())
            time.sleep(1)

    _next_check_at = None
    add_log("INFO", "Monitor stopped")


def start_monitor(source="dashboard"):
    global monitor_thread, monitor_running
    with monitor_lock:
        if monitor_running:
            return False
        monitor_running = True
        monitor_thread = threading.Thread(target=monitor_loop, daemon=True)
        monitor_thread.start()
        add_log("INFO", "Monitor started" + (f" ({source})" if source != "dashboard" else ""))
    _in_background(dc_monitor_state, True, source)
    return True


def stop_monitor(source="dashboard"):
    global monitor_running
    with monitor_lock:
        if not monitor_running:
            return False
        monitor_running = False
        add_log("INFO", "Stopping monitor…" + (f" ({source})" if source != "dashboard" else ""))
    _in_background(dc_monitor_state, False, source)
    return True


def start_manual_check(urls=None, source="dashboard"):
    """CHECK NOW in the background. urls=None means every active site; an
    explicit list (from the Discord bot) is checked even if paused."""
    def do_check():
        cfg = load_config()
        loaded_at = time.time()
        state = load_state()
        paused = set(cfg.get("paused_urls", []))
        for url in (urls or cfg["urls"]):
            if urls is None and url in paused:
                add_log("INFO", f"[Manual] Skipping paused site: {nickname_for(cfg, url)}")
                continue
            _check_one(url, cfg, state, manual=True)
        apply_pending_kw_resets(state, loaded_at)
        save_state(state)
        _safe(dc_update_status_board, cfg, state)

    if source != "dashboard":
        add_log("INFO", f"Manual check requested ({source})")
    threading.Thread(target=do_check, daemon=True).start()


def set_paused(url, paused_flag=None):
    """Pause / resume a site. paused_flag=None toggles. Returns new state or None."""
    cfg = load_config()
    if url not in cfg["urls"]:
        return None
    paused = cfg.setdefault("paused_urls", [])
    now_paused = (url not in paused) if paused_flag is None else bool(paused_flag)
    if now_paused and url not in paused:
        paused.append(url)
    elif not now_paused and url in paused:
        paused.remove(url)
    save_config(cfg)
    add_log("INFO", f"{'Paused' if now_paused else 'Resumed'}: {nickname_for(cfg, url)}")
    _in_background(refresh_discord_names)
    return now_paused


def set_priority(url, flag=None):
    """Turn the priority flag on/off for one site. Stored under cfg["sites"][url]
    so it travels with the site's other overrides. Returns new state or None."""
    cfg = load_config()
    if url not in cfg["urls"]:
        return None
    site = cfg.setdefault("sites", {}).setdefault(url, {})
    now_priority = (not bool(site.get("priority"))) if flag is None else bool(flag)
    site["priority"] = now_priority
    save_config(cfg)
    add_log("INFO", f"Priority {'ON' if now_priority else 'off'}: {nickname_for(cfg, url)}")
    return now_priority


# ─────────────────────────────────────────────
# DISCORD BOT (optional slash commands: pip install discord.py)
# ─────────────────────────────────────────────
# Runs in its own thread with its own asyncio loop, next to Flask and the
# monitor. Webhook alerts work without it; the bot adds two-way control:
#   /status  /check [site]  /pause site  /resume site  /priority site  /screenshot site
#   /track entry  /untrack  /deadlines   (1.7) plus buttons on bot-sent alerts
#   /changes site  /digest  /monitor start|stop  /keyword add|remove|list

_bot = {"thread": None, "loop": None, "client": None, "status": "stopped", "detail": ""}
_bot_lock = threading.Lock()


def bot_installed():
    try:
        import discord  # noqa: F401
        return True
    except ImportError:
        return False


def bot_invite_url(token):
    """The first part of a bot token is the bot's ID in base64: build the invite link from it."""
    try:
        first = (token or "").strip().split(".")[0]
        first += "=" * (-len(first) % 4)
        cid = base64.urlsafe_b64decode(first).decode()
        if cid.isdigit():
            # 1.7: View Channel, Send Messages, Embed Links, Attach Files, Read Message
            # History, Create Public Threads, Send Messages in Threads (forum posts)
            # 1.8: + Manage Channels and Manage Webhooks (channel per group, country feed)
            # 1.9: + Manage Messages (pin the deadline board), Manage Threads (thread icons)
            perms = (16 | 1024 | 2048 | 8192 | 16384 | 32768 | 65536 | (1 << 29) | (1 << 34)
                     | (1 << 35) | (1 << 38))
            return (f"https://discord.com/oauth2/authorize?client_id={cid}"
                    f"&scope=bot+applications.commands&permissions={perms}")
    except Exception:
        pass
    return ""


def bot_status():
    cfg = load_config()
    alive = bool(_bot["thread"] and _bot["thread"].is_alive())
    status = _bot["status"] if (alive or _bot["status"] == "error") else "stopped"
    if not bot_installed():
        status, detail = "missing", "discord.py is not installed: pip install discord.py"
    elif not cfg.get("discord_bot_enabled"):
        status, detail = ("stopped" if not alive else status), "Bot is turned off under ⚙ › Discord Bot"
    else:
        detail = _bot["detail"]
    return {"status": status, "detail": detail, "installed": bot_installed(),
            "invite_url": bot_invite_url(cfg.get("discord_bot_token"))}


def start_bot():
    cfg = load_config()
    token = (cfg.get("discord_bot_token") or "").strip()
    if not cfg.get("discord_bot_enabled"):
        return False, "Bot is turned off under ⚙ › Discord Bot"
    if not token:
        return False, "No bot token set"
    if not bot_installed():
        _bot.update(status="missing", detail="pip install discord.py")
        return False, "discord.py is not installed (pip install discord.py)"
    with _bot_lock:
        if _bot["thread"] and _bot["thread"].is_alive():
            return True, "Bot already running"
        t = threading.Thread(target=_bot_thread, args=(token,), daemon=True)
        _bot.update(thread=t, status="starting", detail="Connecting to Discord…")
        t.start()
    add_log("INFO", "Discord bot starting…")
    return True, "Bot starting"


def stop_bot():
    loop, client, t = _bot["loop"], _bot["client"], _bot["thread"]
    if loop and client and loop.is_running():
        try:
            asyncio.run_coroutine_threadsafe(client.close(), loop).result(timeout=15)
        except Exception:
            pass
    if t and t.is_alive():
        t.join(timeout=15)
    _bot.update(thread=None, loop=None, client=None, status="stopped", detail="")


def restart_bot():
    stop_bot()
    return start_bot()


def _bot_thread(token):
    import discord
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    client = None
    try:
        client = _build_bot()
        _bot.update(loop=loop, client=client)
        loop.run_until_complete(client.start(token))
        _bot.update(status="stopped", detail="")
    except discord.LoginFailure:
        _bot.update(status="error", detail="Discord rejected the bot token (reset it in the Developer Portal)")
        add_log("ERROR", "Discord bot: invalid token")
    except Exception as e:
        _bot.update(status="error", detail=str(e)[:300])
        add_log("ERROR", f"Discord bot stopped: {e}")
    finally:
        try:
            if client is not None and not client.is_closed():
                loop.run_until_complete(client.close())
        except Exception:
            pass
        loop.close()
        _bot.update(loop=None, client=None)


def _resolve_site(cfg, value):
    urls = cfg.get("urls", [])
    v = str(value or "").strip()
    if not v:
        return None
    if v.isdigit() and int(v) < len(urls):
        return urls[int(v)]
    vl = v.lower()
    for u in urls:
        if u == v or nickname_for(cfg, u).lower() == vl:
            return u
    for u in urls:
        if vl in nickname_for(cfg, u).lower() or vl in u.lower():
            return u
    return None


def _build_bot():
    import discord
    from discord import app_commands

    client = discord.Client(intents=discord.Intents.default())
    tree = app_commands.CommandTree(client)

    def allowed(inter):
        cfg = load_config()
        gid = (cfg.get("discord_bot_guild_id") or "").strip()
        if gid and str(inter.guild_id) != gid:
            return False
        rid = (cfg.get("discord_bot_role_id") or "").strip()
        if rid:
            roles = getattr(inter.user, "roles", None) or []
            if not any(str(r.id) == rid for r in roles):
                return False
        return True

    async def deny(inter):
        await inter.response.send_message("⛔ You're not allowed to control webmon.", ephemeral=True)

    async def site_ac(inter, current):
        cfg = load_config()
        paused = set(cfg.get("paused_urls", []))
        cur = (current or "").lower()
        out = []
        for i, u in enumerate(cfg.get("urls", [])):
            nm = nickname_for(cfg, u)
            if not cur or cur in nm.lower() or cur in u.lower():
                out.append(app_commands.Choice(name=_trim(("⏸️ " if u in paused else "") + nm, 100), value=str(i)))
        return out[:25]

    async def kw_ac(inter, current):
        cur = (current or "").lower()
        return [app_commands.Choice(name=_trim(k, 100), value=_trim(k, 100))
                for k in load_config().get("keywords", []) if cur in k.lower()][:25]

    def emb(d):
        return discord.Embed.from_dict(d)

    # ── Commands ──
    @tree.command(name="status", description="Status of every monitored site")
    async def status_cmd(inter: discord.Interaction):
        if not allowed(inter):
            return await deny(inter)
        await inter.response.send_message(embed=emb(build_status_embed(load_config(), load_state())))

    @tree.command(name="check", description="Run a check now (one site, or every active site)")
    @app_commands.describe(site="Site to check (leave empty for all)")
    @app_commands.autocomplete(site=site_ac)
    async def check_cmd(inter: discord.Interaction, site: Optional[str] = None):
        if not allowed(inter):
            return await deny(inter)
        cfg = load_config()
        url = _resolve_site(cfg, site) if site else None
        if site and not url:
            return await inter.response.send_message("Unknown site.", ephemeral=True)
        start_manual_check([url] if url else None, source=f"Discord /check by {inter.user}")
        what = f"**{nickname_for(cfg, url)}**" if url else "every active site"
        await inter.response.send_message(f"⟳ Checking {what} now. Alerts will post as usual if anything changed.")

    @tree.command(name="pause", description="Pause a site")
    @app_commands.autocomplete(site=site_ac)
    async def pause_cmd(inter: discord.Interaction, site: str):
        if not allowed(inter):
            return await deny(inter)
        cfg = load_config()
        url = _resolve_site(cfg, site)
        if not url:
            return await inter.response.send_message("Unknown site.", ephemeral=True)
        set_paused(url, True)
        await inter.response.send_message(f"⏸️ Paused **{nickname_for(cfg, url)}**")
        _in_background(dc_update_status_board, load_config(), load_state())

    @tree.command(name="resume", description="Resume a paused site")
    @app_commands.autocomplete(site=site_ac)
    async def resume_cmd(inter: discord.Interaction, site: str):
        if not allowed(inter):
            return await deny(inter)
        cfg = load_config()
        url = _resolve_site(cfg, site)
        if not url:
            return await inter.response.send_message("Unknown site.", ephemeral=True)
        set_paused(url, False)
        await inter.response.send_message(f"▶️ Resumed **{nickname_for(cfg, url)}**")
        _in_background(dc_update_status_board, load_config(), load_state())

    @tree.command(name="priority", description="Turn priority on/off for a site (every change escalates)")
    @app_commands.autocomplete(site=site_ac)
    @app_commands.choices(state=[app_commands.Choice(name="on", value="on"),
                                 app_commands.Choice(name="off", value="off")])
    async def priority_cmd(inter: discord.Interaction, site: str, state: app_commands.Choice[str]):
        if not allowed(inter):
            return await deny(inter)
        cfg = load_config()
        url = _resolve_site(cfg, site)
        if not url:
            return await inter.response.send_message("Unknown site.", ephemeral=True)
        on = set_priority(url, state.value == "on")
        await inter.response.send_message(
            f"🚨 Priority **ON** for **{nickname_for(cfg, url)}**: every change now escalates"
            if on else f"Priority off for **{nickname_for(cfg, url)}**")

    @tree.command(name="screenshot", description="Latest screenshot of a site")
    @app_commands.autocomplete(site=site_ac)
    async def screenshot_cmd(inter: discord.Interaction, site: str):
        if not allowed(inter):
            return await deny(inter)
        cfg = load_config()
        url = _resolve_site(cfg, site)
        if not url:
            return await inter.response.send_message("Unknown site.", ephemeral=True)
        await inter.response.defer(thinking=True)
        files, ref = await asyncio.to_thread(_dc_screenshot_files, cfg, url, False)
        if not files:
            return await inter.followup.send("No screenshot yet. Run a check first.")
        s = load_state().get(url, {})
        e = {"title": f"📸 {_trim(nickname_for(cfg, url), 240)}", "color": DC_BLUE,
             "description": f"Captured at last check {_rel(s.get('last_checked'))}",
             "image": {"url": ref}, "footer": _footer()}
        await inter.followup.send(embed=emb(e),
                                  files=[discord.File(io.BytesIO(b), filename=n) for n, b, _ in files])

    @tree.command(name="changes", description="Latest change recorded for a site")
    @app_commands.autocomplete(site=site_ac)
    async def changes_cmd(inter: discord.Interaction, site: str):
        if not allowed(inter):
            return await deny(inter)
        cfg = load_config()
        url = _resolve_site(cfg, site)
        if not url:
            return await inter.response.send_message("Unknown site.", ephemeral=True)
        s = load_state().get(url, {})
        if not s.get("last_diff"):
            return await inter.response.send_message(f"No changes recorded for **{nickname_for(cfg, url)}** yet.")
        embeds, overflow = build_change_embeds(cfg, url, s["last_diff"], s.get("last_changed"), s.get("history"))
        kwargs = {"embeds": [emb(e) for e in embeds]}
        if overflow:
            kwargs["file"] = discord.File(io.BytesIO(overflow.encode("utf-8")), filename="changes.txt")
        await inter.response.send_message(**kwargs)

    @tree.command(name="digest", description="Summary of the last 24 hours")
    async def digest_cmd(inter: discord.Interaction):
        if not allowed(inter):
            return await deny(inter)
        await inter.response.send_message(embed=emb(build_digest_embed(load_config(), load_state())))

    @tree.command(name="monitor", description="Start or stop scheduled monitoring")
    @app_commands.choices(action=[app_commands.Choice(name="start", value="start"),
                                  app_commands.Choice(name="stop", value="stop")])
    async def monitor_cmd(inter: discord.Interaction, action: app_commands.Choice[str]):
        if not allowed(inter):
            return await deny(inter)
        src = f"Discord /monitor by {inter.user}"
        if action.value == "start":
            changed = start_monitor(src)
            msg = "▶️ Monitoring started" if changed else "Monitoring was already running"
        else:
            changed = stop_monitor(src)
            msg = "⏹️ Monitoring stopped" if changed else "Monitoring was already stopped"
        await inter.response.send_message(msg)

    kw = app_commands.Group(name="keyword", description="Manage keyword watch")

    @kw.command(name="add", description="Watch for a company name or domain")
    async def kw_add(inter: discord.Interaction, keyword: str):
        if not allowed(inter):
            return await deny(inter)
        keyword = keyword.strip()
        cfg = load_config()
        kws = cfg.get("keywords", [])
        if any(k.lower() == keyword.lower() for k in kws):
            return await inter.response.send_message("Already watching that.", ephemeral=True)
        kws.append(keyword)
        cfg["keywords"] = kws
        save_config(cfg)
        add_log("INFO", f"Keyword added from Discord: {keyword}")
        note = "" if cfg.get("keyword_alerts_enabled") else "\n⚠️ Keyword watch is turned off in webmon."
        await inter.response.send_message(f"🔎 Now watching **{_md(keyword)}**{note}")

    @kw.command(name="remove", description="Stop watching a keyword")
    @app_commands.autocomplete(keyword=kw_ac)
    async def kw_remove(inter: discord.Interaction, keyword: str):
        if not allowed(inter):
            return await deny(inter)
        cfg = load_config()
        kws = cfg.get("keywords", [])
        keep = [k for k in kws if k.lower() != keyword.strip().lower()]
        if len(keep) == len(kws):
            return await inter.response.send_message("Not watching that.", ephemeral=True)
        cfg["keywords"] = keep
        save_config(cfg)
        add_log("INFO", f"Keyword removed from Discord: {keyword}")
        await inter.response.send_message(f"🗑️ Stopped watching **{_md(keyword)}**")

    @kw.command(name="list", description="Show watched keywords")
    async def kw_list(inter: discord.Interaction):
        if not allowed(inter):
            return await deny(inter)
        cfg = load_config()
        kws = cfg.get("keywords", [])
        state = load_state()
        lines = []
        for k in kws:
            fired = [nickname_for(cfg, u) for u, s in state.items()
                     if any(f.lower() == k.lower() for f in (s or {}).get("keywords_fired", []))]
            lines.append(f"• **{_md(k)}**" + (f" (fired on {_md(', '.join(fired))})" if fired else ""))
        e = {"title": "🔎 Keyword watch", "color": DC_RED if cfg.get("keyword_alerts_enabled") else DC_GREY,
             "description": _trim("\n".join(lines) or "No keywords yet. Add one with /keyword add.", 4000),
             "footer": {"text": "Watch is ON" if cfg.get("keyword_alerts_enabled") else "Watch is OFF in webmon"}}
        await inter.response.send_message(embed=emb(e))

    tree.add_command(kw)

    @tree.error
    async def on_tree_error(inter, error):
        add_log("ERROR", f"Discord command error: {error}")
        try:
            if inter.response.is_done():
                await inter.followup.send(f"⚠️ {error}", ephemeral=True)
            else:
                await inter.response.send_message(f"⚠️ {error}", ephemeral=True)
        except Exception:
            pass

    # ── 1.7: alert buttons + deadline commands ──
    def _url_by_hash(h):
        for u in load_config().get("urls", []):
            if url_to_filename(u)[:12] == h:
                return u
        return None

    def _due_text(d):
        return f"<t:{d['due']}:F> (<t:{d['due']}:R>)"

    def _tracking_msg(user, d):
        return (f"⏰ {user.mention} is tracking **{_md(_trim(d['victim'], 80))}** on **{_md(d['site'])}**: "
                f"deadline {_due_text(d)}. Reminders at 24h, 1h and when it passes.")

    class DueModal(discord.ui.Modal, title="Publication deadline"):
        when = discord.ui.TextInput(label="Deadline (UTC)", placeholder="2026-12-05 03:55   or   2d 4h",
                                    max_length=40)

        def __init__(self, ekey):
            super().__init__()
            self.ekey = ekey

        async def on_submit(self, inter2: discord.Interaction):
            ent = get_entry(self.ekey)
            due = parse_user_due(str(self.when.value))
            if not ent or not due:
                return await inter2.response.send_message(
                    "Couldn't read that. Try `2026-12-05 03:55` (UTC) or `2d 4h`.", ephemeral=True)
            d, _ = add_deadline(ent["url"], ent["block"], due, added_by=str(inter2.user), seen_iso=ent.get("ts"))
            await inter2.response.send_message(_tracking_msg(inter2.user, d))

    @client.event
    async def on_interaction(inter: discord.Interaction):
        if inter.type != discord.InteractionType.component:
            return
        cid = (inter.data or {}).get("custom_id", "") or ""
        if not cid.startswith("wm:"):
            return
        if not allowed(inter):
            return await deny(inter)
        act, _, arg = cid[3:].partition(":")
        try:
            if act == "t":
                ent = get_entry(arg)
                if not ent:
                    return await inter.response.send_message("webmon no longer has this entry.", ephemeral=True)
                d = find_deadline(arg)
                if d:
                    return await inter.response.send_message(f"Already tracking: deadline {_due_text(d)}", ephemeral=True)
                d, need = add_deadline(ent["url"], ent["block"], None, added_by=str(inter.user), seen_iso=ent.get("ts"))
                if need:
                    return await inter.response.send_modal(DueModal(arg))
                await inter.response.send_message(_tracking_msg(inter.user, d))
            elif act == "r":
                view = discord.ui.View.from_message(inter.message)
                for item in view.children:
                    if (getattr(item, "custom_id", None) or "").startswith("wm:r"):
                        item.disabled = True
                        item.label = "Reviewed"
                content = ((inter.message.content or "")
                           + f"\n✅ Reviewed by **{_md(inter.user.display_name)}** <t:{_now_epoch()}:R>")
                await inter.response.edit_message(content=content[:2000], view=view)
                add_log("INFO", f"Alert marked reviewed in Discord by {inter.user}")
            elif act == "p":
                url = _url_by_hash(arg)
                if not url:
                    return await inter.response.send_message("That site isn't in webmon any more.", ephemeral=True)
                set_paused(url, True)
                await inter.response.send_message(f"⏸️ {inter.user.mention} paused **{_md(nickname_for(load_config(), url))}**")
                _in_background(dc_update_status_board, load_config(), load_state())
            elif act == "c":
                url = _url_by_hash(arg)
                if not url:
                    return await inter.response.send_message("That site isn't in webmon any more.", ephemeral=True)
                start_manual_check([url], source=f"Discord button by {inter.user}")
                await inter.response.send_message(f"⟳ Checking **{_md(nickname_for(load_config(), url))}** now.", ephemeral=True)
            elif act == "u":
                remove_deadline(arg, by=str(inter.user))
                await inter.response.send_message(f"🗑️ {inter.user.mention} stopped tracking this deadline.")
        except Exception as e:
            add_log("ERROR", f"Discord button '{act}' failed: {e}")
            try:
                if not inter.response.is_done():
                    await inter.response.send_message(f"⚠️ {e}", ephemeral=True)
            except Exception:
                pass

    async def entry_ac(inter, current):
        cur = (current or "").lower()
        with _dl_lock:
            ents = _dl_load()["entries"]
        cfg = load_config()
        rows = sorted(ents.items(), key=lambda kv: kv[1].get("ts", ""), reverse=True)
        out = []
        for k, e in rows:
            label = f"{nickname_for(cfg, e['url'])}: {e['block']}"
            if not cur or cur in label.lower():
                out.append(app_commands.Choice(name=_trim(label, 100), value=k))
            if len(out) >= 25:
                break
        return out

    async def deadline_ac(inter, current):
        cur = (current or "").lower()
        return [app_commands.Choice(name=_trim(f"{d['site']}: {d['victim']}", 100), value=d["key"])
                for d in list_deadlines(include_done=False)
                if not cur or cur in (d["site"] + " " + d["victim"]).lower()][:25]

    @tree.command(name="track", description="Track a victim's publication deadline (reminders at 24h, 1h, passed)")
    @app_commands.describe(entry="A recent new entry (start typing the victim)",
                           deadline="Only if webmon can't read it: 2026-12-05 03:55 (UTC) or 2d 4h")
    @app_commands.autocomplete(entry=entry_ac)
    async def track_cmd(inter: discord.Interaction, entry: str, deadline: Optional[str] = None):
        if not allowed(inter):
            return await deny(inter)
        ent = get_entry(entry)
        if not ent:
            return await inter.response.send_message("Pick an entry from the list.", ephemeral=True)
        due = parse_user_due(deadline) if deadline else None
        if deadline and not due:
            return await inter.response.send_message("Couldn't read that deadline.", ephemeral=True)
        d, need = add_deadline(ent["url"], ent["block"], due, added_by=str(inter.user), seen_iso=ent.get("ts"))
        if need:
            return await inter.response.send_modal(DueModal(entry))
        await inter.response.send_message(_tracking_msg(inter.user, d))

    @tree.command(name="untrack", description="Stop tracking a deadline")
    @app_commands.autocomplete(deadline=deadline_ac)
    async def untrack_cmd(inter: discord.Interaction, deadline: str):
        if not allowed(inter):
            return await deny(inter)
        remove_deadline(deadline, by=str(inter.user))
        await inter.response.send_message("🗑️ Stopped tracking that deadline.")

    @tree.command(name="deadlines", description="Tracked publication deadlines")
    async def deadlines_cmd(inter: discord.Interaction):
        if not allowed(inter):
            return await deny(inter)
        dls = list_deadlines(include_done=False)
        lines = [f"⏰ <t:{d['due']}:R> · **{_md(_trim(clean_label(d['victim']), 70))}** · {_md(d['site'])}" for d in dls]
        e = {"title": "⏰ Tracked deadlines", "color": DC_AMBER if dls else DC_GREY,
             "description": _trim("\n".join(lines) or "Nothing tracked. Press ⏰ on a new entry, or use /track.", 4000),
             "footer": _footer()}
        await inter.response.send_message(embed=emb(e))

    # ── 1.7: ransomware.live + history search ──
    @tree.command(name="search", description="Search webmon history and ransomware.live for a victim name or domain")
    @app_commands.describe(query="Company name or domain")
    async def search_cmd(inter: discord.Interaction, query: str):
        if not allowed(inter):
            return await deny(inter)
        await inter.response.defer(thinking=True)
        cfg, state = load_config(), load_state()
        q = query.strip().lower()
        local = []
        for u, s_ in state.items():
            for h in (s_ or {}).get("history") or []:
                for b in h.get("added") or []:
                    if q in b.lower():
                        local.append(f"🆕 **{_md(_trim(b, 90))}** · {_md(nickname_for(cfg, u))} · {str(h.get('ts', ''))[:10]}")
                for b in h.get("removed") or []:
                    if q in b.lower():
                        local.append(f"🗑️ ~~{_md(_trim(b, 90))}~~ · {_md(nickname_for(cfg, u))} · removed {str(h.get('ts', ''))[:10]}")
        desc = ["**In webmon**"] + (local[:10] or ["Nothing in your sites' history."])
        if rl_enabled(cfg):
            found, err = await asyncio.to_thread(rl_search, cfg, query.strip(), 10)
            desc += ["", "**On ransomware.live**"]
            desc += ([rl_victim_line(v) for v in found] if found else [err or "No claims found."])
        e = {"title": _trim(f"🔎 {query}", 256), "description": _trim("\n".join(desc), 4000),
             "color": DC_RED if local else DC_BLUE, "footer": _footer()}
        await inter.followup.send(embed=emb(e))

    @tree.command(name="group", description="A ransomware group's profile from ransomware.live")
    @app_commands.describe(name="Group name, e.g. akira, qilin, lockbit3")
    async def group_cmd(inter: discord.Interaction, name: str):
        if not allowed(inter):
            return await deny(inter)
        cfg = load_config()
        if not rl_enabled(cfg):
            return await inter.response.send_message("Set up ransomware.live under ⚙ in webmon first.", ephemeral=True)
        await inter.response.defer(thinking=True)
        g, err = await asyncio.to_thread(rl_group, cfg, name)
        if not g:
            return await inter.followup.send(f"⚠️ {err or 'Not found'}")
        recent, _ = await asyncio.to_thread(lambda: rl_get(cfg, "/victims/", {"group": name.strip().lower()}))
        recent = sorted(_rl_list(recent), key=lambda v: str(_v(v, "discovered")), reverse=True)[:5]
        locs = g.get("locations") or []
        sites = []
        for l in locs[:8]:
            if isinstance(l, dict):
                fq = l.get("fqdn") or l.get("slug") or ""
                up = l.get("available")
                sites.append(f"{'🟢' if up else '🔴' if up is False else '⚪'} `{_trim(fq, 70)}`")
        fields = [
            {"name": "Victims", "value": str(g.get("victims") if not isinstance(g.get("victims"), list) else len(g["victims"])) or "-", "inline": True},
            {"name": "First seen", "value": str(g.get("firstseen") or "-")[:10], "inline": True},
            {"name": "Last seen", "value": str(g.get("lastseen") or "-")[:10], "inline": True},
        ]
        if sites:
            fields.append({"name": "Leak sites", "value": _trim("\n".join(sites), 1024)})
        if recent:
            fields.append({"name": "Latest victims", "value": _trim("\n".join(rl_victim_line(v) for v in recent), 1024)})
        e = {"title": _trim(f"🏴 {g.get('name') or g.get('group') or name}", 256),
             "description": _trim(_md(re.sub(r"<[^>]+>", "", str(g.get("description") or ""))), 1500),
             "url": f"https://www.ransomware.live/group/{requests.utils.quote(name.strip().lower())}",
             "color": DC_PURPLE, "fields": fields, "footer": {"text": "Source: ransomware.live"}}
        await inter.followup.send(embed=emb(e))

    rlw = app_commands.Group(name="rlwatch", description="Watch list for the ransomware.live feed")

    @rlw.command(name="add", description="Alert in #rl-watch when ransomware.live lists this name or domain")
    async def rlw_add(inter: discord.Interaction, keyword: str):
        if not allowed(inter):
            return await deny(inter)
        cfg = load_config()
        kws = cfg.get("rlive_watch_keywords", [])
        if any(k.lower() == keyword.strip().lower() for k in kws):
            return await inter.response.send_message("Already on the watch list.", ephemeral=True)
        cfg["rlive_watch_keywords"] = kws + [keyword.strip()]
        save_config(cfg)
        add_log("INFO", f"ransomware.live watch added from Discord: {keyword}")
        note = "" if rl_enabled(cfg) else "\n⚠️ The ransomware.live feed is off in webmon (⚙ › ransomware.live feed)."
        await inter.response.send_message(f"👀 Watching ransomware.live for **{_md(keyword)}**{note}")

    async def rlw_ac(inter, current):
        cur = (current or "").lower()
        return [app_commands.Choice(name=_trim(k, 100), value=_trim(k, 100))
                for k in load_config().get("rlive_watch_keywords", []) if cur in k.lower()][:25]

    @rlw.command(name="remove", description="Remove a name from the ransomware.live watch list")
    @app_commands.autocomplete(keyword=rlw_ac)
    async def rlw_remove(inter: discord.Interaction, keyword: str):
        if not allowed(inter):
            return await deny(inter)
        cfg = load_config()
        cfg["rlive_watch_keywords"] = [k for k in cfg.get("rlive_watch_keywords", []) if k.lower() != keyword.lower()]
        save_config(cfg)
        await inter.response.send_message(f"🗑️ No longer watching ransomware.live for **{_md(keyword)}**")

    @rlw.command(name="list", description="Show the ransomware.live watch list")
    async def rlw_list(inter: discord.Interaction):
        if not allowed(inter):
            return await deny(inter)
        cfg = load_config()
        kws = cfg.get("rlive_watch_keywords", [])
        e = {"title": "👀 ransomware.live watch list", "color": DC_BLUE,
             "description": _trim("\n".join(f"• **{_md(k)}**" for k in kws) or "Empty. Add with /rlwatch add.", 4000),
             "footer": {"text": f"Checked every {rl_interval(cfg) // 60} min · hits go to #rl-watch"}}
        await inter.response.send_message(embed=emb(e))

    tree.add_command(rlw)

    async def setup_hook():
        gid = (load_config().get("discord_bot_guild_id") or "").strip()
        if gid.isdigit():
            guild = discord.Object(id=int(gid))
            tree.copy_global_to(guild=guild)
            await tree.sync(guild=guild)      # instant in your server
        else:
            await tree.sync()                 # global: can take up to an hour to appear

    client.setup_hook = setup_hook

    @client.event
    async def on_ready():
        _bot.update(status="online", detail=f"Online as {client.user}")
        add_log("INFO", f"Discord bot online as {client.user}")

    return client


# ─────────────────────────────────────────────
# FLASK APP
# ─────────────────────────────────────────────

app = Flask(__name__)

HTML_TEMPLATE = r"""
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="apple-mobile-web-app-title" content="webmon">
<meta name="theme-color" content="#0a0a0f">
<title>DKrypt // webmon<!--ENV_TITLE--></title>
<link rel="icon" type="image/svg+xml" href="data:image/svg+xml,%3Csvg%20xmlns='http://www.w3.org/2000/svg'%20viewBox='0%200%2032%2032'%3E%3Crect%20width='32'%20height='32'%20rx='7'%20fill='%230a0a0f'/%3E%3Ccircle%20cx='16'%20cy='16'%20r='9'%20fill='none'%20stroke='%2300ff88'%20stroke-width='2'/%3E%3Ccircle%20cx='16'%20cy='16'%20r='3.2'%20fill='%2300ff88'/%3E%3C/svg%3E">
<style>
@import url('https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@300;400;500;600;700&family=Space+Grotesk:wght@400;500;600;700&display=swap');

* { margin: 0; padding: 0; box-sizing: border-box; }

:root {
    --bg: #0a0a0f;
    --bg2: #12121a;
    --bg3: #1a1a25;
    --border: #2a2a3a;
    --text: #e0e0e8;
    --text-dim: #6a6a80;
    --green: #00ff88;
    --green-dim: #00ff8833;
    --red: #ff3366;
    --red-dim: #ff336633;
    --yellow: #ffaa00;
    --yellow-dim: #ffaa0033;
    --blue: #00aaff;
    --blue-dim: #00aaff22;
    --purple: #aa66ff;
}

body {
    background: var(--bg);
    color: var(--text);
    font-family: 'JetBrains Mono', monospace;
    min-height: 100vh;
    overflow-x: hidden;
}

body::after {
    content: '';
    position: fixed;
    top: 0; left: 0; right: 0; bottom: 0;
    background: repeating-linear-gradient(0deg, transparent, transparent 2px, rgba(0,0,0,0.03) 2px, rgba(0,0,0,0.03) 4px);
    pointer-events: none;
    z-index: 9999;
}

.app { max-width: 1100px; margin: 0 auto; padding: 20px; }

.header {
    display: flex; align-items: center; justify-content: space-between;
    padding: 20px 0 30px; border-bottom: 1px solid var(--border); margin-bottom: 30px;
}

.logo { font-size: 24px; font-weight: 700; letter-spacing: 4px; color: var(--green);
    text-shadow: 0 0 20px var(--green-dim), 0 0 40px var(--green-dim); display:flex; align-items:center; gap:10px; }
.logo span { color: var(--text-dim); font-weight: 300; }

.dev-badge {
    font-size: 10px; font-weight: 700; letter-spacing: 2px;
    color: var(--purple); border: 1px solid var(--purple);
    border-radius: 4px; padding: 3px 8px; text-shadow: none;
    background: #aa66ff22;
}
.ver { font-size: 10px; color: var(--text-dim); letter-spacing: 1px; font-weight: 400; }

.status-badge {
    display: flex; align-items: center; gap: 8px; padding: 8px 16px;
    border-radius: 4px; font-size: 12px; font-weight: 600; letter-spacing: 2px; text-transform: uppercase;
}
.status-badge.running { background: var(--green-dim); color: var(--green); border: 1px solid var(--green); }
.status-badge.stopped { background: var(--red-dim); color: var(--red); border: 1px solid var(--red); }
.status-dot { width: 8px; height: 8px; border-radius: 50%; background: currentColor; animation: pulse 2s infinite; }
@keyframes pulse { 0%, 100% { opacity: 1; } 50% { opacity: 0.3; } }

.grid { display: grid; grid-template-columns: 1fr 1fr; gap: 20px; margin-bottom: 20px; }
.grid-full { grid-column: 1 / -1; }
/* 1.5.1: settings cards in a 2x2 grid; cards in a row match height and the
   action button sits at the bottom of each card */
.card-fill { display: flex; flex-direction: column; }
.card-fill .card-body { flex: 1; display: flex; flex-direction: column; }
.card-fill .card-body > .btn:last-child { margin-top: auto; }
.card-note { font-size: 11px; line-height: 1.6; color: var(--text-dim); letter-spacing: 1px; margin-bottom: 14px; }

.card { background: var(--bg2); border: 1px solid var(--border); border-radius: 6px; overflow: hidden; }
.card-header {
    display: flex; align-items: center; justify-content: space-between;
    padding: 14px 18px; border-bottom: 1px solid var(--border); background: var(--bg3);
}
.card-title { font-size: 11px; font-weight: 600; letter-spacing: 3px; text-transform: uppercase; color: var(--text-dim); }
.card-body { padding: 18px; }

.form-group { margin-bottom: 16px; }
.form-label { display: block; font-size: 10px; font-weight: 600; letter-spacing: 2px; text-transform: uppercase; color: var(--text-dim); margin-bottom: 6px; }
.form-input, .form-select {
    width: 100%; padding: 10px 14px; background: var(--bg); border: 1px solid var(--border);
    border-radius: 4px; color: var(--text); font-family: 'JetBrains Mono', monospace; font-size: 13px;
    outline: none; transition: border-color 0.2s;
}
.form-input:focus, .form-select:focus { border-color: var(--green); box-shadow: 0 0 0 2px var(--green-dim); }
.form-input::placeholder { color: var(--text-dim); opacity: 0.5; }
.form-row { display: flex; gap: 12px; align-items: flex-end; }
.form-row .form-group { flex: 1; margin-bottom: 0; }

.btn {
    padding: 10px 20px; border: 1px solid var(--border); border-radius: 4px;
    font-family: 'JetBrains Mono', monospace; font-size: 11px; font-weight: 600; letter-spacing: 2px;
    text-transform: uppercase; cursor: pointer; transition: all 0.2s; outline: none; white-space: nowrap;
    background: transparent;   /* 1.6: no browser-grey default on plain buttons (e.g. the update check) */
}
.btn-green { background: var(--green-dim); color: var(--green); border-color: var(--green); }
.btn-green:hover { background: var(--green); color: var(--bg); }
.btn-red { background: var(--red-dim); color: var(--red); border-color: var(--red); }
.btn-red:hover { background: var(--red); color: #fff; }
.btn-blue { background: var(--blue-dim); color: var(--blue); border-color: var(--blue); }
.btn-blue:hover { background: var(--blue); color: var(--bg); }
.btn-yellow { background: var(--yellow-dim); color: var(--yellow); border-color: var(--yellow); }
.btn-yellow:hover { background: var(--yellow); color: var(--bg); }
.btn-sm { padding: 6px 12px; font-size: 10px; }
.btn-group { display: flex; gap: 10px; margin-top: 16px; }

.url-list { list-style: none; }
.drag-handle {
    cursor: grab; color: var(--text-dim); font-size: 16px; padding: 0 4px;
    user-select: none; letter-spacing: -3px; line-height: 1;
}
.drag-handle:hover { color: var(--green); }
.url-item.dragging { opacity: 0.4; }
.url-item.drop-before { box-shadow: inset 0 2px 0 var(--green); }
.url-item.drop-after { box-shadow: inset 0 -2px 0 var(--green); }
.url-item {
    display: flex; align-items: center; justify-content: space-between;
    padding: 12px 14px; border-bottom: 1px solid var(--border); transition: background 0.15s; gap: 10px;
}
.url-item:last-child { border-bottom: none; }
.url-item:hover { background: var(--bg3); }
.url-item.paused { opacity: 0.55; }
.url-info { flex: 1; min-width: 0; }
.url-nick { font-size: 13px; color: var(--purple); font-weight: 600; letter-spacing: 1px; }
.url-nick.unnamed { color: var(--text-dim); font-style: italic; font-weight: 400; }
.url-text { font-size: 12px; color: var(--green); word-break: break-all; margin-top: 2px; }
.url-meta { font-size: 10px; color: var(--text-dim); margin-top: 4px; letter-spacing: 1px; }
.url-status {
    display: inline-block; padding: 2px 8px; border-radius: 3px; font-size: 9px; font-weight: 600;
    letter-spacing: 1px; text-transform: uppercase; margin-right: 8px;
}
.url-status.ok { background: var(--green-dim); color: var(--green); }
.url-status.changed { background: var(--yellow-dim); color: var(--yellow); }
.url-status.error { background: var(--red-dim); color: var(--red); }
.url-status.baseline { background: var(--blue-dim); color: var(--blue); }
.url-status.pending { background: var(--bg3); color: var(--text-dim); }
.url-status.paused { background: var(--bg3); color: var(--text-dim); }
.url-status.priority { background: var(--red-dim); color: var(--red); border: 1px solid var(--red); }
.url-status.api { background: var(--blue-dim); color: var(--blue); }
.url-actions { display: flex; gap: 8px; flex-shrink: 0; justify-content: flex-end; }
/* 1.5: fixed button widths so rows line up whatever the labels say */
.url-actions .btn { height: 32px; padding: 0; text-align: center; display: inline-flex; align-items: center; justify-content: center; }
/* 1.5.4: breathing room between address, uptime strip and buttons */
.url-item { gap: 28px; }
.url-item .drag-handle { margin-right: -16px; }
/* 1.5.3: icon-only site buttons, 32px squares, labels on hover */
.url-actions .btn { width: 32px; }
.url-actions .btn svg { width: 14px; height: 14px; fill: none; stroke: currentColor; stroke-width: 2.2; stroke-linecap: round; stroke-linejoin: round; }
.url-actions .btn-nick { background: #aa66ff1a; color: var(--purple); border-color: var(--purple); }
.url-actions .btn-nick:hover { background: var(--purple); color: var(--bg); }
.url-actions .btn-prio:not(.btn-red) { background: var(--bg3); color: #8a8aa0; border-color: #3a3a4a; }
.url-actions .btn-prio:not(.btn-red):hover { border-color: var(--red); color: var(--red); }
.url-actions .btn-prio.btn-red svg { fill: currentColor; }
.url-actions .btn-del { background: #ff33661a; border-color: #ff336680; }
.url-item.paused { opacity: 1; }
.url-item.paused .url-info, .url-item.paused .uptime,
.url-item.paused .url-actions .btn:not(.btn-pause) { opacity: 0.5; }
/* 1.5: uptime strip, last UPTIME_CHECKS checks, oldest left */
.uptime { flex-shrink: 0; display: flex; flex-direction: column; align-items: flex-end; gap: 5px; }
.uptime-bars { display: flex; gap: 2px; }
.uptime-bars span { width: 8px; height: 20px; border-radius: 1px; background: var(--border); }
.uptime-bars span.up { background: var(--green); }
.uptime-bars span.down { background: var(--red); }
.url-item.paused .uptime-bars span.up, .url-item.paused .uptime-bars span.down { background: #3a3a4a; }
.uptime-count { font-size: 9px; letter-spacing: 1px; color: var(--text-dim); }
.uptime-count b { font-weight: 700; }

.log-container { height: 300px; overflow-y: auto; background: var(--bg); border-radius: 4px; padding: 12px; font-size: 12px; line-height: 1.8; }
.log-container::-webkit-scrollbar, .preview-container::-webkit-scrollbar, .modal-body::-webkit-scrollbar { width: 6px; }
.log-container::-webkit-scrollbar-thumb, .preview-container::-webkit-scrollbar-thumb, .modal-body::-webkit-scrollbar-thumb { background: var(--border); border-radius: 3px; }
.log-line { white-space: pre-wrap; word-break: break-all; }
.log-ts { color: var(--text-dim); }
.log-INFO { color: var(--blue); }
.log-WARN { color: var(--yellow); }
.log-ERROR { color: var(--red); }
.log-ALERT { color: var(--green); font-weight: 700; text-shadow: 0 0 10px var(--green-dim); }

.toast {
    position: fixed; bottom: 30px; right: 30px; padding: 14px 24px; border-radius: 4px;
    font-size: 12px; font-weight: 500; letter-spacing: 1px; z-index: 10010;
    animation: slideIn 0.3s ease; border: 1px solid;
}
.toast.success { background: var(--green-dim); color: var(--green); border-color: var(--green); }
.toast.error { background: var(--red-dim); color: var(--red); border-color: var(--red); }
@keyframes slideIn { from { transform: translateX(100px); opacity: 0; } to { transform: translateX(0); opacity: 1; } }

.empty-state { text-align: center; padding: 40px 20px; color: var(--text-dim); font-size: 12px; letter-spacing: 1px; }
.empty-state .icon { font-size: 32px; margin-bottom: 12px; }

/* Screenshot gallery */
.gallery { display: grid; gap: 14px; }
.tile {
    background: #0d0d12; border: 1px solid var(--border); border-radius: 5px; overflow: hidden;
    cursor: pointer; transition: border-color 0.15s, transform 0.1s; display: flex; flex-direction: column;
}
.tile:hover { border-color: var(--green); transform: translateY(-2px); }
.tile-label {
    display: flex; align-items: center; justify-content: space-between; gap: 8px;
    padding: 8px 10px; background: var(--bg3); border-bottom: 1px solid var(--border);
}
.tile-nick { font-size: 11px; font-weight: 600; letter-spacing: 1px; color: var(--purple); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.tile-shot { width: 100%; height: 180px; object-fit: cover; object-position: top; display: block; background: #0d0d12; }
.tile.single .tile-shot { height: 420px; object-fit: contain; }
.tile-noshot { height: 180px; display: flex; align-items: center; justify-content: center; color: var(--text-dim); font-size: 11px; }
.tile.single .tile-noshot { height: 420px; }
/* 1.5.2: paused sites sit in a small, greyed row under the active gallery */
.gallery-paused-wrap { margin-top: 18px; padding-top: 14px; border-top: 1px solid var(--border); }
.gallery-paused-title { font-size: 10px; font-weight: 600; letter-spacing: 2px; color: var(--text-dim); margin-bottom: 10px; }
.gallery-paused { display: grid; grid-template-columns: repeat(auto-fill, minmax(180px, 1fr)); gap: 10px; }
.tile.mini .tile-label { padding: 5px 8px; }
.tile.mini .tile-nick { font-size: 10px; color: var(--text-dim); }
.tile.mini .tile-date { font-size: 9px; color: var(--text-dim); letter-spacing: 1px; white-space: nowrap; }
.tile.mini .tile-shot, .tile.mini .tile-noshot { height: 90px; }
.tile.mini .tile-shot { filter: grayscale(1); opacity: 0.45; transition: opacity 0.15s; }
.tile.mini:hover { border-color: var(--text-dim); }
.tile.mini:hover .tile-shot { opacity: 0.8; }

/* Modal */
.modal-overlay {
    position: fixed; inset: 0; background: rgba(0,0,0,0.85); z-index: 10001;
    display: none; align-items: center; justify-content: center; padding: 30px;
}
.modal-overlay.open { display: flex; }
/* 2.2: unmistakable save feedback in the settings header */
.saved-pill { display: inline-block; margin-left: 12px; padding: 3px 10px; border-radius: 12px; font-size: 10px;
    letter-spacing: 1.5px; opacity: 0; transform: translateY(-2px); transition: opacity .25s, transform .25s; vertical-align: middle; }
.saved-pill.show { opacity: 1; transform: none; }
.saved-pill.ok { background: var(--green-dim); color: var(--green); border: 1px solid var(--green); }
.saved-pill.bad { background: var(--red-dim); color: var(--red); border: 1px solid var(--red); }
.saved-pill.busy { background: var(--bg3); color: var(--text-dim); border: 1px solid var(--border); }
/* 1.7: deadlines */
.dl-item { display: flex; align-items: center; gap: 12px; padding: 10px 2px; border-bottom: 1px solid var(--border); }
.dl-item:last-child { border-bottom: none; }
.dl-left { font-size: 15px; font-weight: 700; color: var(--yellow); min-width: 128px; font-variant-numeric: tabular-nums; }
.dl-item.soon .dl-left { color: var(--red); }
.dl-item.done { opacity: .5; }
.dl-item.done .dl-left { color: var(--text-dim); }
.dl-info { flex: 1; min-width: 0; }
.dl-victim { font-size: 12px; color: var(--text); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.dl-meta { font-size: 10px; color: var(--text-dim); letter-spacing: 1px; margin-top: 3px; }
.dl-empty { font-size: 11px; color: var(--text-dim); padding: 12px 0; letter-spacing: .5px; }
.diff-line.diff-add { display: flex; gap: 8px; align-items: flex-start; }
.diff-line .dl-txt { flex: 1; }
.track-btn { background: none; border: 1px solid #ffaa0066; color: var(--yellow); border-radius: 3px; cursor: pointer;
    font-size: 12px; padding: 1px 6px; line-height: 1.5; flex-shrink: 0; opacity: .55; }
.track-btn:hover { opacity: 1; background: var(--yellow-dim); }
.track-btn.on { opacity: 1; background: var(--yellow); color: var(--bg); border-color: var(--yellow); }
/* 1.6.1: settings popup */
.btn-gear { font-size: 16px; padding: 7px 13px; letter-spacing: 0; }
.settings-modal { height: 88vh; }
.set-tabs { display: flex; gap: 2px; padding: 0 12px; background: var(--bg3); border-bottom: 1px solid var(--border);
    overflow-x: auto; scrollbar-width: none; flex-shrink: 0; }
.set-tabs::-webkit-scrollbar { display: none; }
.set-tab { background: none; border: none; border-bottom: 2px solid transparent; color: var(--text-dim); cursor: pointer;
    font-family: 'JetBrains Mono', monospace; font-size: 10px; font-weight: 600; letter-spacing: 2px;
    text-transform: uppercase; padding: 12px 12px 10px; white-space: nowrap; display: flex; align-items: center; gap: 7px; }
.set-tab:hover { color: var(--text); }
.set-tab.active { color: var(--green); border-bottom-color: var(--green); }
.set-dot { width: 6px; height: 6px; border-radius: 50%; background: var(--border); flex-shrink: 0; }
.set-dot.on { background: var(--green); box-shadow: 0 0 6px var(--green); }
.set-body { flex: 1; padding: 16px; }
.set-pane { display: none; }
.set-pane.active { display: block; }
.set-pane > .card { border-color: var(--border); }
.modal {
    background: var(--bg2); border: 1px solid var(--green); border-radius: 6px;
    width: 100%; max-width: 900px; max-height: 88vh; display: flex; flex-direction: column;
    box-shadow: 0 0 40px var(--green-dim);
}
.modal-header { display: flex; align-items: center; justify-content: space-between; padding: 14px 18px; border-bottom: 1px solid var(--border); background: var(--bg3); }
.modal-title { font-size: 13px; font-weight: 600; letter-spacing: 2px; color: var(--purple); }
.modal-close { cursor: pointer; color: var(--text-dim); font-size: 18px; background: none; border: none; }
.modal-close:hover { color: var(--red); }
.modal-body { padding: 18px; overflow-y: auto; }
.modal-shot { width: 100%; border: 1px solid var(--border); border-radius: 4px; margin-bottom: 18px; }
/* 1.5.6: screenshots from the last few changes, side by side */
.shot-hist { display: grid; grid-template-columns: repeat(3, 1fr); gap: 10px; margin-bottom: 18px; }
.shot-hist a { display: block; border: 1px solid var(--border); border-radius: 4px; overflow: hidden; background: #0d0d12; text-decoration: none; }
.shot-hist a:hover { border-color: var(--green); }
.shot-hist img { width: 100%; height: 260px; object-fit: cover; object-position: top; display: block; }
.shot-hist span { display: block; padding: 6px 8px; font-size: 10px; letter-spacing: 1px; color: var(--text-dim); background: var(--bg3); }
.shot-hist span.now { color: var(--green); }
@media (max-width: 768px) { .shot-hist { grid-template-columns: 1fr; } }
/* 1.5.6: header buttons look like every other button (no logo glow/size) */
.logo .btn { text-shadow: none; }

.diff-block { margin-bottom: 18px; }
.diff-title { font-size: 10px; letter-spacing: 2px; text-transform: uppercase; color: var(--text-dim); margin-bottom: 8px; }
.diff-line { font-size: 12px; line-height: 1.6; padding: 6px 10px; border-radius: 3px; margin-bottom: 4px; word-break: break-word; }
.diff-add { background: var(--green-dim); color: var(--green); border-left: 2px solid var(--green); }
.diff-rem { background: var(--red-dim); color: var(--red); border-left: 2px solid var(--red); text-decoration: line-through; opacity: 0.8; }
.hist-entry { border-top: 1px solid var(--border); padding-top: 12px; margin-top: 12px; }
.hist-ts { font-size: 10px; color: var(--text-dim); letter-spacing: 1px; margin-bottom: 6px; }

.controls { display: flex; gap: 10px; align-items: center; }

/* 1.6: Discord cards */
:root { --discord: #5865f2; --discord-dim: #5865f233; }
.card.discord-card { border-color: #5865f266; }
.sub { font-size: 10px; font-weight: 700; letter-spacing: 3px; text-transform: uppercase; color: #aab2ff;
    margin: 22px 0 12px; padding-bottom: 6px; border-bottom: 1px dashed var(--border); }
.sub:first-child { margin-top: 0; }
.two-col { display: grid; grid-template-columns: 1fr 1fr; gap: 0 16px; }
.form-hint { font-size: 10px; color: var(--text-dim); margin-top: 5px; line-height: 1.5; letter-spacing: .3px; }
.form-textarea { width: 100%; min-height: 120px; resize: vertical; padding: 10px 14px; background: var(--bg);
    border: 1px solid var(--border); border-radius: 4px; color: var(--text); outline: none;
    font-family: 'JetBrains Mono', monospace; font-size: 12px; line-height: 1.6; }
.form-textarea:focus { border-color: var(--green); box-shadow: 0 0 0 2px var(--green-dim); }
.form-input.good { border-color: #00ff8866; }
.form-input.bad { border-color: var(--red); }
.toggles { display: grid; grid-template-columns: repeat(auto-fill, minmax(min(280px, 100%), 1fr)); gap: 10px; }
.toggle { display: flex; gap: 12px; align-items: flex-start; padding: 11px 12px; cursor: pointer;
    border: 1px solid var(--border); border-radius: 4px; background: var(--bg); transition: border-color .15s; }
.toggle:hover { border-color: #5865f2aa; }
.toggle input[type=checkbox] { margin-top: 2px; accent-color: var(--green); width: 15px; height: 15px; flex-shrink: 0; }
.toggle-title { font-size: 12px; font-weight: 600; color: var(--text); }
.toggle-hint { font-size: 10px; color: var(--text-dim); margin-top: 3px; line-height: 1.5; }
.toggle input[type=number] { width: 58px; padding: 3px 6px; margin: 0 3px; font-size: 11px; background: var(--bg2);
    color: var(--text); border: 1px solid var(--border); border-radius: 3px; font-family: inherit; }
.btn-discord { background: var(--discord-dim); color: #c4caff; border-color: var(--discord); }
.btn-discord:hover { background: var(--discord); color: #fff; }
.btn-ghost { color: var(--text-dim); border-color: var(--border); background: none; }
.btn-ghost:hover { color: var(--text); border-color: var(--text-dim); }
a.btn { text-decoration: none; display: inline-block; text-align: center; }
.btn.disabled { opacity: .35; pointer-events: none; }
.btn-wrap { display: flex; flex-wrap: wrap; gap: 8px; }
.callout { font-size: 11px; line-height: 1.7; color: var(--text-dim); background: var(--bg); border: 1px solid var(--border);
    border-left: 3px solid var(--discord); border-radius: 4px; padding: 10px 14px; margin-bottom: 16px; }
.callout code { color: #c4caff; }
.url-status.online { background: var(--green-dim); color: var(--green); }
.url-status.starting { background: var(--blue-dim); color: var(--blue); }
.url-status.stopped, .url-status.missing { background: var(--bg3); color: var(--text-dim); }

@media (max-width: 768px) {
    .grid, .two-col { grid-template-columns: 1fr; }
    .header { flex-direction: column; gap: 16px; }
}

#kwList { display:flex !important; flex-wrap:wrap; gap:6px; list-style:none; padding:0; }
#kwList .empty-state { width:100%; }
.kw-chip { display:inline-flex; align-items:center; gap:4px; padding:3px 4px 3px 10px; border:1px solid var(--border); border-radius:999px; font-size:12px; color:var(--red); line-height:1.4; }
.kw-chip.fired { border-color:var(--red); background:rgba(255,60,60,0.12); }
.kw-chip .kw-x { background:none; border:none; color:var(--text-dim); cursor:pointer; font-size:11px; padding:0 4px; }
.kw-chip .kw-x:hover { color:var(--red); }

/* Phones: tighter spacing, bigger tap targets, full-screen site detail */
@media (max-width: 640px) {
    .app { padding: 12px; }
    .header { padding: 10px 0 16px; margin-bottom: 16px; gap: 10px; }
    .logo { font-size: 18px; letter-spacing: 2px; flex-wrap: wrap; }
    .controls { width: 100%; justify-content: space-between; flex-wrap: wrap; gap: 8px; }
    .status-badge { padding: 6px 10px; font-size: 10px; letter-spacing: 1px; }
    .grid { gap: 14px; }
    .card-header { padding: 10px 12px; flex-wrap: wrap; gap: 8px; }
    .card-header > div { width: 100%; }
    .card-body { padding: 12px; }
    .form-row { flex-direction: column; align-items: stretch; gap: 8px; }
    .form-row .btn { width: 100%; padding: 12px; }
    .form-input, .form-select { font-size: 16px; }
    .url-item { flex-wrap: wrap; padding: 10px 4px; gap: 10px; }
    .url-item .drag-handle { margin-right: 0; }
    .url-info { flex: 1 1 calc(100% - 40px); }
    .url-actions { width: 100%; justify-content: flex-end; }
    .url-actions .btn { height: 40px; width: 40px; }
    .uptime { width: 100%; }
    .dl-item { flex-wrap: wrap; }
    .dl-left { min-width: 0; width: 100%; }
    .btn-check .btn-lbl { display: none; }
    .controls .btn { padding: 8px 12px; }
    .btn-gear { font-size: 13px; padding: 8px 12px; }
    #settingsModal { padding: 0; }
    .settings-modal { height: 100%; max-height: 100dvh; max-width: none; border-radius: 0; border: none; }
    .set-tab { padding: 14px 12px 12px; }
    .set-body { padding: 10px; }
    .drag-handle { font-size: 20px; padding: 6px; }
    .url-text { font-size: 11px; }
    .url-meta { line-height: 1.9; }
    #galleryFilter { width: 100% !important; }
    .gallery { grid-template-columns: 1fr 1fr !important; gap: 10px; }
    .tile-shot, .tile-noshot { height: 140px; }
    .tile.single .tile-shot, .tile.single .tile-noshot { height: 300px; }
    .gallery-paused { grid-template-columns: 1fr 1fr 1fr; gap: 8px; }
    .tile.mini .tile-shot, .tile.mini .tile-noshot { height: 70px; }
    .tile.mini .tile-date { display: none; }
    .modal-overlay { padding: 0; align-items: stretch; }
    .modal { max-width: none; max-height: 100vh; height: 100%; border-radius: 0; border: none; }
    .modal-close { font-size: 28px; padding: 4px 12px; }
    .log-container { height: 240px; font-size: 11px; }
    .toast { left: 12px; right: 12px; bottom: 16px; text-align: center; }
    body::after { display: none; }
}
</style>
</head>
<body>
<div class="app">
    <!-- Header -->
    <div class="header">
        <div class="logo">
            DKrypt<span> webmon_</span>
            <!--ENV_BADGE-->
            <span class="ver" id="verText"></span>
            <button id="updateBtn" class="btn btn-sm btn-green" style="display:none;" onclick="applyUpdate()">UPDATE</button>
            <button id="checkUpdBtn" class="btn btn-sm btn-ghost" onclick="checkUpdateNow()" title="Check GitHub for updates now">⟳</button>
        </div>
        <div class="controls">
            <div id="torBadge" class="status-badge stopped" style="cursor:pointer;" onclick="startTor()" title="Click to restart Tor">
                <div class="status-dot"></div><span id="torText">TOR</span>
            </div>
            <div id="statusBadge" class="status-badge stopped">
                <div class="status-dot"></div><span id="statusText">STOPPED</span>
            </div>
            <button id="toggleBtn" class="btn btn-green" onclick="toggleMonitor()">START</button>
            <button class="btn btn-blue btn-check" onclick="checkNow()" title="Check every active site now" aria-label="Check now">⟳<span class="btn-lbl"> CHECK</span></button>
            <button class="btn btn-ghost btn-gear" onclick="openSettings()" title="Settings" aria-label="Settings">⚙</button>
        </div>
    </div>

    <div class="grid">
        <!-- Screenshot Gallery Card -->
        <div class="card grid-full">
            <div class="card-header">
                <span class="card-title">› Screenshot Gallery</span>
                <div style="display:flex;gap:8px;align-items:center;">
                    <input type="text" id="galleryFilter" class="form-input" placeholder="filter by nickname / status" style="width:240px;padding:5px 10px;font-size:11px;" oninput="renderGallery()">
                    <button class="btn btn-sm" style="color:var(--text-dim);border-color:var(--border);" onclick="loadConfig()">⟳</button>
                </div>
            </div>
            <div class="card-body">
                <div class="gallery" id="gallery">
                    <div class="empty-state"><div class="icon">◉</div>No screenshots yet, run a check first</div>
                </div>
                <div class="gallery-paused-wrap" id="galleryPausedWrap" style="display:none;">
                    <div class="gallery-paused-title">› PAUSED</div>
                    <div class="gallery-paused" id="galleryPaused"></div>
                </div>
            </div>
        </div>

        <!-- URLs Card -->
        <!-- Deadlines (1.7) -->
        <div class="card grid-full" id="deadlinesCard">
            <div class="card-header">
                <span class="card-title">› ⏰ Deadlines</span>
                <span class="card-title" id="dlCount" style="color:var(--yellow);"></span>
            </div>
            <div class="card-body" style="padding:6px 18px;">
                <ul class="url-list" id="dlList"></ul>
            </div>
        </div>

        <div class="card grid-full">
            <div class="card-header">
                <span class="card-title">› Monitored Sites <span style="color:var(--text-dim);font-size:10px;letter-spacing:1px;text-transform:none;">drag ⋮⋮ to reorder</span></span>
                <span class="card-title" id="urlCount" style="color:var(--green);">0 sites</span>
            </div>
            <div class="card-body">
                <div class="form-row" style="margin-bottom:16px;">
                    <div class="form-group" style="flex:2;">
                        <input type="text" id="newUrl" class="form-input" placeholder="http://example.onion/page">
                    </div>
                    <div class="form-group" style="flex:1;">
                        <input type="text" id="newNick" class="form-input" placeholder="nickname (optional)">
                    </div>
                    <button class="btn btn-green btn-sm" onclick="addUrl()">+ ADD</button>
                </div>
                <ul class="url-list" id="urlList">
                    <li class="empty-state"><div class="icon">◎</div>No sites added yet</li>
                </ul>
            </div>
        </div>

        <!-- Log Card -->
        <div class="card grid-full">
            <div class="card-header">
                <span class="card-title">› Live Log</span>
                <button class="btn btn-sm" style="color:var(--text-dim);border-color:var(--border);" onclick="clearLog()">CLEAR</button>
            </div>
            <div class="card-body" style="padding:0;">
                <div class="log-container" id="logContainer">
                    <div class="empty-state"><div class="icon">▸</div>Waiting for events…</div>
                </div>
            </div>
        </div>
    </div>
</div>

<!-- Settings popup (1.6.1) -->
<div class="modal-overlay" id="settingsModal" onclick="if(event.target===this)closeSettings()">
    <div class="modal settings-modal" role="dialog" aria-label="Settings">
        <div class="modal-header">
            <span class="modal-title">⚙ SETTINGS <span id="savedPill" class="saved-pill" aria-live="polite"></span></span>
            <button class="modal-close" onclick="closeSettings()" aria-label="Close settings">✕</button>
        </div>
        <div class="set-tabs" id="setTabs">
            <button class="set-tab" data-pane="general" onclick="showPane('general')">General</button>
            <button class="set-tab" data-pane="telegram" onclick="showPane('telegram')"><span class="set-dot" data-flag="telegram_enabled"></span>Telegram</button>
            <button class="set-tab" data-pane="keywords" onclick="showPane('keywords')"><span class="set-dot" data-flag="keyword_alerts_enabled"></span>Keywords</button>
            <button class="set-tab" data-pane="ha" onclick="showPane('ha')"><span class="set-dot" data-flag="ha_webhook_enabled"></span>Home Assistant</button>
            <button class="set-tab" data-pane="discord" onclick="showPane('discord')"><span class="set-dot" data-flag="discord_enabled"></span>Discord</button>
            <button class="set-tab" data-pane="bot" onclick="showPane('bot')"><span class="set-dot" data-flag="discord_bot_enabled"></span>Discord Bot</button>
            <button class="set-tab" data-pane="rlive" onclick="showPane('rlive')"><span class="set-dot" data-flag="rlive_enabled"></span>ransomware.live feed</button>
        </div>
        <div class="modal-body set-body">
            <div class="set-pane" data-pane="general">
        <!-- Frequency Card -->
        <div class="card">
            <div class="card-header"><span class="card-title">› Check Frequency</span></div>
            <div class="card-body">
                <div class="form-group">
                    <label class="form-label">Interval</label>
                    <select id="interval" class="form-select" onchange="updateInterval()">
                        <option value="300">Every 5 minutes</option>
                        <option value="600">Every 10 minutes</option>
                        <option value="900">Every 15 minutes</option>
                        <option value="1800" selected>Every 30 minutes</option>
                        <option value="3600">Every 1 hour</option>
                        <option value="7200">Every 2 hours</option>
                    </select>
                </div>
                <div class="form-group">
                    <label class="form-label">Compare Mode</label>
                    <select id="textOnly" class="form-select" onchange="updateTextOnly()">
                        <option value="true">Text content only</option>
                        <option value="false">Full HTML source</option>
                    </select>
                </div>
                <button class="btn btn-blue btn-sm" onclick="checkNow()" style="width:100%;">⟳ CHECK NOW</button>
            </div>
        </div>
            </div>
            <div class="set-pane" data-pane="telegram">
        <!-- Telegram Card -->
        <div class="card">
            <div class="card-header">
                <span class="card-title">› Telegram Alerts</span>
                <label style="display:flex;align-items:center;gap:8px;cursor:pointer;">
                    <input type="checkbox" id="tgEnabled" onchange="updateTelegram()">
                    <span class="card-title" style="color:var(--green);">Enabled</span>
                </label>
            </div>
            <div class="card-body">
                <div class="form-group">
                    <label class="form-label">Bot Token</label>
                    <input type="password" id="tgToken" class="form-input" placeholder="123456:ABC-DEF..." onchange="updateTelegram()">
                </div>
                <div class="form-group">
                    <label class="form-label">Chat ID</label>
                    <input type="text" id="tgChatId" class="form-input" placeholder="1234567890" onchange="updateTelegram()">
                </div>
                <button class="btn btn-yellow btn-sm" onclick="testTelegram()" style="width:100%;">⚡ SEND TEST MESSAGE</button>
            </div>
        </div>
            </div>
            <div class="set-pane" data-pane="keywords">
        <!-- Keyword Watch Card -->
        <div class="card">
            <div class="card-header">
                <span class="card-title" style="cursor:help;" title="Keyword matches are always priority alerts: sent to the keyword channel and to Home Assistant, once per keyword per site.">› 🚨 Keyword Watch <span style="display:inline-flex;align-items:center;justify-content:center;width:14px;height:14px;border:1px solid var(--text-dim);border-radius:50%;font-size:9px;letter-spacing:0;margin-left:6px;">i</span></span>
                <label style="display:flex;align-items:center;gap:8px;cursor:pointer;">
                    <input type="checkbox" id="kwEnabled" onchange="updateKeywordCfg()">
                    <span class="card-title" style="color:var(--red);">Enabled</span>
                </label>
            </div>
            <div class="card-body">
                <div class="form-group">
                    <label class="form-label">Keyword Chat ID (don't mute this one)</label>
                    <input type="text" id="kwChatId" class="form-input" placeholder="-1001234567890" onchange="updateKeywordCfg()">
                </div>
                <div class="form-row" style="margin-bottom:16px;">
                    <div class="form-group">
                        <input type="text" id="newKeyword" class="form-input" placeholder="company name or domain (case-insensitive)">
                    </div>
                    <button class="btn btn-red btn-sm" onclick="addKeyword()">+ ADD</button>
                </div>
                <ul class="url-list" id="kwList">
                    <li class="empty-state"><div class="icon">🔍</div>No keywords watched</li>
                </ul>
                <div id="prioSummary" style="font-size:11px;color:var(--text-dim);letter-spacing:1px;margin-top:14px;padding:10px 12px;background:var(--bg);border:1px solid var(--border);border-radius:4px;"></div>
                <button class="btn btn-yellow btn-sm" onclick="testKeywordChat()" style="width:100%;margin-top:14px;">⚡ TEST KEYWORD CHANNEL</button>
            </div>
        </div>
            </div>
            <div class="set-pane" data-pane="ha">
        <!-- Wake-Me-Up Card (1.5.1: own card in the 2x2 grid) -->
        <div class="card">
            <div class="card-header">
                <span class="card-title">› 💡 Wake-Me-Up (Home Assistant)</span>
                <label style="display:flex;align-items:center;gap:8px;cursor:pointer;">
                    <input type="checkbox" id="haEnabled" onchange="updateKeywordCfg()">
                    <span class="card-title" style="color:var(--purple);">Enabled</span>
                </label>
            </div>
            <div class="card-body">
                <div class="form-group">
                    <label class="form-label">HA Webhook URL</label>
                    <input type="text" id="haWebhookUrl" class="form-input" placeholder="http://homeassistant.local:8123/api/webhook/webmon_keyword" onchange="updateKeywordCfg()">
                </div>
                <div class="card-note">Fires on a keyword match or a PRIORITY site change: lights, siren, whatever your automation does.</div>
                <button class="btn btn-sm" style="width:100%;color:var(--purple);border-color:var(--purple);background:#aa66ff22;" onclick="testHaWebhook()">💡 TEST HA WEBHOOK</button>
            </div>
        </div>
            </div>
            <div class="set-pane" data-pane="discord">
        <!-- Discord webhooks -->
        <div class="card discord-card" id="discordCard">
            <div class="card-header">
                <span class="card-title" style="color:#aab2ff;">› Discord Alerts</span>
                <label style="display:flex;align-items:center;gap:8px;cursor:pointer;">
                    <input type="checkbox" data-cfg="discord_enabled">
                    <span class="card-title" style="color:var(--green);">Enabled</span>
                </label>
            </div>
            <div class="card-body">
                <div class="callout"><b>Easiest:</b> with the bot on, click <b>✨ Set up Discord for me</b> below and it creates the channels and fills in every box. Doing it by hand: only the <b>Leak alerts webhook</b> is required; leave any other box empty and those alerts go to the leak alerts channel. Get a URL in Discord: <code>channel ⚙ Edit Channel › Integrations › Webhooks › New Webhook › Copy Webhook URL</code>. Full walkthrough in <code>DISCORD_SETUP.md</code> in the install folder.</div>

                <div class="btn-wrap" style="margin-bottom:16px;">
                    <button class="btn btn-green btn-sm" onclick="if(confirm('The bot will create (or reuse) #leak-alerts, #keyword-hits, #system, #status-board, #daily-digest and #deadlines in a webmon category, and fill in every webhook box below. Continue?'))dcAction('/api/discord/autosetup', 'Discord set up').then(loadConfig)">✨ Set up Discord for me</button>
                </div>
                <div class="sub">Webhooks</div>
                <div class="two-col">
                    <div class="form-group">
                        <label class="form-label">Leak alerts webhook (required)</label>
                        <input type="password" class="form-input hook" data-cfg="discord_webhook_url" placeholder="https://discord.com/api/webhooks/…">
                        <div class="form-hint">Victim cards from the sites you monitor, e.g. #leak-alerts. Also used for any box below that's left empty.</div>
                        <label class="toggle" style="margin-top:8px;padding:8px 10px;">
                            <input type="checkbox" data-cfg="discord_forum_threads">
                            <div><div class="toggle-title">Forum mode: one thread per site</div>
                            <div class="toggle-hint">Only tick this if the leak alerts channel is a Forum channel. Each threat actor gets its own running timeline.</div></div>
                        </label>
                    </div>
                    <div class="form-group">
                        <label class="form-label">Loud alerts webhook (keyword, priority, seizure)</label>
                        <input type="password" class="form-input hook" data-cfg="discord_keyword_webhook_url" placeholder="optional, e.g. #keyword-hits (keep it unmuted)">
                        <label class="form-label" style="margin-top:12px;">Role to ping on loud alerts</label>
                        <input type="text" class="form-input" data-cfg="discord_keyword_mention" placeholder="role ID, or everyone / here">
                        <div class="form-hint">Role ID: Server Settings › Roles › right-click role › Copy Role ID (needs Developer Mode on).</div>
                    </div>
                    <div class="form-group">
                        <label class="form-label">Health webhook (site down, Tor, start/stop)</label>
                        <input type="password" class="form-input hook" data-cfg="discord_ops_webhook_url" placeholder="optional, e.g. #system">
                    </div>
                    <div class="form-group">
                        <label class="form-label">Deadline reminders webhook</label>
                        <input type="password" class="form-input hook" data-cfg="discord_deadline_webhook_url" placeholder="optional: otherwise the bot makes #deadlines">
                        <label class="toggle" style="margin-top:8px;padding:8px 10px;">
                            <input type="checkbox" data-cfg="discord_deadline_channel">
                            <div><div class="toggle-title">Bot makes #deadlines</div>
                            <div class="toggle-hint">Reminders plus a pinned countdown board, edited as deadlines change. Pinning needs Manage Messages.</div></div>
                        </label>
                    </div>
                    <div class="form-group">
                        <label class="form-label">Status board webhook</label>
                        <input type="password" class="form-input hook" data-cfg="discord_status_webhook_url" placeholder="optional, e.g. #status-board (empty: health channel)">
                    </div>
                    <div class="form-group">
                        <label class="form-label">Daily digest webhook</label>
                        <input type="password" class="form-input hook" data-cfg="discord_digest_webhook_url" placeholder="optional, e.g. #daily-digest (empty: leak alerts channel)">
                    </div>
                    <div class="form-group">
                        <label class="form-label">Display name</label>
                        <input type="text" class="form-input" data-cfg="discord_username" placeholder="DKrypt webmon">
                    </div>
                    <div class="form-group">
                        <label class="form-label">Avatar image URL</label>
                        <input type="text" class="form-input" data-cfg="discord_avatar_url" placeholder="optional, https://…/logo.png">
                    </div>
                </div>

                <div class="sub">Channel per group (needs the bot)</div>
                <label class="toggle" style="margin-bottom:12px;">
                    <input type="checkbox" data-cfg="discord_group_channels">
                    <div><div class="toggle-title">📂 Also post each alert to a channel for its group</div>
                    <div class="toggle-hint">The bot makes a channel per group in a "Leak sites" category, with its own webhook so alerts still arrive if the bot is offline. Your main / forum channel keeps getting every alert too, so you can compare. Removed groups move to "Archive". Needs Manage Channels + Manage Webhooks: click Invite bot again under ⚙ › Discord Bot.</div></div>
                </label>
                <div class="toggles" style="margin-bottom:12px;">
                    <label class="toggle"><input type="checkbox" data-cfg="discord_channel_icons">
                        <div><div class="toggle-title">🟢 / ⏸ Status icons on names</div><div class="toggle-hint">Group channels and forum threads start with 🟢 while monitored and ⏸ while paused. Thread titles need Manage Threads.</div></div></label>
                    <label class="toggle"><input type="checkbox" data-cfg="discord_channel_down_icon">
                        <div><div class="toggle-title">🔴 while a site is down</div><div class="toggle-hint">After the "site down" alert. Discord allows ~2 renames per channel every 10 min, so a flapping site can lag.</div></div></label>
                </div>
                <div class="form-hint" style="margin:0 0 8px;">Channel names. Sites with the same name share a channel (e.g. a group's blog and its disclosures page).</div>
                <ul class="url-list" id="groupList" style="margin-bottom:10px;"></ul>
                <button class="btn btn-discord btn-sm" onclick="dcAction('/api/discord/channels/sync', 'Channels synced')">📂 Create / sync channels now</button>

                <div class="sub">What gets sent</div>
                <div class="toggles">
                    <label class="toggle"><input type="checkbox" data-cfg="ignore_paged_out">
                        <div><div class="toggle-title">📄 Ignore entries pushed to page 2</div><div class="toggle-hint">When new victims push the oldest off the front page, those aren't reported as removed. A victim that disappears from the middle of the list still is.</div></div></label>
                    <label class="toggle"><input type="checkbox" data-cfg="seizure_detection">
                        <div><div class="toggle-title">🚔 Seizure / takedown detection</div><div class="toggle-hint">Loud alert on Discord, Telegram and Home Assistant when a site starts showing law-enforcement seizure wording.</div></div></label>
                    <label class="toggle"><input type="checkbox" data-cfg="discord_screenshots">
                        <div><div class="toggle-title">📸 Screenshot preview</div><div class="toggle-hint">Top of the page shown inside the alert (cropping needs Pillow).</div></div></label>
                    <label class="toggle"><input type="checkbox" data-cfg="discord_attach_full_screenshot">
                        <div><div class="toggle-title">🖼️ Attach full-page capture</div><div class="toggle-hint">Added when it fits under Discord's 10 MB upload cap.</div></div></label>
                    <label class="toggle"><input type="checkbox" data-cfg="discord_smart_alerts">
                        <div><div class="toggle-title">🧠 Smart victim cards</div><div class="toggle-hint">One card per victim with name, website, size, country and deadline pulled out, labelled new / data published / deadline moved / updated / removed, and a screenshot cropped to that victim.</div></div></label>
                    <label class="toggle"><input type="checkbox" data-cfg="discord_victim_cards">
                        <div><div class="toggle-title">🃏 One card per new entry</div><div class="toggle-hint">Each new victim gets its own card. Cards that hit a keyword turn red.</div></div></label>
                    <label class="toggle"><input type="checkbox" data-cfg="discord_alert_removals">
                        <div><div class="toggle-title">🗑️ Alert on removals</div><div class="toggle-hint">Amber alert when entries only disappear (paid, negotiating, pulled).</div></div></label>
                    <label class="toggle"><input type="checkbox" data-cfg="discord_health_alerts">
                        <div><div class="toggle-title">🔴 Site down / 🟢 back</div><div class="toggle-hint">After <input type="number" min="1" max="50" data-cfg="discord_health_threshold" data-type="number" onclick="event.stopPropagation()"> failed checks in a row, plus a recovery alert with downtime.</div></div></label>
                    <label class="toggle"><input type="checkbox" data-cfg="discord_tor_alerts">
                        <div><div class="toggle-title">🧅 Tor down / back</div><div class="toggle-hint">Checked at the start of every cycle.</div></div></label>
                    <label class="toggle"><input type="checkbox" data-cfg="discord_monitor_state_alerts">
                        <div><div class="toggle-title">▶️ Monitor started / stopped</div><div class="toggle-hint">Know when someone (or a crash) stops coverage.</div></div></label>
                    <label class="toggle"><input type="checkbox" data-cfg="discord_partial_load_notices">
                        <div><div class="toggle-title">🌫️ Partial-load notices</div><div class="toggle-hint">Quiet note each time a half-loaded page is skipped. Can be noisy.</div></div></label>
                    <label class="toggle"><input type="checkbox" data-cfg="discord_status_board">
                        <div><div class="toggle-title">📊 Live status board</div><div class="toggle-hint">One message edited after every check. Pin it in Discord.</div></div></label>
                    <label class="toggle"><input type="checkbox" data-cfg="discord_digest_enabled">
                        <div><div class="toggle-title">🗞️ Daily digest</div><div class="toggle-hint">Sent at <input type="number" min="0" max="23" data-cfg="discord_digest_hour" data-type="number" onclick="event.stopPropagation()">:00 (server time): new victims per actor, 7-day trend, keyword hits.</div></div></label>
                </div>

                <div class="sub">Seizure phrases (one per line)</div>
                <textarea class="form-textarea" data-cfg="seizure_phrases" data-type="lines" placeholder="this hidden site has been seized"></textarea>
                <div class="form-hint">Case-insensitive. Checked before the "page didn't load fully" guard, because seizure banners are tiny pages.</div>

                <div class="sub">Try it</div>
                <div class="btn-wrap">
                    <button class="btn btn-discord btn-sm" onclick="dcTest('main')">✅ Test leak alerts</button>
                    <button class="btn btn-discord btn-sm" onclick="dcTest('keyword')">✅ Test loud alerts + ping</button>
                    <button class="btn btn-discord btn-sm" onclick="dcTest('ops')">✅ Test health</button>
                    <button class="btn btn-discord btn-sm" onclick="dcAction('/api/discord/sample', 'Sample alert sent')">🧪 Send sample alert</button>
                    <button class="btn btn-discord btn-sm" onclick="dcAction('/api/discord/statusboard', 'Status board updated')">📊 Post / refresh status board</button>
                    <button class="btn btn-discord btn-sm" onclick="dcAction('/api/discord/digest', 'Digest sent')">🗞️ Send digest now</button>
                    <button class="btn btn-ghost btn-sm" onclick="if(confirm('Forget saved forum threads and the status board message? Use this after moving webhooks to new channels.'))dcAction('/api/discord/reset', 'Reset')">↺ Reset threads</button>
                </div>
            </div>
        </div>
            </div>
            <div class="set-pane" data-pane="bot">
        <!-- Discord bot -->
        <div class="card discord-card">
            <div class="card-header">
                <span class="card-title" style="color:#aab2ff;">› Discord Bot (slash commands) <span id="botPill" class="url-status stopped" style="margin-left:10px;">stopped</span></span>
                <label style="display:flex;align-items:center;gap:8px;cursor:pointer;">
                    <input type="checkbox" data-cfg="discord_bot_enabled">
                    <span class="card-title" style="color:var(--green);">Enabled</span>
                </label>
            </div>
            <div class="card-body">
                <label class="toggle" style="margin-bottom:14px;">
                    <input type="checkbox" data-cfg="discord_bot_alerts">
                    <div><div class="toggle-title">🔘 Bot posts alerts, with buttons</div>
                    <div class="toggle-hint">While the bot is online it sends change and keyword alerts itself, with ⏰ Track deadline, ✅ Reviewed and ⏸ Pause site buttons. Webhooks take over if it's offline. After updating, click Invite bot again so it can post in forum threads.</div></div>
                </label>
                <div class="callout">Optional. Lets you run <code>/status</code> <code>/check</code> <code>/pause</code> <code>/resume</code> <code>/priority</code> <code>/track</code> <code>/deadlines</code> <code>/search</code> <code>/group</code> <code>/rlwatch</code> <code>/screenshot</code> <code>/changes</code> <code>/digest</code> <code>/monitor</code> <code>/keyword</code> from Discord. Needs <code>pip install discord.py</code>. <span id="botDetail"></span></div>
                <div class="two-col">
                    <div class="form-group">
                        <label class="form-label">Bot token</label>
                        <input type="password" class="form-input" data-cfg="discord_bot_token" placeholder="from Developer Portal › Bot › Reset Token">
                    </div>
                    <div class="form-group">
                        <label class="form-label">Server ID</label>
                        <input type="text" class="form-input" data-cfg="discord_bot_guild_id" placeholder="right-click server icon › Copy Server ID">
                        <div class="form-hint">Commands appear instantly here and only work in this server.</div>
                    </div>
                    <div class="form-group">
                        <label class="form-label">Allowed role ID (optional)</label>
                        <input type="text" class="form-input" data-cfg="discord_bot_role_id" placeholder="only members with this role can use commands">
                    </div>
                    <div class="form-group" style="display:flex;align-items:flex-end;gap:8px;">
                        <a id="botInvite" class="btn btn-discord btn-sm disabled" target="_blank" rel="noopener">➕ Invite bot to server</a>
                        <button class="btn btn-green btn-sm" onclick="dcAction('/api/discord/bot/restart', 'Bot restarting').then(()=>setTimeout(loadBot,3000))">⟳ (Re)start bot</button>
                    </div>
                </div>
            </div>
        </div>
            </div>
            <div class="set-pane" data-pane="rlive">
        <div class="card discord-card">
            <div class="card-header">
                <span class="card-title" style="color:#aab2ff;">› 🌐 ransomware.live · Discord feed</span>
                <label style="display:flex;align-items:center;gap:8px;cursor:pointer;">
                    <input type="checkbox" data-cfg="rlive_enabled">
                    <span class="card-title" style="color:var(--green);">Enabled</span>
                </label>
            </div>
            <div class="card-body">
                <div class="callout"><b style="color:#c4caff;">Feed for Discord only.</b> Nothing from ransomware.live is added to webmon's sites, history or dashboard, and webmon's own checks stay the primary source (they're faster). It powers <code>/search</code>, <code>/group</code>, extra lines on Discord alert cards, and keyword hits in Discord across every group. Its alerts never go to Telegram or Home Assistant.<br>Free PRO API key from <code>my.ransomware.live</code>. Their terms ask that commercial use is cleared with them first.</div>
                <div class="form-group">
                    <label class="form-label">API key</label>
                    <input type="password" class="form-input" data-cfg="rlive_api_key" placeholder="xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx">
                </div>
                <div class="toggles" style="margin-bottom:14px;">
                    <label class="toggle"><input type="checkbox" data-cfg="rlive_enrich">
                        <div><div class="toggle-title">🌐 Victim lookups on alerts</div><div class="toggle-hint">New-entry cards in Discord show what ransomware.live knows: other groups claiming the same victim, sector and country. Needs a domain in the entry.</div></div></label>
                    <label class="toggle"><input type="checkbox" data-cfg="rlive_keyword_watch">
                        <div><div class="toggle-title">🚨 Keyword watch across all groups</div><div class="toggle-hint">On every check (interval below), your Keyword Watch list is checked against ransomware.live's newest claims, so you hear about a client even on a site you don't monitor. Posts to the Discord keyword channel only.</div></div></label>
                </div>
                <div class="form-group">
                    <label class="form-label">Check ransomware.live every</label>
                    <select class="form-select" data-cfg="rlive_poll_minutes" data-type="number" onchange="rlEstimate()">
                        <option value="1">1 minute</option><option value="2">2 minutes</option>
                        <option value="5">5 minutes</option><option value="10">10 minutes</option>
                        <option value="15">15 minutes</option><option value="30">30 minutes</option>
                    </select>
                    <div class="form-hint" id="rlEstimate"></div>
                </div>

                <div class="sub">Country channels</div>
                <label class="toggle" style="margin-bottom:12px;">
                    <input type="checkbox" data-cfg="rlive_country_feed" onchange="rlEstimate()">
                    <div><div class="toggle-title">🌏 Post new victims in these countries to their own channel</div>
                    <div class="toggle-hint">e.g. #australia, made by the bot in a "ransomware.live" category as soon as you switch it on. New claims post from then (no backlog); removed countries move to Archive. Each post says if webmon already saw it, and has a ⏰ Track button.</div></div>
                </label>
                <div class="two-col">
                    <div class="form-group">
                        <label class="form-label">Countries (2-letter codes)</label>
                        <input type="text" class="form-input" data-cfg="rlive_countries" placeholder="AU, NZ" onchange="rlEstimate()">
                    </div>
                    <div class="form-group">
                        <label class="form-label">Fallback webhook (only without the bot)</label>
                        <input type="password" class="form-input hook" data-cfg="discord_country_webhook_url" placeholder="optional">
                    </div>
                </div>

                <div class="sub">All claims</div>
                <label class="toggle" style="margin-bottom:12px;">
                    <input type="checkbox" data-cfg="rlive_global_feed" onchange="rlEstimate()">
                    <div><div class="toggle-title">🌐 Post every new claim to #all-claims</div>
                    <div class="toggle-hint">A catch-all: every new victim ransomware.live lists, every group and country, 10 to a message. No extra API calls. 🚨 marks keyword matches, amber marks your country channels, 👁️ means webmon already saw it. Can be busy: mute the channel if you only want to scroll it.</div></div>
                </label>

                <div class="sub">ransomware.live watch list</div>
                <div class="form-hint" style="margin:0 0 10px;">Names checked only against ransomware.live, separate from Keyword Watch. Hits go to #rl-watch. Also managed in Discord with <code>/rlwatch add</code>.</div>
                <div class="form-row" style="margin-bottom:10px;">
                    <div class="form-group"><input type="text" id="newRlKw" class="form-input" placeholder="company name or domain"></div>
                    <button class="btn btn-discord btn-sm" onclick="addRlKw()">+ ADD</button>
                </div>
                <ul class="url-list" id="rlKwList" style="margin-bottom:14px;"></ul>

                <div class="btn-wrap">
                    <button class="btn btn-discord btn-sm" onclick="dcAction('/api/rlive/test', 'Key works')">✅ Test key</button>
                </div>
                <div class="form-hint" style="margin-top:12px;">In Discord: <code>/search acme</code> looks through your sites' history and ransomware.live. <code>/group akira</code> shows a group's profile, leak sites and latest victims.</div>
            </div>
        </div>
            </div>
        </div>
    </div>
</div>

<!-- Detail Modal -->
<div class="modal-overlay" id="modal" onclick="if(event.target===this)closeModal()">
    <div class="modal">
        <div class="modal-header">
            <span class="modal-title" id="modalTitle">Site</span>
            <button class="modal-close" onclick="closeModal()">✕</button>
        </div>
        <div class="modal-body" id="modalBody"></div>
    </div>
</div>

<script>
let logInterval;
let CFG = { urls: [], nicknames: {}, paused_urls: [] };
let STATE = {};
let SHOTS = {};

let _savedTimer = null;
function flashSaved(state) {
    const el = document.getElementById('savedPill');
    if (!el) return;
    el.className = 'saved-pill show ' + state;
    el.textContent = state === 'ok' ? '✓ SAVED' : state === 'bad' ? '✕ NOT SAVED' : 'SAVING…';
    clearTimeout(_savedTimer);
    if (state !== 'busy') _savedTimer = setTimeout(() => el.classList.remove('show'), state === 'ok' ? 2200 : 6000);
}

async function api(path, method='GET', body=null) {
    const opts = { method, headers: { 'Content-Type': 'application/json' } };
    if (body) opts.body = JSON.stringify(body);
    const isSave = method === 'POST' && ['/api/config', '/api/site_group'].includes(path);
    if (isSave) flashSaved('busy');
    try {
        const r = await fetch(path, opts);
        const data = await r.json();
        if (isSave) flashSaved(r.ok && data.ok !== false ? 'ok' : 'bad');
        return data;
    } catch (e) {
        if (isSave) flashSaved('bad');
        throw e;
    }
}

function toast(msg, type='success') {
    const el = document.createElement('div');
    el.className = `toast ${type}`;
    el.textContent = msg;
    document.body.appendChild(el);
    setTimeout(() => el.remove(), 3500);
}

function escHtml(s) {
    return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
}

function nick(url) { return CFG.nicknames[url] || ''; }
function isPaused(url) { return (CFG.paused_urls || []).includes(url); }
function siteCfg(url) { return (CFG.sites || {})[url] || {}; }
function isPriority(url) { return !!siteCfg(url).priority; }
function isApi(url) { return !!(siteCfg(url).api_url || ''); }
function priorityUrls() { return (CFG.urls || []).filter(isPriority); }

// ─── Config ───
async function loadConfig() {
    const data = await api('/api/config');
    CFG = data.config; STATE = data.state || {}; SHOTS = data.screenshots || {};
    document.getElementById('verText').textContent = 'v' + (data.version || '1.38');

    renderUrls();
    renderGallery();
    renderKeywords();
    renderPrioritySummary();
    populateSettings();
    updateTabDots();
    if (!document.activeElement || !document.activeElement.dataset || document.activeElement.dataset.gi === undefined) renderGroupList();
    renderRlKw();
    rlEstimate();

    document.getElementById('interval').value = CFG.interval_seconds || 1800;
    document.getElementById('textOnly').value = String(CFG.text_only !== false);
    document.getElementById('tgEnabled').checked = CFG.telegram_enabled || false;
    document.getElementById('tgToken').value = CFG.telegram_bot_token || '';
    document.getElementById('tgChatId').value = CFG.telegram_chat_id || '';
    document.getElementById('kwEnabled').checked = CFG.keyword_alerts_enabled || false;
    document.getElementById('kwChatId').value = CFG.keyword_chat_id || '';
    document.getElementById('haEnabled').checked = CFG.ha_webhook_enabled || false;
    document.getElementById('haWebhookUrl').value = CFG.ha_webhook_url || '';

    updateStatus(data.running);
}

let DRAGGING = false;
const UPTIME_CHECKS = 20;
// 1.5.3: site button icons (stroke = currentColor, so hover colours follow)
const ICONS = {
    pen: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 20l4-1 11-11-3-3L5 16z"/></svg>',
    bell: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 16V11a6 6 0 0 1 12 0v5l2 2H4z"/><path d="M10 21h4"/></svg>',
    pause: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M9 5v14M15 5v14"/></svg>',
    play: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M7 5l12 7-12 7z"/></svg>',
    trash: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13"/></svg>',
};

// 1.5: last 20 checks as green/red blocks, oldest left, grey = no data yet.
function uptimeHtml(s) {
    const checks = (s.checks || []).slice(-UPTIME_CHECKS);
    const pad = UPTIME_CHECKS - checks.length;
    let bars = '<span></span>'.repeat(pad);
    bars += checks.map(c => `<span class="${c.up ? 'up' : 'down'}" title="${new Date(c.ts).toLocaleString()}: ${c.up ? 'up' : 'down'}"></span>`).join('');
    const ups = checks.filter(c => c.up).length;
    const pct = checks.length ? ups / checks.length : 1;
    const col = !checks.length ? 'var(--text-dim)' : pct >= 0.95 ? 'var(--green)' : pct >= 0.8 ? 'var(--yellow)' : 'var(--red)';
    const count = checks.length ? `<b style="color:${col}">${ups}/${checks.length}</b> UP` : 'NO CHECKS YET';
    return `<div class="uptime" title="Last ${UPTIME_CHECKS} checks, oldest on the left"><div class="uptime-bars">${bars}</div><div class="uptime-count">${count}</div></div>`;
}

function renderUrls() {
    if (DRAGGING) return;   // don't rebuild the list under the user's mouse
    const urls = CFG.urls || [];
    const list = document.getElementById('urlList');
    document.getElementById('urlCount').textContent = `${urls.length} site${urls.length !== 1 ? 's' : ''}`;

    if (urls.length === 0) {
        list.innerHTML = '<li class="empty-state"><div class="icon">◎</div>No sites added yet</li>';
        return;
    }

    list.innerHTML = urls.map((url, i) => {
        const s = STATE[url] || {};
        const paused = isPaused(url);
        const prio = isPriority(url);
        const status = paused ? 'paused' : (s.status || 'pending');
        const lastChecked = s.last_checked ? new Date(s.last_checked).toLocaleString() : 'never';
        const lastChanged = s.last_changed ? new Date(s.last_changed).toLocaleString() : '—';
        const nm = nick(url);
        const nickHtml = nm
            ? `<div class="url-nick">${escHtml(nm)}</div>`
            : `<div class="url-nick unnamed">unnamed</div>`;
        return `
            <li class="url-item ${paused ? 'paused' : ''}" data-idx="${i}">
                <span class="drag-handle" title="Drag to reorder" onmousedown="armDrag(this)" ontouchstart="armDrag(this)">⋮⋮</span>
                <div class="url-info" style="flex:1;">
                    ${nickHtml}
                    <div class="url-text">${escHtml(url)}</div>
                    <div class="url-meta">
                        ${(status === 'ok' || status === 'error') ? '' : `<span class="url-status ${status}">${status}</span>`}
                        ${prio ? '<span class="url-status priority" title="Every change escalates to the keyword channel + HA webhook">\ud83d\udea8 priority</span>' : ''}
                        ${isApi(url) ? '<span class="url-status api" title="Diffed from the site JSON API, not a rendered page">api</span>' : ''}
                        CHECKED: ${lastChecked} &nbsp;|&nbsp; CHANGED: ${lastChanged}
                    </div>
                </div>
                ${uptimeHtml(s)}
                <div class="url-actions">
                    <button class="btn btn-sm btn-nick" onclick="editNick(${i})" title="Set nickname" aria-label="Set nickname">${ICONS.pen}</button>
                    <button class="btn btn-sm btn-prio ${prio ? 'btn-red' : ''}" onclick="togglePriority(${i})" title="${prio ? 'Priority ON: every change escalates. Click to turn off' : 'Priority off. Click to escalate every change on this site'}" aria-label="${prio ? 'Turn priority off' : 'Turn priority on'}" aria-pressed="${prio}">${ICONS.bell}</button>
                    <button class="btn btn-sm btn-pause ${paused ? 'btn-green' : 'btn-yellow'}" onclick="togglePause(${i})" title="${paused ? 'Resume' : 'Pause'}" aria-label="${paused ? 'Resume' : 'Pause'}">${paused ? ICONS.play : ICONS.pause}</button>
                    <button class="btn btn-red btn-sm btn-del" onclick="removeUrl(${i})" title="Remove site" aria-label="Remove site">${ICONS.trash}</button>
                </div>
            </li>`;
    }).join('');
}

// ─── Drag to reorder (1.2) ───
// Only the ⋮⋮ handle starts a drag, so text in the row can still be selected.
function armDrag(handle) {
    const li = handle.closest('.url-item');
    li.draggable = true;
}
document.addEventListener('mouseup', () => {
    if (!DRAGGING) document.querySelectorAll('#urlList .url-item[draggable="true"]')
        .forEach(li => li.draggable = false);
});

(function setupDrag() {
    const list = document.getElementById('urlList');
    let from = null;
    const clear = () => list.querySelectorAll('.drop-before,.drop-after')
        .forEach(el => el.classList.remove('drop-before', 'drop-after'));

    list.addEventListener('dragstart', e => {
        const li = e.target.closest('.url-item');
        if (!li || !li.draggable) { e.preventDefault(); return; }
        from = +li.dataset.idx; DRAGGING = true;
        li.classList.add('dragging');
        e.dataTransfer.effectAllowed = 'move';
        e.dataTransfer.setData('text/plain', String(from));
    });
    list.addEventListener('dragover', e => {
        const li = e.target.closest('.url-item');
        if (from === null || !li) return;
        e.preventDefault();
        clear();
        const r = li.getBoundingClientRect();
        li.classList.add(e.clientY < r.top + r.height / 2 ? 'drop-before' : 'drop-after');
    });
    list.addEventListener('drop', async e => {
        e.preventDefault();
        const li = e.target.closest('.url-item');
        if (from === null || !li) return;
        const r = li.getBoundingClientRect();
        let to = +li.dataset.idx + (e.clientY < r.top + r.height / 2 ? 0 : 1);
        if (to > from) to -= 1;
        const urls = (CFG.urls || []).slice();
        if (to !== from) {
            const [moved] = urls.splice(from, 1);
            urls.splice(to, 0, moved);
            CFG.urls = urls;
            const data = await api('/api/urls/order', 'POST', { urls });
            if (!data.ok) toast(data.error || 'Could not save order', 'error');
        }
    });
    list.addEventListener('dragend', e => {
        const li = e.target.closest('.url-item');
        if (li) { li.classList.remove('dragging'); li.draggable = false; }
        clear(); from = null; DRAGGING = false;
        renderUrls(); renderGallery();
    });
})();

async function addUrl() {
    const input = document.getElementById('newUrl');
    const nickInput = document.getElementById('newNick');
    const url = input.value.trim();
    const nickname = nickInput.value.trim();
    if (!url) return;
    const data = await api('/api/urls', 'POST', { url, nickname });
    if (data.ok) { input.value = ''; nickInput.value = ''; toast('Site added'); loadConfig(); }
    else toast(data.error || 'Error', 'error');
}

async function removeUrl(index) {
    const url = (CFG.urls || [])[index];
    if (!confirm('Remove ' + (nick(url) || url) + '? Baseline and history will be lost.')) return;
    const data = await api('/api/urls', 'DELETE', { index });
    if (data.ok) { toast('Site removed'); loadConfig(); }
}

async function editNick(index) {
    const url = (CFG.urls || [])[index];
    const current = nick(url);
    const name = prompt('Nickname for:\n' + url, current);
    if (name === null) return;
    const data = await api('/api/nickname', 'POST', { url, nickname: name.trim() });
    if (data.ok) { toast('Nickname saved'); loadConfig(); }
}

async function togglePriority(index) {
    const url = (CFG.urls || [])[index];
    const data = await api('/api/priority', 'POST', { url });
    if (data.ok) { toast(data.priority ? 'Priority ON: every change escalates' : 'Priority off'); loadConfig(); }
    else toast(data.error || 'Error', 'error');
}

async function togglePause(index) {
    const url = (CFG.urls || [])[index];
    const data = await api('/api/pause', 'POST', { url });
    if (data.ok) { toast(data.paused ? 'Site paused' : 'Site resumed'); loadConfig(); }
}

async function updateInterval() {
    const val = parseInt(document.getElementById('interval').value);
    await api('/api/config', 'POST', { interval_seconds: val });
    toast(`Interval set to ${val / 60} min`);
}

async function updateTextOnly() {
    const val = document.getElementById('textOnly').value === 'true';
    await api('/api/config', 'POST', { text_only: val });
    toast('Compare mode updated');
}

async function updateTelegram() {
    await api('/api/config', 'POST', {
        telegram_enabled: document.getElementById('tgEnabled').checked,
        telegram_bot_token: document.getElementById('tgToken').value,
        telegram_chat_id: document.getElementById('tgChatId').value,
    });
}

// ─── Keyword Watch ───

function renderKeywords() {
    const list = document.getElementById('kwList');
    const kws = CFG.keywords || [];
    if (!kws.length) {
        list.innerHTML = '<li class="empty-state"><div class="icon">🔍</div>No keywords watched</li>';
        return;
    }
    list.innerHTML = kws.map((k, i) => {
        // Show which sites have already fired for this keyword.
        const firedOn = Object.entries(STATE || {})
            .filter(([u, s]) => (s.keywords_fired || [])
                .some(f => f.toLowerCase() === k.toLowerCase()))
            .map(([u]) => nick(u) || u);
        const badge = firedOn.length
            ? `<span class="url-status changed" title="Already alerted. It won't alert again on these sites until reset.">fired: ${escHtml(firedOn.join(', '))}</span>`
            : '<span class="url-status ok">watching</span>';
        const resetBtn = firedOn.length
            ? `<button class="btn btn-yellow btn-sm" onclick="resetKeyword(${i})" title="Clear the fired flag so this keyword can alert again">↺ RESET</button>`
            : '';
        return `
            <li class="url-item">
                <div class="url-info">
                    <div class="url-text" style="color:var(--red);">${escHtml(k)}</div>
                    <div class="url-meta">${badge}</div>
                </div>
                <div style="display:flex;gap:6px;">
                    ${resetBtn}
                    <button class="btn btn-red btn-sm" onclick="removeKeyword(${i})">✕</button>
                </div>
            </li>`;
    }).join('');
}

// Two independent things alert to the keyword channel: keyword hits (any site)
// and priority sites (every change). This line makes the second one visible
// here, so this card shows everything that can reach that chat.
function renderPrioritySummary() {
    const el = document.getElementById('prioSummary');
    if (!el) return;
    const prio = priorityUrls();
    if (!prio.length) {
        el.innerHTML = 'This channel also receives <span style="color:var(--red);">PRIORITY SITE</span> alerts. None set. Turn one on with the bell button on a site.';
        return;
    }
    const names = prio.map(u => escHtml(nick(u) || u)).join(', ');
    el.innerHTML = 'Also alerting to this channel, <span style="color:var(--red);">on every change</span>: <b style="color:var(--purple);">' + names + '</b>';
}

async function addKeyword() {
    const input = document.getElementById('newKeyword');
    const kw = input.value.trim();
    if (!kw) return;
    const kws = (CFG.keywords || []).slice();
    if (kws.some(k => k.toLowerCase() === kw.toLowerCase())) {
        toast('Keyword already watched', 'error');
        return;
    }
    kws.push(kw);
    await api('/api/config', 'POST', { keywords: kws });
    input.value = '';
    toast('Keyword added: ' + kw);
    loadConfig();
}

async function resetKeyword(index) {
    const kw = (CFG.keywords || [])[index];
    if (!kw) return;
    const data = await api('/api/keyword/reset', 'POST', { keyword: kw });
    if (data.ok) toast('Re-armed: ' + kw + '. It will alert again on the next match.');
    loadConfig();
}

async function removeKeyword(index) {
    const kws = (CFG.keywords || []).slice();
    const removed = kws.splice(index, 1);
    // 1.2: clear its fired history too, so re-adding it later starts fresh.
    if (removed[0]) await api('/api/keyword/reset', 'POST', { keyword: removed[0] });
    await api('/api/config', 'POST', { keywords: kws });
    toast('Keyword removed: ' + (removed[0] || ''));
    loadConfig();
}

async function updateKeywordCfg() {
    await api('/api/config', 'POST', {
        keyword_alerts_enabled: document.getElementById('kwEnabled').checked,
        keyword_chat_id: document.getElementById('kwChatId').value,
        ha_webhook_enabled: document.getElementById('haEnabled').checked,
        ha_webhook_url: document.getElementById('haWebhookUrl').value,
    });
    toast('Keyword settings saved');
}

async function testHaWebhook() {
    await updateKeywordCfg();
    const data = await api('/api/ha/test', 'POST');
    if (data.ok) toast('HA webhook fired, check your lights!');
    else toast(data.error || 'HA webhook failed', 'error');
}

async function testKeywordChat() {
    await updateKeywordCfg();
    const data = await api('/api/keyword/test', 'POST');
    if (data.ok) toast('Test sent to keyword channel!');
    else toast(data.error || 'Failed to send', 'error');
}

async function testTelegram() {
    await updateTelegram();
    const data = await api('/api/telegram/test', 'POST');
    if (data.ok) toast('Test message sent!'); else toast(data.error || 'Failed to send', 'error');
}

// ─── Discord (1.6) ───
const HOOK_RE = /^https:\/\/((ptb|canary)\.)?discord(app)?\.com\/api\/(v\d+\/)?webhooks\/\d+\/[\w-]+\/?$/;
// Any element with data-cfg="key" is saved on change (Discord card only).
function readField(el) {
    const t = el.dataset.type;
    if (el.type === 'checkbox') return el.checked;
    if (t === 'number') return parseInt(el.value || '0', 10);
    if (t === 'bool') return el.value === 'true';
    if (t === 'lines') return el.value.split('\n').map(s => s.trim()).filter(Boolean);
    return el.value.trim();
}

function writeField(el, v) {
    if (document.activeElement === el) return;   // don't clobber what you're typing
    if (el.type === 'checkbox') el.checked = !!v;
    else if (el.dataset.type === 'lines') el.value = (v || []).join('\n');
    else if (el.dataset.type === 'bool') el.value = String(v !== false);
    else el.value = (v === undefined || v === null) ? '' : v;
    if (el.classList.contains('hook')) markHook(el);
}

function markHook(el) {
    const v = el.value.trim();
    el.classList.toggle('bad', !!v && !HOOK_RE.test(v));
    el.classList.toggle('good', !!v && HOOK_RE.test(v));
}

async function saveField(el) {
    const key = el.dataset.cfg;
    const val = readField(el);
    if (el.classList.contains('hook') && val && !HOOK_RE.test(val)) {
        markHook(el);
        toast("That isn't a Discord webhook URL (https://discord.com/api/webhooks/…)", 'error');
        return;
    }
    await api('/api/config', 'POST', { [key]: val });
    CFG[key] = val;
    updateTabDots();
    if (key.startsWith('discord_bot')) setTimeout(loadBot, 2500);
}

function bindSettings() {
    document.querySelectorAll('[data-cfg]').forEach(el => {
        el.addEventListener('change', () => saveField(el));
        if (el.classList.contains('hook')) el.addEventListener('input', () => markHook(el));
    });
}

function populateSettings() {
    document.querySelectorAll('[data-cfg]').forEach(el => writeField(el, CFG[el.dataset.cfg]));
}

async function dcAction(path, okMsg, body) {
    toast('Sending…');
    const d = await api(path, 'POST', body || {});
    if (d.ok) toast(d.detail || okMsg); else toast(d.error || 'Failed', 'error');
    return d;
}
function dcTest(target) { return dcAction('/api/discord/test', 'Test sent', { target }); }

async function loadBot() {
    try {
        const d = await api('/api/discord/bot');
        const pill = document.getElementById('botPill');
        pill.className = 'url-status ' + (d.status || 'stopped');
        pill.textContent = d.status === 'missing' ? 'not installed' : (d.status || 'stopped');
        document.getElementById('botDetail').textContent = d.detail ? ' Status: ' + d.detail : '';
        const inv = document.getElementById('botInvite');
        if (d.invite_url) { inv.href = d.invite_url; inv.classList.remove('disabled'); }
        else { inv.removeAttribute('href'); inv.classList.add('disabled'); }
    } catch (e) {}
}

// ─── Monitor ───
function updateStatus(running) {
    const badge = document.getElementById('statusBadge');
    const text = document.getElementById('statusText');
    const btn = document.getElementById('toggleBtn');
    if (running) {
        badge.className = 'status-badge running'; text.textContent = 'MONITORING';
        btn.textContent = 'STOP'; btn.className = 'btn btn-red';
    } else {
        badge.className = 'status-badge stopped'; text.textContent = 'STOPPED';
        btn.textContent = 'START'; btn.className = 'btn btn-green';
    }
}

async function toggleMonitor() {
    const data = await api('/api/monitor/toggle', 'POST');
    updateStatus(data.running);
    toast(data.running ? 'Monitor started' : 'Monitor stopped');
}

async function checkNow() {
    await api('/api/monitor/check', 'POST');
    toast('Manual check triggered');
    setTimeout(() => { loadConfig(); }, 3000);
}

// ─── Gallery ───
function columnsFor(n) {
    if (n <= 1) return 1;
    if (n === 2) return 2;
    if (n <= 4) return 2;
    return 3; // 5..9 lands as 3 across (6 -> 3x2), more keeps 3 wide
}

function renderGallery() {
    const filter = (document.getElementById('galleryFilter').value || '').toLowerCase();
    let urls = CFG.urls || [];
    if (filter) {
        urls = urls.filter(u => {
            const status = isPaused(u) ? 'paused' : ((STATE[u] || {}).status || 'pending');
            const tags = (isPriority(u) ? 'priority ' : '') + (isApi(u) ? 'api ' : '');
            return u.toLowerCase().includes(filter) || nick(u).toLowerCase().includes(filter)
                || status.includes(filter) || tags.includes(filter);
        });
    }
    const gallery = document.getElementById('gallery');
    // 1.5.2: paused sites go in their own small, greyed row underneath.
    const pausedUrls = urls.filter(u => isPaused(u));
    urls = urls.filter(u => !isPaused(u));
    renderPausedGallery(pausedUrls);
    if (urls.length === 0) {
        gallery.style.gridTemplateColumns = '1fr';
        gallery.innerHTML = '<div class="empty-state"><div class="icon">◉</div>No screenshots yet, run a check first</div>';
        return;
    }
    const cols = columnsFor(urls.length);
    gallery.style.gridTemplateColumns = `repeat(${cols}, 1fr)`;
    const single = urls.length === 1;

    gallery.innerHTML = urls.map(u => {
        const status = isPaused(u) ? 'paused' : ((STATE[u] || {}).status || 'pending');
        const label = (isPriority(u) ? '\ud83d\udea8 ' : '') + (nick(u) || (u.length > 28 ? u.slice(0,28) + '…' : u));
        const shot = SHOTS[u]
            ? `<img class="tile-shot" src="/api/screenshot?url=${encodeURIComponent(u)}&t=${Date.now()}" alt="screenshot">`
            : `<div class="tile-noshot">no screenshot yet</div>`;
        return `
            <div class="tile ${single ? 'single' : ''}" onclick="openSite('${encodeURIComponent(u)}')">
                <div class="tile-label">
                    <span class="tile-nick">${escHtml(label)}</span>
                    <span class="url-status ${status}" style="margin:0;">${status}</span>
                </div>
                ${shot}
            </div>`;
    }).join('');
}

function renderPausedGallery(urls) {
    const wrap = document.getElementById('galleryPausedWrap');
    const row = document.getElementById('galleryPaused');
    if (!urls.length) { wrap.style.display = 'none'; row.innerHTML = ''; return; }
    wrap.style.display = '';
    row.innerHTML = urls.map(u => {
        const s = STATE[u] || {};
        const label = nick(u) || (u.length > 22 ? u.slice(0,22) + '…' : u);
        const when = s.last_checked ? new Date(s.last_checked).toLocaleDateString() : 'never';
        const shot = SHOTS[u]
            ? `<img class="tile-shot" src="/api/screenshot?url=${encodeURIComponent(u)}" alt="screenshot (paused)">`
            : `<div class="tile-noshot">no screenshot</div>`;
        return `
            <div class="tile mini" onclick="openSite('${encodeURIComponent(u)}')" title="Paused. Screenshot from ${escHtml(when)}">
                <div class="tile-label">
                    <span class="tile-nick">${escHtml(label)}</span>
                    <span class="tile-date">${escHtml(when)}</span>
                </div>
                ${shot}
            </div>`;
    }).join('');
}

// ─── Modal / detail ───
function renderDiff(diff, url) {
    if (!diff || (!(diff.added||[]).length && !(diff.removed||[]).length)) {
        return '<div class="diff-title">No change details recorded</div>';
    }
    let html = '';
    if ((diff.added||[]).length) {
        html += '<div class="diff-block"><div class="diff-title">New content</div>';
        html += diff.added.map(b => {
            if (!url) return `<div class="diff-line diff-add">+ ${escHtml(b)}</div>`;
            const id = TRACK_BLOCKS.push({ url, block: b, seen: diff.ts || '' }) - 1;
            const on = isTracked(url, b);
            return `<div class="diff-line diff-add"><span class="dl-txt">+ ${escHtml(b)}</span>
                <button class="track-btn ${on ? 'on' : ''}" onclick="trackEntry(${id}, this)" title="${on ? 'Tracking this deadline (click to stop)' : 'Track this publication deadline'}">⏰</button></div>`;
        }).join('');
        html += '</div>';
    }
    if ((diff.removed||[]).length) {
        html += '<div class="diff-block"><div class="diff-title">Removed</div>';
        html += diff.removed.map(b => `<div class="diff-line diff-rem">- ${escHtml(b)}</div>`).join('');
        html += '</div>';
    }
    if (diff.truncated) html += '<div class="diff-title">(change list truncated)</div>';
    return html;
}

async function openSite(encUrl) {
    const url = decodeURIComponent(encUrl);
    document.getElementById('modalTitle').textContent = nick(url) || url;
    const body = document.getElementById('modalBody');
    body.innerHTML = '<div class="empty-state">Loading…</div>';
    document.getElementById('modal').classList.add('open');

    const data = await api('/api/site?url=' + encodeURIComponent(url));
    let html = '';
    const shots = data.shot_history || [];
    if (shots.length) {
        // 1.5.6: screenshots from the last few changes, newest first.
        // Click one to open it full size in a new tab.
        html += '<div class="diff-title" style="color:var(--green);">Screenshots at the last ' + shots.length + ' change' + (shots.length > 1 ? 's' : '') + '</div>';
        html += '<div class="shot-hist">' + shots.map((s, i) => {
            const src = `/api/screenshot?url=${encodeURIComponent(url)}&shot=${encodeURIComponent(s.file)}`;
            return `<a href="${src}" target="_blank" rel="noopener" title="Open full size">
                <img src="${src}" alt="screenshot ${escHtml(s.ts)}" loading="lazy">
                <span class="${i === 0 ? 'now' : ''}">${i === 0 ? 'LATEST · ' : ''}${escHtml(new Date(s.ts).toLocaleString())}</span></a>`;
        }).join('') + '</div>';
    } else if (data.has_screenshot) {
        html += `<img class="modal-shot" src="/api/screenshot?url=${encodeURIComponent(url)}&t=${Date.now()}" alt="screenshot">`;
    }
    html += '<div style="font-size:11px;color:var(--text-dim);letter-spacing:1px;margin-bottom:14px;word-break:break-all;">' + escHtml(url) + '</div>';
    html += '<div class="diff-title" style="color:var(--green);">Latest change</div>';
    TRACK_BLOCKS = [];
    html += renderDiff({ ...(data.last_diff || {}), ts: data.last_changed }, url);

    const hist = data.history || [];
    if (hist.length > 1) {
        html += '<div class="diff-title" style="margin-top:24px;color:var(--purple);">Change history</div>';
        hist.slice(1).forEach(h => {
            html += '<div class="hist-entry"><div class="hist-ts">' + new Date(h.ts).toLocaleString() + '</div>';
            html += renderDiff(h, url) + '</div>';
        });
    }
    body.innerHTML = html;
}

function closeModal() { document.getElementById('modal').classList.remove('open'); }

// ─── 1.8: group channel names, ransomware.live watch list ───
function renderGroupList() {
    const el = document.getElementById('groupList');
    if (!el) return;
    const urls = CFG.urls || [];
    if (!urls.length) { el.innerHTML = '<li class="dl-empty">No sites yet.</li>'; return; }
    el.innerHTML = urls.map((u, i) => {
        const g = siteCfg(u).group || nick(u) || '';
        const slug = (g || 'group').toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '');
        return `<li class="url-item" style="padding:8px 2px;">
            <div class="url-info"><div class="url-text" style="color:var(--text-dim);margin:0;">${escHtml(nick(u) || u)}</div></div>
            <div style="display:flex;align-items:center;gap:6px;flex:1;max-width:320px;">
                <span style="color:var(--text-dim);">#</span>
                <input class="form-input" style="padding:6px 10px;font-size:12px;" value="${escHtml(g)}" title="#${escHtml(slug)}"
                    onchange="setGroup(${i}, this.value)" ${document.activeElement && document.activeElement.dataset && document.activeElement.dataset.gi == i ? '' : ''} data-gi="${i}">
            </div></li>`;
    }).join('');
}
async function setGroup(i, val) {
    const url = (CFG.urls || [])[i];
    const d = await api('/api/site_group', 'POST', { url, group: val });
    if (d.ok) toast('Channel: #' + d.channel); else toast(d.error || 'Error', 'error');
}
function renderRlKw() {
    const el = document.getElementById('rlKwList');
    if (!el) return;
    const kws = CFG.rlive_watch_keywords || [];
    el.innerHTML = kws.length ? kws.map((k, i) => `<li class="url-item" style="padding:8px 2px;">
        <div class="url-info"><div class="url-text" style="color:#aab2ff;margin:0;">${escHtml(k)}</div></div>
        <button class="btn btn-red btn-sm" onclick="removeRlKw(${i})">✕</button></li>`).join('')
        : '<li class="dl-empty">Nothing on the watch list.</li>';
}
async function addRlKw() {
    const inp = document.getElementById('newRlKw');
    const kw = inp.value.trim();
    if (!kw) return;
    const kws = (CFG.rlive_watch_keywords || []).slice();
    if (kws.some(k => k.toLowerCase() === kw.toLowerCase())) { toast('Already on the list', 'error'); return; }
    kws.push(kw);
    await api('/api/config', 'POST', { rlive_watch_keywords: kws });
    CFG.rlive_watch_keywords = kws; inp.value = ''; renderRlKw(); toast('Watching: ' + kw);
}
async function removeRlKw(i) {
    const kws = (CFG.rlive_watch_keywords || []).slice(); kws.splice(i, 1);
    await api('/api/config', 'POST', { rlive_watch_keywords: kws });
    CFG.rlive_watch_keywords = kws; renderRlKw();
}
function rlEstimate() {
    const el = document.getElementById('rlEstimate');
    if (!el) return;
    const mins = parseInt(document.querySelector('[data-cfg="rlive_poll_minutes"]').value || '30', 10);
    const countries = (document.querySelector('[data-cfg="rlive_countries"]').value || '').split(/[,\s]+/).filter(Boolean).length;
    const feed = document.querySelector('[data-cfg="rlive_country_feed"]').checked;
    const perPoll = 1 + (feed ? countries : 0);   // all-claims shares the first call
    const month = Math.round(perPoll * 30 * 1440 / mins);
    const over = month > 500000;
    el.innerHTML = `About <b>${month.toLocaleString()}</b> calls a month (${perPoll} per check). Fair use is about 500,000 a month.`
        + (over ? ' <span style="color:var(--red);">That is over it: pick a longer interval or fewer countries.</span>' : '')
        + (mins < 5 ? ' Checking faster than ransomware.live updates won\'t find claims sooner.' : '');
}

// ─── Deadlines (1.7) ───
let DEADLINES = [];
let TRACK_BLOCKS = [];
function isTracked(url, block) { return DEADLINES.some(d => !d.done && d.url === url && d.block === block); }
function fmtLeft(secs) {
    if (secs <= 0) return 'PASSED';
    const d = Math.floor(secs / 86400), h = Math.floor(secs % 86400 / 3600),
          m = Math.floor(secs % 3600 / 60), s = Math.floor(secs % 60);
    return (d ? d + 'd ' : '') + String(h).padStart(2, '0') + 'h ' + String(m).padStart(2, '0') + 'm ' + String(s).padStart(2, '0') + 's';
}
function renderDeadlines() {
    const list = document.getElementById('dlList');
    const active = DEADLINES.filter(d => !d.done);
    document.getElementById('dlCount').textContent = active.length ? active.length + ' tracked' : '';
    if (!DEADLINES.length) {
        list.innerHTML = '<li class="dl-empty">Nothing tracked. Open a site and click ⏰ next to a new entry to get reminders at 24h, 1h and when its deadline passes.</li>';
        return;
    }
    const now = Date.now() / 1000;
    list.innerHTML = DEADLINES.map(d => {
        const left = d.due - now;
        const cls = d.done ? 'done' : (left < 3600 ? 'soon' : '');
        const when = new Date(d.due * 1000).toLocaleString();
        return `<li class="dl-item ${cls}">
            <span class="dl-left" data-due="${d.due}">${fmtLeft(left)}</span>
            <div class="dl-info"><div class="dl-victim" title="${escHtml(d.victim)}">${escHtml(d.victim)}</div>
                <div class="dl-meta">${escHtml(d.site)} · ${escHtml(when)} · by ${escHtml(d.added_by)}</div></div>
            <button class="btn btn-red btn-sm" onclick="untrack('${encodeURIComponent(d.id)}')" title="Stop tracking">✕</button>
        </li>`;
    }).join('');
}
function tickDeadlines() {
    const now = Date.now() / 1000;
    document.querySelectorAll('.dl-left[data-due]').forEach(el => {
        const left = +el.dataset.due - now;
        el.textContent = fmtLeft(left);
        el.closest('.dl-item').classList.toggle('soon', left > 0 && left < 3600);
    });
}
async function loadDeadlines() {
    try { DEADLINES = (await api('/api/deadlines')).deadlines || []; renderDeadlines(); } catch (e) {}
}
async function trackEntry(id, btn) {
    const t = TRACK_BLOCKS[id];
    if (!t) return;
    const existing = DEADLINES.find(d => !d.done && d.url === t.url && d.block === t.block);
    if (existing) { await untrack(encodeURIComponent(existing.id)); btn.classList.remove('on'); return; }
    let data = await api('/api/deadlines', 'POST', { url: t.url, block: t.block, seen: t.seen });
    if (data.need_date) {
        const due = prompt("Couldn't find a deadline in this entry.\nEnter it (UTC), e.g. 2026-12-05 03:55 or 2d 4h:");
        if (!due) return;
        data = await api('/api/deadlines', 'POST', { url: t.url, block: t.block, seen: t.seen, due });
    }
    if (data.ok) {
        btn.classList.add('on');
        toast('⏰ Tracking: ' + new Date(data.deadline.due * 1000).toLocaleString());
        loadDeadlines();
    } else toast(data.error || 'Could not track that', 'error');
}
async function untrack(encId) {
    await api('/api/deadlines', 'DELETE', { id: decodeURIComponent(encId) });
    toast('Stopped tracking');
    loadDeadlines();
}

// ─── Settings popup (1.6.1) ───
function showPane(key) {
    document.querySelectorAll('.set-pane').forEach(p => p.classList.toggle('active', p.dataset.pane === key));
    document.querySelectorAll('.set-tab').forEach(t => {
        const on = t.dataset.pane === key;
        t.classList.toggle('active', on);
        if (on) t.scrollIntoView({ block: 'nearest', inline: 'nearest' });
    });
    document.querySelector('.set-body').scrollTop = 0;
    try { localStorage.setItem('webmon_settings_pane', key); } catch (e) {}
    if (key === 'bot') loadBot();
}
function openSettings(key) {
    let pane = key;
    if (!pane) { try { pane = localStorage.getItem('webmon_settings_pane'); } catch (e) {} }
    if (!document.querySelector(`.set-pane[data-pane="${pane}"]`)) pane = 'general';
    document.getElementById('settingsModal').classList.add('open');
    document.body.style.overflow = 'hidden';
    showPane(pane);
}
function closeSettings() {
    document.getElementById('settingsModal').classList.remove('open');
    document.body.style.overflow = '';
}
function updateTabDots() {
    document.querySelectorAll('.set-dot').forEach(d => d.classList.toggle('on', !!CFG[d.dataset.flag]));
}

// ─── Log ───
async function fetchLog() {
    const data = await api('/api/log');
    const container = document.getElementById('logContainer');
    if (!data.lines || data.lines.length === 0) return;
    // Only auto-follow when the user is already at (or near) the bottom.
    // If they've scrolled up to read something, hold their position instead
    // of yanking them back down on every 5s refresh.
    const pinned = (container.scrollHeight - container.scrollTop - container.clientHeight) < 40;
    const prevTop = container.scrollTop;
    container.innerHTML = data.lines.map(l =>
        `<div class="log-line"><span class="log-ts">${l.ts}</span> <span class="log-${l.level}">[${l.level}]</span> ${escHtml(l.msg)}</div>`
    ).join('');
    container.scrollTop = pinned ? container.scrollHeight : prevTop;
}

function clearLog() {
    api('/api/log', 'DELETE');
    document.getElementById('logContainer').innerHTML = '<div class="empty-state"><div class="icon">▸</div>Log cleared</div>';
}

document.getElementById('newUrl').addEventListener('keypress', e => { if (e.key === 'Enter') addUrl(); });
document.getElementById('newNick').addEventListener('keypress', e => { if (e.key === 'Enter') addUrl(); });
document.getElementById('newKeyword').addEventListener('keypress', e => { if (e.key === 'Enter') addKeyword(); });
document.getElementById('newRlKw').addEventListener('keypress', e => { if (e.key === 'Enter') addRlKw(); });
document.addEventListener('keydown', e => { if (e.key === 'Escape') { closeModal(); closeSettings(); } });

// ─── Tor ───
async function checkTor() {
    const data = await api('/api/tor/status');
    const badge = document.getElementById('torBadge');
    badge.className = data.running ? 'status-badge running' : 'status-badge stopped';
}

async function startTor() {
    toast('Starting Tor…');
    const data = await api('/api/tor/start', 'POST');
    if (data.ok) toast('Tor is running'); else toast('Failed to start Tor', 'error');
    checkTor();
}


// Compact keyword chips (replaces the one-per-row list)
function renderKeywords() {
    const list = document.getElementById('kwList');
    const kws = CFG.keywords || [];
    if (!kws.length) { list.innerHTML = '<li class="empty-state">No keywords watched</li>'; return; }
    list.innerHTML = kws.map((k, i) => {
        const firedOn = Object.entries(STATE || {})
            .filter(([u, s]) => (s.keywords_fired || []).some(f => f.toLowerCase() === k.toLowerCase()))
            .map(([u]) => nick(u) || u);
        const tip = firedOn.length ? 'Already alerted on: ' + firedOn.join(', ') : 'Watching';
        return `<li class="kw-chip${firedOn.length ? ' fired' : ''}" title="${escHtml(tip)}">${escHtml(k)}${firedOn.length ? ' ●' : ''}<button class="kw-x" onclick="removeKeyword(${i})" title="Remove">✕</button></li>`;
    }).join('');
}

// ─── In-app update (1.5.2) ───
async function checkUpdate(force) {
    try {
        const d = await api('/api/update/check' + (force ? '?force=1' : ''));
        const btn = document.getElementById('updateBtn');
        if (d.ok && d.behind > 0) {
            btn.style.display = '';
            btn.title = `${d.behind} new commit${d.behind > 1 ? 's' : ''} on ${d.branch}: ${d.latest}`;
        } else {
            btn.style.display = 'none';
        }
    } catch (e) { /* offline: leave as is */ }
}

// 1.5.5: check GitHub right now instead of waiting for the 10-min poll
async function checkUpdateNow() {
    const b = document.getElementById('checkUpdBtn');
    b.disabled = true; b.textContent = '…';
    try {
        const d = await api('/api/update/check?force=1');
        const btn = document.getElementById('updateBtn');
        if (d.ok && d.behind > 0) {
            btn.style.display = '';
            btn.title = `${d.behind} new commit${d.behind > 1 ? 's' : ''} on ${d.branch}: ${d.latest}`;
            toast(`Update available: ${d.latest || d.behind + ' new commit(s)'}`);
        } else if (d.ok) {
            btn.style.display = 'none';
            toast('Up to date');
        } else {
            toast('Update check failed: ' + (d.error || 'unknown error'), 'error');
        }
    } catch (e) {
        toast('Update check failed', 'error');
    }
    b.disabled = false; b.textContent = '⟳';
}

async function applyUpdate() {
    const btn = document.getElementById('updateBtn');
    if (!confirm('Update webmon now?\n\n' + (btn.title || '') + '\n\nThe app restarts; monitoring resumes on its own.')) return;
    const before = (await api('/api/version')).version;
    const r = await api('/api/update/apply', 'POST');
    if (!r.ok) { toast(r.error || 'Update failed', 'error'); return; }
    btn.textContent = 'UPDATING…'; btn.disabled = true;
    toast('Updating… the page reloads when it\'s back');
    const started = Date.now();
    const poll = setInterval(async () => {
        try {
            const v = (await api('/api/version')).version;
            if (v && v !== before) { clearInterval(poll); location.reload(); return; }
        } catch (e) { /* restarting */ }
        if (Date.now() - started > 120000) {
            clearInterval(poll);
            btn.textContent = 'UPDATE'; btn.disabled = false;
            let tail = '';
            try { tail = ((await api('/api/update/log')).log || '').trim().split('\n').slice(-1)[0]; } catch (e) {}
            toast('Update didn\'t finish: ' + (tail || 'check journalctl -u webmon'), 'error');
        }
    }, 2000);
}

// Init
bindSettings();
loadDeadlines();
setInterval(loadDeadlines, 30000);
setInterval(tickDeadlines, 1000);
if (location.hash === '#settings') openSettings();
// Tab dots follow the older (non data-cfg) on/off boxes straight away too
[['tgEnabled', 'telegram_enabled'], ['kwEnabled', 'keyword_alerts_enabled'], ['haEnabled', 'ha_webhook_enabled']]
    .forEach(([id, key]) => document.getElementById(id).addEventListener('change', e => { CFG[key] = e.target.checked; updateTabDots(); }));
loadBot();
setInterval(loadBot, 30000);
loadConfig();
fetchLog();
checkTor();
logInterval = setInterval(() => { fetchLog(); }, 5000);
setInterval(loadConfig, 15000);
setInterval(checkTor, 30000);
checkUpdate();
setInterval(checkUpdate, 600000);
</script>
</body>
</html>
"""


@app.route("/")
def index():
    page = HTML_TEMPLATE
    if IS_DEV:
        page = (page.replace("<!--ENV_TITLE-->", " [DEV]")
                    .replace("<!--ENV_BADGE-->", '<span class="dev-badge">DEV</span>'))
    page = page.replace("<!--ENV_TITLE-->", "").replace("<!--ENV_BADGE-->", "")
    return render_template_string(page)


# ─────────────────────────────────────────────
# 1.5.2: in-app update (runs update.sh)
# ─────────────────────────────────────────────
UPDATE_SCRIPT = BASE_DIR / "update.sh"
UPDATE_LOG = BASE_DIR / ".update.log"
_update_cache = {"at": 0, "data": None}
_update_lock = threading.Lock()


def _git(*args, timeout=60):
    r = subprocess.run(["git", "-C", str(BASE_DIR), *args],
                       capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).strip() or "git failed")
    return r.stdout.strip()


def update_status(force=False):
    """Is there a newer commit on GitHub for the branch we're on? Cached 10 min."""
    with _update_lock:
        if not force and _update_cache["data"] and time.time() - _update_cache["at"] < 600:
            return _update_cache["data"]
        try:
            branch = _git("symbolic-ref", "--short", "-q", "HEAD", timeout=10) or "main"
        except Exception:
            branch = "main"
        try:
            _git("fetch", "--quiet", "origin", branch, timeout=60)
            behind = int(_git("rev-list", "--count", f"HEAD..origin/{branch}", timeout=10) or 0)
            latest = _git("log", "-1", "--format=%s", f"origin/{branch}", timeout=10) if behind else ""
            data = {"ok": True, "branch": branch, "behind": behind, "latest": latest}
        except Exception as e:
            data = {"ok": False, "branch": branch, "behind": 0, "error": str(e)[:300]}
        _update_cache.update(at=time.time(), data=data)
        return data


def _restart_allowed():
    """update.sh restarts the service with sudo; check it can do that without a password."""
    import shutil
    sc = shutil.which("systemctl") or "/usr/bin/systemctl"
    try:
        r = subprocess.run(["sudo", "-n", "-l", sc, "restart", "webmon"],
                           capture_output=True, text=True, timeout=10)
        return r.returncode == 0, sc
    except Exception:
        return False, sc


@app.route("/api/update/check", methods=["GET"])
def update_check():
    return jsonify({**update_status(force=request.args.get("force") == "1"),
                    "version": read_version()})


@app.route("/api/update/apply", methods=["POST"])
def update_apply():
    if IS_DEV:
        return jsonify({"ok": False, "error": "Updates from the app are for prod only. Use update.sh."})
    if not UPDATE_SCRIPT.exists():
        return jsonify({"ok": False, "error": "update.sh not found"})
    try:
        if _git("status", "--porcelain", "--untracked-files=no", timeout=10):
            return jsonify({"ok": False, "error": "Local edits on the server. Run: git status"})
    except Exception as e:
        return jsonify({"ok": False, "error": f"git: {e}"})
    allowed, sc = _restart_allowed()
    if not allowed:
        user = os.environ.get("USER") or subprocess.run(["id", "-un"], capture_output=True, text=True).stdout.strip()
        return jsonify({"ok": False, "error": (
            "Can't restart the service without a password. On the server run: "
            f"echo '{user} ALL=(root) NOPASSWD: {sc} restart webmon' | sudo tee /etc/sudoers.d/webmon-update")})
    add_log("INFO", f"Update requested from the app (v{read_version()}), running update.sh")
    # Own session so it outlives this process when update.sh restarts the service.
    with open(UPDATE_LOG, "w") as log:
        subprocess.Popen(["bash", str(UPDATE_SCRIPT)], cwd=str(BASE_DIR),
                         stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    _update_cache["data"] = None
    return jsonify({"ok": True})


@app.route("/api/update/log", methods=["GET"])
def update_log():
    try:
        return jsonify({"log": UPDATE_LOG.read_text(errors="replace")[-4000:]})
    except Exception:
        return jsonify({"log": ""})


@app.route("/api/version", methods=["GET"])
def get_version():
    return jsonify({"version": read_version()})


@app.route("/api/config", methods=["GET"])
def get_config():
    cfg = load_config()
    state = load_state()
    screenshots = {url: has_screenshot(url) for url in cfg.get("urls", [])}
    return jsonify({
        "config": cfg,
        "state": state,
        "screenshots": screenshots,
        "running": monitor_running,
        "version": read_version(),
    })


@app.route("/api/config", methods=["POST"])
def update_config():
    cfg = load_config()
    data = request.json or {}
    bot_keys_changed = False
    for key in data:
        if key in cfg:
            if key.startswith("discord_bot") and cfg.get(key) != data[key]:
                bot_keys_changed = True
            cfg[key] = data[key]
    save_config(cfg)
    if bot_keys_changed:
        # 1.6: token / server / on-off changed: (re)start or stop the bot to match.
        _in_background(restart_bot if cfg.get("discord_bot_enabled") else stop_bot)
    if any(k in data for k in ("rlive_country_feed", "rlive_countries", "rlive_enabled", "rlive_api_key",
                               "rlive_global_feed")):
        _in_background(ensure_country_channels)
    if any(k in data for k in ("discord_channel_icons", "discord_channel_down_icon", "discord_group_channels")):
        _in_background(refresh_discord_names)
    if any(k in data for k in ("discord_deadline_channel", "discord_deadline_webhook_url")):
        _in_background(update_deadline_board)
    return jsonify({"ok": True})


@app.route("/api/urls", methods=["POST"])
def add_url():
    cfg = load_config()
    data = request.json
    url = data.get("url", "").strip()
    nickname = (data.get("nickname") or "").strip()
    if not url:
        return jsonify({"ok": False, "error": "Empty URL"})
    if url in cfg["urls"]:
        return jsonify({"ok": False, "error": "URL already exists"})
    cfg["urls"].append(url)
    if nickname:
        cfg.setdefault("nicknames", {})[url] = nickname
    save_config(cfg)
    add_log("INFO", f"Site added: {nickname + ' ' if nickname else ''}({url})")
    if cfg.get("discord_group_channels"):
        _in_background(sync_group_channels)
    return jsonify({"ok": True})


@app.route("/api/urls/order", methods=["POST"])
def reorder_urls():
    """Save a new site order (drag to reorder). Must be the same set of URLs,
    so a stale page can't drop or resurrect a site. The order is also the
    check order and the gallery order."""
    cfg = load_config()
    new = [u for u in (request.json or {}).get("urls", []) if isinstance(u, str)]
    if sorted(new) != sorted(cfg["urls"]):
        return jsonify({"ok": False, "error": "Site list changed, reload the page and try again"})
    cfg["urls"] = new
    save_config(cfg)
    add_log("INFO", "Site order updated")
    return jsonify({"ok": True})


@app.route("/api/urls", methods=["DELETE"])
def remove_url():
    cfg = load_config()
    data = request.json
    idx = data.get("index", -1)
    if 0 <= idx < len(cfg["urls"]):
        removed = cfg["urls"].pop(idx)
        cfg.get("nicknames", {}).pop(removed, None)
        # dev 1.39: also drop the per-site overrides, so a removed site doesn't
        # leave orphaned api_url/priority settings behind in the config.
        cfg.get("sites", {}).pop(removed, None)
        if removed in cfg.get("paused_urls", []):
            cfg["paused_urls"].remove(removed)
        save_config(cfg)
        state = load_state()
        state.pop(removed, None)
        save_state(state)
        shutil.rmtree(shot_history_dir(removed), ignore_errors=True)
        add_log("INFO", f"Site removed: {removed}")
        if cfg.get("discord_group_channels"):
            _in_background(sync_group_channels)
    return jsonify({"ok": True})


@app.route("/api/nickname", methods=["POST"])
def set_nickname():
    cfg = load_config()
    data = request.json
    url = (data.get("url") or "").strip()
    nickname = (data.get("nickname") or "").strip()
    if url not in cfg["urls"]:
        return jsonify({"ok": False, "error": "Unknown URL"})
    cfg.setdefault("nicknames", {})
    if nickname:
        cfg["nicknames"][url] = nickname
    else:
        cfg["nicknames"].pop(url, None)  # clearing the nickname
    save_config(cfg)
    add_log("INFO", f"Nickname for {url} set to '{nickname or '(none)'}'")
    if cfg.get("discord_group_channels"):
        _in_background(sync_group_channels)
    return jsonify({"ok": True})


@app.route("/api/pause", methods=["POST"])
def toggle_pause():
    data = request.json
    url = (data.get("url") or "").strip()
    now_paused = set_paused(url)
    if now_paused is None:
        return jsonify({"ok": False, "error": "Unknown URL"})
    _in_background(dc_update_status_board, load_config(), load_state())
    return jsonify({"ok": True, "paused": now_paused})


@app.route("/api/priority", methods=["POST"])
def toggle_priority():
    """Turn the priority flag on/off for one site (dev 1.39).

    Stored under cfg["sites"][url] so it travels with the site's other
    overrides and can never leak onto another site.
    """
    data = request.json
    url = (data.get("url") or "").strip()
    now_priority = set_priority(url)
    if now_priority is None:
        return jsonify({"ok": False, "error": "Unknown URL"})
    _in_background(dc_update_status_board, load_config(), load_state())
    return jsonify({"ok": True, "priority": now_priority})


@app.route("/api/site", methods=["GET"])
def site_detail():
    url = request.args.get("url", "")
    cfg = load_config()
    state = load_state()
    s = state.get(url, {})
    return jsonify({
        "url": url,
        "nickname": nickname_for(cfg, url),
        "status": s.get("status", "pending"),
        "last_checked": s.get("last_checked"),
        "last_changed": s.get("last_changed"),
        "last_diff": s.get("last_diff"),
        "history": s.get("history", []),
        "has_screenshot": has_screenshot(url),
        "shot_history": list_shot_history(url),
        "paused": url in cfg.get("paused_urls", []),
    })


@app.route("/api/telegram/test", methods=["POST"])
def test_telegram():
    cfg = load_config()
    ok, detail = send_telegram(cfg, f"✅ {APP_LABEL} test message - notifications are working!")
    return jsonify({"ok": ok, "error": detail if not ok else None})


@app.route("/api/keyword/test", methods=["POST"])
def test_keyword_chat():
    cfg = load_config()
    chat = (cfg.get("keyword_chat_id") or "").strip()
    if not chat:
        return jsonify({"ok": False, "error": "No keyword chat ID set"})
    kws = ", ".join(cfg.get("keywords", [])) or "(none yet)"
    ok, detail = send_telegram(
        cfg,
        "🚨🚨 <b>KEYWORD CHANNEL TEST</b>\n\nThis is the channel that alerts when a "
        f"watched name appears.\nCurrently watching: <b>{_tg_escape(kws)}</b>\n\n"
        "Do not mute this chat.",
        chat_id=chat,
    )
    return jsonify({"ok": ok, "error": detail if not ok else None})


@app.route("/api/keyword/reset", methods=["POST"])
def keyword_reset():
    """Re-arm a fired keyword. Body: {"keyword": "bupa"} for one keyword,
    {} for every keyword; optional "url" limits it to one site."""
    data = request.json or {}
    kw = (data.get("keyword") or "").strip() or None
    url = (data.get("url") or "").strip() or None
    n = reset_keyword(kw, url)
    add_log("INFO", f"Keyword re-armed: {kw or 'all keywords'}"
                    + (f" on {nickname_for(load_config(), url)}" if url else "")
                    + f" ({n} site{'s' if n != 1 else ''} cleared)")
    return jsonify({"ok": True, "cleared": n})


@app.route("/api/ha/test", methods=["POST"])
def test_ha_webhook():
    cfg = load_config()
    ok, detail = notify_ha_webhook(cfg, "", [], test=True)
    if ok:
        add_log("INFO", "HA webhook test fired")
    else:
        add_log("WARN", f"HA webhook test failed: {detail}")
    return jsonify({"ok": ok, "error": detail if not ok else None})


# ── Discord routes (1.6) ──

def _dc_result(ok, detail):
    return jsonify({"ok": bool(ok), "detail": detail if ok else None, "error": None if ok else detail})


@app.route("/api/discord/test", methods=["POST"])
def discord_test():
    target = (request.json or {}).get("target", "main")
    return _dc_result(*dc_test(load_config(), target))


@app.route("/api/discord/sample", methods=["POST"])
def discord_sample():
    cfg = load_config()
    if not dc_valid_hook(cfg.get("discord_webhook_url")):
        return _dc_result(False, "Set the leak alerts webhook first")
    ok, detail = dc_sample(cfg)
    return _dc_result(ok, "Sample alert sent" if ok else detail)


@app.route("/api/discord/statusboard", methods=["POST"])
def discord_statusboard():
    cfg = load_config()
    if not _dc_enabled(cfg):
        return _dc_result(False, "Turn Discord on and set the leak alerts webhook first")
    if not cfg.get("discord_status_board", True):
        return _dc_result(False, "Live status board is switched off")
    return _dc_result(*dc_update_status_board(cfg, load_state()))


@app.route("/api/discord/digest", methods=["POST"])
def discord_digest():
    cfg = load_config()
    if not dc_valid_hook(cfg.get("discord_webhook_url")):
        return _dc_result(False, "Set the leak alerts webhook first")
    ok, detail = dc_send_digest(cfg)
    return _dc_result(ok, "Digest sent" if ok else detail)


@app.route("/api/discord/reset", methods=["POST"])
def discord_reset():
    with _dc_lock:
        rt = _dc_load_rt()
        rt.pop("threads", None)
        rt.pop("status_board", None)
        _dc_save_rt(rt)
    add_log("INFO", "Discord threads + status board reset")
    return _dc_result(True, "Forgot saved threads and status board")


@app.route("/api/deadlines", methods=["GET"])
def deadlines_list():
    dls = [{**d, "victim": clean_label(d.get("victim"))} for d in list_deadlines()]
    return jsonify({"deadlines": dls, "now": _now_epoch()})


@app.route("/api/deadlines", methods=["POST"])
def deadlines_add():
    data = request.json or {}
    url, block = (data.get("url") or "").strip(), data.get("block") or ""
    if not url or not block:
        return jsonify({"ok": False, "error": "Missing entry"})
    due = None
    if data.get("due"):
        due = parse_user_due(str(data["due"]))
        if not due:
            return jsonify({"ok": False, "error": "Couldn't read that date. Try 2026-12-05 03:55 (UTC) or 2d 4h"})
    d, need = add_deadline(url, block, due, added_by="dashboard", seen_iso=data.get("seen"))
    if need:
        return jsonify({"ok": False, "need_date": True})
    return jsonify({"ok": True, "deadline": d})


@app.route("/api/deadlines", methods=["DELETE"])
def deadlines_remove():
    ok = remove_deadline((request.json or {}).get("id", ""), by="dashboard")
    return jsonify({"ok": ok})


@app.route("/api/site_group", methods=["POST"])
def set_site_group():
    """1.8: the Discord channel a site posts to. Sites with the same name share one."""
    cfg = load_config()
    data = request.json or {}
    url = (data.get("url") or "").strip()
    if url not in cfg["urls"]:
        return jsonify({"ok": False, "error": "Unknown URL"})
    site = cfg.setdefault("sites", {}).setdefault(url, {})
    g = (data.get("group") or "").strip()
    if g and g != nickname_for(cfg, url):
        site["group"] = g
    else:
        site.pop("group", None)
    save_config(cfg)
    if cfg.get("discord_group_channels"):
        _in_background(sync_group_channels)
    return jsonify({"ok": True, "channel": _slug(site_group(cfg, url))})


@app.route("/api/discord/autosetup", methods=["POST"])
def discord_autosetup():
    ok, detail = auto_setup_discord(load_config())
    return jsonify({"ok": ok, "detail": detail if ok else None, "error": None if ok else detail})


@app.route("/api/discord/channels/sync", methods=["POST"])
def discord_channels_sync():
    ok, detail = sync_group_channels(load_config())
    return jsonify({"ok": ok, "detail": detail if ok else None, "error": None if ok else detail})


@app.route("/api/rlive/test", methods=["POST"])
def rlive_test():
    cfg = load_config()
    if not (cfg.get("rlive_api_key") or "").strip():
        return jsonify({"ok": False, "error": "Paste your API key first"})
    ok, detail = rl_validate(cfg)
    return jsonify({"ok": ok, "detail": detail if ok else None, "error": None if ok else detail})


@app.route("/api/discord/bot", methods=["GET"])
def discord_bot_status():
    return jsonify(bot_status())


@app.route("/api/discord/bot/restart", methods=["POST"])
def discord_bot_restart():
    ok, detail = restart_bot()
    return _dc_result(ok, detail)


@app.route("/api/monitor/toggle", methods=["POST"])
def toggle_monitor():
    if monitor_running:
        stop_monitor("dashboard")
    else:
        start_monitor("dashboard")
    return jsonify({"running": monitor_running})


@app.route("/api/monitor/check", methods=["POST"])
def check_now():
    start_manual_check(None, source="dashboard")
    return jsonify({"ok": True})


@app.route("/api/log", methods=["GET"])
def get_log():
    return jsonify({"lines": list(LOG_LINES)})


@app.route("/api/log", methods=["DELETE"])
def clear_log():
    LOG_LINES.clear()
    return jsonify({"ok": True})


@app.route("/api/snapshot")
def get_snapshot():
    url = request.args.get("url", "")
    html = load_snapshot(url)
    if html:
        return html, 200, {"Content-Type": "text/html; charset=utf-8"}
    return "No snapshot available yet. Run a check first.", 200, {"Content-Type": "text/plain"}


@app.route("/api/screenshot")
def get_screenshot():
    from flask import send_file
    url = request.args.get("url", "")
    shot = request.args.get("shot", "")
    if shot:
        # 1.5.6: one of the kept screenshots; name is validated, never a path
        if not _SHOT_NAME_RE.match(shot):
            return "Bad screenshot name.", 400
        path = os.path.join(shot_history_dir(url), shot)
    else:
        path = screenshot_path(url)
    if os.path.exists(path):
        return send_file(path, mimetype="image/png")
    return "No screenshot available yet.", 404


def check_tor():
    """Check if Tor is running, start it if not."""
    try:
        result = subprocess.run(
            ["systemctl", "is-active", "tor@default"],
            capture_output=True, text=True, timeout=10
        )
        if result.stdout.strip() == "active":
            add_log("INFO", "Tor is running")
            return True
    except Exception:
        pass

    add_log("WARN", "Tor is not running, attempting to start…")
    try:
        subprocess.run(["sudo", "systemctl", "start", "tor"], capture_output=True, timeout=30)
        for _ in range(30):
            time.sleep(1)
            r = subprocess.run(
                ["systemctl", "is-active", "tor@default"],
                capture_output=True, text=True, timeout=10
            )
            if r.stdout.strip() == "active":
                add_log("INFO", "Tor started successfully")
                return True
        add_log("ERROR", "Tor failed to start within 30s")
        return False
    except Exception as e:
        add_log("ERROR", f"Could not start Tor: {e}")
        return False


@app.route("/api/tor/status", methods=["GET"])
def tor_status():
    try:
        r = subprocess.run(
            ["systemctl", "is-active", "tor@default"],
            capture_output=True, text=True, timeout=10
        )
        return jsonify({"running": r.stdout.strip() == "active"})
    except Exception:
        return jsonify({"running": False})


@app.route("/api/tor/start", methods=["POST"])
def tor_start():
    return jsonify({"ok": check_tor()})


if __name__ == "__main__":
    # Prod deliberately does NOT auto-import any legacy config file. A fresh
    # install starts with an empty site list; sites are added through the GUI
    # so every baseline is created by this build, not inherited from an older
    # one with a different block format.
    cfg = load_config()

    # In the background: if Tor is down this can take 30s, and the UI should
    # be reachable meanwhile (the first check cycle just fails and retries).
    threading.Thread(target=check_tor, daemon=True).start()
    add_log("INFO", f"{APP_LABEL} v{read_version()} started, open http://localhost:{PORT}")
    add_log("INFO", f"Config: {CONFIG_FILE} | State: {STATE_FILE} | Snapshots: {SNAPSHOT_DIR}")

    # 1.2: running as a service means a reboot must bring monitoring back on
    # its own, not wait for someone to press START.
    if AUTOSTART and cfg.get("urls"):
        start_monitor("service start")
        add_log("INFO", "Monitor started automatically (WEBMON_AUTOSTART=1)")

    # 1.7: deadline reminders run whether or not monitoring is started
    start_deadline_loop()

    # 1.6: optional Discord slash-command bot
    if cfg.get("discord_bot_enabled"):
        ok, detail = start_bot()
        if not ok:
            add_log("WARN", f"Discord bot not started: {detail}")

    app.run(host=HOST, port=PORT, debug=False)
