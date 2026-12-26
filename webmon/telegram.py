"""webmon.telegram: Telegram alerts, keyword matching, escalation and the Home Assistant webhook.

Split out of webmon_gui.py in 2.5.0: the code was moved, not changed.
"""

import os
import re
from datetime import datetime
from functools import lru_cache

import requests

# ─────────────────────────────────────────────
# TELEGRAM
# ─────────────────────────────────────────────

def _tg_escape(s):
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def send_telegram(cfg, message, chat_id=None):
    """Send a text message. chat_id defaults to the normal alert chat; pass one
    explicitly to route somewhere else (e.g. the keyword-alert channel)."""
    target = chat_id or cfg.get("telegram_chat_id")
    if not cfg.get("telegram_enabled") or not cfg.get("telegram_bot_token") or not target:
        return False, "Telegram not configured"
    token = cfg["telegram_bot_token"]
    chat_id = target
    api_url = f"https://api.telegram.org/bot{token}/sendMessage"
    try:
        r = requests.post(api_url, json={"chat_id": chat_id, "text": message, "parse_mode": "HTML"}, timeout=15)
        data = r.json()
        if data.get("ok"):
            return True, "Message sent"
        return False, data.get("description", "Unknown error")
    except Exception as e:
        return False, str(e)


def _png_dimensions(path):
    """Read (width, height) from a PNG header. Avoids needing PIL."""
    try:
        with open(path, "rb") as f:
            head = f.read(24)
        if len(head) < 24 or head[:8] != b"\x89PNG\r\n\x1a\n":
            return None
        return int.from_bytes(head[16:20], "big"), int.from_bytes(head[20:24], "big")
    except Exception:
        return None


def _tg_upload(cfg, method, field, caption, path, silent=False):
    """POST an image file to a Telegram method (sendPhoto or sendDocument)."""
    token = cfg["telegram_bot_token"]
    chat_id = cfg["telegram_chat_id"]
    api_url = f"https://api.telegram.org/bot{token}/{method}"
    try:
        with open(path, "rb") as fh:
            r = requests.post(
                api_url,
                data={"chat_id": chat_id, "caption": caption[:1024], "parse_mode": "HTML",
                      **({"disable_notification": "true"} if silent else {})},
                files={field: ("screenshot.png", fh, "image/png")},
                timeout=60,
            )
        data = r.json()
        if data.get("ok"):
            return True, "sent"
        return False, data.get("description", "Unknown error")
    except Exception as e:
        return False, str(e)


def send_telegram_photo(cfg, caption, url, silent=False):
    """Send the screenshot to Telegram. Very tall or very wide screenshots
    (full-page leak-site captures) exceed Telegram's sendPhoto limits
    (width + height must be < 10000, aspect ratio < ~20:1), which returns
    PHOTO_INVALID_DIMENSIONS. Those are sent as a document instead, which has
    no dimension limit, so the image still arrives. Caption is short by design
    (Telegram caps captions ~1024 chars); the change text goes as a separate
    message so long diffs are not truncated.
    """
    if not cfg.get("telegram_enabled") or not cfg.get("telegram_bot_token") or not cfg.get("telegram_chat_id"):
        return False, "Telegram not configured"
    path = os.path.join(SNAPSHOT_DIR, url_to_filename(url) + ".png")
    if not os.path.exists(path):
        return send_telegram(cfg, caption)

    # Decide up front whether the image is within photo limits.
    dims = _png_dimensions(path)
    as_photo = True
    if dims:
        w, h = dims
        ratio = max(w, h) / max(1, min(w, h))
        if (w + h) > 10000 or ratio > 20:
            as_photo = False

    if as_photo:
        ok, detail = _tg_upload(cfg, "sendPhoto", "photo", caption, path, silent)
        if ok:
            return True, "Photo sent"
        # If Telegram rejected the dimensions, fall through and retry as a
        # document. For any other error we also try a document as a last resort.

    ok, detail = _tg_upload(cfg, "sendDocument", "document", caption, path, silent)
    if ok:
        return True, "Document sent (screenshot too large for photo)"
    return False, detail


def _tg_fit(lines, limit=3800):
    """Join whole lines up to Telegram's limit, so no HTML tag is cut in half."""
    out, size = [], 0
    for n, ln in enumerate(lines):
        if size + len(ln) + 1 > limit:
            out.append(f"<i>…and {len(lines) - n} more lines</i>")
            break
        out.append(ln)
        size += len(ln) + 1
    return "\n".join(out).rstrip()


