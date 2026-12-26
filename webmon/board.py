"""webmon.board: 2.8 a live Discord board for one group, and batch alerts.

Some groups (2027 Dataleaks) post many victims in one go, on more than one
address. A site with a "board" name in its settings gets:

  - #<name>-board: one message, edited after every check, with totals, who is
    publishing next, the country you care about and keyword matches first, and
    buttons to list the rest (only you see the lists).
  - Batch alerts: `discord_batch_min` or more victims in one check arrive as
    ONE message, with the full list in a thread under it.

Sites with the same board name share a board, so an onion address and its
clearnet copy count each victim once. Who is on the board is kept in
BOARD_FILE; alerts and change detection don't depend on it.
"""

import json
import os
import re
import threading
from datetime import datetime

_board_lock = threading.RLock()
DAY = 86400
DUE_SLACK = 2 * 3600        # a timer has to move by more than this to count as a new deadline
SAME_TIME = 4500            # two readings of one timer are at most about an hour apart
REMIND_TOGETHER = 600       # victims due within 10 minutes of each other share a reminder
VOUCH_SECS = 3 * 3600       # how long another address's last look counts
REMOVED_KEEP_DAYS = 30
PAGE_CHARS = 3600           # one page of a list (an embed holds 4096)
LINES_PER_PAGE = 25


# ── Store ────────────────────────────────────

def _load():
    try:
        with open(BOARD_FILE) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except ValueError:
        # Never treat a damaged file as empty and save over it.
        os.replace(BOARD_FILE, BOARD_FILE + ".bad")
        add_log("WARN", f"Board file was damaged; kept as {BOARD_FILE}.bad and started again")
        return {}


def _save(data):
    tmp = BOARD_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, BOARD_FILE)


def board_of(cfg, url):
    """The board name a site belongs to, or ""."""
    if not cfg.get("discord_boards", True):
        return ""
    return str(((cfg.get("sites") or {}).get(url) or {}).get("board") or "").strip()


def board_urls(cfg, name):
    return [u for u in cfg.get("urls", []) if board_of(cfg, u) == name]


PLACES = {"AU": "Australia", "NZ": "New Zealand"}


def _homes(cfg):
    """The countries this board is about, e.g. ["AU", "NZ"]."""
    return [c for c in re.split(r"[^A-Z]+", str(cfg.get("discord_board_countries") or "AU, NZ").upper()) if len(c) == 2] or ["AU"]


def _homes_label(cfg):
    return " + ".join(_homes(cfg))


def _vid(name):
    return _alnum(name)[:60] or re.sub(r"\s+", " ", (name or "").strip().lower())[:60]


# ── Noting who is on the page ────────────────

def _narrow(v, lo, hi):
    """"42h left" only says 42 to 43 hours. Each check narrows it down; a timer
    that no longer fits is a new deadline. Returns the old one when it moved."""
    old = v.get("due")
    if old:
        a, b = max(old[0], lo), min(old[1], hi)
        if a <= b:
            v["due"] = [a, b]
            return
        if a - b <= DUE_SLACK:      # rounding: keep the newer reading, not a move
            v["due"] = [lo, hi]
            return
        v["due_moved"] = _now_epoch()
        v["due"] = [lo, hi]
        v.pop("reminded", None)
        # Two addresses that disagree would flip back and forth: say each time once.
        past = v.setdefault("due_said", [])
        known = any(abs(lo - x) <= SAME_TIME for x in past)
        v["due_said"] = [x for x in past if abs(old[0] - x) > SAME_TIME][-5:] + [old[0]]
        return None if known else old[0]
    v["due"] = [lo, hi]


def _squash(text):
    return re.sub(r"\s+", " ", (text or "").replace("|", " ")).strip().lower()


def _history_seen(state, url, cards):
    """{card number: first-seen time} from the change history, for victims that
    were already listed when the board started. 2.10.2: matched on the card's
    text, because alerts before 2.7.8 had the write-up but not the name."""
    texts = [_squash(" ".join(c["lines"])) for c in cards]
    out = {}
    for h in reversed(((state or {}).get(url) or {}).get("history") or []):
        ts = _epoch(h.get("ts"))
        gone = [_squash(b)[:40] for b in h.get("removed") or []]
        found = set()
        for b in h.get("added") or []:
            key = _squash(b)[:80]
            if len(key) >= 12 and key[:40] not in gone:       # same start removed too = an edit, not new
                found.update(i for i, t in enumerate(texts) if key in t)
        if ts and len(found) <= max(5, len(texts) * 0.6):     # nearly everyone = the page was re-read
            for i in found:
                out.setdefault(i, ts)
    return out


