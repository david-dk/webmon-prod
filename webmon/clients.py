"""webmon.clients: 2.15 Client Watch and watched posts.

Client Watch is the table on the main page: each keyword (a client), the group
you expect them on, and where they stand right now: not posted, time left,
data published, removed. Keywords only alert on NEW text; this looks at
everything listed on each page after every check.

Watched posts are the ones you press ⏰ on. The time comes from the site's own
timer (the list page, or the post's page), is read again on every check, and
the site is checked more often as the time runs out.

Kept per site: <snapshots>/<hash>.posts.json, every post on the page with its
timer. Kept in CLIENTS_FILE: each keyword's match on each site, and
ransomware.live results.
"""

import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

_cl_lock = threading.RLock()
DAY = 86400
ALL, ALL_RL = "*", "*rl"           # the two "every group" choices
REMOVED_KEEP = 30 * DAY
RL_EVERY = DAY                      # one ransomware.live search per client per day
FRESH = 1800                        # a page read this recently isn't loaded again for ⏰
# Extra checks for a watched post: (seconds left or less, seconds between checks)
FAST = ((3600, 300), (6 * 3600, 600))
FAST_AFTER = 6 * 3600               # keep the 5-minute checks going this long after the time ran out
EVENTS = 12


# ── Store ────────────────────────────────────

def _load():
    try:
        with open(CLIENTS_FILE) as f:
            data = json.load(f)
    except FileNotFoundError:
        data = {}
    except ValueError:
        os.replace(CLIENTS_FILE, CLIENTS_FILE + ".bad")
        add_log("WARN", f"Client Watch file was damaged; kept as {CLIENTS_FILE}.bad and started again")
        data = {}
    data.setdefault("hits", {})
    data.setdefault("rl", {})
    return data


def _write(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, path)


def _save(data):
    _write(CLIENTS_FILE, data)


def posts_file(addr):
    return os.path.join(SNAPSHOT_DIR, url_to_filename(addr) + ".posts.json")


def _read_index(url):
    try:
        with open(posts_file(url), encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return None


def _key(name):
    return re.sub(r"\s+", " ", (name or "").strip().lower())


# ── Reading a page's posts and their timers ──

_TIMER_ID_RE = re.compile(r"count-?_?down|timer|deadline|time-?_?(?:left|remaining)|remaining", re.I)
_TIMER_ATTR_RE = re.compile(r"count|dead|end|expir|target|publish|until|due|time", re.I)
_DUE_LINE_RE = re.compile(
    r"\b(?:left|remaining|remains|until|till|countdown|timer|deadline)\b"
    r"|\b(?:publish|unlock|leak|releas|expir|open|availab)\w*\s+in\b", re.I)
_MONEY_RE = re.compile(r"[$€£¥]|\b(?:revenue|employees|staff|size|founded|[kmgt]i?b)\b", re.I)
_DATE_RE = re.compile(r"\b\d{4}[-/.]\d{1,2}[-/.]\d{1,2}\b|\b\d{1,2}[./]\d{1,2}[./]\d{4}\b"
                      r"|\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(?:\d{1,2},?\s+)?\d{4}\b", re.I)


def _exact(value, seen):
    """A date in an attribute (data-deadline="1785373200000" or an ISO date)."""
    v = str(value or "").strip()
    if re.fullmatch(r"\d{10}|\d{13}", v):
        t = int(v[:10])
    elif re.match(r"\d{4}-\d{2}-\d{2}", v):
        try:
            d = datetime.fromisoformat(v.replace("Z", "+00:00"))
            t = int((d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp())
        except ValueError:
            t = parse_deadline(v)
    else:
        return None
    return t if t and seen - 400 * DAY < t < seen + 400 * DAY else None


def _span(text, seen):
    """(earliest, latest) the time in a timer's text can mean, or None."""
    text = re.sub(r"\s+", " ", text or "").strip()
    if not text or len(text) > 200 or _CARD_DUE_NOT_RE.search(text) or _MONEY_RE.search(text):
        return None
    if _DATE_RE.search(text):
        t = parse_deadline(text, seen)
        return (t, t + 60) if t and abs(t - seen) < 400 * DAY else None
    secs, step = 0, None
    for n, unit in _CARD_DUE_PART_RE.findall(text):
        step = _UNIT_SECS[unit[0].lower()]
        secs += int(n) * step
    m = _CARD_DUE_CLOCK_RE.search(text)
    if m:
        secs += int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3) or 0)
        step = 1 if m.group(3) else 60
    # All zeros is a timer that ended or hasn't started: it says nothing.
    if not step or not secs or secs > 400 * DAY:
        return None
    return (seen + secs, seen + secs + max(step, 60))


def _keep_timers(soup):
    """Copy each timer's text and dates onto its parent. The timers themselves
    are taken out of the page next, because they tick."""
    for el in soup.find_all(True):
        if el.name in ("html", "body"):
            continue
        ident = " ".join(el.get("class") or []) + " " + (el.get("id") or "")
        named = bool(_TIMER_ID_RE.search(ident))
        dates = [str(v) for k, v in el.attrs.items() if k.startswith("data-") and not k.startswith("data-wm")
                 and (named or _TIMER_ATTR_RE.search(k)) and isinstance(v, str)
                 and re.match(r"\d{10}(?:\d{3})?$|\d{4}-\d{2}-\d{2}", v.strip())]
        text = el.get_text(" ", strip=True) if named else ""
        if len(text) > 200:
            text = ""
        if not text and not dates:
            continue
        home = el.parent if el.parent is not None and el.parent.name not in (None, "[document]") else el
        home["data-wm-t"] = home.get("data-wm-t", "") + "\n" + "\n".join(["=" + d for d in dates] + [text])