def _tg_items(diff, items):
    """Each victim as a bold name with one short detail line under it.
    Returns (lines, blocks it covered)."""
    out, covered = [], set()
    for it in sorted(items, key=lambda x: ITEM_ORDER.index(x["type"]) if x.get("type") in ITEM_ORDER else 99):
        emoji, label, _ = ITEM_STYLE.get(it.get("type"), ("🔔", "Changed", None))
        out.append(f"{emoji} <b>{_tg_escape(it.get('name') or '?')}</b> <i>{_tg_escape(label.lower())}</i>")
        covered.update(it.get("lines") or [])
        if it.get("type") == "updated":
            covered.update(it.get("plus") or [])
            covered.update(it.get("minus") or [])
            for x in (it.get("plus") or [])[:3]:
                out.append("    + " + _tg_escape(x[:150]))
            for x in (it.get("minus") or [])[:3]:
                out.append("    − " + _tg_escape(x[:150]))
        else:
            rest = [x for x in (it.get("lines") or []) if x != it.get("name")]
            if rest:
                out.append("    " + _tg_escape(" · ".join(rest)[:180]))
    # 2.7.7: a block is covered when it matches a shown line, also when one
    # was clipped and the other wasn't (long write-ups), or a card's lines
    # were joined into one block.
    keys = [re.sub(r"\s+", " ", c).strip()[:80] for c in covered if c]

    def shown(b):
        k = re.sub(r"\s+", " ", b).strip()
        return any(k.startswith(c) or c.startswith(k[:80]) or c in k for c in keys if c)
    other = ([f"+ {b}" for b in diff.get("added") or [] if not shown(b)]
             + [f"− {b}" for b in diff.get("removed") or [] if not shown(b)])
    if other:
        out += ["", "<b>Other changes</b>"] + [_tg_escape(x[:200]) for x in other[:10]]
    return out


def format_diff_for_telegram(name, url, diff, items=None, headline=None):
    """2.7.6: tidy Telegram alert. The first line (the notification) is the
    site, the type of alert and the names; then one short block per victim;
    the address last. No timestamp (Telegram shows the time)."""
    if items:
        head = _tg_escape(push_text(headline or change_headline(name, items)))
        lines = [head, ""] + _tg_items(diff, items)
    else:
        n_add, n_rem = len(diff.get("added") or []), len(diff.get("removed") or [])
        what = ", ".join(x for x in (f"{n_add} added" if n_add else "", f"{n_rem} removed" if n_rem else "") if x)
        lines = [f"🔔 {_tg_escape(name)} · {what or 'changed'}", ""]
        lines += ["+ " + _tg_escape(b[:200]) for b in diff.get("added") or []]
        lines += ["− " + _tg_escape(b[:200]) for b in diff.get("removed") or []]
    if diff.get("truncated"):
        lines.append("<i>(more changes than shown)</i>")
    lines += ["", f"🔗 {_tg_escape(url)}"]
    return _tg_fit(lines)


# 2.15: how a keyword is matched, everywhere. Spaces, hyphens, dots and
# underscores never matter ("willow medical" finds willowmedical.com.au and
# Willow-Medical), and * stands for anything short in between
# ("willow*medical" finds Willow Family Medical).
_KW_SEP = r"[\s._\-\u2010-\u2015]*"
_KW_GAP = r"[^\n]{0,40}?"
_KW_LONG = 8      # a run-together word this long also matches written apart


@lru_cache(maxsize=2000)
def kw_regex(keyword):
    """The keyword as a compiled pattern, or None when there is nothing to match."""
    parts = []
    for piece in (keyword or "").strip().lower().split("*"):
        words = [w for w in re.split(r"[\s._\-\u2010-\u2015]+", piece) if w]
        if words:
            parts.append(_KW_SEP.join(
                (_KW_SEP if len(w) >= _KW_LONG else "").join(re.escape(c) for c in w) for w in words))
    if not parts or not any(c.isalnum() for c in keyword):
        return None
    return re.compile(_KW_GAP.join(parts), re.I)


def kw_hit(text, keywords):
    """The first keyword found in the text, or None."""
    for k in keywords or []:
        rx = kw_regex(k) if isinstance(k, str) else None
        if rx and rx.search(text or ""):
            return k
    return None


def match_keywords(blocks, keywords):
    """Return [(keyword, block)] for every keyword found in the given blocks.

    Case-insensitive, anywhere in the text (see kw_regex), so "partnered health"
    matches "Partnered Health LLC" and "www.partneredhealth.com". Matches run over NEW blocks only, so an alert
    means "this just appeared", not "this is still on the page".
    """
    hits = []
    for kw in keywords:
        for b in blocks:
            if kw_hit(b, [kw]):
                hits.append((kw, b))
                break   # one hit per keyword is enough
    return hits