def board_note(cfg, url, html, scfg, items=None, state=None, rebaseline=False):
    """Record the victims on this page. items: the change's victims, for removals."""
    name = board_of(cfg, url)
    if not name:
        return
    cards = card_records(html, scfg)
    if not cards:
        return
    if not any(c["left"] or c["published"] for c in cards):
        add_log("WARN", f"{name} board: {len(cards)} victims read but no timer or PUBLISHED label on any of them")
    now, moved = _now_epoch(), {}
    with _board_lock:
        data = _load()
        b = data.setdefault(name, {"victims": {}, "pages": {}})
        vs, pages = b["victims"], b["pages"]
        # An address seen for the first time (or read in a new way) lists old
        # victims too: those aren't "new today".
        seeding = rebaseline or url not in pages
        seen = max(now, pages.get(url, 0) + 1)        # marks this look at the page
        if seeding:
            for k in list(vs):
                vs[k]["urls"].pop(url, None)
        known, on_page = None, {}
        for i, c in enumerate(cards):
            f = record_facts(c["lines"], url, now)
            k = _vid(f["name"])
            if not k:
                continue
            v = vs.get(k)
            fresh = v is None and not seeding
            if v is None:
                v = vs[k] = {"first": now if fresh else None, "urls": {}}
            elif v.pop("removed", None) and not v.pop("quiet", None):
                v["first"] = now                      # listed again
            v.pop("miss", None)
            if not v.get("first") and not v.get("looked"):
                known = _history_seen(state, url, cards) if known is None else known
                v["first"], v["looked"] = known.get(i), True
            if f["domain"]:
                on_page[f["domain"]] = k
            v.update(name=f["name"], domain=f["domain"], size=f["size"], extra=f["extra"])
            v["country"] = f["country"] or v.get("country") or ""
            v["urls"][url] = seen
            if c["left"]:
                was = _narrow(v, now + c["left"][0], now + c["left"][1])
                if was:
                    moved[k] = was
                v.pop("published", None)
            elif c["published"] and not v.get("published"):
                v["published"] = now if v.get("due") or fresh else 1     # 1: before the board knew
            elif v.get("due") and not v.get("published") and (v["due"][0] > now or v["due"][1] < now - DAY):
                v.pop("due")                          # timer taken off the card, or ran out a day ago
        pages[url] = seen
        # 2.10.2: webmon got better at a name ("Hearing" -> "Hearing Australia"):
        # same website, old name no longer on the page. One victim, not two.
        for k in list(vs):
            new = on_page.get(vs[k].get("domain"))
            if new and new != k and url in vs[k]["urls"] and vs[k]["urls"][url] != seen:
                old = vs.pop(k)
                if not old.get("removed"):
                    vs[new]["first"] = old.get("first") or (vs[new].get("first") if vs[new].get("looked") else None)
                    vs[new]["urls"] = {**old["urls"], **vs[new]["urls"]}
        for it in items or []:
            v = vs.get(_vid(it.get("name"))) if it.get("type") == "removed" else None
            if not v or v["urls"].get(url) == seen:
                continue
            v["urls"].pop(url, None)
        # 2.14.1: gone from this page? Another address only vouches for a victim
        # while it is still in webmon and was read recently: one old look at the
        # clearnet copy kept removed victims on the board for good.
        mine = set(board_urls(cfg, name))
        vouch = lambda v: any(u != url and u in mine and ts == pages.get(u) and now - ts < VOUCH_SECS
                              for u, ts in v["urls"].items())
        lost = []
        for v in vs.values():
            if seeding or v.get("removed") or v["urls"].get(url) == seen or vouch(v):
                continue
            if url in v["urls"]:                      # no removal was reported: be sure first
                v["miss"] = v.get("miss", 0) + 1
                if v["miss"] < 2:
                    continue
                lost.append(dict(v))
                v["urls"].pop(url)
            elif not any((it.get("type") == "removed" and _vid(it.get("name")) == _vid(v["name"])) for it in items or []):
                v["quiet"] = True                     # alerted earlier, or only ever on the other address
            v["removed"] = now
        for k in list(vs):
            if (not vs[k]["urls"] and not vs[k].get("removed")) or now - (vs[k].get("removed") or now) > REMOVED_KEEP_DAYS * DAY:
                vs.pop(k)
        _save(data)
    if moved:
        _safe(notify_moved, cfg, url, name, moved)
    if lost and cfg.get("discord_alert_removals", True):
        lost.sort(key=lambda v: (v.get("country") not in _homes(cfg), v["name"].lower()))
        add_log("ALERT", f"🗑️ {name}: no longer listed: {_names(lost)}")
        _safe(_announce, cfg, url, f"🗑️ {name} · Removed · {_names(lost)}", [_line(v) for v in lost], DC_GREY, "Removed")


