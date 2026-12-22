"""webmon.rlive: ransomware.live PRO API: lookups, keyword watch, all-claims, country feed,
watch list.

Split out of webmon_gui.py in 2.5.0: the code was moved, not changed.
"""

import json
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import requests

# Needed while this module loads (core never imports anything at the top).
from webmon.core import (
    _env, STATE_FILE,
)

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
    if (cfg.get("rlive_keyword_watch", True) or cfg.get("rlive_watch_keywords") or cfg.get("rlive_global_feed")
            or cfg.get("rlive_race_feed") or cfg.get("morning_brief_enabled")):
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
    # 2.6: the claims log (head start + morning brief) rides on the same request
    log_on = bool(cfg.get("rlive_race_feed") or cfg.get("morning_brief_enabled"))
    if not rl_enabled(cfg) or not _dc_enabled(cfg) or not (main_on or watch or global_on or log_on):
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
    if log_on:
        _safe(race_after_poll, cfg, _rl_list(data))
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
            msg = (_dc_post_to(cfg, ch, {k: v2 for k, v2 in payload.items() if k != "allowed_mentions"}, kind="keyword")
                   if ch else None)
            err = None if msg is not None else "no watch channel"
        else:
            msg, err = dc_send(cfg, "keyword", payload, None, "rlive", "🌐 ransomware.live")
        add_log("INFO" if msg is not None else "ERROR", f"ransomware.live keyword alert to Discord: {err or 'sent'}")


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


def _dc_post_to(cfg, ch, payload, components=None, kind="feed"):
    """Post to a bot-made channel. kind decides how it shows on phones (2.6.3):
    "feed" posts are silent; "keyword" and "deadline" notify."""
    payload = phone_ready(cfg, kind, payload)
    if components and ch.get("channel_id") and _bot_can_post(cfg):
        msg, err = _dc_request("POST", f"{DISCORD_API}/channels/{ch['channel_id']}/messages",
                               {"allowed_mentions": {"parse": []},
                                **{k: v for k, v in payload.items() if k not in ("username", "avatar_url")},
                                "components": components},
                               None, None, _bot_headers(cfg))
        if msg is not None:
            return msg
    if ch.get("webhook_url"):
        body = {"allowed_mentions": {"parse": []},
                "username": (cfg.get("discord_username") or "DKrypt webmon")[:80], **payload}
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


# ── 2.7: new-URL watch (a group moved its leak site) ──
# Each site can be linked to a ransomware.live group: automatically when its
# host is one ransomware.live lists for a group, or by hand (cfg["sites"][url]
# ["rl_group"]) for sites ransomware.live doesn't list. Linked groups are
# polled every rlive_urlwatch_hours (hourly while one of their sites is down).
# A host ransomware.live lists for the group that you don't monitor and that
# webmon hasn't seen before posts one Discord alert, and is optionally added.

RL_GROUPS_TTL = 6 * 3600


def _host(u):
    u = (u or "").strip()
    if "://" not in u:
        u = "http://" + u
    try:
        return (urlparse(u).hostname or "").lower().strip(".")
    except Exception:
        return ""


def _rl_locations(g):
    """[{url, host, available, type, title}] from a group record (free or PRO shape)."""
    locs = g.get("locations") or g.get("urls") or g.get("sites") or []
    out, seen = [], set()
    for loc in locs if isinstance(locs, list) else []:
        if isinstance(loc, str):
            loc = {"fqdn": loc}
        if not isinstance(loc, dict):
            continue
        url = loc.get("slug") or loc.get("url") or loc.get("fqdn") or ""
        host = _host(loc.get("fqdn") or url)
        if not host or host in seen:
            continue
        seen.add(host)
        if "://" not in url:
            url = "http://" + url
        out.append({"url": url, "host": host, "available": loc.get("available"),
                    "type": loc.get("type") or "", "title": loc.get("title") or ""})
    return out


def rl_groups_index(cfg, ttl=RL_GROUPS_TTL):
    """Every group ransomware.live tracks, cached for 6 hours.
    Returns ([{name, alt}, ...], err). The PRO list has names only: URLs come
    from each group's own record (rl_group_urls)."""
    data, err = rl_get(cfg, "/groups", ttl=ttl)
    if data is None:
        return None, err
    if isinstance(data, dict):
        data = data.get("groups") or next((v for v in data.values() if isinstance(v, list)), [])
    out = []
    for g in data or []:
        if isinstance(g, str):
            g = {"group": g}
        if isinstance(g, dict) and (g.get("group") or g.get("name")):
            out.append({"name": str(g.get("group") or g.get("name")).strip(),
                        "alt": str(g.get("altname") or "").strip()})
    out.sort(key=lambda g: g["name"].lower())
    return out, None


