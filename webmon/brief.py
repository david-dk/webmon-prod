"""webmon.brief: 2.6.0 morning brief, plus triage memory (✅ Reviewed).

One forum post a day in #morning-brief (default 07:00 Brisbane time, AEST),
titled with the date and the headline numbers. Sections:
  1. AU/NZ (your brief countries) victims since the last brief
  2. Publication deadlines in the next 24 hours
  3. Untriaged new entries, with 👀 Show me / ✅ Mark all reviewed buttons
  4. Movers: groups that spiked, went quiet or are new; your sites down / seized
  5. Re-listings and victims claimed by more than one group
  6. Coverage: ransomware.live's claims vs the groups you monitor, + head start
Everything comes from data webmon already has (history, deadlines, the
ransomware.live claims log in webmon.race). The only extra calls are up to 15
cached ransomware.live searches for re-listings.

Triage: ✅ Reviewed on an alert now records, per site, the time of the alert
it was clicked on. Entries a site reported after that time are "untriaged".
"""

import re
import time
from datetime import datetime

try:
    from zoneinfo import ZoneInfo
except ImportError:   # Python < 3.9
    ZoneInfo = None

BRIEF_SECTION_CHARS = 900
BRIEF_LOOKUPS = 15
UNTRIAGED_DAYS = 7
_ATTR_RE = re.compile(r"^[A-Za-z][A-Za-z ]{1,24}:\s")


def brief_countries(cfg):
    return [c.strip().upper() for c in re.split(r"[,\s]+", cfg.get("morning_brief_countries") or "") if c.strip()]


def brief_tz(cfg):
    name = (cfg.get("morning_brief_tz") or "").strip()
    if name and ZoneInfo:
        try:
            return ZoneInfo(name)
        except Exception:
            add_log("WARN", f"Morning brief: unknown time zone '{name}', using the server's")
    return None


# ── Entries your sites reported ──────────────

def _is_attribute(b):
    """A line that describes the victim above it (size, website, deadline,
    country, "Data published") rather than starting a new victim."""
    c = clean_label(b).strip(" ·|-:")
    if not c:
        return True
    if _LABELISH_RE.match(c) or _ATTR_RE.match(c):
        return True
    if _SIZE_RE.fullmatch(c) or _DOMAIN_RE.fullmatch(c) or _CC_NAME_RE.fullmatch(c):
        return True
    if parse_deadline(c) and len(re.sub(r"[\d\-/.: ]|utc|gmt", "", c.lower())) < 4:
        return True
    if len(c) < 40 and (_PUBLISHED_RE.fullmatch(c) or _PENDING_RE.fullmatch(c)):
        return True
    return False


def group_entries(blocks):
    """Lines of one change, grouped into victims (a name line + its detail lines)."""
    groups = []
    for b in blocks or []:
        if groups and _is_attribute(b):
            groups[-1].append(b)
        else:
            groups.append([b])
    return groups


def _ikey(name, domain):
    return (domain or "").lower().replace("www.", "") or _alnum(name)[:40]


def webmon_items(cfg, state, since, until=None, urls=None):
    """New victims your sites reported in [since, until)."""
    out = []
    for u in (urls if urls is not None else cfg.get("urls", [])):
        for h in (state.get(u) or {}).get("history") or []:
            t = _epoch(h.get("ts"))
            if not t or t < since or (until and t >= until):
                continue
            for g in group_entries(h.get("added")):
                f = record_facts(g, u, t)
                if not f.get("name"):
                    continue
                out.append({"name": f["name"], "domain": f["domain"], "country": f["country"],
                            "deadline": f["deadline"], "site": nickname_for(cfg, u), "url": u,
                            "group": site_group(cfg, u), "t": t, "key": entry_key(u, g[0])})
    return out


# ── Triage memory ────────────────────────────

def mark_reviewed(site_hash, upto=None):
    """✅ Reviewed on an alert: everything the site reported up to `upto` is reviewed."""
    upto = int(upto or time.time())
    with _dc_lock:
        rt = _dc_load_rt()
        rv = rt.setdefault("reviewed", {})
        rv[site_hash] = max(upto, int(rv.get(site_hash, 0)))
        _dc_save_rt(rt)


def mark_all_reviewed(cfg, upto=None):
    n = len(untriaged(cfg, load_state()))
    for u in cfg.get("urls", []):
        mark_reviewed(url_to_filename(u)[:12], upto)
    return n