def _victims(cfg, name):
    """[victim] for a board, with countries filled in from ransomware.live's
    claims where the page doesn't say, and keyword matches marked."""
    with _board_lock:
        vs = [dict(v, id=k) for k, v in ((_load().get(name) or {}).get("victims") or {}).items()]
    if any(not v.get("country") for v in vs):
        by = {}
        for e in (_safe(claims_log) or ({}, None))[0].values():
            if e.get("c"):
                for key in (_alnum(e.get("n")), _alnum(e.get("w"))):
                    if len(key) >= 5:
                        by.setdefault(key, e["c"])
        for v in vs:
            if not v.get("country"):
                v["country"] = by.get(_alnum(v.get("name"))) or by.get(_alnum(v.get("domain"))) or ""
    kws = [k.strip().lower() for k in cfg.get("keywords", []) if k and k.strip()]
    for v in vs:
        text = " ".join(str(v.get(x) or "") for x in ("name", "domain", "extra")).lower()
        v["hit"] = bool(kw_hit(text, kws))
    return vs


def _due(v):
    """The earliest the victim can be published, if a timer is running."""
    return v["due"][0] if v.get("due") and not v.get("published") else None


def board_due(cfg, url, block):
    """Deadline for the ⏰ button: the timer isn't in the entry's text."""
    name = board_of(cfg, url)
    if not name:
        return None
    f = record_facts([p.strip() for p in re.split(r" \| | · ", block) if p.strip()] or [block], url)
    with _board_lock:
        v = ((_load().get(name) or {}).get("victims") or {}).get(_vid(f["name"]))
    due = _due(v) if v else None
    return due if due and due > _now_epoch() else None


def board_enrich(cfg, url, items):
    """Give alert items their timer and country; what matters most goes first."""
    name = board_of(cfg, url)
    if not name or not items:
        return items
    vs = {v["id"]: v for v in _victims(cfg, name)}
    homes, now = _homes(cfg), _now_epoch()
    out = []
    for it in items:
        v = vs.get(_vid(it.get("name"))) or {}
        it = dict(it)
        it["country"] = it.get("country") or v.get("country") or ""
        if v.get("hit"):
            it["hit"] = True
        due = _due(v) if v else None
        if it["type"] in ("new", "updated") and not it.get("deadline") and due and due > now:
            it["deadline"] = due
        out.append(it)
    last = lambda it: ("published", "new", "deadline_moved").count(it["type"]) == 0
    out.sort(key=lambda it: (last(it), not it.get("hit"), it.get("country") not in homes,
                             it["type"] != "published", it.get("deadline") or 9e12))
    return out


# ── Batch alerts ─────────────────────────────

def _short(secs):
    h = max(0, int(secs)) // 3600
    return f"{h // 24}d {h % 24}h" if h >= 48 else (f"{h}h" if h else "under 1h")


def batch_headline(cfg, url, items):
    """"🆕 2027 · 14 new · 3 AU · first publishes in 22h", or None when this
    isn't a batch on a board site."""
    name, least = board_of(cfg, url), int(cfg.get("discord_batch_min", 5) or 0)
    if not name or not least or len(items or []) < least:
        return None
    words = {"new": "new", "published": "published", "deadline_moved": "deadline moved",
             "updated": "updated", "removed": "removed"}
    counts = {t: sum(1 for it in items if it["type"] == t) for t in words}
    lead = max(counts, key=lambda t: counts[t])
    bits = [f"{n} {words[t]}" for t, n in counts.items() if n]
    live = [it for it in items if it["type"] != "removed"]
    hits = sum(1 for it in live if it.get("hit"))
    if hits:
        bits.append(f"{hits} keyword match{'es' if hits > 1 else ''}")
    for cc in _homes(cfg):
        n = sum(1 for it in live if it.get("country") == cc)
        if n:
            bits.append(f"{n} {cc}")
    due = [it["deadline"] for it in live if it.get("deadline") and it["deadline"] > _now_epoch()]
    if due:
        bits.append(f"first publishes in {_short(min(due) - _now_epoch())}")
    return f"{ITEM_STYLE[lead][0]} {name} · " + " · ".join(bits)


def _item_line(it, detail=False):
    emoji = "🚨" if it.get("hit") else ITEM_STYLE[it["type"]][0]
    bits = [f"{emoji} **{_md(_trim(it['name'], 70))}**" + (f" {flag(it.get('country'))}" if flag(it.get("country")) else "")]
    if detail and it.get("domain") and _alnum(it["domain"]) != _alnum(it["name"]):
        bits.append(_md(it["domain"]))
    if it.get("size"):
        bits.append(it["size"])
    if it.get("deadline") and it["deadline"] > _now_epoch() and it["type"] != "removed":
        bits.append(f"publishes <t:{it['deadline']}:R>")
    line = " · ".join(bits)
    if detail and it.get("extra") and it["type"] != "removed":
        line += "\n> " + _md(_trim(re.sub(r"\s+", " ", it["extra"]), 180))
    return line