def _timer_in(box, seen, skip_first=False):
    """((earliest, latest) or None, published) for one post's part of the page."""
    due, published = None, False
    for el in ([box] if box.get("data-wm-t") else []) + box.select("[data-wm-t]"):
        for t in el["data-wm-t"].split("\n"):
            if t.startswith("="):
                x = _exact(t[1:], seen)
                due = due or ((x, x + 60) if x and x > seen else None)
            elif t:
                due = due or _span(t, seen)
                published = published or bool(_CARD_PUBLISHED_RE.match(t))
    lines = [re.sub(r"\s+", " ", x).strip() for x in box.get_text("\n", strip=True).split("\n")]
    tries = lines + [f"{a} {b}" for a, b in zip(lines, lines[1:]) if len(a) <= 40 and len(b) <= 40]
    for x in tries:
        if due:
            break
        if len(x) <= 90 and _DUE_LINE_RE.search(x):
            due = _span(x, seen)
    published = published or any(_CARD_PUBLISHED_RE.match(x) for x in (lines[1:] if skip_first else lines))
    if due and due[1] <= seen:
        due = None if published else due
    return due, bool(published and not due)


def _boxes(groups):
    """For each post's elements, the biggest part of the page that holds no other post."""
    owners = {}
    for i, els in enumerate(groups):
        for el in els:
            for a in [el, *el.parents]:
                owners.setdefault(id(a), set()).add(i)
    out = []
    for i, els in enumerate(groups):
        box = els[0]
        for a in els[0].parents:
            if a.name in (None, "[document]") or owners[id(a)] != {i}:
                break
            box = a
        out.append(box)
    return out


def _link_of(box, els, addr):
    host = (urlparse(addr).hostname or "").lower()
    tags = [a for el in els for a in ([el] if el.name == "a" else []) + [p for p in el.parents if p.name == "a"][:1]]
    for a in tags + box.select("a[href]"):
        href = (a.get("href") or "").strip()
        if not href or href.startswith(("#", "javascript:", "mailto:")):
            continue
        try:
            full = urljoin(addr, href)
            if (urlparse(full).hostname or "").lower() == host and full.rstrip("/") != addr.rstrip("/"):
                return full
        except ValueError:
            continue
    return ""


def _api_posts(raw, scfg, seen):
    """INC's API: the exact time is in leakAt."""
    try:
        data = json.loads(raw)
    except ValueError:
        return []
    data = data.get("payload", data) if isinstance(data, dict) else data
    rows = data.get("announcements") if isinstance(data, dict) and "announcements" in data else data
    rows = rows if isinstance(rows, list) else [rows]
    if not any(isinstance(r, dict) and r.get("company") for r in rows):
        return [_post(record_facts([b], "", seen), [b], [b], None, False, "") for b in api_blocks(raw, scfg)]
    out = []
    for r in rows:
        block = (inc_list_blocks([r]) or [""])[0]
        if not block:
            continue
        lines = block.split(" | ")
        due = _exact(r.get("leakAt"), seen)
        f = record_facts(lines[:1] + lines[2:], "", seen)
        out.append(_post(f, lines, [block], (due, due + 60) if due else None, False, ""))
    return out


def _post(f, lines, blocks, due, published, link):
    return {"n": f["name"] or lines[0][:120], "t": " · ".join(lines)[:700], "b": [b[:MAX_BLOCK_CHARS] for b in blocks][:12],
            "due": list(due) if due else None, "pub": published, "h": link}


def read_posts(raw, scfg, addr, seen):
    """Every post on a page: name, text, timer, published or not, link."""
    if not raw:
        return []
    if scfg.get("api_url"):
        return _api_posts(raw, scfg, seen)
    cfg = with_profile(scfg, raw)
    if cfg.get("post_page"):                               # 2.16: one INC post; its files are the data
        blocks = post_blocks(raw)
        files = [b for b in blocks if b.startswith("File: ")]
        return [_post(record_facts(blocks[:1], addr, seen), blocks, blocks[:1], None, bool(files), "")] if blocks else []
    ignore_text = {s.strip().lower() for s in cfg.get("ignore_text", []) if s.strip()}
    rows = []                                              # (lines, blocks, elements)
    if cfg.get("block_selectors") or cfg.get("auto_cards"):
        soup = BeautifulSoup(raw, "html.parser")
        for tag in soup(["script", "style", "noscript"]):
            tag.decompose()
        _keep_timers(soup)
        for sel in ignore_selectors(cfg):
            for t in soup.select(sel):
                t.decompose()
        strip_volatile(soup, keep_timers=bool(cfg.get("auto_cards")))
        if cfg.get("block_selectors"):
            for sel in cfg["block_selectors"]:
                for el in soup.select(sel):
                    subs = [el.select_one(x) for x in cfg.get("block_fields") or []]
                    lines = [x.get_text(" ", strip=True) for x in subs if x] if subs else [el.get_text(" ", strip=True)]
                    lines = [re.sub(r"\s+", " ", x).strip() for x in lines if x.strip()]
                    if lines:
                        rows.append((lines, [" | ".join(lines)], [el]))
        else:
            roots = [el for sel in cfg.get("watch_selectors", []) for el in soup.select(sel)] or [soup]
            for el in _card_elements(roots, ignore_text):
                lines = _card_lines(el, ignore_text)
                if lines:
                    rows.append((lines, [" | ".join(lines)], [el]))
    if not rows:
        plain = {**cfg, "auto_cards": False, "block_selectors": []}
        rows = [(r["lines"], r["blocks"], r["els"]) for r in extract_records(raw, plain, prep=_keep_timers)
                if r.get("els")]
    out = []
    for (lines, blocks, els), box in zip(rows, _boxes([r[2] for r in rows])):
        f = record_facts(lines, addr, seen)
        due, published = _timer_in(box, seen, skip_first=True)
        if not due and not published and f["deadline"]:
            due = (f["deadline"], f["deadline"] + 60)
        out.append(_post(f, lines, blocks, due, published, _link_of(box, els, addr)))
    return out


