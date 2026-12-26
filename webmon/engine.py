"""webmon.engine: Fetching / rendering pages, turning them into blocks, diffing, and the
check loop (process_url, monitor_loop, start/stop, pause, priority).

Split out of webmon_gui.py in 2.5.0: the code was moved, not changed.
"""

import hashlib
import json
import os
import re
import shutil
import threading
import time
from datetime import datetime, timedelta
from urllib.parse import unquote, urlparse

import requests
import urllib3
from bs4 import BeautifulSoup

# 2.6.2: onion sites may use self-signed HTTPS certs. The .onion address already
# authenticates the server, so cert checks are skipped for onion URLs only, and
# the warning that would print on every such request is silenced.
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

monitor_thread = None
monitor_running = False
monitor_lock = threading.Lock()
_next_check_at = None   # 1.6: epoch seconds of the next scheduled cycle (status board)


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
                         timeout=120, headers={"User-Agent": "Mozilla/5.0"}, verify=False)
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
                ignore_https_errors=is_onion(url),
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
                            # 2.16: or it turned out to be a single post, which has no list
                            "([sel, n, post]) => document.querySelectorAll(sel).length >= n || document.querySelector(post)",
                            arg=[psel, pn, POST_SEL],
                            timeout=int(pset.get("render_wait_timeout_ms", 60000)),
                        )
                        page.wait_for_timeout(1500)   # let the rest of the list land
                    except Exception:
                        pass   # bounded; the retry loop + min-blocks guard handle it
                    break

            # 2.16: the file list on an INC post comes from another onion address, later.
            try:
                if page.query_selector(POST_SEL) and page.query_selector(BOX_SEL):
                    page.eval_on_selector(BOX_SEL, "e => e.scrollIntoView()")
                    page.wait_for_function(READY_JS, arg=BOX_SEL, timeout=int(cfg.get("file_list_wait_ms", 90000)))
                    page.wait_for_timeout(1000)
            except Exception:
                pass   # still loading: noted as "can't be read", never as empty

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


def save_snapshot(url, html, cfg, do_screenshot=True, shot=None):
    """Save HTML, extracted text, and (optionally) a screenshot for a URL.

    do_screenshot=False when the caller already rendered the page in the
    browser this cycle, so we don't launch a second browser pass.
    shot: where the screenshot goes (a backup address uses the site's own).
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
            render_page(url, cfg, screenshot_path=shot or os.path.join(SNAPSHOT_DIR, fname + ".png"))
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
    resp = requests.get(url, headers=headers, proxies=proxies, timeout=120,
                        verify=not is_onion(url))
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


TIMER_SELECTORS = (".timer_publicated", ".countdown-timer")
_TIMER_SEL_RE = re.compile(r"countdown|timer", re.I)


def ignore_selectors(cfg):
    """The site's ignore list. 2.10.3: on card sites, timer entries are skipped.
    The list is global, so ".countdown-timer" added for one noisy site (Qilin)
    also hid 2027's deadlines and PUBLISHED label. Ticks never alert there anyway."""
    sels = cfg.get("ignore_selectors") or []
    return [s for s in sels if not _TIMER_SEL_RE.search(s)] if cfg.get("auto_cards") else sels


def strip_volatile(soup, keep_timers=False):
    """Remove known volatile, no-signal elements before hashing/diffing.

    keep_timers (2.10.2): card sites. 2027 puts both "42h left" and PUBLISHED in
    a .countdown-timer, so removing it hid the deadline and the moment data went
    up. Card reading drops ticking counters itself and keeps the word."""
    for sel in ALWAYS_IGNORE_SELECTORS:
        if keep_timers and sel in TIMER_SELECTORS:
            continue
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
                        timeout=int(cfg.get("goto_timeout_ms", 120000)) / 1000,
                        verify=not is_onion(url))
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
    if cfg.get("block_selectors") or cfg.get("auto_cards") or cfg.get("post_page"):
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


# 2.7.5: a page's running total ("6 entries held · 1147.7 GB under seal",
# "42 victims listed") changes whenever an entry is added or removed, and was
# reported as a new victim. A number, a word for entries, an optional verb,
# then optionally a total size. Old snapshots still holding such a line are
# filtered in compute_change too, so no re-baseline is needed.
_PAGE_TOTAL_RE = re.compile(
    r"^\d[\d.,]*\s+(?:entries|entry|victims?|compan(?:y|ies)|posts?|leaks?|items?|results?|records?|"
    r"targets?|listings?|organi[sz]ations?|publications?)"
    r"(?:\s+(?:held|listed|total|in\s+total|found|shown|published|archived|available))?"
    r"(?:\s*[·|,•]\s*[\d.,]+\s*[KMGT]i?B\b[^·|]{0,40})?$", re.I)