def _chunks(lines, limit=PAGE_CHARS, per=LINES_PER_PAGE):
    out, cur, size = [], [], 0
    for ln in lines:
        if cur and (size + len(ln) + 1 > limit or len(cur) >= per):
            out.append(cur)
            cur, size = [], 0
        cur.append(ln)
        size += len(ln) + 1
    return out + [cur] if cur else out


def dc_notify_batch(cfg, url, items, head):
    """One message for the whole drop; the full list goes in a thread under it
    (silently), so the phone buzzes once."""
    name = board_of(cfg, url)
    lines = [_item_line(it) for it in items[:15]]
    if len(items) > 15:
        lines.append(f"…and {len(items) - 15} more in the full list")
    ent = (_dc_load_rt().get("boards") or {}).get(_slug(name)) or {}
    if ent.get("channel_id"):
        lines += ["", f"📌 Board: <#{ent['channel_id']}>"]
    embed = {"title": _trim(f"{nickname_for(cfg, url)}: {len(items)} changes in one go", 256),
             "description": _trim("\n".join(lines), 4000), "color": ITEM_STYLE[items[0]["type"]][2],
             "timestamp": _utc_iso(), "footer": _footer()}
    if url.startswith("http"):
        embed["url"] = url
    payload = {"content": head, "embeds": [embed]}
    comps = _components(_list_buttons(cfg, name)[:3] + [_btn("⏸️", "Pause site", f"p:{url_to_filename(url)[:12]}")]) \
        if _bot_can_post(cfg) else None
    tkey, tname = _site_thread(cfg, url)
    msg, err = dc_send(cfg, "site", dict(payload), None, tkey, tname, components=comps)
    target, group = msg, False
    if cfg.get("discord_group_channels"):
        gmsg, gerr = _safe(dc_send_group_copy, cfg, url, dict(payload), None, comps) or (None, "error")
        if gmsg is not None:
            target, group = gmsg, True            # the full list goes in the group's own channel
        elif gerr != "off":
            add_log("WARN", f"Group channel copy not sent: {gerr}")
    if target is None:
        return False, err or "error"

    thread = None
    forum = not group and _dc_is_forum(cfg, _dc_hook(cfg, "site"))
    if _bot_can_manage(cfg) and target.get("channel_id") and target.get("id") and not forum:
        title = push_text(re.sub(r"^\S+\s", "", head).split(" · first ")[0])
        thread, terr = _dc_request("POST", f"{DISCORD_API}/channels/{target['channel_id']}/messages/{target['id']}/threads",
                                   {"name": _trim(f"{title} · {datetime.now():%d %b}", 100), "auto_archive_duration": 10080},
                                   headers=_bot_headers(cfg))
        if thread is None:
            add_log("WARN", f"Couldn't open a thread for the full list ({terr}); posted under the alert instead")
    files = _dc_screenshot_files(cfg, url)[0] if cfg.get("discord_screenshots", True) else []
    pages = _chunks([_item_line(it, True) for it in items])
    for i, page in enumerate(pages):
        body = {"embeds": [{"title": f"Full list ({len(items)})" + (f" · {i + 1}/{len(pages)}" if len(pages) > 1 else ""),
                            "description": _trim("\n".join(page), 4096), "color": DC_GREY}],
                "flags": DC_SILENT, "allowed_mentions": {"parse": []}}
        pics = files if i == len(pages) - 1 else None
        if thread and thread.get("id"):
            m, e = _dc_request("POST", f"{DISCORD_API}/channels/{thread['id']}/messages", body, pics, None, _bot_headers(cfg))
        elif group:
            m, e = dc_send_group_copy(cfg, url, body, pics)
        else:
            m, e = dc_send(cfg, "site", body, pics, tkey, tname)
        if m is None:
            add_log("WARN", f"Full list for {name} not sent in full: {e}")
            break
    return msg is not None or group, (err or f"batch of {len(items)} sent")


# ── Deadline alerts (2.12) ───────────────────

def _watched(cfg, name):
    """Listed victims you'd want a ping about: your countries and keyword matches."""
    homes = _homes(cfg)
    return [v for v in _victims(cfg, name) if not v.get("removed") and not v.get("published")
            and (v.get("hit") or v.get("country") in homes)]


def _names(vs):
    return ", ".join(v["name"] for v in vs[:3]) + (f" +{len(vs) - 3} more" if len(vs) > 3 else "")


