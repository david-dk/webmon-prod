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

Install / update: see install.sh and update.sh. Requirements: requirements.txt,
then `playwright install chromium`.
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path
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
APP_VERSION = "1.5.6"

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

monitor_thread = None
monitor_running = False
monitor_lock = threading.Lock()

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


def load_config():
    if Path(CONFIG_FILE).exists():
        with open(CONFIG_FILE) as f:
            cfg = json.load(f)
        merged = {**DEFAULT_CONFIG, **cfg}
        # Deep-merge the per-site block: start from the default settings for
        # each known site, then layer the user's saved overrides on top. This
        # lets new per-site defaults (e.g. INC's retry settings) reach an
        # existing config, while anything the user customised still wins.
        merged_sites = {}
        user_sites = cfg.get("sites") or {}
        for u, dflt in (DEFAULT_CONFIG.get("sites") or {}).items():
            merged_sites[u] = {**dflt, **(user_sites.get(u) or {})}
        for u, uconf in user_sites.items():
            if u not in merged_sites:
                merged_sites[u] = uconf
        merged["sites"] = merged_sites
        # Defensive defaults for the additive keys
        merged.setdefault("nicknames", {})
        merged.setdefault("paused_urls", [])
        return merged
    return DEFAULT_CONFIG.copy()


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


def _normalize(block):
    return _REL_TIME_RE.sub("<time> ago", block).strip().lower()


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
# SHARED CHECK LOGIC (used by loop + manual check)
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
    shot = os.path.join(SNAPSHOT_DIR, url_to_filename(url) + ".png")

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
            state[url] = {**prev, "last_checked": now, "status": "error"}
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
            fired.extend(k for k, _ in hits)

        state[url] = {
            "hash": h, "fmt": fmt, "last_checked": now, "last_changed": now,
            "status": "changed", "last_diff": diff, "history": history,
            "keywords_fired": fired,
            "checks": prev.get("checks", []),
        }
        ok, detail = notify_change(cfg, url, diff)
        if ok:
            add_log("INFO", "Telegram notification + screenshot sent")
        elif cfg.get("telegram_enabled"):
            add_log("ERROR", f"Telegram failed: {detail}")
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


def monitor_loop():
    global monitor_running
    while monitor_running:
        cfg = load_config()
        loaded_at = time.time()
        state = load_state()
        paused = set(cfg.get("paused_urls", []))

        if not cfg["urls"]:
            add_log("WARN", "No URLs configured, sleeping…")
        else:
            for url in cfg["urls"]:
                if url in paused:
                    add_log("INFO", f"Skipping paused site: {nickname_for(cfg, url)}")
                    continue
                try:
                    if _acquire_check(url):
                        try:
                            result = process_url(url, cfg, state, manual=False)
                            record_check(state, url, result != "error")
                        finally:
                            _release_check(url)
                    else:
                        add_log("INFO", f"{nickname_for(cfg, url)}: a check is already running, skipping this one")
                except Exception as e:
                    add_log("ERROR", f"Error checking {nickname_for(cfg, url)}: {e}")
                    entry = state.get(url, {})
                    entry["status"] = "error"
                    entry["last_checked"] = datetime.now().isoformat(timespec="seconds")
                    state[url] = entry
                    record_check(state, url, False)
            apply_pending_kw_resets(state, loaded_at)
            save_state(state)

        interval = cfg.get("interval_seconds", 1800)
        add_log("INFO", f"Next check in {interval}s ({interval // 60} min)")
        for _ in range(interval):
            if not monitor_running:
                break
            time.sleep(1)

    add_log("INFO", "Monitor stopped")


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
    font-size: 12px; font-weight: 500; letter-spacing: 1px; z-index: 10000;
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

