"""webmon.race: 2.6.0 head start. How much earlier webmon sees a victim than
ransomware.live does, posted to #head-start with a live scoreboard.

Also keeps the claims log: every claim ransomware.live hands webmon, kept for
35 days. The morning brief reads it too (movers, coverage, re-listings).

No extra API calls: it rides on the ransomware.live poll webmon already makes
(rl_watch_keywords, every rlive_poll_minutes).

How a race is scored, for a new claim from a group you monitor:
  ransomware.live's time = its own "discovered" time for the claim
  webmon's time          = the first time one of your sites showed the victim
                           (matched by website, or by name of 5+ characters)
  ⚡ win   webmon first by more than a minute
  🐢 loss  ransomware.live first by more than a minute
  🤝 tie   within a minute
  ❌ miss  webmon still hasn't seen it 48 hours after ransomware.live did
A victim already on your site when webmon took the site's baseline has no
"first seen" time, so it isn't raced. Nor is one webmon saw more than 3 days
before ransomware.live: that's a re-listing or a repost, not the same post.
"""

import statistics
import threading
import time
from datetime import datetime, timezone

# Needed while this module loads (core never imports anything at the top).
from webmon.core import DC_AMBER, DC_GREEN, DC_GREY, DC_RED

CLAIM_LOG_DAYS = 35
RACE_WINDOW = 48 * 3600     # how long webmon gets before a claim counts as a miss
RACE_TIE = 60               # within a minute either way is a tie
RACE_MAX_LEAD = 72 * 3600   # webmon seeing it earlier than this = a re-listing, not a race
RACE_RESULTS_LIMIT = 3000
_race_lock = threading.RLock()

RESULT_STYLE = {
    "win": ("⚡", "webmon first by {d}", DC_GREEN),
    "loss": ("🐢", "ransomware.live first by {d}", DC_AMBER),
    "tie": ("🤝", "Same time (within a minute)", DC_GREY),
    "miss": ("❌", "Missed: webmon hasn't seen it in 48h", DC_RED),
}


# ── Claims log ───────────────────────────────

def _rl_epoch(value):
    """ransomware.live times ('2026-12-05 14:32:11.123456', ISO, or a date) as epoch.
    Times without a zone are UTC."""
    s = str(value or "").strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace(" ", "T").replace("Z", "+00:00"))
    except ValueError:
        try:
            dt = datetime.strptime(s[:10], "%Y-%m-%d")
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def claim_id(v):
    """Same id the all-claims feed uses."""
    return str(_v(v, "id") or f"{_v(v, 'victim')}@{_v(v, 'group')}")


def log_claims(victims):
    """Add new claims to the log. Returns (new [(id, entry)], first_run).
    first_run: the log was empty, so these are a backlog, not new claims."""
    now = int(time.time())
    with _race_lock:
        st = _rl_load()
        log = st.setdefault("claims", {})
        first_run = "log_started" not in st
        st.setdefault("log_started", now)
        fresh = []
        for v in victims or []:
            cid = claim_id(v)
            if cid in log:
                continue
            e = {
                "n": str(_v(v, "victim", "post_title"))[:200],
                "g": str(_v(v, "group", "group_name"))[:80],
                "w": str(_v(v, "website")).strip().lower().replace("www.", "")[:120],
                "c": str(_v(v, "country")).strip().upper()[:2],
                "s": str(_v(v, "activity"))[:80],
                "l": str(_v(v, "permalink"))[:300],
                "d": _rl_epoch(_v(v, "discovered")) or now,
                "p": now,
            }
            log[cid] = e
            fresh.append((cid, e))
        cutoff = now - CLAIM_LOG_DAYS * 86400
        for k in [k for k, e in log.items() if e.get("p", 0) < cutoff]:
            log.pop(k, None)
        _rl_save(st)
    return fresh, first_run


def claims_log():
    """(claims {id: entry}, epoch the log started or None)."""
    st = _rl_load()
    return st.get("claims") or {}, st.get("log_started")


# ── Matching claims to your sites ────────────

def monitored_sites(cfg, group):
    """Your sites that belong to a ransomware.live group name (by group name or
    nickname, ignoring case and punctuation: "INC Ransom" = "incransom")."""
    g = _alnum(group)
    if len(g) < 3:
        return []
    out = []
    for u in cfg.get("urls", []):
        for name in (site_group(cfg, u), nickname_for(cfg, u)):
            n = _alnum(name)
            if len(n) >= 3 and (n == g or n.startswith(g) or g.startswith(n)):
                out.append(u)
                break
    return out


def _matches(text, name, dom):
    t = (text or "").lower()
    return bool((dom and dom in t) or (len(name) >= 5 and name in t))


