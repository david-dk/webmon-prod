"""webmon.records: 2.0 smart alerts: victim records, facts, change types, crops and cards.

Split out of webmon_gui.py in 2.5.0: the code was moved, not changed.
"""

import io
import json
import os
import re
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup

# Needed while this module loads (core never imports anything at the top).
from webmon.core import (
    DC_AMBER, DC_BLUE, DC_GREEN, DC_PURPLE,
)

# ─────────────────────────────────────────────
# 2.0: SMARTER ALERTS - victim records, facts, change types, crops
# ─────────────────────────────────────────────
# Detection is unchanged (blocks + diff). This layer only decides how a change
# is PRESENTED: lines that belong to one victim are grouped into a record,
# the useful facts are pulled out (name, website, size, country, deadline,
# published), and each record is labelled as new / data published / deadline
# moved / updated / removed. Discord then shows one card per victim with a
# screenshot cropped to that victim.

_SIZE_RE = re.compile(r"\b(\d+(?:[.,]\d+)?)\s*(TB|GB|MB|Tb|Gb|Mb|tb|gb|mb)\b")
_PUBLISHED_RE = re.compile(
    r"\b(?:data\s+(?:is\s+|was\s+|has\s+been\s+)?(?:published|leaked|released|available)|published|leaked|"
    r"download(?:able)?|full\s+dump|files?\s+(?:available|uploaded|published))\b", re.I)
_PENDING_RE = re.compile(
    r"\b(?:will\s+be\s+(?:published|leaked|released)|pending|time\s+(?:remaining|left)|countdown|"
    r"until\s+publication|publication\s+deadline|deadline|publish(?:es|ing)?\s+in|leaks?\s+in)\b", re.I)
# 2.7.5: a company description, not a company ("A trade association.",
# "Provider of insurance services", "Specializes in ...").
_DESCRIPTOR_RE = re.compile(
    r"^(?:(?:a|an)\s+(?-i:[a-z])|provider\s+of\b|speciali[sz](?:es|ing)\s+in\b|"
    r"leading\s+(?-i:[a-z])|manufacturer\s+of\b|supplier\s+of\b)", re.I)
_SUFFIX_WORDS = {"co", "co.", "ltd", "ltd.", "limited", "inc", "inc.", "llp", "llc", "group", "pty", "plc",
                 "gmbh", "ag", "sa", "corp", "corp.", "partners", "associates"}


def _sentence_like(s):
    """A write-up line, not a name: long, many words, or a full sentence."""
    return len(s) > 60 or len(s.split()) >= 8 or s.rstrip().endswith(".")


def _name_from_domain(text, domain):
    """2.7.5: "Tailored Management's exposed archive ..." + tailoredmanagement.com
    -> "Tailored Management". The words of the sentence that spell the domain's
    name, or None."""
    stem = _alnum(re.sub(r"^www\.", "", domain).split(".")[0])
    words = re.findall(r"[^\s,;:()]+", text)
    if len(stem) >= 3:
        for i in range(len(words)):
            for j in range(i + 1, min(i + 7, len(words) + 1)):
                chunk = words[i:j]
                last = re.sub(r"[’'](?:s$|$)", "", chunk[-1])     # 2.10.2: also "MatchWorks’"
                cand = " ".join(chunk[:-1] + [last]).strip(" .")
                a = _alnum(cand)
                if a == stem:
                    k = j                     # "Farrer" + "& Co" -> "Farrer & Co"
                    while k < len(words) and k < j + 3 and (words[k] in ("&", "and") or
                                                            re.sub(r"[’']s$", "", words[k]).lower() in _SUFFIX_WORDS):
                        k += 1
                    if k == j and last == chunk[-1]:
                        # 2.10.2: "Hearing" + "Australia’s" -> "Hearing Australia"
                        for m in range(j, min(j + 2, len(words))):
                            if not re.match(r"[A-Z]", words[m]):
                                break
                            if re.search(r"[’'](?:s$|$)", words[m]):
                                return " ".join(words[i:m] + [re.sub(r"[’'](?:s$|$)", "", words[m])])
                    if k > j and words[k - 1] not in ("&", "and"):
                        cand = " ".join(words[i:k - 1] + [re.sub(r"[’']s$", "", words[k - 1])]).strip(" .")
                    return cand
                if len(a) > len(stem):
                    break
    return None