def _vid(name):
    return _alnum(name)[:60]


def _merge(posts, before, now):
    """Carry timers over from the last look: "42h left" is narrowed down check
    by check, and a post whose time ran out keeps the time it had."""
    old = {_vid(p["n"]): p for p in before or [] if _vid(p["n"])}
    for p in posts:
        q = old.get(_vid(p["n"]))
        if not q:
            continue
        was = q.get("due")
        if p["due"] and was:
            v = {"due": list(was)}
            _narrow(v, *p["due"])
            p["due"] = v["due"]
        elif was and not p["pub"] and was[0] <= now + 3600:
            p["due"] = was
    return posts


def posts_of(cfg, url):
    """{"at": when, "posts": [...]} for a site, from its last good check."""
    idx = _read_index(url)
    if idx:
        return idx
    path = os.path.join(SNAPSHOT_DIR, url_to_filename(url) + ".html")
    raw = load_snapshot(url)
    if not raw:
        return {"at": 0, "posts": []}
    at = int(os.path.getmtime(path))                       # its timers count from when it was saved
    idx = {"at": at, "posts": read_posts(raw, address_cfg(cfg, url, url), url, at)}
    _write(posts_file(url), idx)
    return idx


def find_post(posts, block):
    """The post an entry belongs to: the same text, else the same name."""
    want = _normalize(clean_label(block or ""))
    if len(want) < 3:
        return None
    for p in posts:
        if any(_normalize(clean_label(b)) == want for b in p["b"] + [p["t"]]):
            return p
    f = record_facts([x.strip() for x in re.split(r" \| | · ", block) if x.strip()] or [block])
    name = _vid(f["name"])
    if len(name) >= 3:
        for p in posts:
            if _vid(p["n"]) == name:
                return p
    if len(want) >= 20:
        return next((p for p in posts if want[:80] in _normalize(p["t"])), None)
    return None


# ── After every check ────────────────────────

def note_page(cfg, url, html, scfg, addr=None):
    """Called when a check of a site ended well: list its posts, update the
    clients found on it and the posts being watched."""
    now = _now_epoch()
    posts = read_posts(html, scfg, addr or url, now)
    if not posts:
        return
    with _cl_lock:
        posts = _merge(posts, (_read_index(url) or {}).get("posts"), now)
        _write(posts_file(url), {"at": now, "posts": posts})
        cfg = load_config()                                # clients may have changed during the check
        if url not in cfg.get("urls", []):
            return
        data = _load()
        for kw in cfg.get("keywords", []):
            _note_hit(data, kw, url, posts, now, live=True)
        _save(data)
    follow(cfg, url, posts)


def _rank(p, now):
    """Most urgent first: counting down, published, time ran out, just posted."""
    due = p.get("due")
    if due and due[0] > now and not p.get("pub"):
        return (0, due[0])
    return (1, 0) if p.get("pub") else ((2, 0) if due else (3, 0))


def _matches(posts, kw):
    return [p for p in posts if kw_hit(f'{p["n"]}\n{p["t"]}', [kw])]


def _note_hit(data, kw, url, posts, now, live):
    hits = data["hits"].setdefault(_key(kw), {})
    h = hits.get(url)
    found = sorted(_matches(posts, kw), key=lambda p: _rank(p, now))
    if not found:
        if h and not h.get("removed") and live:
            h["miss"] = h.get("miss", 0) + 1
            if h["miss"] >= 2:                             # one look can be a half-loaded page
                h["removed"] = now
                _event(h, now, "No longer listed")
        return
    p = found[0]
    if h is None or h.get("removed"):
        ev = (h or {}).get("ev") or []
        h = hits[url] = {"first": now, "ev": ev}
        _event(h, now, "Listed again" if ev else "Seen on the page")
    was = h.get("due")
    if was and p["due"] and abs(p["due"][0] - was[0]) > DUE_SLACK:
        _event(h, now, "Timer extended" if p["due"][0] > was[0] else "Timer cut short")
    if p["pub"] and not h.get("pub"):
        _event(h, now, "Data published")
    h.pop("miss", None)
    h.update(n=p["n"], t=p["t"][:400], b=p["b"][0], due=p["due"], pub=p["pub"], h=p["h"], more=len(found) - 1)


def _event(h, now, text):
    h["ev"] = ([[now, text]] + (h.get("ev") or []))[:EVENTS]


def _scan_new(cfg, data):
    """Look through the pages already saved for clients added since the last check."""
    hit = False
    for kw in cfg.get("keywords", []):
        if _key(kw) in data["hits"]:
            continue
        data["hits"][_key(kw)] = {}
        for url in cfg.get("urls", []):
            _note_hit(data, kw, url, posts_of(cfg, url)["posts"], _now_epoch(), live=False)
        hit = True
    keep = {_key(k) for k in cfg.get("keywords", [])}
    for part in ("hits", "rl"):
        for k in [k for k in data[part] if k not in keep]:
            data[part].pop(k)
            hit = True
    return hit