def _announce(cfg, url, head, lines, color, who="Deadline"):
    """One short alert, to the same places as this site's other alerts."""
    embed = {"description": _trim("\n".join(lines), 4000), "color": color, "footer": _footer(), "timestamp": _utc_iso()}
    payload = {"content": head, "embeds": [embed], "username": who}
    comps = _components([_btn("🔍", "Check site now", f"c:{url_to_filename(url)[:12]}")]) if _bot_can_post(cfg) else None
    sent = False
    if _dc_enabled(cfg):
        tkey, tname = _site_thread(cfg, url)
        msg, err = dc_send(cfg, "site", dict(payload), None, tkey, tname, components=comps)
        sent = msg is not None
        if cfg.get("discord_group_channels"):
            gmsg, _ = _safe(dc_send_group_copy, cfg, url, dict(payload), None, comps) or (None, None)
            sent = sent or gmsg is not None
        if not sent:
            add_log("ERROR", f"Discord deadline alert FAILED: {err}")
    if cfg.get("telegram_enabled"):
        plain = [re.sub(r"<t:(\d+):\w>", lambda m: datetime.fromtimestamp(int(m[1])).strftime("%a %d %b %H:%M"), x)
                 for x in lines]
        text = "\n".join([f"<b>{_tg_escape(head)}</b>", ""] + [_tg_escape(push_text(x)) for x in plain])
        sent = send_telegram(cfg, text[:3900])[0] or sent
    return sent


def _tracked(v):
    """⏰ deadlines set by hand for this victim."""
    key = _squash(v["name"])
    return [d for d in list_deadlines(include_done=False)
            if len(key) >= 3 and _squash(d.get("block")).startswith(key)]


def notify_moved(cfg, url, name, moved):
    """The group changed a timer. moved: {victim id: the old time}."""
    urls = set(board_urls(cfg, name))
    for v in _victims(cfg, name):
        if v["id"] in moved:
            for d in _tracked(v):             # a reminder set by hand follows the new time
                if d.get("url") in urls:
                    add_deadline(d["url"], d["block"], v["due"][0], added_by=d.get("added_by") or "webmon")
    if not cfg.get("discord_board_deadline_alerts", True):
        return
    mine = {v["id"] for v in _watched(cfg, name)}         # 2.15: and any post watched with ⏰
    vs = sorted((v for v in _victims(cfg, name) if v["id"] in moved and v.get("due") and not v.get("removed")
                 and (v["id"] in mine or _tracked(v))), key=_soonest)
    if not vs:
        return
    later = [v["due"][0] > moved[v["id"]] for v in vs]
    what = "extended" if all(later) else ("cut short" if not any(later) else "changed")
    lines = []
    for v, up in zip(vs, later):
        was, due = moved[v["id"]], v["due"][0]
        lines.append(f"{_line(v)} · {'extended' if up else 'cut short'} by about {_short(abs(due - was) + 1800)}\n"
                     f"<t:{was}:f> → **<t:{due}:f>** · <t:{due}:R>")
    add_log("ALERT", f"⏰ {name}: deadline {what}: {_names(vs)}")
    _announce(cfg, url, f"⏰ {name} · Deadline {what} · {_names(vs)}", lines, DC_AMBER)


def board_reminders(cfg=None):
    """1 hour before a watched victim is due: one alert for all due together."""
    cfg = cfg or load_config()
    if not cfg.get("discord_board_reminders", True):
        return
    now, paused = _now_epoch(), set(cfg.get("paused_urls", []))
    for name in dict.fromkeys(board_of(cfg, u) for u in cfg.get("urls", [])):
        urls = [u for u in board_urls(cfg, name) if u not in paused] if name else []
        if not urls:
            continue
        near = [v for v in _watched(cfg, name) if v.get("due") and not v.get("reminded")
                and v["due"][0] - 3600 - REMIND_TOGETHER <= now < v["due"][1]]
        if not any(v["due"][0] - 3600 <= now for v in near):
            continue
        # One set by hand with ⏰ for the same time already reminds you.
        ask = [v for v in near if not any(abs(d["due"] - v["due"][0]) <= DUE_SLACK for d in _tracked(v))]
        ok = True
        if ask:
            ask.sort(key=_soonest)
            url = next((u for u in urls if u in ask[0]["urls"]), urls[0])
            soon = ask[0]["due"][0] - now
            left = "1 hour left" if soon > 2400 else "Under 1 hour left"
            add_log("ALERT", f"⏰ {name}: {left}: {_names(ask)}")
            ok = _announce(cfg, url, f"⏰ {name} · {left} · {_names(ask)}",
                           [f"{_line(v)} · could publish from <t:{v['due'][0]}:t> · <t:{v['due'][0]}:R>" for v in ask], DC_RED)
        with _board_lock:
            data = _load()
            vs = (data.get(name) or {}).get("victims") or {}
            for v in near:
                if v["id"] in vs:
                    tries = vs[v["id"]]["remind_tries"] = 0 if ok else int(vs[v["id"]].get("remind_tries") or 0) + 1
                    if ok or tries >= 3:
                        vs[v["id"]]["reminded"] = now
                        vs[v["id"]].pop("remind_tries", None)
            _save(data)


# ── The board ────────────────────────────────

def _line(v, when=None):
    bits = [("🚨 " if v.get("hit") else "") + f"**{_md(_trim(v['name'], 60))}**"
            + (f" {flag(v.get('country'))}" if flag(v.get("country")) else "")]
    if when:
        bits.append(when)
    return " · ".join(bits)


