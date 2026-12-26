"""webmon.incpost: 2.16 one post on INC's new blog, and the file list on it.

INC's list page and its post pages share a header, so a post was read as a list
with no entries and counted as down. A post page is read here instead: name,
details, write-up, number of photos, and the names in its "Bucket viewer".

The file list loads separately, from another onion address, so it can be
missing from a page that is otherwise fine. Three answers are kept apart:
files, empty, and unknown (still loading, or an error). Unknown never counts
as empty: the last known list is kept. Nothing on the list is ever opened.
"""

import re

from bs4 import BeautifulSoup

POST_SEL = '[class*="ArticleReport__Head"]'
BOX_SEL = '[class*="BucketBrowser__Box"]'
UNREAD_AFTER = 3        # checks in a row before you're told the list can't be read
_WAITING_RE = re.compile(r"loading|connect|retry|error|fail|unavailable|denied|timed?\s*out|please wait", re.I)
_EMPTY_RE = re.compile(r"\b(?:empty|nothing|(?:no|0)\s+(?:files?|objects?|items?|data|folders?|results?|entries)|"
                       r"not\s+(?:been\s+)?(?:published|uploaded)|no\s+\w+\s+(?:yet|found|here))\b", re.I)
_SIZE_RE = re.compile(r"^\d[\d.,]*\s*(?:bytes?|[KMGTP]?i?B)$", re.I)
_SKIP_RE = re.compile(r"BucketBrowser__(?:Bar|Cols|Crumb|State|Hint)", re.I)
_BUTTON_RE = re.compile(r"^(?:download|open|copy|view|preview|load more|show more|next|prev(?:ious)?|more)$", re.I)

# Run in the page: the list has finished loading (or there is none on this post).
READY_JS = """(sel) => {
    const box = document.querySelector(sel);
    if (!box) return true;
    const st = box.querySelector('[class*="BucketBrowser__State"]');
    return !st || !/loading|connect|retry|please wait/i.test(st.textContent);
}"""


def _cls(el):
    return " ".join(el.get("class") or [])


def _soup(html):
    soup = BeautifulSoup(html or "", "html.parser")
    for t in soup(["script", "style", "noscript", "svg"]):
        t.decompose()
    return soup


def _text(el):
    return re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip()


def _rows(box):
    """The list's rows. A box holds a bar, column titles, a state message, and
    the rows, either directly or inside one wrapper."""
    kids = [k for k in box.find_all(True, recursive=False) if not _SKIP_RE.search(_cls(k)) and _text(k)]
    for _ in range(4):
        if len(kids) != 1:
            break
        inner = [k for k in kids[0].find_all(True, recursive=False) if _text(k) and not _SKIP_RE.search(_cls(k))]
        # Its children are rows when they hold parts themselves; otherwise it is the row.
        if not inner or not all(k.find(True) for k in inner):
            break
        kids = inner
    return kids


def file_list(soup):
    """(state, [names with sizes], message). state: files, empty, unknown or none."""
    box = soup.select_one(BOX_SEL)
    if box is None:
        return "none", [], "there is no file list on the page"
    files = []
    for row in _rows(box):
        parts = [p for p in (re.sub(r"\s+", " ", x).strip() for x in row.get_text("\n", strip=True).split("\n"))
                 if p and not _BUTTON_RE.match(p)]
        whole = " ".join(parts)
        size = next((p for p in parts[1:] if _SIZE_RE.match(p)), "")
        if not parts or (not size and len(whole) < 120 and (_EMPTY_RE.search(whole) or _WAITING_RE.search(whole))
                         and "." not in parts[0].rstrip(".…")):
            continue
        name = f"{parts[0][:200]} ({size})" if size else parts[0][:200]
        if name not in files:
            files.append(name)
    if files:
        return "files", files, ""
    head = "[class*='BucketBrowser__Bar'], [class*='BucketBrowser__Cols']"
    for el in box.select(head):
        el.extract()
    said = _text(box)
    if said and _WAITING_RE.search(said):
        return "unknown", [], said[:200]
    if not said or _EMPTY_RE.search(said):
        return "empty", [], said[:200]
    return "unknown", [], said[:200]


def _post(html):
    soup = _soup(html)
    head = soup.select_one(POST_SEL)
    if head is None:
        return None
    h1 = head.select_one("h1")
    facts = []
    for f in soup.select('[class*="ArticleReport__ProfileField"]'):
        label = f.select_one('[class*="ProfileLabel"]')
        rest = _text(f)[len(_text(label)):].strip() if label else _text(f)
        facts.append(f"{_text(label)}: {rest}" if label and rest else _text(f))
    body = soup.select_one('[class*="ArticleReport__Desc"]')
    lines = [re.sub(r"\s+", " ", x).strip() for x in body.get_text("\n", strip=True).split("\n")] if body else []
    photos = len(soup.select('[class*="PhotoGallery__Slide"]'))
    state, files, said = file_list(soup)
    return {"name": _text(h1) if h1 else _text(head), "facts": facts, "lines": [x for x in lines if len(x) >= 3],
            "photos": photos, "state": state, "files": files, "said": said}