def untriaged(cfg, state, days=UNTRIAGED_DAYS):
    """New entries from the last `days` that no ✅ Reviewed click has covered."""
    rv = _dc_load_rt().get("reviewed") or {}
    floor = int(time.time()) - days * 86400
    out = []
    for u in cfg.get("urls", []):
        since = max(floor, int(rv.get(url_to_filename(u)[:12], 0)) + 1)
        out += webmon_items(cfg, state, since, urls=[u])
    return sorted(out, key=lambda it: it["t"], reverse=True)


def untriaged_embed(cfg, state=None):
    items = untriaged(cfg, state if state is not None else load_state())
    lines = [f"• **{_md(_trim(it['name'], 60))}** · {_md(it['site'])} · <t:{it['t']}:R>" for it in items[:30]]
    if len(items) > 30:
        lines.append(f"…and {len(items) - 30} more")
    return {
        "title": f"📥 Untriaged ({len(items)})",
        "description": _trim("\n".join(lines) or "Nothing waiting. Everything new has been reviewed.", 4000),
        "color": DC_AMBER if items else DC_GREEN,
        "footer": {"text": f"New entries from the last {UNTRIAGED_DAYS} days not covered by a ✅ Reviewed click"},
    }


# ── Sections ─────────────────────────────────

def _lines_or(lines, empty, limit=BRIEF_SECTION_CHARS):
    if not lines:
        return empty
    out, used = [], 0
    for i, ln in enumerate(lines):
        if used + len(ln) + 1 > limit - 20:
            out.append(f"…and {len(lines) - i} more")
            break
        out.append(ln)
        used += len(ln) + 1
    return "\n".join(out)


def sec_local(cfg, state, since, claims):
    cc = set(brief_countries(cfg))
    found = {}
    for it in webmon_items(cfg, state, since):
        if it["country"] in cc:
            k = _ikey(it["name"], it["domain"])
            found.setdefault(k, {"name": it["name"], "cc": it["country"], "src": it["site"],
                                 "t": it["t"], "w_t": it["t"], "rl_t": None, "sector": ""})
    for e in claims.values():
        if e.get("c") not in cc or e.get("d", 0) < since:
            continue
        k = _ikey(e.get("n"), e.get("w"))
        hit = found.get(k) or next((v for v in found.values() if _alnum(v["name"]) == _alnum(e.get("n"))), None)
        if hit:
            hit["rl_t"] = e["d"]
            hit["sector"] = hit["sector"] or e.get("s", "")
        else:
            found[k] = {"name": e.get("n"), "cc": e.get("c"), "src": f"{e.get('g')} (ransomware.live)",
                        "t": e["d"], "w_t": None, "rl_t": e["d"], "sector": e.get("s", ""), "link": e.get("l")}
    rows = sorted(found.values(), key=lambda r: r["t"], reverse=True)
    lines = []
    for r in rows:
        name = f"[{_md(_trim(r['name'], 60))}]({r['link']})" if r.get("link") else f"**{_md(_trim(r['name'], 60))}**"
        ln = f"{flag(r['cc'])} {name} · {_md(r['src'])} · <t:{r['t']}:R>"
        if r.get("sector"):
            ln += f" · {_md(_trim(r['sector'], 30))}"
        if r["w_t"] and r["rl_t"] and r["w_t"] < r["rl_t"]:
            ln += " · 👁️ webmon first"
        lines.append(ln)
    return len(rows), lines, [r["name"] for r in rows]


def sec_deadlines(cfg, state, now):
    out = {}
    for d in list_deadlines(include_done=False):
        if now <= d["due"] <= now + 86400:
            name = clean_label(d.get("victim") or "")
            out[(_alnum(name)[:40], d.get("site"))] = {"name": name, "site": d.get("site"), "due": d["due"], "tracked": True}
    for it in webmon_items(cfg, state, now - 14 * 86400):
        due = it.get("deadline")
        if due and now <= due <= now + 86400:
            out.setdefault((_alnum(it["name"])[:40], it["site"]),
                           {"name": it["name"], "site": it["site"], "due": due, "tracked": False})
    rows = sorted(out.values(), key=lambda r: r["due"])
    return len(rows), [f"⏰ <t:{r['due']}:R> · **{_md(_trim(r['name'], 60))}** · {_md(r['site'])}"
                       + (" · tracked" if r["tracked"] else "") for r in rows]