# ── The table ────────────────────────────────

def groups_of(cfg):
    """[(label, [urls])] in the order of your site list."""
    out = {}
    for u in cfg.get("urls", []):
        g = site_group(cfg, u)
        out.setdefault(_alnum(g) or g, (g, []))[1].append(u)
    return list(out.values())


def scope_of(cfg, kw):
    return (cfg.get("client_groups") or {}).get(_key(kw)) or ALL


def _ups(state):
    """{url: did its last check work}, None = never checked."""
    out = {}
    for u, s in list((state or {}).items()):
        checks = (s or {}).get("checks") or []
        out[u] = bool(checks[-1].get("up")) if checks else (True if (s or {}).get("hash") else None)
    return out


def _status(h, now):
    due = h.get("due")
    if h.get("removed"):
        return "removed"
    if h.get("pub"):
        return "published"
    if due:
        return "left" if due[0] > now else "ended"
    return "posted"


ORDER = {"left": 0, "published": 1, "ended": 2, "posted": 3, "blind": 4, "removed": 5, "none": 6}


def _rl_hit(cfg, data, kw):
    """The newest ransomware.live claim for a client: from the feed webmon
    already logs, or its own daily search."""
    best = (data["rl"].get(_key(kw)) or {}).get("hit")
    for e in (_safe(claims_log) or ({}, None))[0].values():
        if kw_hit(f'{e.get("n")}\n{e.get("w")}', [kw]) and int(e.get("d") or 0) > int((best or {}).get("d") or 0):
            best = {"n": e.get("n"), "g": e.get("g"), "d": e.get("d"), "l": e.get("l")}
    return best


def table(cfg=None, state=None, ups=None):
    """Rows for the page and #client-watch, most urgent first."""
    cfg = cfg or load_config()
    ups = ups if ups is not None else _ups(state if state is not None else load_state())
    now, paused = _now_epoch(), set(cfg.get("paused_urls", []))
    groups = groups_of(cfg)
    label = {u: g for g, us in groups for u in us}
    with _cl_lock:
        data = _load()
        if _scan_new(cfg, data):
            _save(data)
    watches = [d for d in list_deadlines() if d.get("state") != "gone"]
    used, rows = set(), []
    for kw in cfg.get("keywords", []):
        scope = scope_of(cfg, kw)
        mine = [g for g in groups if scope in (ALL, ALL_RL) or _alnum(g[0]) == _alnum(scope)]
        urls = {u for _, us in mine for u in us}
        hits = [(u, h) for u, h in (data["hits"].get(_key(kw)) or {}).items()
                if u in urls and now - (h.get("removed") or now) < REMOVED_KEEP]
        hits.sort(key=lambda x: (ORDER[_status(x[1], now)], (x[1].get("due") or [0])[0]))
        row = {"name": kw, "scope": scope, "group": "", "status": "none", "due": None, "post": "", "url": "",
               "block": "", "watching": "", "note": "", "at": 0}
        blind = [g for g, us in mine if all(u in paused or ups.get(u) is not True for u in us)]
        rl = _rl_hit(cfg, data, kw) if scope == ALL_RL else None
        if hits:
            u, h = hits[0]
            row.update(group=label.get(u, ""), status=_status(h, now), due=(h.get("due") or [None])[0], post=h["n"],
                       url=u, block=h["b"], at=h.get("removed") or h.get("first") or 0)
            others = sorted({label.get(x, "") for x, y in hits[1:] if not y.get("removed")} - {row["group"]})
            if others:
                row["note"] = "also on " + ", ".join(others)
            for d in watches:
                if d.get("url") in urls and (d["key"] == entry_key(u, h["b"]) or _same(d, h["n"])):
                    used.add(d["id"])
                    row["watching"] = row["watching"] or d["id"]
                    if row["status"] == "posted" and not d.get("state"):    # its timer is on the post's own page
                        row.update(status="left" if d["due"] > now else "ended", due=d["due"])
                    elif d.get("state") == "published" and row["status"] in ("posted", "ended"):
                        row["status"] = "published"
        if rl and (not hits or row["status"] == "removed"):
            row.update(status="posted", group=rl.get("g") or "ransomware.live", post=rl.get("n") or "",
                       due=None, url="", block="", watching="", at=int(rl.get("d") or 0),
                       note="ransomware.live" + (f' · {datetime.fromtimestamp(int(rl["d"])):%d %b %Y}' if rl.get("d") else ""))
        elif not hits:
            if not mine:
                row.update(status="blind", note="no site in this group")
            elif len(blind) == len(mine):
                row.update(status="blind", note="its site is paused or down" if len(mine) == 1 else "every site is paused or down")
            elif blind:
                row["note"] = f"{len(blind)} of {len(mine)} groups can't be checked"
        if scope == ALL_RL and not rl_enabled(cfg):
            row["note"] = (row["note"] + " · " if row["note"] else "") + "ransomware.live is off"
        rows.append(row)
    for d in watches:
        if d["id"] in used:
            continue
        st = d.get("state") or ("left" if d["due"] > now else "ended")
        rows.append({"name": "", "scope": "", "group": label.get(d.get("url"), d.get("site") or ""), "status": st,
                     "due": d["due"], "post": watch_name(d), "url": d.get("url", ""), "block": d.get("block", ""),
                     "watching": d["id"], "note": "", "at": 0})
    rows.sort(key=lambda r: (ORDER[r["status"]], (r["due"] or 0) if r["status"] == "left" else 0))
    return rows