def webmon_first_seen(state, cfg, e):
    """When one of your sites first showed this victim.
    Returns (epoch, site nickname), ("baseline", nickname) if it was already
    there when the site's baseline was taken, or None."""
    name = (e.get("n") or "").strip().lower()
    dom = (e.get("w") or "").strip().lower()
    best = None
    for u, s_ in (state or {}).items():
        for h in (s_ or {}).get("history") or []:
            if any(_matches(b, name, dom) for b in h.get("added") or []):
                t = _epoch(h.get("ts"))
                if t and (best is None or t < best[0]):
                    best = (t, nickname_for(cfg, u))
    if best:
        return best
    for u in cfg.get("urls", []):
        if any(_matches(load_text_snapshot(a), name, dom) for a in (u, backup_of(cfg, u)) if a):
            return ("baseline", nickname_for(cfg, u))
    return None


def _site_trouble(cfg, state, hashes):
    """Why a monitored site may have missed something (paused / failing)."""
    paused = set(cfg.get("paused_urls", []))
    notes = []
    for u in cfg.get("urls", []):
        if url_to_filename(u)[:12] not in hashes:
            continue
        s_ = state.get(u) or {}
        if u in paused:
            notes.append(f"{nickname_for(cfg, u)} is paused")
        elif s_.get("down_alerted") or s_.get("fail_streak"):
            notes.append(f"{nickname_for(cfg, u)} was failing checks")
    return "; ".join(notes)


# ── Scoring ──────────────────────────────────

def _result(cid, e, kind, seen=None, site="", why=""):
    lead = (e["d"] - seen) if isinstance(seen, int) else None
    return {"id": cid, "n": e.get("n"), "g": e.get("g"), "l": e.get("l"), "w": e.get("w"),
            "r": kind, "lead": lead, "d": e["d"], "seen": seen if isinstance(seen, int) else None,
            "site": site, "why": why, "t": int(time.time())}


def _score(cid, e, seen):
    t, site = seen
    lead = e["d"] - t
    kind = "win" if lead > RACE_TIE else ("loss" if lead < -RACE_TIE else "tie")
    return _result(cid, e, kind, t, site)


def race_after_poll(cfg, victims):
    """Called after each ransomware.live poll: log the claims, then score
    new claims and any still waiting. Posts the results and the board."""
    fresh, first_run = log_claims(victims)
    if not cfg.get("rlive_race_feed"):
        return 0
    now = int(time.time())
    state = load_state()
    results = []
    with _race_lock:
        st = _rl_load()
        race = st.setdefault("race", {})
        pending = race.setdefault("pending", {})
        race.setdefault("started", now)
        new_ids = set()
        if not first_run:
            # fresh = claims new to the log since the last poll. An old claim
            # surfacing late isn't a race.
            for cid, e in fresh:
                if now - e["d"] > RACE_WINDOW:
                    continue
                sites = monitored_sites(cfg, e["g"])
                if not sites:
                    continue
                seen = webmon_first_seen(state, cfg, e)
                if seen and (seen[0] == "baseline" or e["d"] - seen[0] > RACE_MAX_LEAD):
                    continue
                new_ids.add(cid)
                if seen:
                    results.append(_score(cid, e, seen))
                else:
                    pending[cid] = {**e, "sites": [url_to_filename(u)[:12] for u in sites]}
        for cid, e in list(pending.items()):
            if cid in new_ids and cid not in [r["id"] for r in results]:
                continue                      # just added: give webmon a chance
            seen = webmon_first_seen(state, cfg, e)
            if seen and (seen[0] == "baseline" or e["d"] - seen[0] > RACE_MAX_LEAD):
                pending.pop(cid, None)
            elif seen:
                results.append(_score(cid, e, seen))
                pending.pop(cid, None)
            elif now - e["d"] > RACE_WINDOW:
                results.append(_result(cid, e, "miss", why=_site_trouble(cfg, state, set(e.get("sites") or []))))
                pending.pop(cid, None)
        race["results"] = (race.get("results") or []) + results
        race["results"] = race["results"][-RACE_RESULTS_LIMIT:]
        _rl_save(st)
    for r in results:
        add_log("INFO", f"🏁 Head start: {r['r']} on {r['n']} ({r['g']})"
                        + (f", {_fmt_duration(abs(r['lead']))}" if r.get("lead") is not None else ""))
    if results and _dc_enabled(cfg):
        _safe(post_race_results, cfg, results)
        _safe(update_race_board, cfg)
    return len(results)


def race_results(since=0):
    return [r for r in ((_rl_load().get("race") or {}).get("results") or []) if r.get("t", 0) >= since]