def sec_movers(cfg, state, claims, log_started, since, now):
    lines = []
    if claims:
        days = (now - (log_started or now)) / 86400
        per = {}
        for e in claims.values():
            per.setdefault(e.get("g") or "?", []).append(e["d"])
        spikes, quiet, new = [], [], []
        for g, ds in per.items():
            n = sum(1 for d in ds if d >= since)
            prior = sum(1 for d in ds if since - 7 * 86400 <= d < since)
            if days >= 8 and n >= 3 and n >= 2.5 * max(prior / 7, 0.4):
                spikes.append((n, f"📈 **{_md(g)}** {n} claims (usually about {prior / 7:.1f} a day)"))
            if days >= 14:
                before = sum(1 for d in ds if now - 30 * 86400 <= d < now - 7 * 86400)
                if before >= 4 and not any(d >= now - 7 * 86400 for d in ds):
                    quiet.append((before, f"💤 **{_md(g)}** nothing in 7 days ({before} in the weeks before)"))
                if n and min(ds) >= since:
                    new.append((n, f"🆕 **{_md(g)}** first claim in {int(days)} days of data ({n} new)"))
        for bucket in (spikes, quiet, new):
            lines += [t for _, t in sorted(bucket, reverse=True)[:5]]
        if days < 14:
            lines.append(f"_Quiet and new groups need 14 days of ransomware.live data (day {int(days) + 1})._")
    paused = set(cfg.get("paused_urls", []))
    for u in cfg.get("urls", []):
        if u in paused:
            continue
        s_ = state.get(u) or {}
        if s_.get("seizure_alerted"):
            lines.append(f"🚔 **{_md(nickname_for(cfg, u))}** shows seizure wording (since {_rel(s_['seizure_alerted'])})")
        elif s_.get("down_alerted"):
            lines.append(f"🔴 **{_md(nickname_for(cfg, u))}** down since {_rel(s_.get('down_since'), 'a while')}")
    return lines


def _claim_matches(e, o):
    dom, odom = e.get("w") or "", o.get("w") or ""
    if dom and odom:
        return dom == odom
    a, b = _alnum(e.get("n")), _alnum(o.get("n"))
    return len(a) >= 6 and a == b


def sec_relistings(cfg, state, claims, since, now, local_names=()):
    found = {}
    win = [(cid, e) for cid, e in claims.items() if e["d"] >= since]
    mine = webmon_items(cfg, state, 0)
    # your sites' history as claims, so ransomware.live's new claims are compared with it too
    mine_as_claims = [{"n": it["name"], "w": it["domain"], "g": it["group"], "d": it["t"]} for it in mine]
    # 1. the claims log + your history (free)
    for cid, e in win:
        others = [o for oid, o in claims.items() if oid != cid and _claim_matches(e, o)]
        others += [o for o in mine_as_claims if o["d"] < e["d"] - 3 * 86400 and _claim_matches(e, o)]
        cross = sorted({o["g"] for o in others if _alnum(o["g"]) != _alnum(e["g"])})
        older = [o["d"] for o in others if _alnum(o["g"]) == _alnum(e["g"]) and o["d"] < e["d"] - 3 * 86400]
        k = _ikey(e.get("n"), e.get("w"))
        if cross:
            found[k] = f"🔀 **{_md(_trim(e['n'], 50))}** · {_md(e['g'])}, also {_md(', '.join(cross))}"
        elif older:
            found[k] = f"🔁 **{_md(_trim(e['n'], 50))}** · relisted by {_md(e['g'])} (first <t:{min(older)}:D>)"
    # 2. your own sites' history: the same victim on two of your sites
    for it in [i for i in mine if i["t"] >= since]:
        k = _ikey(it["name"], it["domain"])
        if k in found:
            continue
        same = [o for o in mine if o is not it and _ikey(o["name"], o["domain"]) == k]
        cross = sorted({o["group"] for o in same if _alnum(o["group"]) != _alnum(it["group"])})
        older = [o["t"] for o in same if o["url"] == it["url"] and o["t"] < it["t"] - 3 * 86400]
        if cross:
            found[k] = f"🔀 **{_md(_trim(it['name'], 50))}** · {_md(it['group'])}, also {_md(', '.join(cross))}"
        elif older:
            found[k] = f"🔁 **{_md(_trim(it['name'], 50))}** · relisted on {_md(it['site'])} (first <t:{min(older)}:D>)"
    # 3. ransomware.live search by website (cached), brief countries first
    if rl_enabled(cfg):
        cands, seen = [], set()
        local = {_alnum(n) for n in local_names}
        pool = ([(it["name"], it["domain"], it["group"]) for it in mine if it["t"] >= since]
                + [(e["n"], e["w"], e["g"]) for _, e in win])
        pool.sort(key=lambda c: _alnum(c[0]) not in local)
        for name, dom, group in pool:
            if dom and dom not in seen and _ikey(name, dom) not in found:
                seen.add(dom)
                cands.append((name, dom, group))
        for name, dom, group in cands[:BRIEF_LOOKUPS]:
            res, err = rl_search(cfg, dom, limit=10)
            if res is None:
                add_log("WARN", f"Morning brief: ransomware.live search stopped: {err}")
                break
            hits = [(str(_v(r, "group", "group_name")), _rl_epoch(_v(r, "discovered"))) for r in res
                    if dom in str(_v(r, "website")).lower() or dom in str(_v(r, "victim")).lower()]
            cross = sorted({g for g, _ in hits if g and _alnum(g) != _alnum(group)
                            and not _alnum(g).startswith(_alnum(group)) and not _alnum(group).startswith(_alnum(g))})
            older = [d for g, d in hits if d and _alnum(g) == _alnum(group) and d < since - 3 * 86400]
            k = _ikey(name, dom)
            if cross:
                found[k] = f"🔀 **{_md(_trim(name, 50))}** · {_md(group)}, also {_md(', '.join(cross))}"
            elif older:
                found[k] = f"🔁 **{_md(_trim(name, 50))}** · relisted by {_md(group)} (first <t:{min(older)}:D>)"
    return list(found.values())


