"""webmon.backup: a second address for a site, checked only when the first one fails.

Everything about the site (history, alerts, Discord channel, uptime) stays
under its main URL. Only the saved copy of the page is kept per address,
because the two copies of a leak site are often laid out differently: each
address is compared with its own last copy, and victims already known from the
other one are left out by name.
"""

import os
import re
from datetime import datetime

# What belongs to one address, not to the site.
PER_ADDRESS = ("hash", "fmt", "seen_at", "unconfirmed")
# Settings that belong to the site. The rest say how to read one address.
SITE_KEYS = ("group", "rl_group", "priority", "board", "backup_url")
_API_KEYS = ("api_url", "api_format", "render_min_blocks")


def backup_of(cfg, url):
    return str(((cfg.get("sites") or {}).get(url) or {}).get("backup_url") or "").strip()


def all_addresses(cfg):
    """Every address being watched, backups included."""
    urls = cfg.get("urls", [])
    return urls + [b for b in (backup_of(cfg, u) for u in urls) if b]


def address_cfg(cfg, url, addr):
    """Settings for reading addr. A backup is read like the main address unless
    it has settings of its own; a separate API address never carries over."""
    if addr == url:
        return effective_cfg(cfg, url)
    sites = cfg.get("sites") or {}
    main, own = sites.get(url) or {}, sites.get(addr) or {}
    merged = {**{k: v for k, v in main.items() if k not in _API_KEYS}, **own,
              **{k: main[k] for k in SITE_KEYS if k in main}}
    return effective_cfg({**cfg, "sites": {**sites, addr: merged}}, addr)


# ── Who is already known ─────────────────────

def _words(text):
    return " " + re.sub(r"[^\w]+", " ", (text or "").lower()).strip() + " "


def known_text(cfg, url, addr, entry):
    """Text naming the victims known from the site's other address, or "". An
    address that has never been read also counts the copy filed under it, which
    is there when the site's address was edited."""
    pages = [a for a in (url, backup_of(cfg, url)) if a and a != addr]
    if not entry.get("hash"):
        pages.append(addr)
    texts = [t for t in (load_text_snapshot(a) for a in pages) if t]
    if texts and not entry.get("hash"):          # victims since moved off the front page
        for h in entry.get("history") or []:
            texts += h.get("added") or []
    return _words("\n".join(texts)) if texts else ""


def _is_known(f, known):
    return any(len(w.strip()) >= 3 and w in known for w in (_words(f.get("name")), _words(f.get("domain"))))


def first_look(html, scfg, addr, known):
    """An address read for the first time, when the site's victims are known
    from elsewhere. Returns (how many it lists that are known, how many
    aren't, the blocks of those). Only entries laid out like the known victims count, so
    a different menu or footer isn't news."""
    by_sig = {}
    for r in extract_records(html, scfg):
        hit = _is_known(record_facts(r["lines"], addr), known)
        # "td<tr.row" (a card's other lines were repeats) belongs with "tr.row"
        by_sig.setdefault(str(r.get("sig")).split("<")[-1], ([], []))[0 if hit else 1].append(r)
    if not by_sig:
        return 0, 0, []
    hits, new = max(by_sig.values(), key=lambda g: len(g[0]))
    new = new if hits else []
    return len(hits), len(new), [b for r in new for b in r["blocks"]]


def drop_known(url, addr, entry, old_html, html, scfg, added, removed, known):
    """Take out of a change what the other address already showed: new victims
    listed there, and anything alerted since this address was last read."""
    since = entry.get("seen_at") or ""
    told = {k for k, ts in entry.get("alerted") or [] if ts > since}
    diff = {"added": [_clip(b) for b in added], "removed": [_clip(b) for b in removed]}
    items = describe_change(old_html, html, scfg, diff, addr)
    skip = {record_id(it) for it in items
            if _item_key(it) in told or (it["type"] == "new" and _is_known(it, known))}
    if not skip:
        return added, removed
    gone = {b for raw in (old_html, html) for r in extract_records(raw, scfg)
            if record_id(record_facts(r["lines"], addr)) in skip for b in r["blocks"]}
    add_log("INFO", f"{nickname_for(load_config(), url)}: {len(skip)} already known from the other address, not alerted")
    return [b for b in added if b not in gone], [b for b in removed if b not in gone]


# ── Checking ─────────────────────────────────

def _on_backup(url, backup, cfg, state, manual):
    """process_url for the backup, with its per-address fields swapped in."""
    entry = dict(state.get(url) or {})
    main = {k: entry.pop(k) for k in PER_ADDRESS if k in entry}
    alt = entry.pop("backup", None) or {}
    if alt.get("url") == backup:
        entry.update({k: alt[k] for k in PER_ADDRESS if k in alt})
    state[url] = entry
    try:
        return process_url(url, cfg, state, manual=manual, addr=backup)
    finally:
        now = dict(state.get(url) or {})
        now["backup"] = {"url": backup, **{k: now.pop(k) for k in PER_ADDRESS if k in now}}
        now.update(main)
        state[url] = now


def _say(cfg, url, title, text, color):
    add_log("WARN" if color == DC_AMBER else "INFO", title)
    if cfg.get("discord_health_alerts", True) and _dc_enabled(cfg):
        _safe(dc_ops, cfg, title, text, color)