@media (max-width: 768px) {
    .grid { grid-template-columns: 1fr; }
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
            <button id="checkUpdBtn" class="btn btn-sm" style="color:var(--text-dim);border-color:var(--border);" onclick="checkUpdateNow()" title="Check GitHub for updates now">⟳</button>
        </div>
        <div class="controls">
            <div id="torBadge" class="status-badge stopped" style="cursor:pointer;" onclick="startTor()" title="Click to restart Tor">
                <div class="status-dot"></div><span id="torText">TOR</span>
            </div>
            <div id="statusBadge" class="status-badge stopped">
                <div class="status-dot"></div><span id="statusText">STOPPED</span>
            </div>
            <button id="toggleBtn" class="btn btn-green" onclick="toggleMonitor()">START</button>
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

        <!-- Frequency Card -->
        <div class="card card-fill">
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

        <!-- Telegram Card -->
        <div class="card card-fill">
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

        <!-- Keyword Watch Card -->
        <div class="card card-fill">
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

        <!-- Wake-Me-Up Card (1.5.1: own card in the 2x2 grid) -->
        <div class="card card-fill">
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

async function api(path, method='GET', body=null) {
    const opts = { method, headers: { 'Content-Type': 'application/json' } };
    if (body) opts.body = JSON.stringify(body);
    const r = await fetch(path, opts);
    return r.json();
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
function renderDiff(diff) {
    if (!diff || (!(diff.added||[]).length && !(diff.removed||[]).length)) {
        return '<div class="diff-title">No change details recorded</div>';
    }
    let html = '';
    if ((diff.added||[]).length) {
        html += '<div class="diff-block"><div class="diff-title">New content</div>';
        html += diff.added.map(b => `<div class="diff-line diff-add">+ ${escHtml(b)}</div>`).join('');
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
    html += renderDiff(data.last_diff);

    const hist = data.history || [];
    if (hist.length > 1) {
        html += '<div class="diff-title" style="margin-top:24px;color:var(--purple);">Change history</div>';
        hist.slice(1).forEach(h => {
            html += '<div class="hist-entry"><div class="hist-ts">' + new Date(h.ts).toLocaleString() + '</div>';
            html += renderDiff(h) + '</div>';
        });
    }
    body.innerHTML = html;
}

function closeModal() { document.getElementById('modal').classList.remove('open'); }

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
document.addEventListener('keydown', e => { if (e.key === 'Escape') closeModal(); });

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
    data = request.json
    for key in data:
        if key in cfg:
            cfg[key] = data[key]
    save_config(cfg)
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
    return jsonify({"ok": True})


@app.route("/api/pause", methods=["POST"])
def toggle_pause():
    cfg = load_config()
    data = request.json
    url = (data.get("url") or "").strip()
    if url not in cfg["urls"]:
        return jsonify({"ok": False, "error": "Unknown URL"})
    paused = cfg.setdefault("paused_urls", [])
    if url in paused:
        paused.remove(url)
        now_paused = False
    else:
        paused.append(url)
        now_paused = True
    save_config(cfg)
    add_log("INFO", f"{'Paused' if now_paused else 'Resumed'}: {nickname_for(cfg, url)}")
    return jsonify({"ok": True, "paused": now_paused})


@app.route("/api/priority", methods=["POST"])
def toggle_priority():
    """Turn the priority flag on/off for one site (dev 1.39).

    Stored under cfg["sites"][url] so it travels with the site's other
    overrides and can never leak onto another site.
    """
    cfg = load_config()
    data = request.json
    url = (data.get("url") or "").strip()
    if url not in cfg["urls"]:
        return jsonify({"ok": False, "error": "Unknown URL"})
    sites = cfg.setdefault("sites", {})
    site = sites.setdefault(url, {})
    now_priority = not bool(site.get("priority"))
    site["priority"] = now_priority
    save_config(cfg)
    add_log("INFO", f"Priority {'ON' if now_priority else 'off'}: {nickname_for(cfg, url)}")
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


@app.route("/api/monitor/toggle", methods=["POST"])
def toggle_monitor():
    global monitor_thread, monitor_running
    with monitor_lock:
        if monitor_running:
            monitor_running = False
            add_log("INFO", "Stopping monitor…")
        else:
            monitor_running = True
            monitor_thread = threading.Thread(target=monitor_loop, daemon=True)
            monitor_thread.start()
            add_log("INFO", "Monitor started")
    return jsonify({"running": monitor_running})


@app.route("/api/monitor/check", methods=["POST"])
def check_now():
    def do_check():
        cfg = load_config()
        loaded_at = time.time()
        state = load_state()
        paused = set(cfg.get("paused_urls", []))
        for url in cfg["urls"]:
            if url in paused:
                add_log("INFO", f"[Manual] Skipping paused site: {nickname_for(cfg, url)}")
                continue
            try:
                if _acquire_check(url):
                    try:
                        result = process_url(url, cfg, state, manual=True)
                        record_check(state, url, result != "error")
                    finally:
                        _release_check(url)
                else:
                    add_log("INFO", f"[Manual] {nickname_for(cfg, url)}: a check is already running, skipping this one")
            except Exception as e:
                add_log("ERROR", f"Error checking {nickname_for(cfg, url)}: {e}")
                entry = state.get(url, {})
                entry["status"] = "error"
                entry["last_checked"] = datetime.now().isoformat(timespec="seconds")
                state[url] = entry
                record_check(state, url, False)
        apply_pending_kw_resets(state, loaded_at)
        save_state(state)

    threading.Thread(target=do_check, daemon=True).start()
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
        path = os.path.join(SNAPSHOT_DIR, url_to_filename(url) + ".png")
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
        with monitor_lock:
            monitor_running = True
            monitor_thread = threading.Thread(target=monitor_loop, daemon=True)
            monitor_thread.start()
        add_log("INFO", "Monitor started automatically (WEBMON_AUTOSTART=1)")

    app.run(host=HOST, port=PORT, debug=False)