# 2.7.5: a block that is only a countdown ("unlocks in 23:57:54",
# "publishes in 2d 4h") ticks on every check, and a "recently unlocked A / B /
# C" banner scrolls through old entries. Neither is an entry.
_COUNTDOWN_BLOCK_RE = re.compile(
    r"^(?:(?:unlocks?|unlocking|publish(?:es|ed|ing)?|leaks?|releases?|opens?|expires?|available|"
    r"time\s+(?:left|remaining)|deadline|countdown)\s*(?:in|:)?\s*)?"
    r"(?:\d+\s*(?:d|h|m|s|days?|hours?|hrs?|mins?|minutes?|secs?|seconds?)\s*)*"
    r"(?:\d{1,2}:\d{2}(?::\d{2})?)?\s*(?:left|remaining)?$", re.I)
_TICKER_RE = re.compile(r"^recently\s+(?:unlocked|published|added|leaked|released)\b", re.I)


def _page_furniture(text):
    t = text.strip()
    return bool(_PAGE_TOTAL_RE.match(t) or _TICKER_RE.match(t)
                or (re.search(r"\d", t) and _COUNTDOWN_BLOCK_RE.match(t)))


def _is_noise_block(text):
    return bool(
        _page_furniture(text)
        or _NOISE_RE.match(text)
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
    # 2.16: one post on INC's new blog. Checked before the list page, which has
    # the same header. Read by webmon/incpost.py.
    "inc_post": {
        "label": "INC blog (single post)",
        "hint": "ArticleReport__Head",
        "detect": '[class*="ArticleReport__Head"]',
        "settings": {
            "post_page": True,
            "render_min_blocks": 2,
            "render_attempts": 3,
            "render_retry_delay_ms": 12000,
            "new_circuit_between_attempts": True,
        },
    },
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
    if cfg.get("profile") == "inc_news" and detect_profile(html) == "inc_post":
        # 2.16: only the shared header had loaded on the first try, so it looked like the list
        rest = {k: v for k, v in cfg.items() if k not in SITE_PROFILES["inc_news"]["settings"]}
        return {**rest, **SITE_PROFILES["inc_post"]["settings"], "profile": "inc_post"}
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
    if cfg.get("auto_cards"):
        parts.append("auto_cards2")  # appended only when on: other sites keep their signature
        # (2 = 2.7.4 counter stripping: changed block text, so re-baseline quietly once)
    return hashlib.sha1("\x1f".join(parts).encode()).hexdigest()[:12]


def segment_blocks(html, cfg):
    """Break a page into meaningful text blocks (posts, rows, paragraphs).

    A new forum post / listing is typically one block, so comparing block
    sets between checks surfaces genuinely new content instead of a wall of
    text. Respects ignore_selectors and watch_selectors when present.
    """
    if cfg.get("post_page"):
        return post_blocks(html)
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    for sel in ignore_selectors(cfg):
        for t in soup.select(sel):
            t.decompose()
    strip_volatile(soup, keep_timers=bool(cfg.get("auto_cards")))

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

    if cfg.get("auto_cards"):
        cards = _auto_card_blocks(roots, ignore_text)
        if cards:
            return cards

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


# 2.7.3: auto cards. Some leak sites put the victim NAME in an inline tag
# (<span>, <a>, <b>) inside a card <div> that also holds a description <div>.
# The leaf heuristic skips the card (it has a block child) and never looks at
# inline tags, so only the description reached the alerts, with no company
# name (2027 Dataleaks, Dec 2026). With "auto_cards": True the extractor finds
# the repeated card layout on the page by itself (no class names needed, so a
# redesign that keeps cards keeps working) and makes ONE block per card:
# "TWPD LAW | Hundreds of clinical files…". Page text outside the cards is
# still kept as ordinary leaf blocks.
_CARD_UI_RE = re.compile(r"^(show|read|see|view)\s+(more|less|all)$", re.I)
# "69h left", "2d 4h left", "3 days left": ticks every hour, never part of the entry
_CARD_LEFT_RE = re.compile(r"^(\d+\s*(d|h|m|s|days?|hours?|hrs?|mins?|minutes?)\s*)+(left|remaining)$", re.I)
# 2.7.4: older cards tick in other wordings too ("Published 26h ago", "-5h",
# "overdue 3d 2h", "1,204 views", "0d 04:12:33"), which re-fired every card
# whose clock crossed an hour as "updated". Any line holding such a counter
# loses the numbers; if words like "Published" or "Overdue" are left they stay
# (so countdown -> published still alerts), otherwise the line is dropped.
_CARD_TICK_RE = re.compile(
    r"(?<![$€£¥\w.,])[-+]?\d+(?:[.,]\d+)?\s*(?:(?-i:[dhmsw])|days?|hours?|hrs?|mins?|minutes?|secs?|seconds?|weeks?)\b"
    r"|\b\d{1,3}:\d{2}(?::\d{2})?\b"
    r"|\b\d+(?:[.,]\d+)*\s*[km]?\s*(?:views?|visits?|downloads?|clicks?)\b"
    r"|\b(?:views?|visits?|downloads?)\s*:?\s*\d+(?:[.,]\d+)*\s*[km]?\b", re.I)
_CARD_TICK_FILLER_RE = re.compile(
    r"\b(?:left|ago|remaining|time|timer|countdown|in|until|since|views?|visits?|downloads?|clicks?|and)\b"
    r"|[\W_]+", re.I)
_CARD_TICK_MAX = 40    # a counter line is short; long lines are write-ups, left alone


def _card_untick(line):
    """Line without its ticking counters: "" (drop), the status words, or the line unchanged."""
    if len(line) > _CARD_TICK_MAX or not _CARD_TICK_RE.search(line):
        return line
    rest = _CARD_TICK_RE.sub(" ", line)
    if _CARD_TICK_FILLER_RE.sub("", rest) == "":
        return ""
    return _WS_RE.sub(" ", re.sub(r"[\s:.,\-+]+$", "", re.sub(r"\bago\b", "", rest, flags=re.I))).strip()
_CARD_MIN = 3          # a layout must repeat at least this often to count as cards
_CARD_MAX_TEXT = 4000  # bigger than this is a section, not a card


def _card_lines(el, ignore_text):
    out = []
    for raw in el.get_text("\n", strip=True).split("\n"):
        line = _WS_RE.sub(" ", raw).strip()
        line = re.sub(r"^[>»›▸▶►\-–*•]+\s*", "", line).strip()   # "> TWPD LAW" -> "TWPD LAW"
        if not (_CARD_UI_RE.match(line) or _CARD_LEFT_RE.match(line)):
            line = _card_untick(line)
        if (len(line) < 2 or _is_noise_block(line) or _CARD_UI_RE.match(line)
                or _CARD_LEFT_RE.match(line) or line.lower() in ignore_text):
            continue
        if out and line == out[-1]:
            continue
        out.append(line)
    return out


def _card_elements(roots, ignore_text):
    """The page's repeated victim cards (elements), or [] when it has no card layout."""
    def sig(t):
        return (t.name, " ".join(sorted(t.get("class") or [])))

    # Sibling groups: elements under the same parent with the same tag+class.
    groups = {}
    for root in roots:
        for parent in [root] + root.find_all(True):
            kids = [k for k in parent.find_all(True, recursive=False)
                    if k.name not in ("script", "style", "noscript", "br", "hr", "img", "svg")]
            by = {}
            for k in kids:
                by.setdefault(sig(k), []).append(k)
            for s, els in by.items():
                if len(els) >= 2:
                    groups.setdefault(s, []).extend(els)

    best, best_score = None, 0
    for s, els in groups.items():
        if len(els) < _CARD_MIN:
            continue
        lens = [len(e.get_text(" ", strip=True)) for e in els]
        if max(lens) > _CARD_MAX_TEXT:
            continue
        multi = [e for e in els if len(_card_lines(e, ignore_text)) >= 2]
        # Most cards win; a card must hold at least a name and one more line.
        if len(multi) < _CARD_MIN or len(multi) < len(els) * 0.6:
            continue
        score = len(multi) * 1000 + sum(lens) // max(1, len(els))
        if score > best_score:
            best, best_score = els, score
    if not best:
        return []

    # Drop cards nested inside other chosen cards (defensive).
    chosen = set(map(id, best))
    return [e for e in best if not any(id(p) in chosen for p in e.parents)]


# 2.8: the timer on a card ("42h left", "2d 4h left", "unlocks in 23:57:54").
# It is dropped from the block text (it ticks), but the board needs it. Wordings
# that count UP ("Published 26h ago", "overdue 3h", "-5h") are not deadlines.
_CARD_DUE_WORD_RE = re.compile(r"\b(?:left|remaining|in|until|countdown|timer|deadline)\b", re.I)
_CARD_DUE_NOT_RE = re.compile(r"\b(?:ago|overdue|since|views?|visits?|downloads?|clicks?)\b|^\s*[-\u2212]\s*\d", re.I)
_CARD_DUE_PART_RE = re.compile(r"(\d+)\s*(days?|d|hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s|weeks?|w)(?![a-z])", re.I)
_CARD_DUE_CLOCK_RE = re.compile(r"\b(\d{1,3}):(\d{2})(?::(\d{2}))?\b")
_CARD_PUBLISHED_RE = re.compile(r"^(?:data\s+)?(?:published|leaked|released)\b(?:\s+(?:in\s+full|data))?[\s:!.]*$", re.I)
_UNIT_SECS = {"w": 604800, "d": 86400, "h": 3600, "m": 60, "s": 1}


def card_time_left(line):
    """(least, most) seconds left that a timer line can mean, or None.
    "42h left" is anything from 42h to just under 43h."""
    if len(line) > _CARD_TICK_MAX or _CARD_DUE_NOT_RE.search(line) or not _CARD_DUE_WORD_RE.search(line):
        return None
    secs, step = 0, None
    for n, unit in _CARD_DUE_PART_RE.findall(line):
        step = _UNIT_SECS[unit[0].lower()]
        secs += int(n) * step
    m = _CARD_DUE_CLOCK_RE.search(line)
    if m:
        secs += int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3) or 0)
        step = 1 if m.group(3) else 60
    return (secs, secs + step) if step else None


