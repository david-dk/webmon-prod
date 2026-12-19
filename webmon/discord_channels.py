"""webmon.discord_channels: Bot-made channels: one per group, thread titles, country channels and
"Set up Discord for me".

Split out of webmon_gui.py in 2.5.0: the code was moved, not changed.
"""

import re
import threading
from urllib.parse import urlparse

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


def _make_channel(cfg, gid, cat_id, name, topic, display_name=None, ch_type=0):
    """Text channel (ch_type 15: forum) + its own webhook (so alerts still arrive if the bot is offline)."""
    h = _bot_headers(cfg)
    body = {"name": display_name or _slug(name), "type": ch_type, "topic": _trim(topic, 1000)}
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
    """⏸ if every site in the group is paused. 2.7.6: 🔴 only when every active
    address is down, 🟡 when some are (a mirror down, another up), else 🟢."""
    paused = set(cfg.get("paused_urls", []))
    active = [u for u in urls if u not in paused]
    if not active:
        return "⏸"
    if cfg.get("discord_channel_down_icon", True):
        down = [u for u in active if (state.get(u) or {}).get("down_alerted")]
        if down and len(down) == len(active):
            return "🔴"
        if down:
            return "🟡"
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
    # 2.6.5: the copy notifies like the main alert. Add "group" to
    # discord_silent_kinds to make it silent when you watch the main channel instead.
    body = phone_ready(cfg, "group", body)
    if push_name(cfg, "site"):
        body.setdefault("username", push_name(cfg, "site"))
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
    "morning-brief": "☀️", "head-start": "🏁",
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


# ── Names from other webmon modules ──────────────────────────────
# Imported at the BOTTOM on purpose: by the time another module asks for
# one of this module's names, everything above already exists, so the
# modules can use each other without circular-import errors.
from webmon.core import (
    _in_background, _safe, add_log, load_config, load_state, save_config,
)  # noqa: E402
from webmon.discord_out import (
    _bot_can_post, _dc_enabled, _dc_hook, _dc_load_rt, _dc_request, _dc_save_rt,
    _site_thread, _trim, dc_update_status_board, dc_valid_hook, phone_ready, push_name,
)  # noqa: E402
from webmon.deadlines import (
    DISCORD_API, update_deadline_board,
)  # noqa: E402
from webmon.rlive import (
    _countries, _country_channel, _dc_post_to, rl_enabled, rl_global_channel,
    rl_interval,
)  # noqa: E402
from webmon.records import (
    flag,
)  # noqa: E402