def watch_name(d):
    return d.get("name") or record_facts([x.strip() for x in re.split(r" \| | · ", d.get("block") or "") if x.strip()]
                                         or [d.get("victim") or ""])["name"] or d.get("victim") or ""


def _same(d, name):
    a, b = _vid(watch_name(d)), _vid(name)
    return len(a) >= 3 and a == b


def detail(cfg, kw):
    """Everything webmon has on one client, for the pop-up."""
    now, out = _now_epoch(), []
    label = {u: g for g, us in groups_of(cfg) for u in us}
    with _cl_lock:
        data = _load()
    for u, h in (data["hits"].get(_key(kw)) or {}).items():
        if u in label:
            out.append({"url": u, "site": nickname_for(cfg, u), "group": label[u], "status": _status(h, now),
                        "due": (h.get("due") or [None])[0], "name": h["n"], "text": h["t"], "block": h["b"],
                        "more": h.get("more", 0), "events": h.get("ev") or []})
    out.sort(key=lambda x: ORDER[x["status"]])
    return {"name": kw, "posts": out, "rl": _rl_hit(cfg, data, kw)}


# ── Changing the list ────────────────────────

def set_client(name, scope=None, by="dashboard"):
    """Add a client, or change the group of one. Returns (ok, error)."""
    name = re.sub(r"\s+", " ", (name or "")).strip()
    if sum(c.isalnum() for c in name) < 2 or len(name) > 80:
        return False, "Enter a client name (2 to 80 characters)"
    with _cl_lock:
        cfg = load_config()
        have = next((k for k in cfg.get("keywords", []) if _key(k) == _key(name)), None)
        if have and scope is None:
            return False, "Already on the list"
        groups = {_key(k): v for k, v in (cfg.get("client_groups") or {}).items()}
        groups[_key(name)] = scope or ALL
        if not have:
            cfg["keywords"] = list(cfg.get("keywords", [])) + [name]
        cfg["client_groups"] = groups
        save_config(cfg)
    add_log("INFO", f"Client {'updated' if have else 'added'}: {name} ({by})")
    _in_background(_after_change, name)
    return True, None


def remove_client(name, by="dashboard"):
    with _cl_lock:
        cfg = load_config()
        keep = [k for k in cfg.get("keywords", []) if _key(k) != _key(name)]
        if len(keep) == len(cfg.get("keywords", [])):
            return False
        cfg["keywords"] = keep
        cfg["client_groups"] = {k: v for k, v in (cfg.get("client_groups") or {}).items() if _key(k) != _key(name)}
        save_config(cfg)
    reset_keyword(name)                                    # so adding it again later starts fresh
    add_log("INFO", f"Client removed: {name} ({by})")
    _in_background(update_client_board)
    return True


def _after_change(name):
    cfg = load_config()
    if scope_of(cfg, name) == ALL_RL:
        rl_refresh(cfg, only=name)
    update_client_board(cfg)


def rl_refresh(cfg=None, only=None):
    """Search ransomware.live for clients set to include it: once when chosen,
    then daily. One client per call, to spread the requests out."""
    cfg = cfg or load_config()
    if not rl_enabled(cfg):
        return
    now = time.time()
    for kw in cfg.get("keywords", []):
        if scope_of(cfg, kw) != ALL_RL or (only and _key(kw) != _key(only)):
            continue
        with _cl_lock:
            last = (_load()["rl"].get(_key(kw)) or {}).get("at", 0)
        if now - last < (60 if only else RL_EVERY):
            continue
        words = re.findall(r"\w+", kw)
        found, err = rl_search(cfg, max(words, key=len) if words else kw, limit=500)
        if found is None:
            add_log("WARN", f"ransomware.live search for {kw}: {err}")
        found = [v for v in found or [] if kw_hit(f"{_v(v, 'victim', 'post_title')}\n{_v(v, 'website')}", [kw])]
        found.sort(key=lambda v: _rl_epoch(_v(v, "discovered")) or 0)
        hit = None
        if found:
            v = found[-1]
            hit = {"n": str(_v(v, "victim", "post_title"))[:200], "g": str(_v(v, "group", "group_name"))[:80],
                   "d": _rl_epoch(_v(v, "discovered")) or 0, "l": str(_v(v, "permalink"))[:300]}
        with _cl_lock:
            data = _load()
            old = data["rl"].get(_key(kw)) or {}
            # A failed search keeps the last answer and tries again in an hour.
            data["rl"][_key(kw)] = {"at": now - RL_EVERY + 3600 if err else now, "hit": old.get("hit") if err else hit}
            _save(data)
        return


# ── Watching a post ──────────────────────────

def search_posts(cfg, q="", url="", limit=60):
    """Posts listed right now, on one site or all of them."""
    q = (q or "").strip()
    out, now = [], _now_epoch()
    for u in ([url] if url in cfg.get("urls", []) else cfg.get("urls", [])):
        idx = posts_of(cfg, u)
        for p in idx["posts"]:
            if q and not kw_hit(f'{p["n"]}\n{p["t"]}', [q]):
                continue
            out.append({"url": u, "site": nickname_for(cfg, u), "name": p["n"], "text": p["t"][:220], "block": p["b"][0],
                        "due": (p.get("due") or [None])[0], "pub": p["pub"], "_o": _rank(p, now)})
    out.sort(key=lambda p: p["_o"])
    return [{k: v for k, v in p.items() if k != "_o"} for p in out[:limit]], len(out)