def check_site(url, cfg, state, manual=False):
    """The main address, then the backup if that fails. Same results as process_url."""
    backup, label = backup_of(cfg, url), nickname_for(cfg, url)
    error = None
    try:
        result = process_url(url, cfg, state, manual=manual)
    except Exception as e:
        if not backup:
            raise
        result, error = "error", e
    entry = state.setdefault(url, {})
    if result != "error":
        entry.pop("main_fails", None)
        entry.pop("on_backup", None)
        if entry.pop("backup_told", None):
            _say(cfg, url, f"🟢 {label}: back on the main address",
                 f"**{_md(label)}** loads from its main address again.\n{_md(url)}", DC_GREEN)
        return result
    if not backup:
        return result

    add_log("WARN", f"{label}: main address failed ({error or 'page not fully loaded'}), trying the backup")
    fails = int(entry.get("main_fails") or 0) + 1
    try:
        result = _on_backup(url, backup, cfg, state, manual)
    finally:
        entry = state[url]
        entry["main_fails"] = fails
        entry.pop("on_backup", None)
    if result == "error":
        return result
    entry["on_backup"] = True
    if fails >= max(1, int(cfg.get("discord_health_threshold", 3) or 3)) and not entry.get("backup_told"):
        entry["backup_told"] = True
        _say(cfg, url, f"🟡 {label}: using the backup address",
             f"The main address of **{_md(label)}** failed **{fails}** checks in a row. "
             f"It is being read from the backup until the main one is back.\n{_md(backup)}", DC_AMBER)
    return result


# ── Setting it ───────────────────────────────

def page_files(addr):
    """The saved copy of one address (screenshots belong to the site)."""
    base = os.path.join(SNAPSHOT_DIR, url_to_filename(addr))
    return [base + ".html", base + ".txt", base + ".posts.json"]


def forget_page(addr):
    for p in page_files(addr):
        if os.path.exists(p):
            os.remove(p)


def set_backup(url, backup):
    """Set, change or ("") clear a site's backup. Returns (ok, message). A
    backup that is already a site of its own is folded into this one."""
    url, backup = (url or "").strip(), (backup or "").strip()
    if backup and not valid_url(backup):
        return False, "Enter a full backup address starting with http:// or https://"
    with no_checks_running() as idle:
        if not idle:
            return False, "A check is running. Try again when it finishes"
        cfg, state = load_config(), load_state()
        if url not in cfg["urls"]:
            return False, "Unknown URL"
        if backup == url:
            return False, "The backup is the same as the main address"
        old = backup_of(cfg, url)
        if backup == old:
            return True, ""
        if backup and backup not in cfg["urls"] and backup in all_addresses(cfg):
            return False, "That address is already the backup of another site"
        if backup in cfg["urls"] and backup_of(cfg, backup):
            return False, "That site has a backup of its own. Clear it first"

        entry = state.get(url) or {}
        entry.pop("backup", None)
        for k in ("on_backup", "backup_told"):
            entry.pop(k, None)
        site = cfg["sites"].setdefault(url, {})
        merged = backup in cfg["urls"]
        if merged:
            other = state.pop(backup, None) or {}
            entry["backup"] = {"url": backup, **{k: other[k] for k in PER_ADDRESS if k in other}}
            hist = (entry.get("history") or []) + (other.get("history") or [])
            entry["history"] = sorted(hist, key=lambda h: h.get("ts") or "", reverse=True)[:HISTORY_LIMIT]
            entry["alerted"] = ((entry.get("alerted") or []) + (other.get("alerted") or []))[:600]
            fired = entry.get("keywords_fired") or []
            entry["keywords_fired"] = fired + [k for k in other.get("keywords_fired") or [] if k not in fired]
            changed = [t for t in (entry.get("last_changed"), other.get("last_changed")) if t]
            if changed and max(changed) != entry.get("last_changed"):
                entry.update(last_changed=max(changed), last_diff=other.get("last_diff"))
            theirs = cfg["sites"].get(backup) or {}
            for k in SITE_KEYS:                       # keep what only the other site had set
                if theirs.get(k) and not site.get(k):
                    site[k] = theirs[k]
            cfg["urls"].remove(backup)
            cfg["paused_urls"] = [u for u in cfg.get("paused_urls", []) if u != backup]
            cfg["nicknames"].pop(backup, None)
        elif backup:
            forget_page(backup)                       # left over from a site removed earlier
        if backup:
            site["backup_url"] = backup
        else:
            site.pop("backup_url", None)
        if entry:
            state[url] = entry
        save_state(state)
        save_config(cfg)
        if old:
            _safe(forget_page, old)
        if merged:
            _safe(fold_stores, backup, url)
    add_log("INFO", f"Backup address for {nickname_for(cfg, url)}: {backup or 'none'}"
                    + (" (was a site of its own)" if merged else ""))
    if cfg.get("discord_group_channels"):
        _in_background(sync_group_channels)
    return True, ("The two sites are now one" if merged else "")


# ── Names from other webmon modules (at the bottom, see core.py) ──
from webmon.core import (
    _in_background, _safe, add_log, DC_AMBER, DC_GREEN, effective_cfg, HISTORY_LIMIT, load_config,
    load_state, nickname_for, no_checks_running, save_config, save_state, SNAPSHOT_DIR, url_to_filename,
)  # noqa: E402
from webmon.engine import _clip, _item_key, load_text_snapshot, process_url  # noqa: E402
from webmon.records import describe_change, extract_records, record_facts, record_id  # noqa: E402
from webmon.discord_out import _dc_enabled, _md, dc_ops  # noqa: E402
from webmon.discord_channels import sync_group_channels  # noqa: E402
from webmon.moves import fold_stores, valid_url  # noqa: E402