def card_records(html, cfg):
    """2.8: every victim card on the page, for the live board:
    [{"lines": [...], "left": (least, most) seconds or None, "published": bool}].
    Unlike the blocks used for alerts this keeps the timer. [] = no card layout."""
    if not html or cfg.get("api_url") or not cfg.get("auto_cards"):
        return []
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    for sel in ignore_selectors(cfg):
        for t in soup.select(sel):
            t.decompose()
    strip_volatile(soup, keep_timers=True)
    roots = [el for sel in cfg.get("watch_selectors", []) for el in soup.select(sel)] or [soup]
    ignore_text = {s.strip().lower() for s in cfg.get("ignore_text", []) if s.strip()}
    out = []
    for el in _card_elements(roots, ignore_text):
        lines = _card_lines(el, ignore_text)
        if not lines:
            continue
        raw = [_WS_RE.sub(" ", x).strip() for x in el.get_text("\n", strip=True).split("\n")]
        # "<b>42h</b> left" arrives as two lines: also try each short line with the next one
        tries = raw + [f"{a} {b}" for a, b in zip(raw, raw[1:]) if len(a) <= 20 and len(b) <= 20]
        left = next((x for x in map(card_time_left, tries) if x), None)
        published = not left and any(_CARD_PUBLISHED_RE.match(x) for x in lines[1:])
        out.append({"lines": lines, "left": left, "published": published})
    return out


