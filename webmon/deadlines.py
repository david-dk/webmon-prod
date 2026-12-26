"""webmon.deadlines: Entry registry, deadline tracking and reminders, #deadlines and its board.

Split out of webmon_gui.py in 2.5.0: the code was moved, not changed.
"""

import hashlib
import json
import os
import re
import threading
import time
from datetime import datetime, timezone

# Needed while this module loads (core never imports anything at the top).
from webmon.core import (
    _env, STATE_FILE,
)

# ─────────────────────────────────────────────
# 1.7: BOT-SENT ALERTS (buttons) + DEADLINE TRACKER
# ─────────────────────────────────────────────
# When the Discord bot is online, change / keyword / deadline alerts are
# posted BY THE BOT (same look, same channels as the webhooks) so they can
# carry buttons: ⏰ Track deadline, ⏸ Pause site. If the bot is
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
    write_json(DEADLINES_FILE, data)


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


def add_deadline(url, block, due=None, added_by="dashboard", seen_iso=None, auto=None, **extra):
    """Track one entry. Returns (deadline, None) or (None, 'need_date' or
    'published'). auto: the time was read from the site, not typed (2.15).
    extra: link (the post's own page), via="link" (its timer is there), name."""
    cfg = load_config()
    key = entry_key(url, block)
    existing = find_deadline(key)
    if existing and not due:
        return existing, None
    known, published, link = post_due(url, block)       # 2.15: what the last check read off the page
    if not due:
        if published:
            return None, "published"
        due = known or parse_deadline(block, _epoch(seen_iso) if seen_iso else None)
        if not due or due <= _now_epoch():              # the first date in a write-up is often an old one
            due = board_due(cfg, url, block)
        auto = True
    if not due:
        return None, "need_date"
    extra = {**{k: existing[k] for k in ("link", "via", "name", "matched", "auto") if existing and k in existing},
             **({"link": link} if link else {}), **({"auto": auto} if auto is not None else {}),
             **{k: v for k, v in extra.items() if v}}
    left = due - _now_epoch()
    d = {
        "id": key + "-" + str(due), "key": key, "url": url,
        "site": nickname_for(cfg, url), "victim": _trim(clean_label(block), 300), "block": block,
        "due": int(due), "added_by": str(added_by)[:80],
        "added_at": datetime.now().isoformat(timespec="seconds"),
        # A stage you're already inside when you start tracking isn't re-announced.
        "sent": [name for name, thr in DEADLINE_STAGES[:2] if left <= thr],
        "done": False, **extra,
    }
    with _dl_lock:
        data = _dl_load()
        data["deadlines"] = [x for x in data["deadlines"] if not (x.get("key") == key and not x.get("done"))]
        data["deadlines"].append(d)
        _dl_save(data)
    register_entries(url, [block], seen_iso)
    _in_background(update_deadline_board)
    _in_background(update_client_board)
    add_log("INFO", f"⏰ Tracking deadline for {_trim(block, 60)} on {d['site']} "
                    f"(due {datetime.fromtimestamp(d['due'], timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}, by {added_by})")
    return d, None


def remove_deadline(dl_id_or_key, by="dashboard"):
    with _dl_lock:
        data = _dl_load()
        gone = [d for d in data["deadlines"] if dl_id_or_key in (d.get("id"), d.get("key"), *(d.get("old_keys") or []))]
        data["deadlines"] = [d for d in data["deadlines"] if d not in gone]
        _dl_save(data)
    for d in gone:
        add_log("INFO", f"⏰ Stopped tracking {_trim(d.get('victim'), 60)} ({by})")
    if gone:
        _in_background(update_deadline_board)
        _in_background(update_client_board)
    return bool(gone)


def update_deadline(dl_id, change):
    """2.15: change fields of one tracked entry. Returns it, or None if it's gone."""
    with _dl_lock:
        data = _dl_load()
        d = next((x for x in data["deadlines"] if x.get("id") == dl_id), None)
        if d is None:
            return None
        d.update(change)
        _dl_save(data)
        return dict(d)


def _fmt_left(secs):
    return _fmt_duration(secs) if secs > 0 else "now"


def send_deadline_reminder(cfg, d, stage):
    due = d["due"]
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
    return _send_deadline(cfg, d, title, desc, color, stage, stage != "24h", stage != "passed")


def send_watch_alert(cfg, d, kind, was):
    """2.15: a watched post was extended, cut short, published or taken down."""
    victim, site, due = clean_label(d.get("name") or d.get("victim") or ""), d.get("site") or "", d["due"]
    if kind == "published":
        title, color = f"🔴 Data published: {victim}", DC_RED
        desc = f"**{_md(site)}** now shows this post as published."
    elif kind == "removed":
        title, color = f"🗑️ Post removed: {victim}", DC_GREY
        desc = f"It wasn't on **{_md(site)}** in the last two checks."
    else:
        title, color = f"⏰ Deadline {kind}: {victim}", DC_AMBER
        desc = f"<t:{was}:f> → **<t:{due}:f>** (<t:{due}:R>) on **{_md(site)}**."
    add_log("ALERT", title)
    return _send_deadline(cfg, d, title, desc, color, kind, kind != "extended", kind in ("extended", "cut short"))


