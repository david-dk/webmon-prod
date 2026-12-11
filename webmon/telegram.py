"""webmon.telegram: Telegram alerts, keyword matching, escalation and the Home Assistant webhook.

Split out of webmon_gui.py in 2.5.0: the code was moved, not changed.
"""

import os
from datetime import datetime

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


def _tg_upload(cfg, method, field, caption, path):
    """POST an image file to a Telegram method (sendPhoto or sendDocument)."""
    token = cfg["telegram_bot_token"]
    chat_id = cfg["telegram_chat_id"]
    api_url = f"https://api.telegram.org/bot{token}/{method}"
    try:
        with open(path, "rb") as fh:
            r = requests.post(
                api_url,
                data={"chat_id": chat_id, "caption": caption[:1024], "parse_mode": "HTML"},
                files={field: ("screenshot.png", fh, "image/png")},
                timeout=60,
            )
        data = r.json()
        if data.get("ok"):
            return True, "sent"
        return False, data.get("description", "Unknown error")
    except Exception as e:
        return False, str(e)


def send_telegram_photo(cfg, caption, url):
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
        ok, detail = _tg_upload(cfg, "sendPhoto", "photo", caption, path)
        if ok:
            return True, "Photo sent"
        # If Telegram rejected the dimensions, fall through and retry as a
        # document. For any other error we also try a document as a last resort.

    ok, detail = _tg_upload(cfg, "sendDocument", "document", caption, path)
    if ok:
        return True, "Document sent (screenshot too large for photo)"
    return False, detail


def _tg_items(diff, items):
    """2.6.4: the change told victim by victim, so a line that vanished from
    under a company (a deadline, a size) is shown with the company's name
    instead of on its own. Returns (lines, blocks it covered)."""
    out, covered = [], set()
    for it in sorted(items, key=lambda x: ITEM_ORDER.index(x["type"]) if x.get("type") in ITEM_ORDER else 99):
        emoji, label, _ = ITEM_STYLE.get(it.get("type"), ("🔔", "Changed", None))
        out.append(f"{emoji} <b>{_tg_escape(label)}: {_tg_escape(it.get('name') or '?')}</b>")
        rest = [x for x in (it.get("lines") or []) if x != it.get("name")]
        covered.update(it.get("lines") or [])
        if it.get("type") == "updated":
            detail = ([f"+ {x}" for x in it.get("plus") or []] + [f"- {x}" for x in it.get("minus") or []])
            covered.update(it.get("plus") or [])
            covered.update(it.get("minus") or [])
        else:
            detail = rest
        for x in detail[:8]:
            out.append("    " + _tg_escape(x))
        out.append("")
    # Anything the victim view didn't place (page text that isn't an entry)
    other = ([f"+ {b}" for b in diff.get("added") or [] if b not in covered]
             + [f"- {b}" for b in diff.get("removed") or [] if b not in covered])
    if other:
        out.append("<b>Other changes:</b>")
        out += [_tg_escape(x) for x in other]
    return out


def format_diff_for_telegram(name, url, diff, items=None):
    """Build a readable, escaped, length-capped change message."""
    lines = [f"🔔 <b>Change detected: {_tg_escape(name)}</b>", f"URL: {_tg_escape(url)}",
             f"Time: {datetime.now().isoformat(timespec='seconds')}", ""]
    if items:
        lines += _tg_items(diff, items)
        if diff.get("truncated"):
            lines += ["", "(change list truncated)"]
        return "\n".join(lines).rstrip()[:3900]
    if diff["added"]:
        lines.append("<b>New content:</b>")
        for b in diff["added"]:
            lines.append("+ " + _tg_escape(b))
        lines.append("")
    if diff["removed"]:
        lines.append("<b>Removed:</b>")
        for b in diff["removed"]:
            lines.append("- " + _tg_escape(b))
    if diff["truncated"]:
        lines.append("")
        lines.append("(change list truncated)")
    msg = "\n".join(lines)
    return msg[:3900]


def match_keywords(blocks, keywords):
    """Return [(keyword, block)] for every keyword found in the given blocks.

    Case-insensitive substring match, so "partnered health" matches
    "Partnered Health LLC" and "partneredhealth" matches
    "www.partneredhealth.com". Matches run over NEW blocks only, so an alert
    means "this just appeared", not "this is still on the page".
    """
    hits = []
    for kw in keywords:
        k = (kw or "").strip().lower()
        if not k:
            continue
        for b in blocks:
            if k in (b or "").lower():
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


def notify_change(cfg, url, diff, items=None):
    """Send screenshot + named change text to Telegram. items (2.6.4): the
    victim-by-victim view from describe_change, so lines come with names."""
    name = nickname_for(cfg, url)
    caption = f"🔔 <b>Change detected: {_tg_escape(name)}</b>\nURL: {_tg_escape(url)}"
    ok, detail = send_telegram_photo(cfg, caption, url)
    # Send the change details as a follow-up text message (handles long diffs)
    if diff["added"] or diff["removed"]:
        send_telegram(cfg, format_diff_for_telegram(name, url, diff, items))
    return ok, detail


# ── Names from other webmon modules ──────────────────────────────
# Imported at the BOTTOM on purpose: by the time another module asks for
# one of this module's names, everything above already exists, so the
# modules can use each other without circular-import errors.
from webmon.core import (
    nickname_for, SNAPSHOT_DIR, url_to_filename,
)  # noqa: E402
from webmon.records import ITEM_ORDER, ITEM_STYLE  # noqa: E402