def post_due(url, block):
    """(when, published, link) webmon already knows for an entry, without loading anything."""
    idx = _read_index(url)
    p = find_post(idx["posts"], block) if idx else None
    if not p:
        return None, False, ""
    due = p["due"][0] if p.get("due") else None
    return (due if due and due > _now_epoch() else None), p["pub"], p["h"]


def _fetch(cfg, addr, scfg):
    if (scfg.get("api_url") or "").strip():
        return fetch_api(scfg["api_url"], scfg)
    if scfg.get("use_browser", True):
        try:
            return render_page(addr, scfg)
        except Exception as e:
            add_log("WARN", f"Browser render failed for {addr}: {e} - using plain fetch")
    return fetch_url(addr, scfg)


def monitored_host(cfg, link):
    """The site a link belongs to, or None. Only addresses you already monitor are opened."""
    host = (urlparse(link or "").hostname or "").lower()
    if not host or urlparse(link).scheme not in ("http", "https"):
        return None
    for u in cfg.get("urls", []):
        if host in {(urlparse(a).hostname or "").lower() for a in (u, backup_of(cfg, u)) if a}:
            return u
    return None


def read_link(cfg, url, link, name=""):
    """Open one post's own page: {"due", "pub", "name", "gone"}."""
    if monitored_host(cfg, link) is None:
        raise ValueError("not on a site you monitor")
    scfg = {**effective_cfg(cfg, url), "api_url": "", "render_wait_selector": "", "render_wait_count_selector": ""}
    html = _fetch(cfg, link, scfg)
    seen = _now_epoch()
    soup = BeautifulSoup(html or "", "html.parser")
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    _keep_timers(soup)
    due, pub = _timer_in(soup.body or soup, seen)
    if not due and not pub:
        for x in soup.get_text("\n", strip=True).split("\n"):
            if len(x) <= 200 and _DUE_LINE_RE.search(x) and _DATE_RE.search(x):
                t = parse_deadline(x, seen)
                if t and t > seen:
                    due = (t, t + 60)
                    break
    head = next((h.get_text(" ", strip=True) for h in soup.select("h1, h2") if len(h.get_text(strip=True)) >= 3), "")
    text = _alnum(soup.get_text(" "))
    return {"due": due[0] if due and due[0] > seen else None, "pub": pub, "name": (head or title)[:120],
            "gone": bool(name and _vid(name) and text and _vid(name) not in text)}


def watch_post(url, block, due=None, by="dashboard", seen_iso=None, live=True):
    """Watch a post, reading its time from the site. Returns (deadline, None),
    or (None, "need_date" / "published" / "slow": it needs loading, live=False)."""
    cfg = load_config()
    if due:
        return add_deadline(url, block, due, added_by=by, seen_iso=seen_iso)
    d, need = add_deadline(url, block, None, added_by=by, seen_iso=seen_iso)
    if d or need == "published" or url not in cfg.get("urls", []):
        return d, need
    if not live:
        return None, "slow"
    idx = _read_index(url) or {"at": 0, "posts": []}
    p = find_post(idx["posts"], block)
    link = (p or {}).get("h") or ""
    if _now_epoch() - idx["at"] > FRESH:
        addr = backup_of(cfg, url) if (load_state().get(url) or {}).get("on_backup") else url
        try:
            scfg = address_cfg(cfg, url, addr)
            now = _now_epoch()
            p = find_post(read_posts(_fetch(cfg, addr, scfg), scfg, addr, now), block)
            if p and p["pub"]:
                return None, "published"
            if p and p["due"] and p["due"][0] > now:
                return add_deadline(url, block, p["due"][0], added_by=by, seen_iso=seen_iso, auto=True, link=p["h"])
            link = (p or {}).get("h") or link
        except Exception as e:
            add_log("WARN", f"Couldn't load {nickname_for(cfg, url)} to read the timer: {e}")
    if link:
        try:
            r = read_link(cfg, url, link)
            if r["pub"]:
                return None, "published"
            if r["due"]:
                return add_deadline(url, block, r["due"], added_by=by, seen_iso=seen_iso, auto=True, link=link, via="link")
        except Exception as e:
            add_log("WARN", f"Couldn't open the post's page: {e}")
    return None, "need_date"


def watch_link(link, due=None, by="dashboard"):
    """Watch a post by its own address. Returns (deadline, need, url, block)."""
    cfg, link = load_config(), (link or "").strip()
    url = monitored_host(cfg, link)
    if not url:
        return None, "Paste a link from a site webmon monitors", "", ""
    for u in cfg.get("urls", []):                          # a post webmon has already listed
        for p in posts_of(cfg, u)["posts"]:
            if p["h"] and p["h"].rstrip("/") == link.rstrip("/"):
                return (*watch_post(u, p["b"][0], due, by), u, p["b"][0])
    try:
        r = read_link(cfg, url, link)
    except Exception as e:
        add_log("WARN", f"Couldn't open {link}: {e}")
        return None, "That page didn't load. Try again, or search for the post by name", "", ""
    block = r["name"] or link
    if r["pub"]:
        return None, "published", url, block
    if not (due or r["due"]):
        return None, "need_date", url, block
    d, need = add_deadline(url, block, due or r["due"], added_by=by, auto=not due, link=link, via="link", name=r["name"])
    return d, need, url, block