def _status(v):
    now, due = _now_epoch(), _due(v)
    if v.get("removed"):
        return f"🗑️ removed <t:{v['removed']}:R>"
    if v.get("published"):
        return "📂 published" + (f" <t:{v['published']}:R>" if v["published"] > 1 else "")
    if due and due <= now < v["due"][1]:
        return "⌛ any minute now"
    if due:
        return f"⏳ <t:{due}:R>" if due > now else f"⌛ was due <t:{due}:R>"
    return f"listed <t:{v['first']}:R>" if v.get("first") else ""


def _soonest(v):
    """Sort: timers first (soonest on top), then no timer, then published."""
    return (2 if v.get("published") else (0 if _due(v) else 1), _due(v) or 0, -(v.get("first") or 0), v["name"].lower())


def _views(cfg, vs):
    """{view: (title, victims)}: the lists behind the buttons."""
    now, homes = _now_epoch(), _homes(cfg)
    live = [v for v in vs if not v.get("removed")]
    newest = sorted(live, key=lambda v: -(v.get("first") or 0))
    return {
        "new": ("🆕 New in the last 7 days", [v for v in newest if (v.get("first") or 0) > now - 7 * DAY]),
        "due": ("⏳ Publishing soon", sorted((v for v in live if _due(v)), key=_soonest)),
        "home": (" ".join(map(flag, homes)) + " " + _homes_label(cfg), sorted((v for v in live if v.get("country") in homes), key=_soonest)),
        "all": ("📋 All victims", sorted(live, key=lambda v: v["name"].lower())),
        "gone": ("🗑️ Removed", sorted((v for v in vs if v.get("removed")), key=lambda v: -v["removed"])),
        "hits": ("🚨 Keyword matches", sorted((v for v in live if v.get("hit")), key=_soonest)),
    }


def _list_buttons(cfg, name):
    s = _slug(name)
    return [_btn("🆕", "New", f"b:new:{s}:0"), _btn("⏳", "Publishing soon", f"b:due:{s}:0"),
            _btn(flag(_homes(cfg)[0]), _homes_label(cfg), f"b:home:{s}:0"),
            _btn("📋", "All victims", f"b:all:{s}:0"), _btn("🔍", "Check now", f"b:check:{s}:0")]


def _span(secs):
    """What Discord shows for a time this far off, so victims that would show the
    same words ("in 6 days") share one heading."""
    secs = abs(secs)
    if secs < 22 * 3600:
        return "h", round(secs / 3600)
    return "d", 1 if secs < 36 * 3600 else round(secs / DAY)


def _grouped(vs, when, cap=1500):
    """Victims under their shared time, one name per line (2.14):
        in 6 days
        🇦🇺 Amana Living
        🇦🇺 Warrigal
    vs is in display order. Returns (text, the victims that fitted)."""
    now, groups = _now_epoch(), []
    for v in vs:
        t = when(v)
        soon = _due(v) == t and t <= now
        key = ("now", now < v["due"][1]) if soon else (t > now, _span(t - now))
        if not groups or groups[-1][0] != key:
            words = ("any minute now" if key[1] else "was due <t:%d:R>" % t) if soon else f"<t:{t}:R>"
            groups.append((key, words, []))
        groups[-1][2].append(v)
    blocks, shown, size = [], [], 0
    for _, words, members in groups:
        rows, full = [], False
        for v in members:
            text = f"{flag(v.get('country'))} {_md(_trim(v['name'], 60))}".strip() + (" 🚨" if v.get("hit") else "")
            if size + len(text) + 40 > cap:
                full = True
                break
            rows.append(text)
            size += len(text) + 1
            shown.append(v)
        if rows:
            size += len(words) + 6
            blocks.append("\n".join([f"**{words}**"] + rows))
        if full:
            break
    if len(vs) > len(shown):
        blocks.append(f"…and {len(vs) - len(shown)} more")
    return "\n\n".join(blocks), shown