def notify_escalation(cfg, url, diff, hits, reason):
    """Send ONE high-priority alert to the dedicated keyword chat.

    dev 1.39: two independent things can escalate a change.
      "keyword"  - a watched name appeared in new content on any site
      "priority" - any change at all on a site flagged priority
    If both fire on the same check the alert is still sent once, labelled with
    both, so a priority page that also matches a keyword can't double-ping you.
    """
    chat = (cfg.get("keyword_chat_id") or "").strip()
    if not chat:
        return False, "No keyword chat configured"
    name = nickname_for(cfg, url)
    kw_list = ", ".join(sorted({h[0] for h in hits})) if hits else ""

    if reason == "keyword":
        header = f"🚨🚨 <b>KEYWORD MATCH: {_tg_escape(kw_list)}</b>"
    elif reason == "priority":
        header = f"🚨🚨 <b>PRIORITY SITE UPDATED: {_tg_escape(name)}</b>"
    else:
        header = (f"🚨🚨 <b>PRIORITY SITE UPDATED + KEYWORD MATCH: "
                  f"{_tg_escape(kw_list)}</b>")

    lines = [
        header, "",
        f"Site: <b>{_tg_escape(name)}</b>",
        f"URL: {_tg_escape(url)}",
        f"Time: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        "",
    ]
    if hits:
        lines.append("<b>Matched in new content:</b>")
        for kw, block in hits:
            lines.append(f"• {_tg_escape(block)}")
        lines.append("")
    if diff and diff.get("added"):
        lines.append("<b>New content:</b>")
        for b in diff["added"]:
            lines.append("+ " + _tg_escape(b))
        lines.append("")
    if diff and diff.get("removed"):
        lines.append("<b>Removed:</b>")
        for b in diff["removed"]:
            lines.append("- " + _tg_escape(b))
    msg = "\n".join(lines)[:3900]
    return send_telegram(cfg, msg, chat_id=chat)


def notify_ha_webhook(cfg, url, hits, test=False, reason="keyword_match", diff=None):
    """POST a keyword hit to the Home Assistant webhook (wake-me-up path).

    HA webhooks need no auth token, the webhook id IS the secret, so keep the
    URL private. Sent as JSON so the automation can read trigger.json fields.
    Plain LAN request, deliberately not routed through Tor.
    """
    if not cfg.get("ha_webhook_enabled") and not test:
        return False, "HA webhook disabled"
    ha_url = (cfg.get("ha_webhook_url") or "").strip()
    if not ha_url:
        return False, "No HA webhook URL configured"
    name = nickname_for(cfg, url) if url else "webmon"
    payload = {
        "event": "test" if test else reason,
        "site": name,
        "url": url or "",
        "keywords": sorted({k for k, _ in hits}) if hits else [],
        "matches": [{"keyword": k, "block": b} for k, b in (hits or [])],
        # dev 1.39: priority sites escalate with no keyword, so the automation
        # needs the change itself to have something to announce out loud.
        "added": (diff or {}).get("added", []),
        "removed": (diff or {}).get("removed", []),
        "time": datetime.now().isoformat(timespec="seconds"),
    }
    try:
        r = requests.post(ha_url, json=payload, timeout=10)
        if r.status_code == 200:
            return True, "HA webhook fired"
        return False, f"HA returned HTTP {r.status_code}"
    except Exception as e:
        return False, str(e)


def notify_change(cfg, url, diff, items=None, headline=None):
    """Send screenshot + named change text to Telegram. items (2.6.4): the
    victim-by-victim view from describe_change, so lines come with names."""
    # 2.7.6: the text first (that's the notification), then the screenshot
    # silently under it, so one change makes one ping.
    name = nickname_for(cfg, url)
    ok, detail = send_telegram(cfg, format_diff_for_telegram(name, url, diff, items, headline))
    if cfg.get("telegram_screenshots", True):
        _, pdetail = send_telegram_photo(cfg, f"📷 {_tg_escape(name)}", url, silent=True)
    return ok, detail


# ── Names from other webmon modules ──────────────────────────────
# Imported at the BOTTOM on purpose: by the time another module asks for
# one of this module's names, everything above already exists, so the
# modules can use each other without circular-import errors.
from webmon.core import (
    nickname_for, SNAPSHOT_DIR, url_to_filename,
)  # noqa: E402
from webmon.records import ITEM_ORDER, ITEM_STYLE, change_headline  # noqa: E402
from webmon.discord_out import push_text  # noqa: E402