def race_summary(results):
    """Counts and medians for a list of results."""
    c = {k: sum(1 for r in results if r["r"] == k) for k in RESULT_STYLE}
    wins = [r["lead"] for r in results if r["r"] == "win" and r.get("lead") is not None]
    losses = [-r["lead"] for r in results if r["r"] == "loss" and r.get("lead") is not None]
    scored = c["win"] + c["loss"] + c["miss"]
    return {
        **c, "scored": scored,
        "rate": round(100 * c["win"] / scored) if scored else None,
        "median_win": int(statistics.median(wins)) if wins else None,
        "median_loss": int(statistics.median(losses)) if losses else None,
        "best": max((r for r in results if r["r"] == "win"), key=lambda r: r["lead"] or 0, default=None),
    }


def race_line(results):
    """One line for the morning brief, or '' if nothing was raced."""
    s = race_summary(results)
    if not (s["scored"] or s["tie"]):
        return ""
    bits = [f"webmon first on **{s['win']} of {s['scored']}**" if s["scored"] else "no decided races"]
    if s["median_win"] is not None:
        bits.append(f"median {_fmt_duration(s['median_win'])} ahead")
    if s["loss"]:
        bits.append(f"🐢 {s['loss']} behind")
    if s["miss"]:
        bits.append(f"❌ {s['miss']} missed")
    return "🏁 Head start: " + " · ".join(bits)


# ── #head-start ──────────────────────────────

def race_channel(cfg):
    """#head-start, made by the bot in the webmon category; else the digest webhook."""
    ent = (_dc_load_rt().get("country_channels") or {}).get("_race")
    if ent and not ent.get("archived"):
        return ent
    if _bot_can_manage(cfg):
        gid, err = _guild_id(cfg)
        if gid:
            with _gc_lock:
                cat, err = _category(cfg, gid, SETUP_CATEGORY)
                if cat:
                    ent, err = _make_channel(cfg, gid, cat, "head-start",
                                             "How much earlier webmon sees a victim than ransomware.live (webmon)",
                                             iconed("head-start"))
                    if ent:
                        rt = _dc_load_rt()
                        rt.setdefault("country_channels", {})["_race"] = ent
                        _dc_save_rt(rt)
                        _dc_post_to(cfg, ent, {"content": (
                            "🏁 webmon vs ransomware.live. When a group you monitor posts a victim, this "
                            "channel shows who saw it first: ⚡ webmon, 🐢 ransomware.live, 🤝 within a "
                            "minute, ❌ webmon missed it (48h). ransomware.live's own \"discovered\" time "
                            "is used, so its 30-minute polling doesn't count against it. The pinned "
                            "scoreboard is kept up to date.")})
                        return ent
        add_log("WARN", f"Couldn't create #head-start: {err}")
    hook = _dc_hook(cfg, "digest")
    return {"webhook_url": hook} if hook else None


def _result_embed(r):
    icon, title, color = RESULT_STYLE[r["r"]]
    d = _fmt_duration(abs(r["lead"])) if r.get("lead") is not None else ""
    lines = [f"**{_md(r.get('g'))}**" + (f" · 🌐 {_md(r['w'])}" if r.get("w") else "")]
    if r.get("seen"):
        lines.append(f"👁️ webmon: **{_md(r.get('site'))}** <t:{r['seen']}:f>")
    lines.append(f"🌐 ransomware.live: <t:{r['d']}:f>")
    if r.get("why"):
        lines.append(f"⚠️ {_md(r['why'])}")
    e = {"title": _trim(f"{icon} {r.get('n')}", 256), "description": "\n".join(lines),
         "color": color, "footer": {"text": title.format(d=d)}}
    if r.get("l"):
        e["url"] = r["l"]
    return e


def post_race_results(cfg, results):
    if not cfg.get("rlive_race_losses", True):
        results = [r for r in results if r["r"] == "win"]
    if not results:
        return 0
    ch = race_channel(cfg)
    if not ch:
        return 0
    for i in range(0, len(results), 10):
        chunk = results[i:i + 10]
        s = race_summary(chunk)
        head = " · ".join(f"{RESULT_STYLE[k][0]} {s[k]}" for k in RESULT_STYLE if s[k])
        best = s["best"]
        if best:
            head += f" · best: **{_md(_trim(best['n'], 40))}** {_fmt_duration(best['lead'])} ahead"
        _dc_post_to(cfg, ch, {"content": _trim(f"🏁 {head}", 300),
                              "embeds": [_result_embed(r) for r in chunk]})
    return len(results)