def build_board(cfg, name, state):
    """The board message: a list of embeds, one box per section (2.13)."""
    vs, now = _victims(cfg, name), _now_epoch()
    views = _views(cfg, vs)
    live = views["all"][1]
    first = lambda days: sum(1 for v in live if (v.get("first") or 0) > now - days * DAY)
    paused = set(cfg.get("paused_urls", []))
    sites, down = [], 0
    for u in board_urls(cfg, name):
        s = state.get(u) or {}
        checks = s.get("checks") or []
        up = checks[-1].get("up") if checks else None
        down += up is False and u not in paused
        icon = "⏸️" if u in paused else ("⚪" if up is None else ("🟢" if up else "🔴"))
        kind = "Onion" if ".onion" in u else "Clearnet"
        sites.append(f"{icon} {kind} · checked {_rel(s.get('last_checked'))}")
    # "due" timers that already ran out stay on the list until the page changes
    due = views["due"][1]
    gone7 = sum(1 for v in views["gone"][1] if v["removed"] > now - 7 * DAY)
    n_pub = sum(1 for v in live if v.get("published"))
    stats = [f"**{len(live)}** listed · **{len(due)}** counting down · **{n_pub}** published",
             f"**{first(1)}** new today · **{first(7)}** this week" + (f" · **{gone7}** removed" if gone7 else "")]
    mine, label = views["home"][1], _homes_label(cfg)
    # 2.11: the board is about your countries; everyone else is behind the buttons
    latest = sorted((v for v in mine if v.get("first")), key=lambda v: -v["first"])
    soon = [v for v in mine if _due(v)]
    new_text, new_shown = _grouped(latest, lambda v: v["first"])
    soon_text, soon_shown = _grouped(soon, _due)
    shown = {v["id"] for v in new_shown + soon_shown}
    # Keyword matches carry a 🚨 in the lists; the box is for those not in them.
    hits = [v for v in views["hits"][1] if v["id"] not in shown]

    boxes = [{"title": f"📌 {_md(name)}", "description": "\n".join(sites + stats),
              "color": DC_AMBER if down else DC_GREEN}]
    if hits:
        lines = [_line(v, _status(v)) for v in hits[:10]] + ([f"…and {len(hits) - 10} more"] if len(hits) > 10 else [])
        boxes.append({"title": f"🚨 Keyword matches ({len(hits)})", "description": "\n".join(lines), "color": DC_RED})
    boxes.append({"title": f"🆕 Latest {label}", "description": new_text or "Nothing new", "color": DC_BLUE})
    boxes.append({"title": f"⏳ Publishing next {label}", "description": soon_text or "No timers running", "color": DC_AMBER})
    totals = []
    for cc in _homes(cfg):
        here = [v for v in mine if v.get("country") == cc]
        totals.append(f"{flag(cc)} **{len(here)}** listed · **{sum(1 for v in here if _due(v))}** counting down"
                      f" · **{sum(1 for v in here if v.get('published'))}** published")
    boxes.append({"title": f"📊 Total {label}", "description": "\n".join(totals), "color": DC_GREY})
    if gone7:
        lines = [_line(v, f"<t:{v['removed']}:R>") for v in views["gone"][1][:gone7][:5]]
        boxes.append({"title": f"🗑️ Removed ({gone7})", "color": DC_GREY,
                      "description": "\n".join(lines + ([f"…and {gone7 - 5} more"] if gone7 > 5 else []))})
    boxes[-1]["footer"] = {"text": f"Updates after every check · timers are to the hour · v{read_version()}"}
    boxes[-1]["timestamp"] = _utc_iso()
    return boxes


def _make_board_channel(cfg, name):
    gid, err = _guild_id(cfg)
    if not gid:
        return None, err
    cat = _category(cfg, gid, GROUP_CATEGORY)[0] if cfg.get("discord_group_channels") else None
    body = {"name": f"📌┃{_slug(name)}-board", "type": 0,
            "topic": f"Live board for {name}: who is listed, who is publishing next. Edited after every check."}
    if cat:
        body["parent_id"] = cat
    ch, err = _dc_request("POST", f"{DISCORD_API}/guilds/{gid}/channels", body, headers=_bot_headers(cfg))
    if ch is None:
        return None, _perm_hint(err)
    add_log("INFO", f"Discord: created #{_slug(name)}-board")
    return {"channel_id": ch["id"]}, None


def _save_ent(key, ent):
    with _dc_lock:
        rt = _dc_load_rt()
        boards = rt.setdefault("boards", {})
        if ent is None:
            boards.pop(key, None)
        else:
            boards[key] = ent
        _dc_save_rt(rt)


def update_board(cfg, url, state):
    """Post or edit the board of the group this site belongs to."""
    name = board_of(cfg, url)
    if not name or not _dc_enabled(cfg):
        return False, "off"
    if not _bot_can_manage(cfg):
        return False, "The board needs the Discord bot (⚙ › Discord Bot)"
    with _board_lock:
        if not (_load().get(name) or {}).get("victims"):
            return False, "nothing on the board yet"
        key, h = _slug(name), _bot_headers(cfg)
        payload = {"embeds": build_board(cfg, name, state), "components": _components(_list_buttons(cfg, name)),
                   "allowed_mentions": {"parse": []}}
        ent = (_dc_load_rt().get("boards") or {}).get(key)
        for _ in range(2):
            if not ent:
                ent, err = _make_board_channel(cfg, name)
                if not ent:
                    add_log("WARN", f"Couldn't make the {name} board: {err}")
                    return False, err
                _save_ent(key, ent)
            base = f"{DISCORD_API}/channels/{ent['channel_id']}"
            if ent.get("msg_id"):
                msg, err = _dc_request("PATCH", f"{base}/messages/{ent['msg_id']}", payload, headers=h, give_up_over=10)
                if msg is not None:
                    return True, "updated"
                if "code 10008)" not in err and "code 10003)" not in err:
                    add_log("WARN", f"Couldn't update the {name} board: {err}")
                    return False, err
                if "code 10003)" in err:           # channel deleted: make it again
                    ent = None
                    _save_ent(key, None)
                    continue
            msg, err = _dc_request("POST", f"{base}/messages", {**payload, "flags": DC_SILENT}, headers=h)
            if msg is None and "code 10003)" in err:
                ent = None
                _save_ent(key, None)
                continue
            if msg is None:
                add_log("WARN", f"Couldn't post the {name} board: {_perm_hint(err)}")
                return False, err
            ent["msg_id"] = msg.get("id")
            _save_ent(key, ent)
            _dc_request("PUT", f"{base}/pins/{msg.get('id')}", None, headers=h, give_up_over=5)
            return True, "posted"
    return False, "error"