def _auto_card_blocks(roots, ignore_text):
    """One block per repeated card, or [] when the page has no card layout."""
    best = _card_elements(roots, ignore_text)
    if not best:
        return []
    chosen = set(map(id, best))

    blocks, seen = [], set()
    for el in best:
        text = " | ".join(_card_lines(el, ignore_text))
        if len(text) < 3 or text in seen:
            continue
        seen.add(text)
        blocks.append(text)

    # Everything else on the page (banners, "revenue: …" notes) as leaf blocks.
    for root in roots:
        for el in root.find_all(BLOCK_TAGS):
            if el.find(BLOCK_TAGS) or id(el) in chosen or any(id(p) in chosen for p in el.parents):
                continue
            text = _WS_RE.sub(" ", el.get_text(separator=" ", strip=True)).strip()
            if not (_CARD_UI_RE.match(text) or _CARD_LEFT_RE.match(text)):
                text = _card_untick(text)
            if (len(text) < 3 or _is_noise_block(text) or _CARD_UI_RE.match(text)
                    or _CARD_LEFT_RE.match(text) or text.lower() in ignore_text or text in seen):
                continue
            seen.add(text)
            blocks.append(text)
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
    old_blocks = [b for b in old_blocks if not _page_furniture(b)]
    new_blocks = [b for b in new_blocks if not _page_furniture(b)]
    old_norm = {_normalize(b) for b in old_blocks}
    new_seen = {}
    for b in new_blocks:
        new_seen.setdefault(_normalize(b), b)
    old_seen = {}
    for b in old_blocks:
        old_seen.setdefault(_normalize(b), b)

    added = [orig for norm, orig in new_seen.items() if norm not in old_norm]
    removed = [orig for norm, orig in old_seen.items() if norm not in new_seen]

    # 2.8: the caps below are for display. Keyword matching and the victim list
    # use the full lists, so a name at entry 45 of a big batch is never missed.
    added_all, removed_all = added, removed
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
        "added_all": added_all,
        "removed_all": removed_all,
    }