def sec_coverage(cfg, claims, log_started, since):
    if not rl_enabled(cfg):
        return ["Turn on ransomware.live (⚙ › ransomware.live) to see coverage, movers and re-listings."]
    if not claims:
        return ["Collecting ransomware.live data. Coverage shows from the next poll."]
    paused = set(cfg.get("paused_urls", []))
    win = [e for e in claims.values() if e["d"] >= since]
    per = {}
    for e in win:
        per[e.get("g") or "?"] = per.get(e.get("g") or "?", 0) + 1
    covered = {g for g in per if any(u not in paused for u in monitored_sites(cfg, g))}
    n_cov = sum(per[g] for g in covered)
    pct = round(100 * n_cov / len(win)) if win else 0
    lines = [f"🌐 ransomware.live logged **{len(win)}** claim{'s' if len(win) != 1 else ''} from "
             f"**{len(per)}** group{'s' if len(per) != 1 else ''}. Your sites cover **{len(covered)}** of those "
             f"groups ({n_cov} claims, {pct}%)."]
    gaps = sorted(((n, g) for g, n in per.items() if g not in covered), reverse=True)[:4]
    if gaps:
        lines.append("Biggest gaps: " + " · ".join(f"{_md(g)} {n}" for n, g in gaps))
    rl = race_line(race_results(since))
    if rl:
        lines.append(rl)
    return lines


# ── Build + post ─────────────────────────────