# ── Buttons ──────────────────────────────────

def board_list(cfg, view, slug, page=0):
    """One page of a list, as a Discord message body."""
    name = next((n for n in dict.fromkeys(board_of(cfg, u) for u in cfg.get("urls", [])) if n and _slug(n) == slug), None)
    lists = _views(cfg, _victims(cfg, name)) if name else {}
    if view not in lists:
        return {"content": "That board isn't in webmon any more."}
    title, vs = lists[view]
    pages = _chunks([_line(v, _status(v)) for v in vs]) or [["Nothing here right now."]]
    page = min(max(0, page), len(pages) - 1)
    body = {"embeds": [{"title": _trim(f"{title} ({len(vs)})", 256), "description": "\n".join(pages[page]),
                        "color": DC_GREY, "footer": {"text": f"{name} · page {page + 1} of {len(pages)}"}}]}
    if len(pages) > 1:
        body["components"] = _components([
            _btn("◀️", "Back", f"b:{view}:{slug}:{page - 1}:p", disabled=page == 0),
            _btn("▶️", "Next", f"b:{view}:{slug}:{page + 1}:p", disabled=page == len(pages) - 1)])
    return body


def board_button(arg, inter_id, token, user):
    """Answer a board button. Over REST, so it needs nothing from discord.py.
    arg: "<view>:<board>:<page>[:p]"; p = a page turn (edits the same list)."""
    parts = arg.split(":")
    view, slug, page = (parts + ["", "", ""])[:3]
    turned = parts[3:] == ["p"]
    cfg = load_config()
    if view == "check":
        paused = set(cfg.get("paused_urls", []))
        urls = [u for u in cfg.get("urls", []) if board_of(cfg, u) and _slug(board_of(cfg, u)) == slug and u not in paused]
        if urls:
            start_manual_check(urls, source=f"Discord board by {user}")
        body = {"content": "⟳ Checking now. The board updates when it's done." if urls else "Every address on this board is paused."}
    else:
        body = board_list(cfg, view, slug, int(page) if page.isdigit() else 0)
    if not turned:
        body["flags"] = 64                                # only the person who clicked sees it
    _, err = _dc_request("POST", f"{DISCORD_API}/interactions/{inter_id}/{token}/callback",
                         {"type": 7 if turned else 4, "data": body}, give_up_over=2)
    if err:
        add_log("WARN", f"Board button '{view}' failed: {err}")


# ── Names from other webmon modules ──────────────────────────────
# Imported at the BOTTOM on purpose (see webmon/__init__.py).
from webmon.core import (  # noqa: E402
    _safe, add_log, BOARD_FILE, DC_AMBER, DC_BLUE, DC_GREEN, DC_GREY, DC_RED, load_config, nickname_for,
    read_version, url_to_filename,
)
from webmon.engine import card_records, start_manual_check  # noqa: E402
from webmon.records import _alnum, flag, ITEM_STYLE, record_facts  # noqa: E402
from webmon.discord_out import (  # noqa: E402
    _bot_can_post, _btn, _components, _dc_enabled, _dc_hook, _dc_is_forum, _dc_load_rt, _dc_lock,
    _dc_request, _dc_save_rt, _dc_screenshot_files, _epoch, _footer, _md, _now_epoch, _rel,
    _site_thread, _trim, _utc_iso, dc_send, DC_SILENT, push_text,
)
from webmon.deadlines import add_deadline, DISCORD_API, list_deadlines  # noqa: E402
from webmon.telegram import _tg_escape, kw_hit, send_telegram  # noqa: E402
from webmon.discord_channels import (  # noqa: E402
    _bot_can_manage, _bot_headers, _category, _guild_id, _perm_hint, _slug, dc_send_group_copy,
    GROUP_CATEGORY,
)
from webmon.race import claims_log  # noqa: E402