def _send_deadline(cfg, d, title, desc, color, stage, loud, tracking):
    """One message about a tracked entry, to #deadlines and Telegram."""
    due, victim = d["due"], clean_label(d.get("victim") or "")
    site = d.get("site") or nickname_for(cfg, d.get("url", ""))
    sent_any = False
    if _dc_enabled(cfg):
        mention, allowed = _dc_mention(cfg) if loud else ("", {"parse": []})
        embed = {"title": _trim(title, 256), "description": desc, "color": color,
                 "fields": [{"name": "Entry", "value": _trim(_md(clean_label(d.get("block") or victim)), 1000)},
                            {"name": "URL", "value": _trim(d.get("url", ""), 1000)}],
                 "timestamp": _utc_iso(), "footer": {"text": f"Tracked by {d.get('added_by', '?')} · webmon v{read_version()}"}}
        payload = {"content": (f"{mention} " if mention else "") + f"⏰ **{_md(_trim(victim, 80))}**",
                   "embeds": [embed], "allowed_mentions": allowed}
        comps = _components([
            _btn("🔍", "Check site now", f"c:{url_to_filename(d.get('url', ''))[:12]}"),
            _btn("🗑️", "Stop tracking", f"u:{d['key']}"),
        ]) if tracking else _components([
            _btn("🔍", "Check site now", f"c:{url_to_filename(d.get('url', ''))[:12]}")])
        ch = _deadline_channel(cfg)
        if ch:
            m = _dc_post_to(cfg, ch, payload, comps, kind="deadline")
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
        _safe(board_reminders)                     # 2.12: 1 hour before an AU / NZ / keyword victim is due
        _safe(rl_watch_keywords)
        _safe(rl_country_feed)
        _safe(rl_url_watch)                       # 2.7: new leak-site URLs for linked groups
        _safe(maybe_send_brief)                    # 2.6: once a day at the brief hour
        _in_background(fast_checks)                # 2.15: watched posts that are nearly due
        _safe(rl_refresh)                          # 2.15: clients set to include ransomware.live
        if time.time() - last_sync > 600:          # 1.8: keep group channels in step
            last_sync = time.time()
            cfg = load_config()
            if cfg.get("discord_group_channels") and _bot_can_manage(cfg):
                _safe(sync_group_channels, cfg)
            _safe(sync_thread_titles, cfg)
            _safe(ensure_country_channels, cfg)
            _safe(ensure_feature_channels, cfg)    # 2.6: #morning-brief, #head-start
            _safe(update_client_board, cfg)        # 2.15: #client-watch
            if list_deadlines(include_done=False):
                _safe(update_deadline_board, cfg)
        time.sleep(30)


def start_deadline_loop():
    threading.Thread(target=_deadline_loop, daemon=True, name="deadlines").start()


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


# ── Names from other webmon modules ──────────────────────────────
# Imported at the BOTTOM on purpose: by the time another module asks for
# one of this module's names, everything above already exists, so the
# modules can use each other without circular-import errors.
from webmon.core import (
    _in_background, _safe, add_log, DC_AMBER, DC_GREY, DC_RED, load_config,
    nickname_for, read_version, url_to_filename, write_json,
)  # noqa: E402
from webmon.engine import (
    _COUNTDOWN_RE,
)  # noqa: E402
from webmon.telegram import (
    _tg_escape, send_telegram,
)  # noqa: E402
from webmon.discord_out import (
    _btn, _components, _dc_enabled, _dc_load_rt, _dc_lock, _dc_mention, _dc_request,
    _dc_save_rt, _epoch, _fmt_duration, _md, _now_epoch, _trim, _utc_iso, dc_edit,
    dc_send, dc_valid_hook,
)  # noqa: E402
from webmon.rlive import (
    _dc_post_to, rl_country_feed, rl_url_watch, rl_watch_keywords,
)  # noqa: E402
from webmon.discord_channels import (
    _bot_can_manage, _bot_headers, _gc_lock, _guild_id, _make_channel,
    ensure_country_channels, iconed, sync_group_channels, sync_thread_titles,
)  # noqa: E402
from webmon.brief import ensure_feature_channels, maybe_send_brief  # noqa: E402
from webmon.board import board_due, board_reminders  # noqa: E402
from webmon.clients import fast_checks, post_due, rl_refresh, update_client_board  # noqa: E402