def _around(text, needle, size=600):
    """The part of a long block that holds the matched word."""
    rx = kw_regex(needle)
    m = rx.search(text) if rx else None
    i = m.start() if m else -1
    if len(text) <= size or i < size - 100:
        return _clip(text)
    start = max(0, i - size // 2)
    return "… " + text[start:start + size] + (" …" if start + size < len(text) else "")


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
# SHARED CHECK LOGIC (used by loop + manual check + Discord bot)
# ─────────────────────────────────────────────

def process_url(url, cfg, state, manual=False, addr=None):
    """Check one URL, update its state entry in place. Returns short status.
    addr: the address to read when it isn't the site's own (its backup, 2.10)."""
    addr = addr or url
    tag = "[Manual] " if manual else ""
    label = nickname_for(cfg, url)
    add_log("INFO", f"{tag}Checking: {label}")

    old_html = load_snapshot(addr)
    scfg = address_cfg(cfg, url, addr)   # global config + this site's overrides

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
                html = render_page(addr, scfg, screenshot_path=shot)
                rendered = True
            except Exception as e:
                add_log("WARN", f"Browser render failed for {label} "
                                f"(attempt {attempt}/{attempts}): {e} - using plain fetch")
                html = fetch_url(addr, scfg)
        else:
            html = fetch_url(addr, scfg)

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
        if scfg.get("new_circuit_between_attempts") and is_onion(addr):
            if tor_new_circuit(scfg):
                add_log("INFO", f"{label}: switched to a fresh Tor circuit for the next try")
        time.sleep(max(0, int(scfg.get("render_retry_delay_ms", 5000))) / 1000)

    if scfg.get("post_page"):                    # 2.16: a file list that didn't load isn't an empty one
        html, _post_files[url] = keep_files(html, old_html)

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
        _safe(debug_record, cfg, scfg, url, "partial", old_html, html, note=f"{got} items, floor {floor}")
        _safe(debug_event, cfg, url, "partial", items=got, floor=floor)
        return "error"
    if scfg.get("board"):
        _board_pages[url] = (html, scfg)       # 2.8: _check_one notes it if the check ends well
    _seen_pages[url] = (html, scfg, addr)      # 2.15: the same, for Client Watch and watched posts

    # 1.2: extraction format changed since the stored baseline (API mode
    # switched on, a layout profile recognised, new selectors). Diffing across
    # formats would flag every line, so store a fresh baseline quietly.
    if prev.get("hash") and prev.get("fmt") != fmt:
        _safe(debug_record, cfg, scfg, url, "baseline", old_html, html,
              note=f"format {prev.get('fmt')} -> {fmt}; old blocks shown in the NEW format")
        _safe(debug_event, cfg, url, "rebaseline", old_fmt=prev.get("fmt"), fmt=fmt, items=got)
        save_snapshot(addr, html, scfg, do_screenshot=not rendered, shot=shot)
        state[url] = {**prev, "hash": h, "fmt": fmt, "seen_at": now, "last_checked": now, "status": "baseline"}
        add_log("INFO", f"{label}: how this site is read has changed, so a fresh baseline "
                        f"was stored without alerting ({got} items)")
        return "baseline"

    # 2.10: the site's other address (or the one it had before an edit) already
    # named its victims. A first look at this one alerts only the ones it adds.
    known = known_text(cfg, url, addr, prev)
    first = None
    if known and not prev.get("hash"):
        n_known, n_new, fresh = first_look(html, scfg, addr, known)
        if not n_known and addr != url:
            raise RuntimeError("the backup loaded but lists none of the victims already known")
        # More strangers than known victims: a longer list or another page, not news.
        first = fresh if n_new <= n_known else None
        add_log("INFO", f"{label}: first look at {addr}: {n_known} already known, {n_new} not"
                        + ("" if first or not n_new else " (too many to be new, so not alerted)"))

    if not prev.get("hash") and not first:
        save_snapshot(addr, html, scfg, do_screenshot=not rendered, shot=shot)
        state[url] = {
            **prev,
            "hash": h, "fmt": fmt, "seen_at": now, "last_checked": now, "status": "baseline",
            # 2.10: nothing to check this first load against, so the next one confirms it
            "unconfirmed": not known,
            "history": prev.get("history", []),
            "last_diff": prev.get("last_diff"),
            "last_changed": prev.get("last_changed"),
            "keywords_fired": prev.get("keywords_fired", []),
            "checks": prev.get("checks", []),
        }
        archive_screenshot(url, now)
        add_log("INFO", f"Baseline stored for {label} (hash: {h[:12]}…)")
        return "baseline"

    unconfirmed = prev.get("unconfirmed")
    prev = {k: v for k, v in prev.items() if k != "unconfirmed"}

    if first or prev["hash"] != h:
        if first:
            old_html = None
        old_blocks = content_blocks(old_html, scfg) if old_html else []
        new_blocks = content_blocks(html, scfg)
        diff = compute_change([], first) if first else compute_change(old_blocks, new_blocks)
        added_all, removed_all = diff.pop("added_all"), diff.pop("removed_all")   # not kept in state

        # 2.10: a site just added whose page is suddenly much longer on the second
        # look had only partly loaded on the first. That isn't a batch of victims.
        if unconfirmed and not scfg.get("post_page") and len(added_all) >= max(5, len(old_blocks) // 3):
            save_snapshot(addr, html, scfg, do_screenshot=not rendered, shot=shot)
            state[url] = {**prev, "hash": h, "fmt": fmt, "seen_at": now, "last_checked": now,
                          "status": "baseline"}
            add_log("WARN", f"{label}: the first load after adding this site was incomplete "
                            f"({len(old_blocks)} items, now {len(new_blocks)}), so a new baseline was "
                            f"stored without alerting")
            _safe(debug_record, cfg, scfg, url, "baseline", old_html, html, old_blocks, new_blocks,
                  note="first load was incomplete")
            return "baseline"

        # 2.10: leave out what the site's other address already showed.
        if known and not first:
            a2, r2 = _safe(drop_known, url, addr, prev, old_html, html, scfg, added_all, removed_all,
                           known) or (added_all, removed_all)
            if (len(a2), len(r2)) != (len(added_all), len(removed_all)):
                added_all, removed_all = a2, r2
                diff = {"added": [_clip(b) for b in a2[:MAX_DIFF_BLOCKS]],
                        "removed": [_clip(b) for b in r2[:MAX_DIFF_BLOCKS]],
                        "truncated": max(len(a2), len(r2)) > MAX_DIFF_BLOCKS}

        # 2.4.1: entries that only slid onto the next page aren't "removed".
        if cfg.get("ignore_paged_out", True) and diff["removed"] and diff["added"] and not scfg.get("post_page"):
            full = {"added": [_clip(b) for b in added_all], "removed": [_clip(b) for b in removed_all]}
            drop = set(_safe(paged_out_blocks, old_html, html, scfg, full, addr) or [])
            if drop:
                removed_all = [b for b in removed_all if _clip(b) not in drop]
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
            save_snapshot(addr, html, scfg, do_screenshot=False)
            add_log("INFO", f"No real change for {label} (only page furniture shifted) - not alerting")
            _safe(debug_event, cfg, url, "furniture", blocks=len(new_blocks))
            state[url] = {**prev, "hash": h, "fmt": fmt, "seen_at": now, "last_checked": now, "status": "ok"}
            return "ok"

        # Collapse guard: the rendered content dropped to almost nothing while
        # the baseline had substantial content. Almost always a failed or
        # half-finished render (empty SPA shell, spinner, dropped Tor
        # connection, requests fallback showing only a title) rather than a
        # real mass-deletion. Fires even if the shell left one stray block
        # (e.g. just "Lynx"). Keep the baseline, don't alert, don't overwrite.
        if (old_blocks and len(old_blocks) >= 4 and not scfg.get("post_page")
                and len(new_blocks) <= max(1, len(old_blocks) // 3)):
            add_log("WARN", f"{label}: page didn't load fully this time "
                            f"(only {len(new_blocks)} of ~{len(old_blocks)} items came through) - "
                            f"skipped this check and kept the last good copy")
            state[url] = {**prev, "last_checked": now, "status": "error",
                          "last_error": f"Page only partly loaded ({len(new_blocks)} of ~{len(old_blocks)} items)"}
            _safe(debug_record, cfg, scfg, url, "partial", old_html, html, old_blocks, new_blocks,
                  note="collapse guard")
            _safe(debug_event, cfg, url, "partial", blocks=len(new_blocks), had=len(old_blocks))
            if cfg.get("discord_partial_load_notices") and _dc_enabled(cfg):
                _safe(dc_ops, cfg, f"🌫️ {label}: partial load skipped",
                      f"Only {len(new_blocks)} of ~{len(old_blocks)} items came through, so this check "
                      f"was skipped and the last good copy kept.", DC_GREY)
            return "error"

        save_snapshot(addr, html, scfg, do_screenshot=not rendered, shot=shot)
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
            hits = [(k, _around(b, k)) for k, b in match_keywords(added_all, watch)]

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
        if cfg.get("discord_smart_alerts", True) and not scfg.get("post_page"):   # lines of one post, not victims
            full = {**diff, "added": [_clip(b) for b in added_all], "removed": [_clip(b) for b in removed_all]}
            items = _safe(describe_change, old_html, html, scfg, full, addr, now) or []
        # 2.8: a site with its own live board: note who is on the page (and their
        # timers) first, so the alert can say who is publishing and when.
        if scfg.get("board"):
            _safe(board_note, cfg, url, html, scfg, items, state)
            items = _safe(board_enrich, cfg, url, items) or items
        # 2.7.6: the same victim on a second address of the same group (a mirror,
        # a clearnet copy) was already alerted; don't alert it twice.
        mirror_dupes = []
        if items and cfg.get("mirror_dedupe", True):
            items, mirror_dupes = _split_mirror_dupes(cfg, url, items, state, now)
        rec = _safe(debug_record, cfg, scfg, url, "changed", old_html, html, old_blocks, new_blocks,
                    diff, items)
        _safe(debug_event, cfg, url, "changed", added=len(diff["added"]), removed=len(diff["removed"]),
              items=[f'{it.get("type")}: {it.get("name")}' for it in items][:20],
              record=os.path.basename(rec) if rec else None)
        state[url] = {
            **prev,   # 1.6: keep health / seizure bookkeeping across changes
            "hash": h, "fmt": fmt, "seen_at": now, "last_checked": now, "last_changed": now,
            "status": "changed", "last_diff": diff, "history": history,
            "keywords_fired": fired, "keyword_log": klog,
            "checks": prev.get("checks", []),
            "last_items": items,
            "alerted": _alerted_keys(prev, items + mirror_dupes, now),
        }
        if mirror_dupes and not items:
            add_log("INFO", f"Not alerted: {label} — already alerted from another address in its group "
                            f"({', '.join(it['name'] for it in mirror_dupes[:3])})")
            return "changed"
        ok, detail = notify_change(cfg, url, diff, items, _safe(batch_headline, cfg, url, items))
        if ok:
            add_log("INFO", "Telegram notification + screenshot sent")
        elif cfg.get("telegram_enabled"):
            add_log("ERROR", f"Telegram failed: {detail}")
        # 2.6.4: "Alert on removals" off holds back only changes where entries
        # simply disappeared. A line gone from under a company that is still
        # listed (a deadline, a size) is an update, and is always sent.
        only_removals = not diff["added"] and all(it.get("type") == "removed" for it in items)
        if _dc_enabled(cfg) and (not only_removals or cfg.get("discord_alert_removals", True)):
            dok, ddetail = _safe(dc_notify_change, cfg, url, diff, state[url]) or (False, "error")
            add_log("INFO" if dok else "ERROR",
                    f"Discord alert {'sent' if dok else 'FAILED'}: {ddetail}")
        elif _dc_enabled(cfg):
            add_log("INFO", f"Discord: not sent, entries only removed and \"Alert on removals\" is off "
                            f"(Telegram still gets it)")
        return "changed"

    # No change
    add_log("INFO", f"No change: {label} (hash: {h[:12]}…)")
    _safe(debug_event, cfg, url, "no_change")
    state[url] = {**prev, "seen_at": now, "last_checked": now, "status": "ok"}
    return "ok"


MIRROR_WINDOW_HOURS = 72
_post_files = {}       # 2.16: url -> what an INC post's file list said in the check in progress
_seen_pages = {}       # 2.15: url -> (html, site cfg, address), for Client Watch and watched posts
_board_pages = {}      # 2.8: url -> (html, site cfg) of the check in progress, for the live board


def _item_key(it):
    return f'{it.get("type")}:{_alnum_key(it.get("name"))}'


def _alnum_key(s):
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


def _alerted_keys(prev, items, now):
    """2.7.6: recent alerted victims for this address, [key, time], newest first."""
    keys = [[_item_key(it), now] for it in items]
    return (keys + list(prev.get("alerted") or []))[:600]


def _split_mirror_dupes(cfg, url, items, state, now):
    """Split items into (new to the group, already alerted from another address
    in the same group within MIRROR_WINDOW_HOURS). Groups come from the site's
    group setting, so mirrors added from ransomware.live count too."""
    group = site_group(cfg, url).strip().lower()
    try:
        cutoff = (datetime.fromisoformat(now) - timedelta(hours=MIRROR_WINDOW_HOURS)).isoformat(timespec="seconds")
    except ValueError:
        return items, []
    seen = set()
    for u in cfg.get("urls", []):
        if u == url or site_group(cfg, u).strip().lower() != group:
            continue
        for key, ts in (state.get(u) or {}).get("alerted") or []:
            if ts >= cutoff:
                seen.add(key)
    if not seen:
        return items, []
    fresh = [it for it in items if _item_key(it) not in seen]
    return fresh, [it for it in items if _item_key(it) in seen]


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
            _board_pages.pop(url, None)
            _seen_pages.pop(url, None)
            _post_files.pop(url, None)
            result = check_site(url, cfg, state, manual=manual)
            record_check(state, url, result != "error")
            page = _board_pages.pop(url, None)
            if page and result in ("ok", "baseline"):     # "changed" noted it before alerting
                _safe(board_note, cfg, url, page[0], page[1], None, state, result == "baseline")
            seen = _seen_pages.pop(url, None)
            if seen and result in ("ok", "baseline", "changed"):
                _safe(note_page, cfg, url, *seen)
            files = _post_files.pop(url, None)
            if files and result in ("ok", "baseline", "changed"):
                if files["state"] == "files" and ((state.get(url) or {}).get("files") or {}).get("state") != "files" and seen:
                    _safe(debug_record, cfg, seen[1], url, "files", "", seen[0], note=f'{len(files["files"])} listed')
                _safe(note_files, cfg, url, files, state)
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
        _safe(update_board, cfg, url, state)
        _safe(update_client_board, None, state)
        return "error"
    _safe(record_check_result, cfg, state, url, result)
    _safe(update_board, cfg, url, state)
    _safe(update_client_board, None, state)
    return result


def monitor_loop():
    global monitor_running, _next_check_at
    while monitor_running:
        with check_run():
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
        with check_run():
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


# ── Names from other webmon modules ──────────────────────────────
# Imported at the BOTTOM on purpose: by the time another module asks for
# one of this module's names, everything above already exists, so the
# modules can use each other without circular-import errors.
from webmon.core import (
    _acquire_check, _in_background, _release_check, _safe, add_log, check_run,
    apply_pending_kw_resets, DC_GREY, effective_cfg, HISTORY_LIMIT, KEYWORD_LOG_LIMIT,
    load_config, load_state, MAX_BLOCK_CHARS, MAX_DIFF_BLOCKS, nickname_for,
    save_config, save_state, SNAPSHOT_DIR, UPTIME_CHECKS, url_to_filename,
)  # noqa: E402
from webmon.backup import address_cfg, check_site, drop_known, first_look, known_text  # noqa: E402
from webmon.telegram import (
    kw_regex, match_keywords, notify_change, notify_escalation, notify_ha_webhook,
)  # noqa: E402
from webmon.discord_out import (
    _dc_enabled, _now_epoch, dc_monitor_state, dc_notify_change, dc_notify_escalation,
    dc_ops, dc_update_status_board, maybe_send_digest, notify_seizure,
    record_check_result, watch_tor,
)  # noqa: E402
from webmon.discord_channels import (
    refresh_discord_names, site_group,
)  # noqa: E402
from webmon.debuglog import debug_event, debug_record  # noqa: E402
from webmon.board import batch_headline, board_enrich, board_note, update_board  # noqa: E402
from webmon.clients import note_page, update_client_board  # noqa: E402
from webmon.incpost import BOX_SEL, keep_files, note_files, post_blocks, POST_SEL, READY_JS  # noqa: E402
from webmon.records import (
    describe_change, flag, paged_out_blocks, save_boxes,
)  # noqa: E402
