"""webmon.core: Config, state, paths, version, logging and small shared helpers.

Split out of webmon_gui.py in 2.5.0: the code was moved, not changed.
"""

import copy
import hashlib
import json
import os
import shutil
import threading
import time
from collections import deque
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

# ─────────────────────────────────────────────
# CONFIG & STATE
# ─────────────────────────────────────────────

# Version lives IN the script so the number can never disagree with the code
# that's actually running. Bump this when shipping a new build; version.txt is
# no longer read.
APP_VERSION = "2.15.0"

# 2.5.0: this file is webmon/core.py, so the app folder is one level up.
BASE_DIR = Path(__file__).resolve().parent.parent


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
# 2.8: who is on each live board (webmon/board.py)
BOARD_FILE = os.path.expanduser(_env(
    "WEBMON_BOARDS", os.path.splitext(STATE_FILE)[0] + "_boards.json"))
# 2.15: which client was found on which site (webmon/clients.py)
CLIENTS_FILE = os.path.expanduser(_env(
    "WEBMON_CLIENTS", os.path.splitext(STATE_FILE)[0] + "_clients.json"))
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
    "moved_urls": {},        # 2.9: { old url hash: new url }, for buttons on old Discord alerts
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
    "keywords": [],                       # 2.15: the clients on the main page
    "client_groups": {},                  # 2.15: {client in lower case: group name, "*" all, "*rl" all + ransomware.live}
    # 2.7.4: keep before/after copies of every alerting check in ~/webmon_debug
    # (see webmon/debuglog.py). Bundle with: python3 debug_bundle.py <site>
    "debug_capture": True,
    "debug_capture_keep": 20,                  # records kept per site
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
    "discord_client_channel": True,       # 2.15: bot makes #client-watch, the Client Watch table as one live message
    "discord_deadline_channel": True,     # 1.9: bot makes #deadlines with a countdown board
    "discord_keyword_webhook_url": "",    # optional loud channel for keyword + seizure hits
    "discord_keyword_mention": "",        # role ID to ping, or "everyone" / "here"
    "discord_ops_webhook_url": "",        # optional: health / Tor / monitor alerts
    "discord_status_webhook_url": "",     # optional: live status board message
    "discord_digest_webhook_url": "",     # 2.3: optional: daily digest channel
    "discord_username": "DKrypt webmon",
    "discord_avatar_url": "",
    "discord_clean_push": True,           # 2.6.3: plain first line, ping last, @silent for quiet kinds
    "discord_typed_names": True,          # 2.6.3: sender name says what happened (Keyword hit, Leak alert...)
    "discord_silent_kinds": ["ops", "status", "digest", "feed"],  # 2.6.3: post without a push (2.6.5: not "group")
    "discord_screenshots": True,          # cropped preview in the alert embed
    "discord_attach_full_screenshot": True,
    "discord_victim_cards": True,         # one card per new entry
    "discord_images_below": True,
    "telegram_screenshots": True,         # 2.7.6: screenshot sent silently after the alert text
    "mirror_dedupe": True,                # 2.7.6: one alert per victim across a group's addresses         # 2.7.5: pictures in a silent message under the alert
    "discord_boards": True,               # 2.8: live board channel for sites with a "board" name (needs the bot)
    "discord_board_countries": "AU, NZ",  # 2.11: the countries a board shows; also first in batch alerts
    "discord_board_deadline_alerts": True,  # 2.12: tell me when a board timer is extended or cut short
    "discord_board_reminders": True,      # 2.12: 1 hour before a board victim is due
    "discord_batch_min": 5,               # 2.8: board sites: this many victims at once = one summary + a thread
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
    # 2.6: morning brief, one forum post a day in #morning-brief (webmon/brief.py)
    "morning_brief_enabled": False,
    "morning_brief_hour": 7,              # hour (0-23) in morning_brief_tz
    "morning_brief_tz": "Australia/Brisbane",   # AEST all year; Australia/Sydney follows daylight saving
    "morning_brief_countries": "AU, NZ",  # the "overnight" section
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
    "rlive_race_feed": False,             # 2.6: #head-start, webmon vs ransomware.live (webmon/race.py)
    "rlive_race_losses": True,            # 2.6: also post losses and misses (off: wins only)
    "rlive_countries": "AU",
    "rlive_url_watch": False,             # 2.7: alert when a linked group gets a URL you don't monitor
    "rlive_urlwatch_hours": 6,            # 2.7: how often each linked group is checked (hourly while down)
    "rlive_urlwatch_autoadd": False,      # 2.7: also add the new URL to webmon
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
        # 2027 Dataleaks (2.7.3): the victim name on each card is an inline tag
        # the leaf heuristic never reads, so alerts showed only the write-up
        # with no company name. auto_cards finds the repeated cards itself and
        # makes one block per card ("TWPD LAW | Hundreds of clinical files…").
        # The "69h left" timer and "SHOW MORE" are dropped from each card.
        # Switching it on re-baselines quietly (format_signature), no flood.
        "http://2027-dataleaks.at/": {
            "auto_cards": True,
            "board": "2027",          # 2.8: own live board (#2027-board) + batch alerts
        },
        # 2.7.8: the onion copy has the same cards. Without card mode the heading
        # link (uq.edu.au) was dropped and alerts named victims by their write-up.
        "http://io5eso7g5lblpq5jq5qyfsqvt45s7t3hsvw2k3wj7rm6ftekn6fadgqd.onion": {
            "auto_cards": True,
            "board": "2027",          # 2.8: own live board (#2027-board) + batch alerts
        },
        "http://io5eso7g5lblpq5jq5qyfsqvt45s7t3hsvw2k3wj7rm6ftekn6fadgqd.onion/": {
            "auto_cards": True,
            "board": "2027",          # 2.8: own live board (#2027-board) + batch alerts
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


# 2.9: how many check runs (a scheduled cycle or CHECK NOW) hold a copy of the
# state, so an address change never lands in the middle of one.
_runs = 0
_runs_lock = threading.Lock()


@contextmanager
def check_run():
    global _runs
    with _runs_lock:
        _runs += 1
    try:
        yield
    finally:
        with _runs_lock:
            _runs -= 1


@contextmanager
def no_checks_running():
    """Yields True and keeps new runs waiting, or False if one is under way."""
    with _runs_lock:
        yield _runs == 0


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
        # 2.6.5: 2.6.3 shipped "group" in the silent list, which muted the alert
        # copies in actor channels (e.g. #2027-dataleaks), the channels people
        # actually watch. A saved list that is still exactly that default loses it.
        if merged.get("discord_silent_kinds") == ["ops", "status", "digest", "group", "feed"]:
            merged["discord_silent_kinds"] = ["ops", "status", "digest", "feed"]
        return merged
    return copy.deepcopy(DEFAULT_CONFIG)


def write_json(path, data):
    """2.15: write to a side file, then swap it in, so nothing ever reads half a file."""
    tmp = f"{path}.{os.getpid()}-{threading.get_ident()}.tmp"
    try:
        with open(tmp, "w") as f:
            json.dump(data, f, indent=2)
        if os.path.exists(path):
            shutil.copymode(path, tmp)
        os.replace(tmp, os.path.realpath(path))
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def save_config(cfg):
    write_json(CONFIG_FILE, cfg)


def load_state():
    if Path(STATE_FILE).exists():
        with open(STATE_FILE) as f:
            return json.load(f)
    return {}


def save_state(state):
    write_json(STATE_FILE, state)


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
                     ("block_exclude_selectors", []), ("profile", ""),
                     ("auto_cards", False), ("board", "")):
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
DC_GREEN = 0x00FF88
DC_AMBER = 0xFFAA00
DC_RED = 0xFF3366
DC_BLUE = 0x00AAFF
DC_PURPLE = 0xAA66FF
DC_GREY = 0x6A6A80
DC_POLICE = 0x3355FF


# ── Names from other webmon modules ──────────────────────────────
# Imported at the BOTTOM on purpose: by the time another module asks for
# one of this module's names, everything above already exists, so the
# modules can use each other without circular-import errors.
from webmon.engine import (
    SITE_PROFILES,
)  # noqa: E402