def build_race_board(now=None):
    now = now or int(time.time())
    allr = race_results(now - 30 * 86400)
    week = [r for r in allr if r["t"] >= now - 7 * 86400]
    pending = len(((_rl_load().get("race") or {}).get("pending") or {}))

    def block(label, rs):
        s = race_summary(rs)
        if not (s["scored"] or s["tie"]):
            return f"**{label}:** nothing raced yet"
        out = [f"**{label}:** ⚡ {s['win']} · 🐢 {s['loss']} · 🤝 {s['tie']} · ❌ {s['miss']}"
               + (f" · **{s['rate']}%** first" if s["rate"] is not None else "")]
        if s["median_win"] is not None:
            out.append(f"Median head start {_fmt_duration(s['median_win'])}")
        if s["median_loss"] is not None:
            out.append(f"Median behind {_fmt_duration(s['median_loss'])}")
        if s["best"]:
            out.append(f"Best: **{_md(_trim(s['best']['n'], 50))}** ({_md(s['best']['g'])}), "
                       f"{_fmt_duration(s['best']['lead'])} ahead")
        return "\n".join(out)

    by_group = {}
    for r in allr:
        by_group.setdefault(r.get("g") or "?", []).append(r)
    rows = []
    for g, rs in sorted(by_group.items(), key=lambda kv: -len(kv[1]))[:15]:
        s = race_summary(rs)
        rows.append(f"**{_md(g)}** ⚡{s['win']} 🐢{s['loss']} ❌{s['miss']}"
                    + (f" · median +{_fmt_duration(s['median_win'])}" if s["median_win"] is not None else ""))
    desc = [block("Last 7 days", week), "", block("Last 30 days", allr)]
    if rows:
        desc += ["", "**By group (30 days)**"] + rows
    if pending:
        desc += ["", f"⏳ {pending} claim{'s' if pending != 1 else ''} waiting for webmon (up to 48h)"]
    s7 = race_summary(week)
    return {
        "title": "🏁 Head start: webmon vs ransomware.live",
        "description": _trim("\n".join(desc), 4000),
        "color": DC_GREEN if (s7["rate"] or 0) >= 50 else (DC_AMBER if s7["scored"] else DC_GREY),
        "footer": {"text": "Uses ransomware.live's own discovered time · edited after every race"},
        "timestamp": _utc_iso(),
    }


def update_race_board(cfg=None):
    cfg = cfg or load_config()
    if not _dc_enabled(cfg):
        return False, "Discord off"
    ch = race_channel(cfg)
    if not ch or not ch.get("webhook_url"):
        return False, "No #head-start channel (turn the bot on, or set a daily digest webhook)"
    hook = ch["webhook_url"].rstrip("/")
    payload = {"embeds": [build_race_board()]}
    with _dc_lock:
        rt = _dc_load_rt()
        b = rt.get("race_board") or {}
        if b.get("hook") == url_to_filename(hook) and b.get("id"):
            msg, err = dc_edit(hook, b["id"], payload)
            if msg is not None:
                return True, "updated"
        msg, err = _dc_request("POST", hook, {**payload, "username": (cfg.get("discord_username") or "DKrypt webmon")[:80]},
                               None, {"wait": "true"})
        if msg is None:
            return False, err
        rt = _dc_load_rt()
        rt["race_board"] = {"hook": url_to_filename(hook), "id": msg.get("id")}
        _dc_save_rt(rt)
    if ch.get("channel_id") and _bot_headers(cfg):
        _dc_request("PUT", f"{DISCORD_API}/channels/{ch['channel_id']}/pins/{msg.get('id')}",
                    None, headers=_bot_headers(cfg), give_up_over=5)
    return True, "posted (pinned if the bot can pin)"


# ── Names from other webmon modules ──────────────────────────────
# Imported at the BOTTOM on purpose (see webmon/__init__.py).
from webmon.core import (  # noqa: E402
    _safe, add_log, load_config, load_state, nickname_for, url_to_filename,
)
from webmon.backup import backup_of  # noqa: E402
from webmon.engine import load_text_snapshot  # noqa: E402
from webmon.discord_out import (  # noqa: E402
    _epoch, _dc_enabled, _dc_hook, _dc_load_rt, _dc_lock, _dc_request, _dc_save_rt, _fmt_duration, _md,
    _trim, _utc_iso, dc_edit,
)
from webmon.deadlines import DISCORD_API  # noqa: E402
from webmon.rlive import _dc_post_to, _rl_load, _rl_save, _v  # noqa: E402
from webmon.discord_channels import (  # noqa: E402
    _bot_can_manage, _bot_headers, _category, _gc_lock, _guild_id, _make_channel, iconed,
    SETUP_CATEGORY, site_group,
)
from webmon.records import _alnum  # noqa: E402