_ENTRY_NO_RE = re.compile(r"^(?:n[º°o]\.?|no\.|№|#|entry|folio)\s*\d+$", re.I)
_LABELISH_RE = re.compile(
    r"^(?:views?|visits?|size|data|status|country|industry|sector|revenue|employees|website|site|date|added|"
    r"published|updated|deadline|time\s+(?:remaining|left)|files?|description|more|read\s+more|details?|proof|"
    r"publication\s+deadline|stolen|leaked|exfiltrated|data\s+analysis|unlocks?)\b\s*:?", re.I)
CC_NAMES = {
    "australia": "AU", "new zealand": "NZ", "united states": "US", "usa": "US", "canada": "CA",
    "united kingdom": "GB", "england": "GB", "germany": "DE", "france": "FR", "italy": "IT", "spain": "ES",
    "brazil": "BR", "india": "IN", "japan": "JP", "singapore": "SG", "netherlands": "NL", "belgium": "BE",
    "switzerland": "CH", "sweden": "SE", "ireland": "IE", "mexico": "MX", "israel": "IL", "south africa": "ZA",
    "austria": "AT", "poland": "PL", "portugal": "PT", "argentina": "AR", "colombia": "CO", "chile": "CL",
    "turkey": "TR", "taiwan": "TW", "thailand": "TH", "malaysia": "MY", "indonesia": "ID", "philippines": "PH",
    "south korea": "KR", "hong kong": "HK", "norway": "NO", "denmark": "DK", "finland": "FI",
    "czech republic": "CZ", "greece": "GR", "romania": "RO", "united arab emirates": "AE", "saudi arabia": "SA",
}
_CC_NAME_RE = re.compile(r"\b(" + "|".join(sorted(map(re.escape, CC_NAMES), key=len, reverse=True)) + r")\b", re.I)
_NOT_CC_TLDS = {"io", "ai", "me", "tv", "cc", "co", "ly", "gg", "fm", "to", "ws", "is", "it", "so", "sh", "la", "im"}
_TLD_FIX = {"UK": "GB"}
ITEM_ORDER = ("published", "new", "deadline_moved", "updated", "removed")
ITEM_STYLE = {
    "new": ("🆕", "New victim", DC_GREEN),
    "published": ("📂", "Data published", DC_PURPLE),
    "deadline_moved": ("⏰", "Deadline moved", DC_AMBER),
    "updated": ("✏️", "Updated", DC_BLUE),
    "removed": ("🗑️", "Removed", DC_AMBER),
}


def flag(cc):
    cc = (cc or "").upper()
    return "".join(chr(0x1F1E6 + ord(c) - 65) for c in cc) if len(cc) == 2 and cc.isalpha() else ""


def _country_of(text, domain):
    m = _CC_NAME_RE.search(text or "")
    if m:
        return CC_NAMES[m.group(1).lower()]
    if domain:
        tld = domain.rsplit(".", 1)[-1].lower()
        if len(tld) == 2 and tld not in _NOT_CC_TLDS:
            return _TLD_FIX.get(tld.upper(), tld.upper())
    return ""


def _alnum(s):
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


# ── Records: which lines belong to the same victim ──

def _sig(t):
    return (t.name, " ".join(sorted(t.get("class") or [])))