def build_brief(cfg, state=None, since=None, now=None):
    now = int(now or time.time())
    since = int(since or now - 86400)
    state = state if state is not None else load_state()
    claims, log_started = claims_log() if rl_enabled(cfg) else ({}, None)
    tz = brief_tz(cfg)
    local_dt = datetime.fromtimestamp(now, tz) if tz else datetime.fromtimestamp(now)
    day = f"{local_dt:%a} {local_dt.day} {local_dt:%b}"
    cc = brief_countries(cfg)
    flags = "".join(flag(c) for c in cc) or "🌏"

    n_local, local, local_names = sec_local(cfg, state, since, claims)
    n_dl, dls = sec_deadlines(cfg, state, now)
    todo = untriaged(cfg, state)
    movers = sec_movers(cfg, state, claims, log_started, since, now)
    relist = sec_relistings(cfg, state, claims, since, now, local_names=local_names)
    cover = sec_coverage(cfg, claims, log_started, since)

    chips = [f"{flags} {n_local} new", f"⏰ {n_dl} due", f"📥 {len(todo)} to triage"]
    if relist:
        chips.append(f"🔁 {len(relist)}")
    head = {
        "title": f"☀️ Morning brief · {day}",
        "description": " · ".join(chips) + f"\nSince <t:{since}:f> (<t:{since}:R>).",
        "color": DC_RED if n_local else (DC_AMBER if (n_dl or todo) else DC_GREEN),
        "timestamp": _utc_iso(),
        "footer": _footer(),
    }
    tlines = [f"• **{_md(_trim(it['name'], 50))}** · {_md(it['site'])} · <t:{it['t']}:R>" for it in todo[:5]]
    if not _bot_can_post(cfg):
        tlines.append("_✅ Reviewed buttons need the Discord bot, so without it everything counts as untriaged._")
    sections = [
        (f"{flags} {', '.join(cc) or 'Local'} overnight ({n_local})",
         _lines_or(local, "Nothing new in your brief countries."), DC_RED if n_local else DC_GREY),
        (f"⏰ Deadlines in the next 24h ({n_dl})", _lines_or(dls, "No publication deadlines due."),
         DC_AMBER if n_dl else DC_GREY),
        (f"📥 Untriaged ({len(todo)})", _lines_or(tlines, "Nothing waiting. Everything new has been reviewed."),
         DC_AMBER if todo else DC_GREY),
        ("📈 Movers", _lines_or(movers, "No big moves, and every site is up."), DC_PURPLE if movers else DC_GREY),
        (f"🔁 Re-listings and cross-group claims ({len(relist)})",
         _lines_or(relist, "None spotted."), DC_PURPLE if relist else DC_GREY),
        ("🔭 Coverage", _lines_or(cover, "-"), DC_BLUE),
    ]
    embeds = [head] + [{"title": t, "description": d, "color": c} for t, d, c in sections]
    while sum(_embed_len(e) for e in embeds) > DC_EMBED_BUDGET:
        big = max(embeds[1:], key=lambda e: len(e["description"]))
        big["description"] = _trim(big["description"], max(80, len(big["description"]) - 200))

    comps = None
    if todo:
        comps = _components([_btn("👀", "Show untriaged", "b:list"),
                             _btn("✅", "Mark all reviewed", "B:all", style=3)])
    name = f"☀️ {day} · {flags} {n_local} · ⏰ {n_dl} · 📥 {len(todo)}"
    return {"embeds": embeds, "components": comps, "thread_name": _trim(name, 100),
            "counts": {"local": n_local, "deadlines": n_dl, "untriaged": len(todo), "relistings": len(relist)}}


def brief_channel(cfg):
    """#morning-brief: a FORUM channel the bot makes in the webmon category,
    so each day's brief is its own post. None without the bot."""
    ent = (_dc_load_rt().get("country_channels") or {}).get("_brief")
    if ent and not ent.get("archived"):
        return ent
    if not _bot_can_manage(cfg):
        return None
    gid, err = _guild_id(cfg)
    if gid:
        with _gc_lock:
            cat, err = _category(cfg, gid, SETUP_CATEGORY)
            if cat:
                ent, err = _make_channel(cfg, gid, cat, "morning-brief",
                                         "One post a day: overnight victims in your countries, deadlines, "
                                         "untriaged entries, movers, re-listings, coverage (webmon)",
                                         iconed("morning-brief"), ch_type=15)
                if ent:
                    rt = _dc_load_rt()
                    rt.setdefault("country_channels", {})["_brief"] = ent
                    _dc_save_rt(rt)
                    add_log("INFO", "Discord: created #morning-brief (forum)")
                    return ent
    add_log("WARN", f"Couldn't create #morning-brief: {err}")
    return None


