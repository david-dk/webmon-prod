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


def _snapshot_paths(url):
    """Every file and folder kept for one address."""
    base = os.path.join(SNAPSHOT_DIR, url_to_filename(url))
    return [base + ext for ext in (".html", ".txt", ".png", ".boxes.json")] + [shot_history_dir(url), _site_dir(url)]


def _remove(path):
    if os.path.isdir(path):
        shutil.rmtree(path, ignore_errors=True)
    elif os.path.exists(path):
        os.remove(path)


def _move_board(old, new):
    with _board_lock:
        data, hit = _board_load(), False
        for b in data.values():
            hit |= _rekey(b.get("pages"), old, new)
            for v in (b.get("victims") or {}).values():
                hit |= _rekey(v.get("urls"), old, new)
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


def change_url(old, new):
    """Returns (True, note) or (False, why not). note is "" or a warning."""
    old, new = (old or "").strip(), (new or "").strip()
    if urlparse(new).scheme not in ("http", "https") or not _host(new) or any(c.isspace() for c in new):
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

        # Copy first and delete last, so a failure part-way loses nothing.
        for src, dst in zip(_snapshot_paths(old), _snapshot_paths(new)):
            _remove(dst)                       # left over from a site removed earlier
            if os.path.isdir(src):
                shutil.copytree(src, dst)
            elif os.path.exists(src):
                shutil.copy2(src, dst)
        state.pop(new, None)
        _rekey(state, old, new)
        entry, old_fmt = state.get(new) or {}, format_signature(effective_cfg(cfg, old))

        cfg["urls"] = [new if u == old else u for u in cfg["urls"]]
        cfg["paused_urls"] = [new if u == old else u for u in cfg.get("paused_urls", [])]
        cfg["nicknames"].pop(new, None)
        _rekey(cfg["nicknames"], old, new)
        _rekey(cfg.get("wait_until_overrides"), old, new)
        site = {**(cfg["sites"].get(new) or {}), **(cfg["sites"].pop(old, None) or {})}
        note, api = "", site.get("api_url") or ""
        if api and _host(api) == _host(old):
            site["api_url"] = api.replace(urlparse(api).netloc, urlparse(new).netloc, 1)
        elif api:
            note = f"This site is still read from its separate API address: {api}"
        if site:
            cfg["sites"][new] = site
        if entry.get("fmt") == old_fmt:        # a new API host is not a new page format
            entry["fmt"] = format_signature(effective_cfg(cfg, new))
        # Buttons on alerts already in Discord carry a hash of the old address.
        moved = {h: (new if u == old else u) for h, u in (cfg.get("moved_urls") or {}).items()}
        moved[url_to_filename(old)[:12]] = new
        moved.pop(url_to_filename(new)[:12], None)
        cfg["moved_urls"] = moved
        save_state(state)
        save_config(cfg)

        for fn in (_move_board, _move_deadlines, _move_thread, _move_rlive):
            _safe(fn, old, new)
        for path in _snapshot_paths(old):
            _safe(_remove, path)
    add_log("INFO", f"Address changed for {nickname_for(cfg, new)}: {old} → {new}")
    if note:
        add_log("WARN", f"{nickname_for(cfg, new)}: {note}")
    if cfg.get("discord_group_channels"):
        _in_background(sync_group_channels)
    return True, note


# ── Names from other webmon modules (at the bottom, see core.py) ──
from webmon.core import (
    _in_background, _safe, add_log, effective_cfg, load_config, load_state, nickname_for, no_checks_running,
    save_config, save_state, SNAPSHOT_DIR, url_to_filename,
)  # noqa: E402
from webmon.engine import format_signature, shot_history_dir  # noqa: E402
from webmon.debuglog import _site_dir  # noqa: E402
from webmon.board import _board_lock, _load as _board_load, _save as _board_save  # noqa: E402
from webmon.deadlines import _dl_load, _dl_lock, _dl_save, entry_key  # noqa: E402
from webmon.discord_out import _dc_load_rt, _dc_lock, _dc_save_rt  # noqa: E402
from webmon.discord_channels import sync_group_channels  # noqa: E402
from webmon.race import _race_lock  # noqa: E402
from webmon.rlive import _rl_load, _rl_save  # noqa: E402
