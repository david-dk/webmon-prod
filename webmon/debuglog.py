"""2.7.4: change capture, so a wrong or noisy alert can be explained later.

webmon keeps only the LATEST copy of each page, so once an alert has fired
nobody can see what tripped it. With "debug_capture" on (the default), every
check that does something notable leaves a record:

  ~/webmon_debug/<site>/<time>-<kind>/
      old.html, new.html            the page before and after
      old_blocks.txt, new_blocks.txt  what the extractor made of each
      diff.json                     added / removed / paged-out entries
      items.json                    how the alert described it (new, updated…)
      info.json                     version, site settings, extraction mode

  kind: changed  - an alert went out
        baseline - extraction changed (e.g. after an update), re-baselined quietly
        partial  - page came back too small, check skipped

Every check (including "no change" and "only page furniture moved") also
adds one line to ~/webmon_debug/events.jsonl.

Records are kept per site (debug_capture_keep, default 20); the event log
rolls over at 5 MB. To send them on, from the webmon folder:

    python3 debug_bundle.py 2027 --last 5

writes ~/webmon_debug_<site>_<time>.zip with the newest records for every
site whose URL contains "2027", plus that site's recent event lines.
"""
import json
import os
import re
import shutil
import zipfile
from datetime import datetime

from webmon.core import APP_VERSION, BOARD_FILE, CLIENTS_FILE, add_log, url_to_filename

DEBUG_DIR = os.path.expanduser(os.environ.get("WEBMON_DEBUG_DIR", "~/webmon_debug"))
EVENTS = os.path.join(DEBUG_DIR, "events.jsonl")
EVENTS_MAX = 5 * 1024 * 1024
_SETTING_KEYS = ("api_url", "api_format", "profile", "auto_cards", "block_selectors", "block_fields",
                 "watch_selectors", "ignore_selectors", "ignore_text", "use_browser", "render_min_blocks", "post_page")


def _on(cfg):
    return bool(cfg.get("debug_capture", True))


def _site_dir(url):
    return os.path.join(DEBUG_DIR, url_to_filename(url))


def _write(path, text):
    with open(path, "w", encoding="utf-8") as f:
        f.write(text if isinstance(text, str) else json.dumps(text, indent=1, ensure_ascii=False, default=str))


def debug_event(cfg, url, outcome, **extra):
    """One line per check in events.jsonl."""
    if not _on(cfg):
        return
    try:
        os.makedirs(DEBUG_DIR, mode=0o700, exist_ok=True)
        if os.path.exists(EVENTS) and os.path.getsize(EVENTS) > EVENTS_MAX:
            os.replace(EVENTS, EVENTS + ".1")
        line = {"ts": datetime.now().isoformat(timespec="seconds"), "v": APP_VERSION,
                "url": url, "outcome": outcome, **extra}
        with open(EVENTS, "a", encoding="utf-8") as f:
            f.write(json.dumps(line, ensure_ascii=False, default=str) + "\n")
    except Exception as e:
        add_log("WARN", f"debug event not written: {e}")


def debug_record(cfg, scfg, url, kind, old_html, new_html, old_blocks=None, new_blocks=None,
                 diff=None, items=None, note=""):
    """Full before/after record for one notable check. Returns its folder or None."""
    if not _on(cfg):
        return None
    try:
        from webmon.engine import content_blocks, format_signature
        ts = datetime.now().strftime("%Y%m%d-%H%M%S")
        d = os.path.join(_site_dir(url), f"{ts}-{kind}")
        os.makedirs(d, mode=0o700, exist_ok=True)
        _write(os.path.join(d, "old.html"), old_html or "")
        _write(os.path.join(d, "new.html"), new_html or "")
        if old_blocks is None:
            old_blocks = content_blocks(old_html, scfg) if old_html else []
        if new_blocks is None:
            new_blocks = content_blocks(new_html, scfg) if new_html else []
        _write(os.path.join(d, "old_blocks.txt"), "\n".join(old_blocks))
        _write(os.path.join(d, "new_blocks.txt"), "\n".join(new_blocks))
        if diff is not None:
            _write(os.path.join(d, "diff.json"), diff)
        if items is not None:
            _write(os.path.join(d, "items.json"), items)
        _write(os.path.join(d, "info.json"), {
            "ts": ts, "version": APP_VERSION, "url": url, "kind": kind, "note": note,
            "format_signature": format_signature(scfg),
            "old_blocks": len(old_blocks), "new_blocks": len(new_blocks),
            "settings": {k: scfg.get(k) for k in _SETTING_KEYS if scfg.get(k) not in (None, "", [], False)},
        })
        _prune(url, int(cfg.get("debug_capture_keep", 20)))
        return d
    except Exception as e:
        add_log("WARN", f"debug record not written for {url}: {e}")
        return None


def _prune(url, keep):
    sd = _site_dir(url)
    runs = sorted(x for x in os.listdir(sd) if os.path.isdir(os.path.join(sd, x)))
    for x in runs[:max(0, len(runs) - max(1, keep))]:
        shutil.rmtree(os.path.join(sd, x), ignore_errors=True)


def bundle(match, last=5):
    """Zip the newest records (and event lines) for sites whose URL contains `match`."""
    if not os.path.isdir(DEBUG_DIR):
        return None, "no debug records yet (nothing notable has happened since 2.7.4)"
    m = match.lower()
    urls = set()
    lines = []
    for path in (EVENTS + ".1", EVENTS):
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                for ln in f:
                    try:
                        u = json.loads(ln).get("url", "")
                    except ValueError:
                        continue
                    if m in u.lower():
                        urls.add(u)
                        lines.append(ln)
    dirs = [url_to_filename(u) for u in urls]
    if not dirs:
        return None, f"no records for sites matching '{match}'"
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    tag = "".join(c for c in re.sub(r"^https?://(www\.)?", "", m) if c.isalnum())[:24] or "all"
    out = os.path.expanduser(f"~/webmon_debug_{tag}_{stamp}.zip")
    n = 0
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("events.jsonl", "".join(lines[-2000:]))
        if os.path.exists(BOARD_FILE):                 # 2.14.1: who the live board thinks is listed
            z.write(BOARD_FILE, "boards.json")
        if os.path.exists(CLIENTS_FILE):               # 2.15: which client was found where
            z.write(CLIENTS_FILE, "clients.json")
        for sd in dirs:
            base = os.path.join(DEBUG_DIR, sd)
            if not os.path.isdir(base):
                continue
            for run in sorted(os.listdir(base))[-max(1, last):]:
                for fn in os.listdir(os.path.join(base, run)):
                    z.write(os.path.join(base, run, fn), f"{sd}/{run}/{fn}")
                n += 1
    return out, f"{n} record(s), {len(lines)} event line(s)"