def post_brief(cfg, brief):
    payload = {"embeds": brief["embeds"], "allowed_mentions": {"parse": []}}
    comps = brief["components"] if _bot_can_post(cfg) else None
    ch = brief_channel(cfg)
    if ch:
        if comps and ch.get("channel_id"):
            t, err = _dc_request("POST", f"{DISCORD_API}/channels/{ch['channel_id']}/threads",
                                 {"name": brief["thread_name"], "message": {**payload, "components": comps}},
                                 headers=_bot_headers(cfg))
            if t is not None:
                return True, "posted to #morning-brief"
            add_log("WARN", f"Bot couldn't post the brief ({err}); sending by webhook without buttons")
        if ch.get("webhook_url"):
            body = {**payload, "thread_name": brief["thread_name"],
                    "username": (cfg.get("discord_username") or "DKrypt webmon")[:80]}
            msg, err = _dc_request("POST", ch["webhook_url"], body, None, {"wait": "true"})
            if msg is None and err and "10015" in err and _repair_webhook(cfg, ch):
                msg, err = _dc_request("POST", ch["webhook_url"], body, None, {"wait": "true"})
            if msg is not None:
                return True, "posted to #morning-brief"
            return False, err
    msg, err = dc_send(cfg, "digest", payload, None, "brief", "☀️ Morning brief", components=comps)
    return msg is not None, (err or "posted to the daily digest channel (turn the bot on for #morning-brief)")


def send_brief(cfg=None, since=None, by_hand=False):
    cfg = cfg or load_config()
    if not _dc_enabled(cfg):
        return False, "Turn Discord on first"
    b = build_brief(cfg, since=since)
    if by_hand:
        b["thread_name"] = _trim("🧪 " + b["thread_name"], 100)
    ok, detail = post_brief(cfg, b)
    add_log("INFO" if ok else "ERROR", f"Morning brief: {detail}")
    return ok, detail


def maybe_send_brief(cfg=None):
    """Called every 30 s. Sends once a day, from the brief hour until 5 hours
    after it (so a webmon that was off at 7:00 still sends when it starts)."""
    cfg = cfg or load_config()
    if not (cfg.get("morning_brief_enabled") and _dc_enabled(cfg)):
        return False
    tz = brief_tz(cfg)
    now_l = datetime.now(tz) if tz else datetime.now()
    hour = int(cfg.get("morning_brief_hour", 7) or 0)
    if not (hour <= now_l.hour < hour + 5):
        return False
    today = now_l.date().isoformat()
    now = int(time.time())
    with _dc_lock:
        rt = _dc_load_rt()
        if rt.get("last_brief_date") == today:
            return False
        last = rt.get("last_brief_epoch")
        rt["last_brief_date"], rt["last_brief_epoch"] = today, now
        _dc_save_rt(rt)
    since = last if (last and 12 * 3600 <= now - int(last) <= 36 * 3600) else now - 86400
    _in_background(send_brief, cfg, since)
    return True


def ensure_feature_channels(cfg=None):
    """Make #morning-brief / #head-start as soon as they're switched on."""
    cfg = cfg or load_config()
    if not _dc_enabled(cfg):
        return
    if cfg.get("morning_brief_enabled"):
        _safe(brief_channel, cfg)
    if cfg.get("rlive_race_feed") and rl_enabled(cfg):
        if race_channel(cfg):
            _safe(update_race_board, cfg)


# ── Names from other webmon modules ──────────────────────────────
# Imported at the BOTTOM on purpose (see webmon/__init__.py).
from webmon.core import (  # noqa: E402
    _in_background, _safe, add_log, DC_AMBER, DC_BLUE, DC_GREEN, DC_GREY, DC_PURPLE, DC_RED,
    load_config, load_state, nickname_for, url_to_filename,
)
from webmon.discord_out import (  # noqa: E402
    _bot_can_post, _btn, _components, _dc_enabled, _dc_load_rt, _dc_lock, _dc_request, _dc_save_rt,
    _embed_len, _epoch, _footer, _md, _rel, _trim, _utc_iso, dc_send, DC_EMBED_BUDGET,
)
from webmon.deadlines import clean_label, DISCORD_API, entry_key, list_deadlines, parse_deadline  # noqa: E402
from webmon.rlive import _DOMAIN_RE, _v, rl_enabled, rl_search  # noqa: E402
from webmon.discord_channels import (  # noqa: E402
    _bot_can_manage, _bot_headers, _category, _gc_lock, _guild_id, _make_channel, _repair_webhook,
    iconed, SETUP_CATEGORY, site_group,
)
from webmon.records import (  # noqa: E402
    _alnum, _CC_NAME_RE, _LABELISH_RE, _PENDING_RE, _PUBLISHED_RE, _SIZE_RE, flag, record_facts,
)
from webmon.race import (  # noqa: E402
    _rl_epoch, claims_log, monitored_sites, race_channel, race_line, race_results, update_race_board,
)