def follow(cfg, url, posts):
    """After a check: compare every watched post on this site with the page."""
    now, told = _now_epoch(), []
    for d in list_deadlines():
        if d.get("url") != url or d.get("state"):
            continue
        p, change = find_post(posts, d.get("block")), {}
        due, pub, gone = None, False, False
        if p:
            due, pub = (p["due"][0] if p["due"] else None), p["pub"]
            change = {"matched": True, "miss": 0}
        elif d.get("matched"):
            gone = True
        if d.get("via") == "link" and not pub and not due and not gone and d.get("link"):
            try:
                r = read_link(cfg, url, d["link"], d.get("name") or "")
                due, pub, gone = r["due"], r["pub"], r["gone"] and not p
            except Exception as e:
                add_log("WARN", f"Couldn't re-read the post for {watch_name(d)}: {e}")
                continue
        kind = None
        if pub:
            kind, change["state"] = "published", "published"
        elif gone:
            change["miss"] = int(d.get("miss") or 0) + 1
            if change["miss"] >= 2:
                kind, change["state"] = "removed", "removed"
        elif due and due != d["due"]:
            if abs(due - d["due"]) > DUE_SLACK:
                kind = "extended" if due > d["due"] else "cut short"
                change.update(done=False, sent=[n for n, t in DEADLINE_STAGES if due - now <= t])
            if kind or (due > now and not d.get("done")):
                change["due"] = due
        if change.get("state"):
            change.update(done=True, done_at=now)
        if any(d.get(k) != v for k, v in change.items()):
            new = update_deadline(d["id"], change)
            if kind and new:
                told.append((new, kind, d["due"]))
    for d, kind, was in told:
        _safe(send_watch_alert, cfg, d, kind, was)
    if told:
        _safe(update_deadline_board, cfg)


_fast_busy = threading.Lock()


def _next_fast(cfg, state, now):
    """The site whose watched post most needs an extra check now, or None."""
    paused = set(cfg.get("paused_urls", []))
    best = None
    for d in list_deadlines():
        u, left = d.get("url"), d["due"] - now
        if d.get("state") or u not in cfg.get("urls", []) or u in paused or left < -FAST_AFTER:
            continue
        every = next((s for limit, s in FAST if left <= limit), None)
        if not every:
            continue
        last = _epoch((state.get(u) or {}).get("last_checked") or "") or 0
        if now - last >= every and (best is None or last < best[1]):
            best = (u, last)
    return best[0] if best else None


def fast_checks():
    """Every 30 s: check a site early if a watched post on it is nearly due.
    Never at the same time as another check, because each run saves its own copy
    of the history at the end."""
    if not wm_engine.monitor_running or not _fast_busy.acquire(blocking=False):
        return
    try:
        cfg = load_config()
        url = _next_fast(cfg, load_state(), _now_epoch())
        if not url:
            return
        with no_checks_running() as idle:
            if not idle:
                return
            loaded_at, state = time.time(), load_state()
            add_log("INFO", f"⏰ Extra check of {nickname_for(cfg, url)}: a watched post is nearly due")
            _check_one(url, cfg, state)
            apply_pending_kw_resets(state, loaded_at)
            save_state(state)
    finally:
        _fast_busy.release()


# ── #client-watch ────────────────────────────

def client_channel(cfg):
    """#client-watch, made by the bot in the webmon category."""
    if not (cfg.get("discord_client_channel", True) and _bot_can_manage(cfg)):
        return None
    ent = (_dc_load_rt().get("country_channels") or {}).get("_clients")
    if ent and not ent.get("archived"):
        return ent
    gid, err = _guild_id(cfg)
    if gid:
        with _gc_lock:
            cat, err = _category(cfg, gid, SETUP_CATEGORY)
            if cat:
                ent, err = _make_channel(cfg, gid, cat, "client-watch",
                                         "Your clients: which group, posted or not, time left. One live message, "
                                         "the same as Client Watch in webmon.", iconed("client-watch"))
                if ent:
                    with _dc_lock:
                        rt = _dc_load_rt()
                        rt.setdefault("country_channels", {})["_clients"] = ent
                        _dc_save_rt(rt)
                    add_log("INFO", "Discord: created #client-watch")
                    return ent
    add_log("WARN", f"Couldn't create #client-watch: {err}")
    return None


STATUS_ICON = {"left": "⏰", "published": "🔴", "ended": "⌛", "posted": "🟠", "blind": "⚠️", "removed": "🗑️", "none": "⚪"}


def status_text(r):
    s = r["status"]
    if s == "left":
        return f"publishes <t:{r['due']}:R>"
    if s == "ended":
        return f"timer ended <t:{r['due']}:R>" if r["due"] else "timer ended"
    return {"published": "**data published**", "posted": "posted", "blind": "can't check", "removed": "removed",
            "none": "not posted"}[s]


def build_client_board(rows):
    lines = []
    for r in rows:
        name = r["name"] or f'{r["post"]} (watched post)'
        group = r["group"] or {ALL: "all groups", ALL_RL: "all groups + ransomware.live"}.get(r["scope"], r["scope"])
        lines.append(f"{STATUS_ICON[r['status']]} **{_md(_trim(name, 80))}** · {_md(group)} · {status_text(r)}"
                     + (f" · {_md(r['note'])}" if r["note"] else ""))
    shown, size = [], 0
    for x in lines:
        if size + len(x) > 3900:
            shown.append(f"…and {len(lines) - len(shown)} more in webmon")
            break
        shown.append(x)
        size += len(x) + 1
    hot = {r["status"] for r in rows}
    return {"title": "👥 Client Watch", "description": "\n".join(shown) or "No clients yet. Add them on webmon's main page.",
            "color": DC_RED if "published" in hot else (DC_AMBER if hot & {"left", "ended", "posted"} else DC_GREY)}