def rl_group_urls(cfg, name):
    """A group's URLs from its ransomware.live record. Returns ([...], err)."""
    g, err = rl_group(cfg, name)
    if g is None:
        return None, err
    return _rl_locations(g), None


def _auto_candidates(cfg, url, index):
    """Groups whose name looks like this site's nickname or channel name."""
    names = {_alnum(nickname_for(cfg, url)),
             _alnum((((cfg.get("sites") or {}).get(url) or {}).get("group") or ""))}
    names = {n for n in names if len(n) >= 3}
    out = []
    for g in index or []:
        for gn in (_alnum(g["name"]), _alnum(g.get("alt"))):
            if len(gn) >= 3 and any(n == gn or n.startswith(gn) or gn.startswith(n) for n in names):
                out.append(g["name"])
                break
    return out[:3]


def rl_resolve_auto_links(cfg=None, budget=10):
    """Find each unlinked site's group automatically: groups named like the
    site whose ransomware.live record lists the site's host. Results are kept
    for a day (a miss too), so this costs a few calls per new site."""
    cfg = cfg or load_config()
    if not rl_enabled(cfg):
        return 0
    index, _ = rl_groups_index(cfg)
    if not index:
        return 0
    st = _rl_load()
    auto = st.setdefault("auto_links", {})
    now, done = time.time(), 0
    for u in cfg.get("urls", []):
        if done >= budget:
            break
        if (((cfg.get("sites") or {}).get(u) or {}).get("rl_group") or "").strip():
            continue
        if now - float((auto.get(u) or {}).get("t", 0)) < 86400:
            continue
        h, found = _host(u), ""
        for name in _auto_candidates(cfg, u, index):
            done += 1
            urls, _ = rl_group_urls(cfg, name)
            if urls and any(x["host"] == h for x in urls):
                found = name
                break
        auto[u] = {"group": found, "t": now}
    for u in [u for u in auto if u not in cfg.get("urls", [])]:
        auto.pop(u, None)
    _rl_save(st)
    return done


def rl_site_links(cfg, index=None):
    """{url: {"group": name, "auto": bool}} for every site (group "" = not linked)."""
    auto = _rl_load().get("auto_links") or {}
    out = {}
    for u in cfg.get("urls", []):
        manual = (((cfg.get("sites") or {}).get(u) or {}).get("rl_group") or "").strip()
        if manual:
            out[u] = {"group": manual, "auto": False}
        else:
            out[u] = {"group": (auto.get(u) or {}).get("group", ""), "auto": True}
    return out


def rl_url_watch(cfg=None, force=False):
    """Poll each linked group and alert on URLs you don't monitor yet."""
    cfg = cfg or load_config()
    if not (rl_enabled(cfg) and cfg.get("rlive_url_watch")):
        return 0
    _safe(rl_resolve_auto_links, cfg)
    links = rl_site_links(cfg)
    groups, sites = {}, {}
    state = load_state()
    paused = set(cfg.get("paused_urls", []))
    for u, ln in links.items():
        if ln["group"] and u not in paused:
            s_ = state.get(u) or {}
            down = bool(s_.get("down_alerted") or s_.get("backup_told"))   # main address dead
            groups[ln["group"]] = groups.get(ln["group"], False) or down
            sites.setdefault(ln["group"], u)   # 2.7.2: its Discord channel gets the alert
    if not groups:
        return 0
    try:
        every = max(1, min(int(cfg.get("rlive_urlwatch_hours") or 6), 24)) * 3600
    except Exception:
        every = 6 * 3600
    st = _rl_load()
    uw = st.setdefault("url_watch", {})
    mine = {_host(u) for u in all_addresses(cfg)}
    fired = 0
    for name, down in groups.items():
        ent = uw.setdefault(name.lower(), {})
        gap = 3600 if down else every
        if not force and time.time() - float(ent.get("last", 0)) < gap - 5:
            continue
        g, err = rl_group(cfg, name)
        ent["last"] = time.time()
        if g is None:
            if err != "Group not found":
                add_log("WARN", f"ransomware.live URL watch ({name}): {err}")
            continue
        locs = _rl_locations(g)
        known = set(ent.get("known", []))
        first_run = "known" not in ent
        fresh = [x for x in locs if x["host"] not in known and x["host"] not in mine]
        known |= {x["host"] for x in locs} | {h for h in mine}
        ent["known"] = sorted(known)[-200:]
        if first_run:
            # No backlog of old mirrors, except a live URL while your site is down
            fresh = [x for x in fresh if down and x.get("available")]
        if not fresh:
            continue
        for x in fresh:
            fired += 1
            added = False
            if cfg.get("rlive_urlwatch_autoadd"):
                added = _safe(_rl_autoadd, name, x["url"])
            _safe(rl_notify_new_url, cfg, name, x, down, added, sites.get(name))
    _rl_save(st)
    return fired


