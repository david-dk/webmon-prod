"""webmon.moves: change a site's address and keep everything stored under the old one.

Webmon files settings, history, snapshots, Discord threads, boards and
deadlines under the site's URL, so an edit has to carry all of them across.
Otherwise the "edited" site would start again from an empty baseline.
"""

import os
import shutil
from urllib.parse import urlparse


def _rekey(d, old, new):
    if isinstance(d, dict) and old in d:
        d[new] = d.pop(old)
        return True
    return False


def _host(url):
    try:
        return (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""


def valid_url(url):
    return bool(urlparse(url).scheme in ("http", "https") and _host(url) and not any(c.isspace() for c in url))


def _site_paths(url):
    """Files and folders kept for a site (its saved pages are in backup.page_files)."""
    base = os.path.join(SNAPSHOT_DIR, url_to_filename(url))
    return [base + ".png", base + ".boxes.json", shot_history_dir(url), _site_dir(url)]


def forget_files(url):
    """2.10: nothing of a removed site is left to confuse one added later."""
    forget_page(url)
    for p in _site_paths(url):
        _remove(p)


def _remove(path):
    if os.path.isdir(path):
        shutil.rmtree(path, ignore_errors=True)
    elif os.path.exists(path):
        os.remove(path)


def _move_board(old, new):
    def move(d):
        if isinstance(d, dict) and old in d:
            ts = d.pop(old)
            d.setdefault(new, ts)          # already there when two sites become one
            return True
        return False

    with _board_lock:
        data, hit = _board_load(), False
        for b in data.values():
            hit |= move(b.get("pages"))
            for v in (b.get("victims") or {}).values():
                hit |= move(v.get("urls"))
        if hit:
            _board_save(data)


def _move_deadlines(old, new):
    """Keys are made from the URL. The old ones keep working, because buttons
    on alerts already in Discord carry them."""
    with _dl_lock:
        data, hit = _dl_load(), False
        for e in list(data["entries"].values()):
            if e.get("url") == old:
                e["url"], hit = new, True
                data["entries"].setdefault(entry_key(new, e["block"]), dict(e))
        for d in data["deadlines"]:
            if d.get("url") == old:
                d["old_keys"] = (d.get("old_keys") or []) + [d["key"]]
                d["url"], d["key"], hit = new, entry_key(new, d["block"]), True
        if hit:
            _dl_save(data)


def _move_thread(old, new):
    with _dc_lock:
        rt = _dc_load_rt()
        if _rekey(rt.get("threads"), f"site:{url_to_filename(old)}", f"site:{url_to_filename(new)}"):
            _dc_save_rt(rt)


def _move_rlive(old, new):
    a, b = url_to_filename(old)[:12], url_to_filename(new)[:12]
    with _race_lock:
        st = _rl_load()
        hit = _rekey(st.get("auto_links"), old, new)
        for e in ((st.get("race") or {}).get("pending") or {}).values():
            if a in (e.get("sites") or []):
                e["sites"], hit = [b if h == a else h for h in e["sites"]], True
        if hit:
            _rl_save(st)


def fold_stores(old, new):
    """Point deadlines, the live board and old buttons at the site old became part of."""
    for fn in (_move_board, _move_deadlines, _move_rlive, move_site):
        _safe(fn, old, new)
    cfg = load_config()
    _alias_buttons(cfg, old, new)
    save_config(cfg)


def _alias_buttons(cfg, old, new):
    """Buttons on alerts already in Discord carry a hash of the old address."""
    moved = {h: (new if u == old else u) for h, u in (cfg.get("moved_urls") or {}).items()}
    moved[url_to_filename(old)[:12]] = new
    moved.pop(url_to_filename(new)[:12], None)
    cfg["moved_urls"] = moved


def change_url(old, new):
    """Give a site a new main address. If that is its backup, the two swap.
    Returns (True, note) or (False, why not). note is "" or a warning."""
    old, new = (old or "").strip(), (new or "").strip()
    if not valid_url(new):
        return False, "Enter a full address starting with http:// or https://"
    # A running check holds its own copy of the state and saves it at the end,
    # which would bring the old address back and lose the history.
    with no_checks_running() as idle:
        if not idle:
            return False, "A check is running. Try again when it finishes"
        cfg, state = load_config(), load_state()
        if old not in cfg["urls"]:
            return False, "Unknown URL"
        if new == old:
            return True, ""
        if new in cfg["urls"]:
            return False, "URL already exists"
        swap = backup_of(cfg, old) == new
        if not swap and new in all_addresses(cfg):
            return False, "That address is the backup of another site"

        # Copy first and delete last, so a failure part-way loses nothing.
        # On a swap each address keeps its own saved page. Otherwise the old page
        # goes with the site, to tell which victims the new address already had.
        paths = list(zip(_site_paths(old), _site_paths(new)))
        if not swap:
            paths += zip(page_files(old), page_files(new))
        for src, dst in paths:
            _remove(dst)                       # left over from a site removed earlier
            if os.path.isdir(src):
                shutil.copytree(src, dst)
            elif os.path.exists(src):
                shutil.copy2(src, dst)

        state.pop(new, None)
        if old in state:
            entry = state[new] = state.pop(old)
            mine = {k: entry.pop(k) for k in PER_ADDRESS if k in entry}
            for k in ("main_fails", "on_backup", "backup_told"):
                entry.pop(k, None)
            if swap:
                alt = entry.pop("backup", None) or {}
                entry.update({k: alt[k] for k in PER_ADDRESS if k in alt})
                entry["backup"] = {"url": old, **mine}

        cfg["urls"] = [new if u == old else u for u in cfg["urls"]]
        cfg["paused_urls"] = [new if u == old else u for u in cfg.get("paused_urls", [])]
        cfg["nicknames"].pop(new, None)
        _rekey(cfg["nicknames"], old, new)
        _rekey(cfg.get("wait_until_overrides"), old, new)
        was, own = cfg["sites"].pop(old, None) or {}, cfg["sites"].get(new) or {}
        note = ""
        if swap:
            reading = {k: v for k, v in was.items() if k not in SITE_KEYS}
            site = {**{k: v for k, v in reading.items() if not k.startswith("api_") and k != "render_min_blocks"},
                    **own, **{k: v for k, v in was.items() if k in SITE_KEYS}, "backup_url": old}
            cfg["sites"][old] = reading
        else:
            site = {**own, **was}
            api = site.get("api_url") or ""
            if api and _host(api) == _host(old):
                site["api_url"] = api.replace(urlparse(api).netloc, urlparse(new).netloc, 1)
            elif api:
                note = f"This site is still read from its separate API address: {api}"
        if site:
            cfg["sites"][new] = site
        _alias_buttons(cfg, old, new)
        save_state(state)
        save_config(cfg)

        for fn in (_move_board, _move_deadlines, _move_thread, _move_rlive, move_site):
            _safe(fn, old, new)
        for src, _ in paths:
            _safe(_remove, src)
    add_log("INFO", f"{'Main and backup swapped' if swap else 'Address changed'} for "
                    f"{nickname_for(cfg, new)}: {old} → {new}")
    if note:
        add_log("WARN", f"{nickname_for(cfg, new)}: {note}")
    if cfg.get("discord_group_channels"):
        _in_background(sync_group_channels)
    return True, note


# ── Names from other webmon modules (at the bottom, see core.py) ──
from webmon.core import (
    _in_background, _safe, add_log, load_config, load_state, nickname_for, no_checks_running,
    save_config, save_state, SNAPSHOT_DIR, url_to_filename,
)  # noqa: E402
from webmon.engine import shot_history_dir  # noqa: E402
from webmon.backup import PER_ADDRESS, SITE_KEYS, all_addresses, backup_of, forget_page, page_files  # noqa: E402
from webmon.debuglog import _site_dir  # noqa: E402
from webmon.board import _board_lock, _load as _board_load, _save as _board_save  # noqa: E402
from webmon.deadlines import _dl_load, _dl_lock, _dl_save, entry_key  # noqa: E402
from webmon.discord_out import _dc_load_rt, _dc_lock, _dc_save_rt  # noqa: E402
from webmon.discord_channels import sync_group_channels  # noqa: E402
from webmon.race import _race_lock  # noqa: E402
from webmon.clients import move_site  # noqa: E402
from webmon.rlive import _rl_load, _rl_save  # noqa: E402