def update_client_board(cfg=None, state=None):
    """Post or edit the live message. Discord is only called when a row changed:
    the countdowns run by themselves."""
    ups = _ups(state) if state is not None else None
    cfg = cfg or load_config()
    if not _dc_enabled(cfg) or not cfg.get("discord_client_channel", True) or not _bot_can_manage(cfg):
        return False, "off"
    with _board_send:
        rows = table(cfg, ups=ups)
        ent = _dc_load_rt().get("client_board") or {}
        if not rows and not ent.get("id"):
            return False, "nothing to show"
        embed = build_client_board(rows)
        sig = url_to_filename(json.dumps(embed, sort_keys=True))
        for _ in range(2):
            ch = client_channel(cfg)
            if not ch or not ch.get("webhook_url"):
                return False, "no channel"
            hook = ch["webhook_url"].rstrip("/")
            ent = _dc_load_rt().get("client_board") or {}
            payload = {"embeds": [{**embed, "timestamp": _utc_iso(), "footer": {"text": "Changes when a status changes"}}],
                       "allowed_mentions": {"parse": []}}
            if ent.get("hook") == url_to_filename(hook) and ent.get("id"):
                if ent.get("sig") == sig:
                    return True, "no change"
                msg, err = dc_edit(hook, ent["id"], payload)
                if msg is not None:
                    _keep_board({**ent, "sig": sig})
                    return True, "updated"
                if "code 10008)" not in str(err) and "code 10015)" not in str(err):
                    add_log("WARN", f"Couldn't update #client-watch: {err}")
                    return False, err
            msg, err = _dc_request("POST", hook, {**payload, "flags": DC_SILENT,
                                                  "username": (cfg.get("discord_username") or "DKrypt webmon")[:80]},
                                   None, {"wait": "true"})
            if msg is not None:
                _keep_board({"hook": url_to_filename(hook), "id": msg.get("id"), "sig": sig})
                _dc_request("PUT", f"{DISCORD_API}/channels/{ch['channel_id']}/pins/{msg.get('id')}", None,
                            headers=_bot_headers(cfg), give_up_over=5)
                return True, "posted"
            if "10015" not in str(err):
                add_log("WARN", f"Couldn't post #client-watch: {err}")
                return False, err
            if not _repair_webhook(cfg, ch):               # the channel itself was deleted: make it again
                with _dc_lock:
                    rt = _dc_load_rt()
                    (rt.get("country_channels") or {}).pop("_clients", None)
                    rt.pop("client_board", None)
                    _dc_save_rt(rt)
    return False, "error"


_board_send = threading.Lock()


def _keep_board(ent):
    with _dc_lock:
        rt = _dc_load_rt()
        rt["client_board"] = ent
        _dc_save_rt(rt)


def move_site(old, new):
    """A site's address changed, or two sites became one."""
    with _cl_lock:
        data = _load()
        for hits in data["hits"].values():
            if old in hits:
                h = hits.pop(old)
                hits.setdefault(new, h)
        _save(data)


# ── Names from other webmon modules ──────────────────────────────
# Imported at the BOTTOM on purpose (see webmon/__init__.py).
from webmon.core import (  # noqa: E402
    _in_background, _safe, add_log, apply_pending_kw_resets, CLIENTS_FILE, DC_AMBER, DC_GREY, DC_RED, effective_cfg,
    load_config, load_state, MAX_BLOCK_CHARS, nickname_for, no_checks_running, reset_keyword, save_config, save_state,
    SNAPSHOT_DIR, url_to_filename,
)
from webmon.engine import (  # noqa: E402
    _CARD_DUE_CLOCK_RE, _CARD_DUE_NOT_RE, _CARD_DUE_PART_RE, _CARD_PUBLISHED_RE, _UNIT_SECS, _card_elements,
    _card_lines, _check_one, _normalize, api_blocks, fetch_api, fetch_url, ignore_selectors, inc_list_blocks,
    load_snapshot, render_page, strip_volatile, with_profile,
)
from webmon import engine as wm_engine  # noqa: E402  (monitor_running changes at run time)
from webmon.backup import address_cfg, backup_of  # noqa: E402
from webmon.records import _alnum, extract_records, record_facts  # noqa: E402
from webmon.telegram import kw_hit  # noqa: E402
from webmon.incpost import post_blocks  # noqa: E402
from webmon.board import _narrow, DUE_SLACK  # noqa: E402
from webmon.deadlines import (  # noqa: E402
    add_deadline, clean_label, DEADLINE_STAGES, DISCORD_API, entry_key, list_deadlines, parse_deadline,
    send_watch_alert, update_deadline, update_deadline_board,
)
from webmon.discord_out import (  # noqa: E402
    _dc_enabled, _dc_load_rt, _dc_lock, _dc_request, _dc_save_rt, _epoch, _md, _now_epoch, _trim, _utc_iso,
    DC_SILENT, dc_edit,
)
from webmon.discord_channels import (  # noqa: E402
    _bot_can_manage, _bot_headers, _category, _gc_lock, _guild_id, _make_channel, _repair_webhook, iconed,
    SETUP_CATEGORY, site_group,
)
from webmon.rlive import _v, rl_enabled, rl_search  # noqa: E402
from webmon.race import _rl_epoch, claims_log  # noqa: E402