def post_blocks(html):
    """What is compared between checks. The view counter isn't in it."""
    p = _post(html)
    if not p or not p["name"]:
        return []
    out = [p["name"]] + p["facts"] + p["lines"] + ([f"Photos: {p['photos']}"] if p["photos"] else [])
    return list(dict.fromkeys(out + [f"File: {x}" for x in p["files"]]))


def keep_files(html, old_html):
    """(html to compare and store, what the file list really said). When the list
    couldn't be read, the last known one takes its place, so files don't look removed."""
    p = _post(html)
    if not p:
        return html, None
    if p["state"] in ("unknown", "none") and old_html:
        old = _post(old_html)
        if old and old["state"] == "files":
            soup, was = BeautifulSoup(html, "html.parser"), BeautifulSoup(old_html, "html.parser").select_one(BOX_SEL)
            box = soup.select_one(BOX_SEL)
            if box is not None:
                box.replace_with(was)
            else:
                (soup.select_one(POST_SEL).parent or soup).append(was)
            html = str(soup)
    return html, p


def note_files(cfg, url, p, state):
    """After a good check: say once when files appear, and once if the list
    can't be read for several checks."""
    entry = state.setdefault(url, {})
    f = dict(entry.get("files") or {})
    label, now = nickname_for(cfg, url), _now_epoch()
    if p["state"] in ("unknown", "none"):
        f["fails"] = int(f.get("fails") or 0) + 1
        add_log("WARN", f"{label}: file list couldn't be read ({p['said'] or 'no message'}), try {f['fails']}")
        if f["fails"] >= UNREAD_AFTER and not f.get("told"):
            f["told"] = True
            known = {"files": f"files listed ({f.get('n')})", "empty": "empty"}.get(f.get("state"), "never read")
            _tell(cfg, url, f"⚠️ File list can't be read: {p['name']}",
                  f"The post loads, but its file list didn't in the last {f['fails']} checks.\n"
                  f"Page says: {p['said'] or 'nothing'}\nLast known: {known}. Check it in Tor Browser.", False)
        entry["files"] = f
        return
    was = f.get("state")
    if f.pop("told", None):
        _tell(cfg, url, f"File list can be read again: {p['name']}",
              "It has files." if p["state"] == "files" else "It is empty.", False)
    f.update(fails=0, n=len(p["files"]), at=now)
    if p["state"] == "files" and was != "files":
        names = p["files"][:30]
        text = "\n".join(f"• {x}" for x in names) + (f"\n…and {len(p['files']) - 30} more" if len(p["files"]) > 30 else "")
        sent = _tell(cfg, url, f"📂 Files published: {p['name']} ({len(p['files'])} listed)", text, True)
        f["tries"] = 0 if sent else int(f.get("tries") or 0) + 1
        if not sent and f["tries"] < 3:                    # nothing got through: try again next check
            entry["files"] = f
            return
    else:
        add_log("INFO", f"{label}: file list {'has ' + str(f['n']) + ' entries' if p['state'] == 'files' else 'is empty'}")
    f["state"] = p["state"]
    entry["files"] = f


def _tell(cfg, url, title, text, loud):
    add_log("ALERT" if loud else "WARN", title)
    sent = False
    if _dc_enabled(cfg):
        if loud:
            mention, allowed = _dc_mention(cfg)
            embed = {"title": _trim(title, 256), "description": _trim(_md(text), 4000), "color": DC_RED,
                     "fields": [{"name": "Site", "value": _trim(nickname_for(cfg, url), 1024), "inline": True},
                                {"name": "URL", "value": _trim(url, 1000), "inline": False}],
                     "timestamp": _utc_iso(), "footer": _footer()}
            tkey, tname = _site_thread(cfg, url)
            msg, err = dc_send(cfg, "keyword", {"content": f"{mention} {_md(_trim(title, 200))}".strip(), "embeds": [embed],
                                                "allowed_mentions": allowed}, None, tkey, tname)
            sent = msg is not None
        else:
            sent, err = _safe(dc_ops, cfg, title, _md(text) + "\n" + _md(url), DC_AMBER) or (False, "error")
        if not sent:
            add_log("ERROR", f"Discord: file list alert not sent: {err}")
    if cfg.get("telegram_enabled"):
        body = f"<b>{_tg_escape(title)}</b>\n\n{_tg_escape(text[:3000])}\n\nSite: {_tg_escape(nickname_for(cfg, url))}\nURL: {_tg_escape(url)}"
        chat = (cfg.get("keyword_chat_id") or "").strip() if loud else ""
        sent = send_telegram(cfg, body, chat_id=chat or None)[0] or sent
    return sent


# ── Names from other webmon modules ──────────────────────────────
# Imported at the BOTTOM on purpose (see webmon/__init__.py).
from webmon.core import _safe, add_log, DC_AMBER, DC_RED, nickname_for  # noqa: E402
from webmon.telegram import _tg_escape, send_telegram  # noqa: E402
from webmon.discord_out import (  # noqa: E402
    _dc_enabled, _dc_mention, _footer, _md, _now_epoch, _site_thread, _trim, _utc_iso, dc_ops, dc_send,
)