def extract_records(raw, cfg, prep=None):
    """Group a page's blocks into victim records: [{"lines": [...], "blocks": [...]}].

    Sites with explicit blocks (profiles, block_selectors, API mode) already
    give one block per victim, so each block is a record split into its parts.
    Generic pages: each line's record is the highest REPEATED element above it
    (a card, row, list item) that holds 2-25 lines - that's how leak sites
    lay out one victim per card.

    prep (2.15): called with the parsed page before timers are taken out of it;
    each generic record then also carries its elements ("els")."""
    if not raw:
        return []
    cfg2 = cfg if cfg.get("api_url") else with_profile(cfg, raw)
    if cfg2.get("api_url") or cfg2.get("block_selectors") or cfg2.get("auto_cards") or cfg2.get("post_page"):
        # auto_cards: one block per card already ("NAME | description"), but a
        # page with no card layout falls back to plain leaf blocks: same split works.
        return [{"lines": [p.strip() for p in b.split(" | ") if p.strip()] or [b], "blocks": [b], "sig": "block"}
                for b in content_blocks(raw, cfg2)]
    soup = BeautifulSoup(raw, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    if prep:
        prep(soup)
    for sel in cfg2.get("ignore_selectors", []):
        for t in soup.select(sel):
            t.decompose()
    strip_volatile(soup)
    roots = []
    for sel in cfg2.get("watch_selectors", []):
        roots.extend(soup.select(sel))
    roots = roots or [soup]
    ignore_text = {s.strip().lower() for s in cfg2.get("ignore_text", []) if s.strip()}
    leaves, seen = [], set()
    for root in roots:
        for el in root.find_all(BLOCK_TAGS):
            if el.find(BLOCK_TAGS):
                continue
            text = _WS_RE.sub(" ", el.get_text(separator=" ", strip=True)).strip()
            if len(text) < 3 or _is_noise_block(text) or text.lower() in ignore_text or text in seen:
                continue
            seen.add(text)
            leaves.append((text, el))
    if not leaves:
        return [{"lines": [b], "blocks": [b], "sig": "line"} for b in segment_blocks(raw, cfg2)]

    leaf_ids = {id(el) for _, el in leaves}
    n_leaves, n_text = {}, {}

    def leaf_count(a):
        k = id(a)
        if k not in n_leaves:
            n_leaves[k] = sum(1 for d in a.find_all(BLOCK_TAGS) if id(d) in leaf_ids) + (1 if k in leaf_ids else 0)
        return n_leaves[k]

    def text_len(a):
        k = id(a)
        if k not in n_text:
            n_text[k] = len(a.get_text(" ", strip=True))
        return n_text[k]

    def container(el):
        best, node = None, el
        for _ in range(10):
            parent = node.parent
            if parent is None or parent.name in (None, "[document]", "html", "body"):
                break
            grand = parent.parent
            if grand is not None and grand.name not in (None, "[document]"):
                sig = _sig(parent)
                same = sum(1 for s in grand.find_all(recursive=False) if _sig(s) == sig)
                if same >= 2 and 2 <= leaf_count(parent) <= 25 and text_len(parent) <= 1500:
                    best = parent
            node = parent
        return best

    groups, order, sigs = {}, [], {}
    for text, el in leaves:
        c = container(el)
        key = id(c) if c is not None else id(el)
        if key not in groups:
            groups[key] = []
            order.append(key)
            # layout signature: same for every victim card / row / list item on a page
            sigs[key] = repr(_sig(c)) if c is not None else repr(_sig(el)) + "<" + repr(_sig(el.parent))
        groups[key].append((text, el))
    out = []
    for k in order:
        texts = [t for t, _ in groups[k]]
        lines = texts
        if len(texts) == 1:
            # One block holding a whole card: split it back into its parts.
            sub = [_WS_RE.sub(" ", x).strip() for x in groups[k][0][1].get_text("\n", strip=True).split("\n")]
            sub = [x for x in sub if len(x) >= 2 and not _is_noise_block(x)]
            if len(sub) >= 2:
                lines = sub
        out.append({"lines": lines, "blocks": texts, "sig": sigs[k]})
        if prep:
            out[-1]["els"] = [el for _, el in groups[k]]
    return out


# ── Facts ──

def record_facts(lines, site_url="", seen_epoch=None):
    text = " · ".join(lines)
    site_host = (urlparse(site_url).hostname or "").lower() if site_url else ""
    domain = None
    for m in _DOMAIN_RE.finditer(text):
        d = m.group(1).lower().strip(".")
        if (d.endswith(_NOT_DOMAINS) or d == site_host or d.replace(".", "").isdigit()
                or re.fullmatch(r"\d+(?:\.\d+)+\s*", d)):
            continue
        domain = d[4:] if d.startswith("www.") else d
        break
    size = None
    ms = _SIZE_RE.search(text)
    if ms:
        size = f"{ms.group(1)} {ms.group(2).upper()}"
    due = parse_deadline(text, seen_epoch)
    deadline = date = None
    if due:
        if due > _now_epoch() - 300 or _PENDING_RE.search(text):
            deadline = due
        else:
            date = due
    pending = bool(_PENDING_RE.search(text)) or bool(deadline and deadline > _now_epoch())
    published = bool(_PUBLISHED_RE.search(text)) and not pending

    name = ""
    for ln in lines:
        c = clean_label(ln).strip(" ·|-:")
        if not c or len(c) < 2:
            continue
        if _LABELISH_RE.match(c) or _SIZE_RE.fullmatch(c) or _COUNTDOWN_RE.fullmatch(c):
            continue
        if domain and _alnum(c) == _alnum(domain):
            continue
        if parse_deadline(c) and len(re.sub(r"[\d\-/.: ]|utc|gmt", "", c.lower())) < 4:
            continue        # a bare date
        if _ENTRY_NO_RE.match(c):
            continue        # 2.7.5: "Nº 0008", "#12", "No. 3": the site's own entry number
        name = c
        break
    if not name:
        name = domain or clean_label(lines[0] if lines else "")
    elif domain and len(name.split()) >= 4:
        # 2.7.5: a write-up picked as the name: the company named in it, else the domain
        found = _name_from_domain(name, domain)
        if found:
            name = found
        elif _sentence_like(name) or (len(name.split()) >= 6
                                      and _alnum(clean_label(lines[0])) in (_alnum(domain), "www" + _alnum(domain))):
            name = domain       # 2.8: also when the heading IS the domain and a write-up follows
    # "Theta Pty Ltd - theta.com.au - 1TB": the name is the first part that isn't
    # a website or a size (only splits on spaced separators, so "Coca-Cola" stays).
    parts = [p.strip() for p in re.split(r"\s+[-–—|·,]\s+|\s*[·|]\s*", name) if p and p.strip()]
    if len(parts) > 1:
        keep = [p for p in parts
                if not (domain and domain in p.lower()) and not _DOMAIN_RE.fullmatch(p)
                and not _SIZE_RE.fullmatch(p) and len(_alnum(p)) >= 2]
        if keep:
            name = keep[0]
    name = re.sub(r"^www\.(?=[\w-]+\.)", "", name, flags=re.I)   # 2.7.5: "www.issep.be" -> "issep.be"
    name = _trim(re.sub(r"\s*[|·]\s*$", "", name), 120)

    used = {name}
    extra = []
    for ln in lines:
        c = clean_label(ln)
        if not c or c in used or c == name:
            continue
        if (domain and _alnum(c) == _alnum(domain)) or _SIZE_RE.fullmatch(c.strip()):
            continue
        # Lines that only restate a fact already shown as a field are dropped.
        rest = c
        if domain:
            rest = re.sub(re.escape(domain), "", rest, flags=re.I)
        rest = _SIZE_RE.sub("", rest)
        rest = _DT_ISO_RE.sub("", _DT_DMY_RE.sub("", _DT_MON_RE.sub("", rest)))
        rest = re.sub(r"\b(?:website|site|domain|url|size|data|publication\s+deadline|deadline|"
                      r"time\s+(?:remaining|left)|country|utc|gmt|www)\b|[:·|,;\-–]", " ", rest, flags=re.I)
        rest = re.sub(_CC_NAME_RE, " ", rest)
        if len(_alnum(rest)) < 4:
            continue
        extra.append(c)
    return {
        "name": name, "domain": domain or "", "size": size or "",
        "country": _country_of(text, domain), "deadline": deadline, "date": date,
        "published": published, "pending": pending,
        "extra": _trim(" · ".join(extra), 300), "lines": [_clip(x) for x in lines[:12]],
    }


def record_id(f):
    return f.get("domain") or _alnum(f.get("name"))[:60] or _alnum(" ".join(f.get("lines") or []))[:60]


def describe_change(old_raw, new_raw, cfg, diff, site_url, seen_iso=None):
    """Turn a block diff into labelled victim items (see ITEM_STYLE)."""
    seen = _epoch(seen_iso) if seen_iso else _now_epoch()
    added, removed = set(diff.get("added") or []), set(diff.get("removed") or [])
    # The diff clips long blocks; compare on the clipped form too.
    clip = lambda b: _clip(b)
    new_recs = extract_records(new_raw, cfg)
    old_recs = extract_records(old_raw, cfg) if old_raw else []
    facts_new = [(r, record_facts(r["lines"], site_url, seen)) for r in new_recs]
    facts_old = [(r, record_facts(r["lines"], site_url, seen)) for r in old_recs]
    old_by_id = {record_id(f): (r, f) for r, f in facts_old}
    new_by_id = {record_id(f): (r, f) for r, f in facts_new}
    items, done = [], set()

    for r, f in facts_new:
        plus = [b for b in r["blocks"] if clip(b) in added]
        if not plus:
            continue
        rid = record_id(f)
        if rid in done:
            continue
        done.add(rid)
        old = old_by_id.get(rid)
        if old is None:
            items.append({"type": "new", **f})
            continue
        o_r, of = old
        minus = [b for b in o_r["blocks"] if clip(b) in removed]
        # 2.10.2: a card's own PUBLISHED label decides; the write-up may already say "published"
        label = lambda rec: any(_CARD_PUBLISHED_RE.match(x) for x in rec["lines"][1:])
        if (f["published"] and not of["published"]) or (label(r) and not label(o_r)):
            items.append({"type": "published", **f})
        elif f["deadline"] and of["deadline"] and abs(f["deadline"] - of["deadline"]) > 3600:
            items.append({"type": "deadline_moved", **f, "old_deadline": of["deadline"]})
        else:
            items.append({"type": "updated", **f, "plus": [_clip(x) for x in plus][:6],
                          "minus": [_clip(x) for x in minus][:6]})

    for r, f in facts_old:
        minus = [b for b in r["blocks"] if clip(b) in removed]
        if not minus:
            continue
        rid = record_id(f)
        if rid in done:
            continue
        done.add(rid)
        if rid in new_by_id:
            items.append({"type": "updated", **new_by_id[rid][1], "plus": [], "minus": [_clip(x) for x in minus][:6]})
        else:
            items.append({"type": "removed", **f})

    items.sort(key=lambda it: ITEM_ORDER.index(it["type"]))
    # 2.7.5: a company description split off from its card is not a victim
    items = [it for it in items if it.get("domain") or it.get("size") or not _DESCRIPTOR_RE.match(it.get("name") or "")]
    return items          # 2.8: all of them; each channel caps what it shows


_FOOTERISH_RE = re.compile(
    r"^(?:«|»|‹|›|<|>|prev(?:ious)?|next|first|last|page\b|more\b|load\s+more|show\s+more|[\d\s.…|/-]+$)|"
    r"©|copyright|all\s+rights\s+reserved|powered\s+by", re.I)


def paged_out_blocks(old_raw, new_raw, cfg, diff, site_url=""):
    """2.4.1: a leak site's front page shows only the newest victims, so each
    new one pushes the oldest onto page 2. Returns the removed blocks that are
    just that: the entries that vanished are the LAST victims on the old page
    (ignoring unchanged footer/pagination after them) and at least as many new
    victims appeared. Anything else (a victim gone from the middle, or nothing
    new added) is still a real removal."""
    removed = set(diff.get("removed") or [])
    added = set(diff.get("added") or [])
    if not removed or not added:
        return []
    clip = _clip
    victimish = lambda r: (len(_alnum(" ".join(r["lines"]))) >= 4
                           and not _FOOTERISH_RE.search(" ".join(r["lines"]).strip()))
    old_v = [r for r in extract_records(old_raw, cfg) if victimish(r)]
    new_v = [r for r in extract_records(new_raw, cfg) if victimish(r)]
    gone = lambda r: any(clip(b) in removed for b in r["blocks"])
    rem = [r for r in old_v if gone(r)]
    if not rem:
        return []
    # Only entries laid out like the removed ones (same card / row / list-item
    # type) count, so headers, pagers and footers can't get in the way.
    sigs = {r.get("sig") for r in rem}
    if len(sigs) != 1:
        return []
    same = [r for r in old_v if r.get("sig") in sigs]
    if [id(r) for r in same[-len(rem):]] != [id(r) for r in rem]:
        return []                               # something other than the last ones went
    fresh = [r for r in new_v if r.get("sig") in sigs and any(clip(b) in added for b in r["blocks"])]
    if len(fresh) < len(rem):
        return []
    return [b for r in rem for b in r["blocks"] if clip(b) in removed]


def change_headline(site, items):
    """The first line of the message: what your phone's notification shows.

    2.7.5: the type of alert first, then up to three company names, nothing
    else ("🗑️ Removed · Acme Logistics", "🆕 2 new, 1 removed · A, B, C").
    Sizes, flags and pictures stay in the cards. site=None leaves the site out
    (the channel or thread name already says it)."""
    counts = {}
    for it in items:
        counts[it["type"]] = counts.get(it["type"], 0) + 1
    words = {"new": "new", "published": "published", "deadline_moved": "deadline moved",
             "updated": "updated", "removed": "removed"}
    kinds = [t for t in ITEM_ORDER if t in counts]
    if not kinds:
        return f"🔔 **{_md(site)}** · Changed" if site else "🔔 Changed"
    if len(kinds) == 1:
        what = words[kinds[0]].capitalize()
    else:
        what = ", ".join(f"{counts[t]} {words[t]}" for t in kinds)
        what = what[0].upper() + what[1:]
    names = [_md(_trim(it["name"], 50)) for it in items[:3]]
    more = f" +{len(items) - 3} more" if len(items) > 3 else ""
    emoji = ITEM_STYLE[items[0]["type"]][0] if items else "🔔"
    lead = f"{emoji} **{_md(site)}** · " if site else f"{emoji} "
    return _trim(f"{lead}{what} · {', '.join(names)}{more}", 400)


# ── Screenshot crops ──

_BOXES_JS = """() => {
  const out = [];
  const sel = 'p,li,tr,td,article,section,blockquote,h1,h2,h3,h4,h5,h6,dd,dt,figcaption,div,span,a,strong,b';
  for (const el of document.querySelectorAll(sel)) {
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) continue;
    const t = (el.innerText || '').replace(/\\s+/g, ' ').trim();
    if (t.length < 3 || t.length > 600) continue;
    out.push([t.slice(0, 240), Math.round(r.left + window.scrollX), Math.round(r.top + window.scrollY),
              Math.round(r.width), Math.round(r.height)]);
    if (out.length > 8000) break;
  }
  return out;
}"""


def boxes_path(url):
    return os.path.join(SNAPSHOT_DIR, url_to_filename(url) + ".boxes.json")


def save_boxes(page, shot_path):
    """Called right after the full-page screenshot: where each piece of text sits."""
    try:
        boxes = page.evaluate(_BOXES_JS)
        with open(os.path.splitext(shot_path)[0] + ".boxes.json", "w") as f:
            json.dump(boxes, f)
    except Exception:
        pass


def crop_for(url, lines):
    """PNG bytes of the screenshot cropped to one victim, with a highlight box."""
    try:
        from PIL import Image, ImageDraw
        with open(boxes_path(url)) as f:
            boxes = json.load(f)
        keys = [_alnum(l)[:120] for l in lines if len(_alnum(l)) >= 4]
        hits = []
        for k in keys:
            cands = [b for b in boxes if _alnum(b[0])[:120] == k] or \
                    [b for b in boxes if k and k in _alnum(b[0]) and len(_alnum(b[0])) < len(k) * 3]
            if cands:
                hits.append(min(cands, key=lambda b: b[3] * b[4]))
        if not hits:
            return None
        x0 = min(b[1] for b in hits); y0 = min(b[2] for b in hits)
        x1 = max(b[1] + b[3] for b in hits); y1 = max(b[2] + b[4] for b in hits)
        with Image.open(screenshot_path(url)) as im:
            W, H = im.size
            pad = 24
            cx0, cy0 = max(0, x0 - pad), max(0, y0 - pad)
            cx1, cy1 = min(W, x1 + pad), min(H, y1 + pad)
            if cx1 - cx0 < 640:                       # widen thin rows to give context
                grow = (640 - (cx1 - cx0)) // 2
                cx0, cx1 = max(0, cx0 - grow), min(W, cx1 + grow)
            if cy1 - cy0 < 140:
                grow = (140 - (cy1 - cy0)) // 2
                cy0, cy1 = max(0, cy0 - grow), min(H, cy1 + grow)
            cy1 = min(cy1, cy0 + 1100)
            crop = im.crop((cx0, cy0, cx1, cy1)).convert("RGB")
            ImageDraw.Draw(crop).rectangle(
                (x0 - cx0 - 6, y0 - cy0 - 6, min(x1, cx1) - cx0 + 6, min(y1, cy1) - cy0 + 6),
                outline=(255, 170, 0), width=4)
            if crop.width > 1000:
                crop = crop.resize((1000, int(crop.height * 1000 / crop.width)))
            buf = io.BytesIO()
            crop.save(buf, "PNG", optimize=True)
            return buf.getvalue()
    except Exception:
        return None


# ── Discord cards ──

def _favicon(domain):
    return f"https://www.google.com/s2/favicons?domain={requests.utils.quote(domain)}&sz=128" if domain else None


def build_item_embeds(cfg, url, items, when_iso=None, history=None, enrich=None, crop_refs=None, test=False):
    """Summary embed + one card per victim item. Returns (embeds, overflow_lines)."""
    site = nickname_for(cfg, url)
    epoch = (_epoch(when_iso) if when_iso else None) or _now_epoch()
    kws = [k.strip().lower() for k in cfg.get("keywords", []) if k and k.strip()]
    crop_refs = crop_refs or {}
    enrich = enrich or {}
    counts = {}
    for it in items:
        counts[it["type"]] = counts.get(it["type"], 0) + 1
    words = {"new": "new", "published": "data published", "deadline_moved": "deadline moved",
             "updated": "updated", "removed": "removed"}
    title = f"{'[TEST] ' if test else ''}{site}: " + " · ".join(f"{counts[t]} {words[t]}" for t in ITEM_ORDER if t in counts)

    cards = []
    for i, it in enumerate(items[:DC_MAX_CARDS]):
        emoji, label, color = ITEM_STYLE[it["type"]]
        text_l = " ".join(it.get("lines") or []).lower()
        hit = kw_hit(text_l, kws)
        rl = enrich.get(i) or []
        sector = next((str(_v(v, "activity")) for v in rl if _v(v, "activity")), "")
        cc = it.get("country") or next((str(_v(v, "country")).upper() for v in rl if _v(v, "country")), "")
        head = f"{emoji} {it['name']}" + (f" {flag(cc)}" if flag(cc) else "")
        if it["type"] != "new":
            head = f"{emoji} {label}: {it['name']}" + (f" {flag(cc)}" if flag(cc) else "")
        facts = [x for x in (f"🌐 {it['domain']}" if it.get("domain") else "",
                             f"📦 {it['size']}" if it.get("size") else "",
                             f"🏭 {_md(sector)}" if sector else "") if x]
        desc = []
        if hit:
            desc.append("🚨 **Matches your keyword watch**")
        if facts:
            desc.append(" · ".join(facts))
        if it["type"] == "deadline_moved" and it.get("old_deadline"):
            desc.append(f"⏰ <t:{it['old_deadline']}:f> → **<t:{it['deadline']}:f>** (<t:{it['deadline']}:R>)")
        elif it.get("deadline") and it["deadline"] > _now_epoch() and it["type"] != "removed":
            desc.append(f"⏰ Publishes <t:{it['deadline']}:R> · <t:{it['deadline']}:f>")
        if it["type"] == "published" or (it.get("published") and it["type"] == "new"):
            desc.append("📂 **Data published**")
        if it["type"] == "removed":
            desc.append("Often means a ransom was paid, a negotiation started, or the post was pulled.")
        if it["type"] == "updated":
            dl = [f"+ {x}" for x in it.get("plus") or []] + [f"- {x}" for x in it.get("minus") or []]
            code, _ = _codeblock([clean_label(x) for x in dl], 500)
            if code:
                desc.append(code)
        elif it.get("extra"):
            desc.append("> " + _md(_trim(it["extra"], 220)))
        for v in rl[:2]:
            desc.append("🌐 ransomware.live: " + rl_victim_line(v))
        card = {"title": _trim(head, 256), "description": _trim("\n".join(desc) or " ", 700),
                "color": DC_RED if hit else color}
        if it.get("domain"):
            card["thumbnail"] = {"url": _favicon(it["domain"])}
        if i in crop_refs:
            card["image"] = {"url": crop_refs[i]}
        cards.append(card)

    summary_lines = []
    for it in items[:15]:
        emoji = ITEM_STYLE[it["type"]][0]
        bits = [b for b in (flag(it.get("country")), it.get("size")) if b]
        summary_lines.append(f"{emoji} **{_md(_trim(it['name'], 70))}**" + (f" · {' · '.join(bits)}" if bits else ""))
    if len(items) > 15:
        summary_lines.append(f"…and {len(items) - 15} more (see changes.txt)")
    hist = history or []
    fields = [{"name": "URL", "value": _trim(url, 1000), "inline": False}]
    if len(hist) > 1 and hist[1].get("ts"):
        fields.append({"name": "Previous change", "value": _rel(hist[1]["ts"]), "inline": True})
    main = {"title": _trim(title, 256),
            "description": _trim(f"Changed <t:{epoch}:R> · <t:{epoch}:f>\n" + "\n".join(summary_lines), 1500),
            "color": ITEM_STYLE[items[0]["type"]][2] if items else DC_GREEN,
            "fields": fields, "timestamp": _utc_iso(), "footer": _footer()}
    if url.startswith("http"):
        main["url"] = url
    if len(items) == 1 and len(cards) == 1:
        # One victim: a single card says it all (no summary box repeating it).
        card = cards[0]
        card["description"] = _trim(f"**{_md(site)}** · changed <t:{epoch}:R>\n" + card["description"], 1500)
        card["fields"] = fields
        card["timestamp"], card["footer"] = main["timestamp"], main["footer"]
        if url.startswith("http"):
            card["url"] = url
        return [card], False
    embeds = [main] + cards
    while sum(_embed_len(e) for e in embeds) > DC_EMBED_BUDGET and len(embeds) > 1:
        embeds.pop()
    overflow = len(items) > len(embeds) - 1
    return embeds, overflow


# ── Names from other webmon modules ──────────────────────────────
# Imported at the BOTTOM on purpose: by the time another module asks for
# one of this module's names, everything above already exists, so the
# modules can use each other without circular-import errors.
from webmon.core import (
    DC_RED, nickname_for, SNAPSHOT_DIR, url_to_filename,
)  # noqa: E402
from webmon.engine import (
    _CARD_PUBLISHED_RE, _clip, _COUNTDOWN_RE, _is_noise_block, _WS_RE, BLOCK_TAGS, content_blocks,
    screenshot_path, segment_blocks, strip_volatile, with_profile,
)  # noqa: E402
from webmon.discord_out import (
    _codeblock, _embed_len, _epoch, _footer, _md, _now_epoch, _rel, _trim, _utc_iso,
    DC_EMBED_BUDGET, DC_MAX_CARDS,
)  # noqa: E402
from webmon.deadlines import (
    _DT_DMY_RE, _DT_ISO_RE, _DT_MON_RE, clean_label, parse_deadline,
)  # noqa: E402
from webmon.telegram import kw_hit  # noqa: E402
from webmon.rlive import (
    _DOMAIN_RE, _NOT_DOMAINS, _v, rl_victim_line,
)  # noqa: E402