def _rl_autoadd(group, url):
    cfg = load_config()
    if url in cfg["urls"] or _host(url) in {_host(u) for u in all_addresses(cfg)}:
        return False
    cfg["urls"].append(url)
    cfg.setdefault("nicknames", {})[url] = f"{group} (new URL)"
    cfg.setdefault("sites", {}).setdefault(url, {})["rl_group"] = group
    save_config(cfg)
    add_log("INFO", f"Site added from ransomware.live: {group} ({url})")
    return True


def rl_notify_new_url(cfg, group, loc, down=False, added=False, site_url=None):
    add_log("ALERT", f"🔗 New {group} URL on ransomware.live: {loc['url']}")
    if not _dc_enabled(cfg):
        return
    mention, allowed = _dc_mention(cfg)
    lines = [f"ransomware.live now lists a URL for **{_md(group)}** that webmon isn't monitoring."]
    if down:
        lines.append("🔴 Your current site for this group is down, so this may be where it moved.")
    lines.append("✅ Added to webmon and being checked." if added
                 else "Add it in webmon (› Monitored Sites) to start checking it.")
    av = loc.get("available")
    embed = {"title": _trim(f"🔗 New {group} URL", 256), "description": "\n".join(lines),
             "color": DC_AMBER, "timestamp": _utc_iso(), "footer": _footer(),
             "fields": [{"name": "URL", "value": _trim(f"`{loc['url']}`", 1024), "inline": False}]
             + ([{"name": "Type", "value": _trim(loc["type"], 100), "inline": True}] if loc.get("type") else [])
             + ([{"name": "ransomware.live says", "value": "online" if av else "offline", "inline": True}]
                if av is not None else [])}
    payload = {"content": f"{mention} 🔗 New {_md(group)} URL on ransomware.live".strip(),
               "embeds": [embed], "allowed_mentions": allowed}
    # 2.7.2: to the group's own channel (e.g. #genesis); the keyword channel if it has none
    msg, err = None, "no group channel"
    if site_url and cfg.get("discord_group_channels"):
        msg, err = dc_send_group_copy(cfg, site_url, payload)
    where = "group channel"
    if msg is None:
        msg, err = dc_send(cfg, "keyword", payload, None, "rlive", "🌐 ransomware.live")
        where = "keyword channel"
    add_log("INFO" if msg is not None else "ERROR", f"New-URL alert to Discord ({where}): {err or 'sent'}")


# ── Names from other webmon modules ──────────────────────────────
# Imported at the BOTTOM on purpose: by the time another module asks for
# one of this module's names, everything above already exists, so the
# modules can use each other without circular-import errors.
from webmon.core import (
    _safe, add_log, DC_AMBER, DC_BLUE, DC_RED, load_config, load_state, nickname_for,
    read_version, save_config,
)  # noqa: E402
from webmon.backup import all_addresses  # noqa: E402
from webmon.discord_out import (
    _bot_can_post, _btn, _components, _dc_enabled, _dc_hook, _dc_load_rt, _dc_mention,
    _dc_request, _dc_save_rt, _footer, _md, _rel, _trim, _utc_iso, dc_send,
    dc_valid_hook, phone_ready,
)  # noqa: E402
from webmon.deadlines import (
    _dl_load, _dl_lock, _dl_save, DISCORD_API, register_entries,
)  # noqa: E402
from webmon.discord_channels import (
    _bot_can_manage, _bot_headers, _category, _gc_lock, _guild_id, _make_channel,
    _repair_webhook, COUNTRY_CATEGORY, COUNTRY_NAMES, dc_send_group_copy, iconed,
)  # noqa: E402
from webmon.records import (
    _favicon, flag,
)  # noqa: E402
from webmon.race import race_after_poll  # noqa: E402
from webmon.records import _alnum  # noqa: E402
