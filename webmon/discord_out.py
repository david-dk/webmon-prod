"""webmon.discord_out: Discord webhooks: change / keyword / seizure / ops alerts, health tracking,
the status board, the daily digest, tests, and bot-posted messages over REST.

Split out of webmon_gui.py in 2.5.0: the code was moved, not changed.
"""

import io
import json
import os
import re
import subprocess
import threading
import time
from datetime import datetime, timezone
from urllib.parse import urlparse

import requests

# Needed while this module loads (core never imports anything at the top).
from webmon.core import (
    UPTIME_CHECKS,
)

# ─────────────────────────────────────────────
# DISCORD (webhooks)
# ─────────────────────────────────────────────
# Everything here is plain HTTPS via requests: no extra dependency.
# Webhook roles (all optional except the main one):
#   main     -> change alerts. Can be a normal text channel, or a FORUM channel
#               (turn on "forum mode") to get one thread per monitored site.
#   keyword  -> keyword hits + seizure alerts, with a role ping. Falls back to main.
#   ops      -> site down/up, Tor down/up, monitor started/stopped. Falls back to main.
#   status   -> one live status-board message edited every cycle. Falls back to ops, then main.


DC_FILE_LIMIT = 9_500_000      # keep total uploads under Discord's 10 MB cap (non-boosted servers)
DC_EMBED_BUDGET = 5800         # Discord caps all embeds in one message at 6000 characters
DC_MAX_CARDS = 9               # 10 embeds per message: 1 summary + 9 entry cards

_DC_HOOK_RE = re.compile(
    r"^https://(?:(?:ptb|canary)\.)?discord(?:app)?\.com/api/(?:v\d+/)?webhooks/\d+/[\w-]+/?$"
)
_dc_lock = threading.RLock()

STATUS_EMOJI = {
    "ok": "🟢", "changed": "🟡", "error": "🔴", "baseline": "🔵",
    "pending": "⚪", "paused": "⏸️",
}


def dc_valid_hook(url):
    return bool(_DC_HOOK_RE.match((url or "").strip()))


def _dc_enabled(cfg):
    return bool(cfg.get("discord_enabled") and dc_valid_hook(cfg.get("discord_webhook_url")))


def _dc_load_rt():
    try:
        with open(DISCORD_STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def _dc_save_rt(rt):
    with open(DISCORD_STATE_FILE, "w") as f:
        json.dump(rt, f, indent=2)


def _now_epoch():
    return int(time.time())


def _epoch(iso):
    try:
        return int(datetime.fromisoformat(iso).timestamp())
    except Exception:
        return None


def _rel(iso, empty="never"):
    """Discord timestamp markup: renders as '5 minutes ago' in each viewer's own timezone."""
    e = _epoch(iso) if iso else None
    return f"<t:{e}:R>" if e else empty


def _utc_iso():
    return datetime.now(timezone.utc).isoformat()


def _trim(s, n):
    s = str(s or "")
    return s if len(s) <= n else s[: max(0, n - 1)] + "…"


_MD_RE = re.compile(r"([\\*_`~|>#\[\]])")


def _md(s):
    """Escape Discord markdown so leak-site text can't break formatting."""
    return _MD_RE.sub(r"\\\1", str(s or ""))


def _footer():
    return {"text": f"DKrypt webmon v{read_version()}"}


# ── Phone notifications (2.6.3) ──────────────
# A phone's notification shows the message's text as typed: Discord markdown
# (**, `, backslash escapes) appears raw, a role ping at the start pushes the
# point off screen, and embed-only posts have no text at all. Every post goes
# through phone_ready(): plain first line, ping at the end, a sender name that
# says what happened, and Discord's @silent flag for posts that shouldn't buzz.

DC_SILENT = 4096                                  # SUPPRESS_NOTIFICATIONS: posts, but no push
DC_SILENT_KINDS_DEFAULT = ["ops", "status", "digest", "feed"]   # 2.6.5: group copies notify again
DC_LOUD_KINDS = ("site", "keyword", "deadline")   # these get a text line if they have none
DC_PUSH_NAMES = {
    "site": "Leak alert", "keyword": "Keyword hit", "seizure": "Possible seizure",
    "deadline": "Deadline", "ops": "webmon ops", "status": "webmon status",
    "digest": "webmon digest", "feed": "ransomware.live",
}
_PUSH_MENTION_RE = re.compile(r"<@[&!]?\d+>|@everyone|@here")
_PUSH_TS_RE = re.compile(r"\s*<t:\d+(?::[tTdDfFR])?>")
_PUSH_UNESC_RE = re.compile(r"\\([\\*_`~|>#\[\]])")


def push_text(s):
    """The message's first line as a phone shows it: no markdown, pings last."""
    s = str(s or "")
    mentions = list(dict.fromkeys(_PUSH_MENTION_RE.findall(s)))
    s = _PUSH_TS_RE.sub("", _PUSH_MENTION_RE.sub(" ", s))
    for mark in ("**", "__", "~~", "||", "`"):
        s = s.replace(mark, "")
    s = _PUSH_UNESC_RE.sub(r"\1", s)
    s = re.sub(r"\s+", " ", s).strip()
    return f"{s} {' '.join(mentions)}".strip() if mentions else s


def _clean_push(cfg):
    return cfg.get("discord_clean_push", True)


def _silent_kinds(cfg):
    kinds = cfg.get("discord_silent_kinds")
    return DC_SILENT_KINDS_DEFAULT if kinds is None else kinds


def push_name(cfg, kind):
    """Sender name for a kind of post (the notification's title), or None to keep the default."""
    if _clean_push(cfg) and cfg.get("discord_typed_names", True):
        return DC_PUSH_NAMES.get(kind)
    return None


def phone_ready(cfg, kind, payload):
    """Copy of payload tidied for phone notifications (see the note above)."""
    p = dict(payload)
    if not _clean_push(cfg):
        return p
    if p.get("content"):
        p["content"] = _trim(push_text(p["content"]), 2000)
    elif kind in DC_LOUD_KINDS and p.get("embeds") and not int(p.get("flags") or 0) & DC_SILENT:
        title = push_text((p["embeds"][0] or {}).get("title"))
        if title:
            p["content"] = _trim(title, 200)
    if kind in _silent_kinds(cfg):
        p["flags"] = int(p.get("flags") or 0) | DC_SILENT
    name = push_name(cfg, kind)
    if name and "username" not in p:
        p["username"] = name
    return p


def _site_thread(cfg, url):
    nick = (cfg.get("nicknames", {}) or {}).get(url)
    if not nick:
        host = urlparse(url).hostname or url
        nick = host if len(host) <= 30 else host[:24] + "…" + host[-6:]
    return f"site:{url_to_filename(url)}", _trim(nick, 100)


def _dc_hook(cfg, kind):
    """Resolve which webhook a message kind goes to (with fallbacks)."""
    main = (cfg.get("discord_webhook_url") or "").strip()
    kw = (cfg.get("discord_keyword_webhook_url") or "").strip()
    ops = (cfg.get("discord_ops_webhook_url") or "").strip()
    status = (cfg.get("discord_status_webhook_url") or "").strip()
    order = {
        "site": [main],
        "keyword": [kw, main],
        "ops": [ops, main],
        "status": [status, ops, main],
        "digest": [(cfg.get("discord_digest_webhook_url") or "").strip(), main],
        "deadline": [(cfg.get("discord_deadline_webhook_url") or "").strip(), kw, main],
    }.get(kind, [main])
    for h in order:
        if dc_valid_hook(h):
            return h.rstrip("/")
    return None


def _dc_is_forum(cfg, hook):
    main = (cfg.get("discord_webhook_url") or "").strip().rstrip("/")
    return bool(cfg.get("discord_forum_threads")) and hook == main


def _dc_request(method, url, payload=None, files=None, params=None, headers=None, give_up_over=None):
    """Call the Discord API. Returns (json_or_{}, None) or (None, error_text).
    Retries on rate limits (429) using Discord's retry_after."""
    for _ in range(4):
        try:
            if files:
                multipart = {"payload_json": (None, json.dumps(payload or {}), "application/json")}
                for i, (fname, data, mime) in enumerate(files):
                    multipart[f"files[{i}]"] = (fname, data, mime)
                r = requests.request(method, url, params=params, files=multipart, timeout=90, headers=headers)
            elif method == "GET":
                r = requests.request(method, url, params=params, timeout=20, headers=headers)
            else:
                r = requests.request(method, url, params=params, json=payload or {}, timeout=20, headers=headers)
        except Exception as e:
            return None, str(e)
        if r.status_code == 429:
            try:
                wait = float(r.json().get("retry_after", 1))
            except Exception:
                wait = 1.0
            if give_up_over is not None and wait > give_up_over:
                return None, f"Discord rate limit: retry in {int(wait)}s"
            time.sleep(min(wait, 15) + 0.25)
            continue
        if r.status_code >= 400:
            try:
                err = r.json()
            except Exception:
                err = {"message": (r.text or "")[:200]}
            code = err.get("code", "?")
            msg = f"HTTP {r.status_code}: {err.get('message', err)} (code {code})"
            if str(code) == "220001":
                msg += " - this webhook is in a Forum channel: tick 'Forum mode' under ⚙ › Discord"
            if str(code) == "220003":
                msg += " - 'Forum mode' is on but this webhook is a normal text channel: untick it under ⚙ › Discord"
            if r.status_code == 404 and str(code) == "10015":
                msg += " - the webhook was deleted in Discord; create a new one"
            return None, msg
        try:
            return (r.json() if r.content else {}), None
        except Exception:
            return {}, None
    return None, "Discord rate limit: gave up after retries"


_THREAD_GONE_CODES = ("code 10003)", "code 50083)", "code 160005)")


def dc_send(cfg, kind, payload, files=None, thread_key=None, thread_name=None, components=None):
    """Post a message to the right webhook. In forum mode, routes into (and
    creates on first use) a thread per thread_key. Returns (message_json, err).

    1.7: when buttons are passed and the bot is online, the bot posts it (same
    channel / thread) so the buttons work; otherwise the webhook posts it
    without buttons."""
    hook = _dc_hook(cfg, kind)
    if not hook:
        return None, "Discord webhook not configured"
    payload = phone_ready(cfg, kind, payload)
    if components and _bot_can_post(cfg):
        with _dc_lock:
            msg, err = _bot_send(cfg, hook, payload, files, thread_key, thread_name,
                                 components, _dc_is_forum(cfg, hook))
        if msg is not None:
            return msg, None
        add_log("WARN", f"Bot couldn't post this alert ({err}); sent by webhook without buttons. "
                        f"Re-invite the bot from ⚙ › Discord Bot if it lacks permissions.")
    payload.setdefault("username", (cfg.get("discord_username") or "DKrypt webmon")[:80])
    if (cfg.get("discord_avatar_url") or "").startswith("http"):
        payload.setdefault("avatar_url", cfg["discord_avatar_url"])
    payload.setdefault("allowed_mentions", {"parse": []})
    params = {"wait": "true"}

    with _dc_lock:   # serialise posts: respects rate limits, avoids duplicate threads
        if not _dc_is_forum(cfg, hook):
            return _dc_request("POST", hook, payload, files, params)

        key = thread_key or "general"
        rt = _dc_load_rt()
        tid = (rt.get("threads") or {}).get(key)
        if tid:
            msg, err = _dc_request("POST", hook, payload, files, {**params, "thread_id": tid})
            if msg is not None:
                return msg, None
            if not any(c in err for c in _THREAD_GONE_CODES):
                return None, err
            # Thread was deleted / archived / locked: start a fresh one below.
        payload["thread_name"] = _trim(thread_name or key, 100)
        msg, err = _dc_request("POST", hook, payload, files, params)
        if msg is not None and msg.get("channel_id"):
            rt = _dc_load_rt()
            rt.setdefault("threads", {})[key] = msg["channel_id"]
            _dc_save_rt(rt)
        return msg, err


def dc_edit(hook, msg_id, payload, thread_id=None):
    params = {"thread_id": thread_id} if thread_id else None
    return _dc_request("PATCH", f"{hook}/messages/{msg_id}", payload, None, params)


# ── Screenshots ──────────────────────────────

def _dc_screenshot_files(cfg, url, include_full=None):
    """Return (files, image_ref). Full-page leak-site captures are very tall, so
    (with Pillow installed) a top-of-page preview is cropped for the embed and
    the full PNG is attached too when it fits under the upload cap."""
    path = screenshot_path(url)
    if not os.path.exists(path):
        return [], None
    if include_full is None:
        include_full = cfg.get("discord_attach_full_screenshot", True)
    with open(path, "rb") as fh:
        full = fh.read()

    preview, pname, pmime = None, "preview.png", "image/png"
    try:
        from PIL import Image
        with Image.open(io.BytesIO(full)) as im:
            w, h = im.size
            max_h = max(900, int(w * 1.4))
            crop = im.crop((0, 0, w, max_h)) if h > max_h else im.copy()
            if crop.width > 1400:
                crop = crop.resize((1400, int(crop.height * 1400 / crop.width)))
            crop = crop.convert("RGB")
            buf = io.BytesIO()
            crop.save(buf, "PNG", optimize=True)
            preview = buf.getvalue()
            if len(preview) > 3_000_000:
                buf = io.BytesIO()
                crop.save(buf, "JPEG", quality=82)
                preview, pname, pmime = buf.getvalue(), "preview.jpg", "image/jpeg"
    except Exception:
        preview = None   # Pillow not installed or unreadable image

    files, ref, total = [], None, 0
    if preview:
        files.append((pname, preview, pmime))
        ref, total = f"attachment://{pname}", len(preview)
        if include_full and total + len(full) <= DC_FILE_LIMIT:
            files.append(("full-page.png", full, "image/png"))
    elif len(full) <= DC_FILE_LIMIT:
        files.append(("screenshot.png", full, "image/png"))
        ref = "attachment://screenshot.png"
    return files, ref


# ── Change alerts ────────────────────────────

def _embed_len(e):
    n = len(e.get("title", "")) + len(e.get("description", ""))
    n += len((e.get("footer") or {}).get("text", ""))
    for f in e.get("fields", []):
        n += len(f.get("name", "")) + len(f.get("value", ""))
    return n


def _codeblock(lines, limit):
    """Fit as many diff lines as possible in a ```diff block. Returns (text, shown)."""
    out, used = [], len("```diff\n\n```")
    for i, line in enumerate(lines):
        line = line.replace("```", "'''")
        if used + len(line) + 1 > limit:
            return ("```diff\n" + "\n".join(out) + "\n```" if out else ""), i
        out.append(line)
        used += len(line) + 1
    return ("```diff\n" + "\n".join(out) + "\n```" if out else ""), len(lines)


def build_change_embeds(cfg, url, diff, when_iso=None, history=None, image_ref=None, test=False, enrich=None):
    """Build the change alert. Returns (embeds, overflow_text_or_None)."""
    name = nickname_for(cfg, url)
    added = list(diff.get("added") or [])
    removed = list(diff.get("removed") or [])
    epoch = _epoch(when_iso) if when_iso else None
    epoch = epoch or _now_epoch()
    kws = [k.strip().lower() for k in cfg.get("keywords", []) if k and k.strip()]

    if added:
        color = DC_GREEN
        headline = f"🆕 {len(added)} new" + (f" · 🗑️ {len(removed)} removed" if removed else "")
    else:
        color = DC_AMBER
        headline = f"🗑️ {len(removed)} removed"
    title = _trim(f"{'[TEST] ' if test else ''}{headline} | {name}", 256)

    # One card per new entry (up to 9). Entries containing a watched keyword are red.
    cards, card_budget = [], 3000
    if cfg.get("discord_victim_cards", True) and added:
        for b in added[:DC_MAX_CARDS]:
            hit = any(k in b.lower() for k in kws)
            desc = ("🚨 " if hit else "🆕 ") + "**" + _md(_trim(b, 280)) + "**"
            found = (enrich or {}).get(b) or []
            if found:
                # 1.7: what ransomware.live knows about this victim (other claims, sector, country)
                desc += "\n🌐 " + "\n🌐 ".join(rl_victim_line(v) for v in found[:2])
                if len(found) > 2:
                    desc += f"\n🌐 …{len(found) - 2} more on ransomware.live"
            if card_budget - len(desc) < 0:
                break
            card_budget -= len(desc)
            cards.append({"description": desc, "color": DC_RED if hit else DC_GREEN})
    shown_as_cards = len(cards)

    diff_lines = [f"+ {b}" for b in added[shown_as_cards:]] + [f"- {b}" for b in removed]
    intro = f"**{_md(name)}** changed <t:{epoch}:R> · <t:{epoch}:f>"
    if removed and not added:
        intro += ("\n⚠️ Entries disappeared. That often means a ransom was paid, "
                  "a negotiation started, or the post was pulled.")
    if shown_as_cards:
        intro += f"\nNew entries are shown as cards below."

    fields = [{"name": "URL", "value": _trim(url, 1000), "inline": False}]
    hist = history or []
    if len(hist) > 1 and hist[1].get("ts"):
        fields.append({"name": "Previous change", "value": _rel(hist[1]["ts"]), "inline": True})
    fields.append({"name": "Changes logged", "value": str(max(len(hist), 1)), "inline": True})

    used = len(title) + len(_footer()["text"]) + sum(len(f["name"]) + len(f["value"]) for f in fields)
    used += sum(_embed_len(c) for c in cards)
    desc_limit = max(300, min(4000, DC_EMBED_BUDGET - used - len(intro) - 4))
    code, shown = _codeblock(diff_lines, desc_limit)
    desc = intro + ("\n" + code if code else "")
    overflow = None
    if shown < len(diff_lines) or diff.get("truncated"):
        hidden = len(diff_lines) - shown
        if hidden:
            desc += f"\n…and {hidden} more line(s) in **changes.txt**"
        overflow = "\n".join([f"+ {b}" for b in added] + [f"- {b}" for b in removed])
        if diff.get("truncated"):
            overflow += "\n\n(the monitor capped this change list)"

    main = {
        "title": title,
        "description": _trim(desc, 4096),
        "color": color,
        "fields": fields,
        "timestamp": _utc_iso(),
        "footer": _footer(),
    }
    if url.startswith("http"):
        main["url"] = url
    if image_ref:
        main["image"] = {"url": image_ref}
    return [main] + cards, overflow


def dc_notify_change(cfg, url, diff, entry=None, test=False):
    entry = entry or {}
    if entry.get("last_items") and cfg.get("discord_smart_alerts", True):
        head = None if test else batch_headline(cfg, url, entry["last_items"])
        if head:                                  # 2.8: a big drop on a board site
            return dc_notify_batch(cfg, url, entry["last_items"], head)
        return dc_notify_items(cfg, url, diff, entry, test)
    files, ref = ([], None)
    if cfg.get("discord_screenshots", True):
        files, ref = _dc_screenshot_files(cfg, url)
    enrich = _safe(rl_enrich_blocks, cfg, (diff.get("added") or [])[:DC_MAX_CARDS]) or {}
    embeds, overflow = build_change_embeds(
        cfg, url, diff, entry.get("last_changed"), entry.get("history"), ref, test, enrich)
    txt = [("changes.txt", overflow.encode("utf-8"), "text/plain")] if overflow else []
    name = nickname_for(cfg, url)
    n_add, n_rem = len(diff.get("added") or []), len(diff.get("removed") or [])
    content = (f"{'🧪 ' if test else ''}🆕 **{_md(_trim(name, 80))}**: {n_add} new entr{'y' if n_add == 1 else 'ies'}"
               if n_add else f"{'🧪 ' if test else ''}🗑️ **{_md(_trim(name, 80))}**: {n_rem} entr{'y' if n_rem == 1 else 'ies'} removed")
    payload = {"content": content, "embeds": embeds}
    tkey, tname = ("test", "🧪 Tests") if test else _site_thread(cfg, url)
    comps = _alert_buttons(cfg, url, diff.get("added") or [], entry.get("last_changed"))

    pics = []
    if cfg.get("discord_images_below", True) and files:
        # 2.7.5: picture in a silent message under the alert (see dc_notify_items)
        pics, files = files, []
        for e in embeds:
            e.pop("image", None)
    msg, err = dc_send(cfg, "site", payload, files + txt, tkey, tname, components=comps)
    if msg is not None and pics:
        _safe(dc_send, cfg, "site", _images_below_payload([], pics, {}, ref), pics, tkey, tname)
    if msg is None and err and err.startswith("HTTP 413"):
        # Upload too big for this server: drop the images, keep the text.
        for e in embeds:
            e.pop("image", None)
        files = []
        msg, err = dc_send(cfg, "site", payload, txt, tkey, tname, components=comps)
    if not test and cfg.get("discord_group_channels"):
        # 1.8: same alert, also in the group's own channel (forum/main still gets it)
        gmsg, gerr = _safe(dc_send_group_copy, cfg, url, payload, files + txt, comps) or (None, "error")
        if gmsg is None and gerr not in ("off",):
            add_log("WARN", f"Group channel copy not sent: {gerr}")
    return msg is not None, (err or "sent")


def dc_notify_items(cfg, url, diff, entry, test=False):
    """2.0: one card per victim, with facts, a change type and its own crop."""
    items = entry["last_items"]
    files, crop_refs = [], {}
    below = cfg.get("discord_images_below", True)
    if cfg.get("discord_screenshots", True):
        for i, it in enumerate(items[:DC_MAX_CARDS - 1]):
            if it["type"] == "removed":
                continue
            png = crop_for(url, it.get("lines") or [])
            if png:
                name = f"victim-{i + 1}.png"
                files.append((name, png, "image/png"))
                crop_refs[i] = f"attachment://{name}"
        if not crop_refs:
            pf, ref = _dc_screenshot_files(cfg, url)
            files += pf
        elif cfg.get("discord_attach_full_screenshot", True) and has_screenshot(url):
            with open(screenshot_path(url), "rb") as fh:
                full = fh.read()
            if sum(len(f[1]) for f in files) + len(full) <= DC_FILE_LIMIT:
                files.append(("full-page.png", full, "image/png"))
    enrich = {}
    if rl_enabled(cfg) and cfg.get("rlive_enrich", True):
        for i, it in enumerate(items[:DC_MAX_CARDS]):
            if it.get("domain"):
                found, err = rl_search(cfg, it["domain"], 5)
                if found:
                    enrich[i] = found
                elif err:
                    break
    embeds, overflow = build_item_embeds(cfg, url, items, entry.get("last_changed"), entry.get("history"),
                                         enrich, {} if below else crop_refs, test)
    shot_ref = next((f"attachment://{n}" for n, _, _ in files if n.startswith(("preview", "screenshot"))), None)
    if not crop_refs and shot_ref and not below:
        embeds[0]["image"] = {"url": shot_ref}
    # 2.7.5: pictures go in a second, silent message under the alert, so the
    # phone notification is text only (Android shows an attached picture).
    pics = files if below else []
    if below:
        files = []
    if overflow or diff.get("truncated"):
        full_txt = "\n".join([f"+ {b}" for b in diff.get("added") or []] + [f"- {b}" for b in diff.get("removed") or []])
        files.append(("changes.txt", full_txt.encode("utf-8"), "text/plain"))
    site = None if (_dc_is_forum(cfg, _dc_hook(cfg, "site")) and not test) else nickname_for(cfg, url)
    content = ("🧪 " if test else "") + change_headline(site, items)
    payload = {"content": content, "embeds": embeds}
    tkey, tname = ("test", "🧪 Tests") if test else _site_thread(cfg, url)
    trackable = [it for it in items if it["type"] != "removed"][:DC_MAX_CARDS]
    comps = _alert_buttons(cfg, url, [" · ".join(it.get("lines") or [it["name"]]) for it in trackable],
                           entry.get("last_changed"), [it["name"] for it in trackable])
    msg, err = dc_send(cfg, "site", payload, files, tkey, tname, components=comps)
    if msg is None and err and err.startswith("HTTP 413"):
        for e in embeds:
            e.pop("image", None)
        files = [f for f in files if f[0] == "changes.txt"]
        msg, err = dc_send(cfg, "site", payload, files, tkey, tname, components=comps)
    below_payload = _images_below_payload(items, pics, crop_refs, shot_ref) if pics else None
    if msg is not None and below_payload:
        _safe(dc_send, cfg, "site", below_payload, pics, tkey, tname)
    if not test and cfg.get("discord_group_channels"):
        gpayload = {**payload, "content": ("🧪 " if test else "") + change_headline(None, items)}
        gmsg, gerr = _safe(dc_send_group_copy, cfg, url, gpayload, files, comps) or (None, "error")
        if gmsg is None and gerr not in ("off",):
            add_log("WARN", f"Group channel copy not sent: {gerr}")
        elif gmsg is not None and below_payload:
            _safe(dc_send_group_copy, cfg, url, below_payload, pics, None)
    return msg is not None, (err or "sent")


def _images_below_payload(items, files, crop_refs, shot_ref):
    """2.7.5: the silent message that carries an alert's pictures, one per victim
    crop (titled with the name), else the page preview. The full-page PNG rides
    along as a plain attachment."""
    embeds = []
    for i, ref in sorted(crop_refs.items()):
        if i < len(items):
            emoji = ITEM_STYLE.get(items[i]["type"], ("🔔",))[0]
            embeds.append({"title": _trim(f"{emoji} {items[i]['name']}", 250), "image": {"url": ref},
                           "color": DC_GREY})
    if not embeds and shot_ref:
        embeds.append({"title": "Screenshot", "image": {"url": shot_ref}, "color": DC_GREY})
    if not embeds and not files:
        return None
    return {"embeds": embeds[:10], "flags": DC_SILENT, "allowed_mentions": {"parse": []}}


def _alert_buttons(cfg, url, new_blocks, seen_iso=None, labels=None):
    """1.7: ⏰ per new entry (up to 9), then ⏸ Pause site. (✅ Reviewed removed in 2.6.1.)"""
    if not _bot_can_post(cfg):
        return None
    shown = list(new_blocks)[:DC_MAX_CARDS]
    keys = register_entries(url, shown, seen_iso)
    labels = list(labels or shown)
    btns = [_btn("⏰", f"{i + 1}. {labels[i]}" if len(shown) > 1 else "Track deadline", f"t:{k}")
            for i, k in enumerate(keys)]
    btns += [_btn("⏸️", "Pause site", f"p:{url_to_filename(url)[:12]}")]
    return _components(btns)


# ── Keyword + seizure alerts (loud) ──────────

def _dc_mention(cfg):
    m = (cfg.get("discord_keyword_mention") or "").strip()
    if not m:
        return "", {"parse": []}
    ml = m.lower().lstrip("@")
    if ml in ("everyone", "here"):
        return f"@{ml}", {"parse": ["everyone"]}
    digits = re.sub(r"\D", "", m)
    if digits:
        return f"<@&{digits}>", {"roles": [digits]}
    return "", {"parse": []}


def dc_notify_escalation(cfg, url, diff, hits, reason, test=False):
    """Loud alert (role ping) for the two escalation paths:
    "keyword" (watched name in new content), "priority" (any change on a
    priority site), or "keyword_and_priority". Mirrors notify_escalation()."""
    name = nickname_for(cfg, url)
    kw_list = ", ".join(sorted({k for k, _ in hits})) if hits else ""
    mention, allowed = _dc_mention(cfg)
    if reason == "keyword":
        head, short = f"🚨 KEYWORD MATCH: {kw_list}", f"Keyword match **{_md(_trim(kw_list, 200))}**"
    elif reason == "priority":
        head, short = f"🚨 PRIORITY SITE UPDATED | {name}", "Priority site updated"
    else:
        head, short = (f"🚨 PRIORITY SITE UPDATED + KEYWORD MATCH: {kw_list}",
                       f"Priority site updated + keyword **{_md(_trim(kw_list, 200))}**")
    parts = [f"🔎 **{_md(kw)}**\n> {_md(_trim(block, 500))}" for kw, block in (hits or [])]
    desc = f"On **{_md(name)}**"
    if parts:
        desc += "\n\n" + "\n\n".join(parts)
    diff = diff or {}
    if reason != "keyword" and (diff.get("added") or diff.get("removed")):
        lines = [f"+ {b}" for b in diff.get("added") or []] + [f"- {b}" for b in diff.get("removed") or []]
        code, _ = _codeblock(lines, max(300, 3800 - len(desc)))
        desc += "\n" + code
    embed = {
        "title": _trim(("[TEST] " if test else "") + head, 256),
        "description": _trim(desc, 4000),
        "color": DC_RED,
        "fields": [
            {"name": "Site", "value": _trim(name, 1024), "inline": True},
            {"name": "Detected", "value": f"<t:{_now_epoch()}:R>", "inline": True},
            {"name": "URL", "value": _trim(url, 1000), "inline": False},
        ],
        "timestamp": _utc_iso(),
        "footer": _footer(),
    }
    files, ref = (_dc_screenshot_files(cfg, url, include_full=False)
                  if cfg.get("discord_screenshots", True) else ([], None))
    if ref:
        embed["image"] = {"url": ref}
    content = f"{mention} 🚨 {short} on **{_md(_trim(name, 80))}**".strip()
    payload = {"content": content, "embeds": [embed], "allowed_mentions": allowed}
    tkey, tname = ("test", "🧪 Tests") if test else _site_thread(cfg, url)
    track = [b for _, b in (hits or [])] or list(diff.get("added") or [])
    msg, err = dc_send(cfg, "keyword", payload, files, tkey, tname,
                       components=_alert_buttons(cfg, url, track))
    return msg is not None, (err or "sent")


def dc_notify_keywords(cfg, url, hits, test=False):
    return dc_notify_escalation(cfg, url, None, hits, "keyword", test)


def notify_seizure(cfg, url, phrases, new_blocks):
    """Possible law-enforcement takedown: loud alert on Discord + Telegram."""
    name = nickname_for(cfg, url)
    lines = [b for b in new_blocks if any(p in b.lower() for p in phrases)][:5]
    if _dc_enabled(cfg):
        mention, allowed = _dc_mention(cfg)
        embed = {
            "title": _trim(f"🚔 POSSIBLE SEIZURE / TAKEDOWN | {name}", 256),
            "description": _trim(
                f"**{_md(name)}** now shows law-enforcement wording.\n\n"
                + "\n".join(f"> {_md(_trim(b, 400))}" for b in lines), 4000),
            "color": DC_POLICE,
            "fields": [
                {"name": "Matched", "value": _trim(", ".join(phrases), 1024), "inline": False},
                {"name": "URL", "value": _trim(url, 1000), "inline": False},
            ],
            "timestamp": _utc_iso(),
            "footer": _footer(),
        }
        files, ref = _dc_screenshot_files(cfg, url, include_full=False)
        if ref:
            embed["image"] = {"url": ref}
        payload = {"content": f"{mention} 🚔 Possible seizure of **{_md(_trim(name, 80))}**".strip(),
                   "embeds": [embed], "allowed_mentions": allowed}
        if push_name(cfg, "seizure"):
            payload["username"] = push_name(cfg, "seizure")
        msg, err = dc_send(cfg, "keyword", payload, files, *_site_thread(cfg, url))
        add_log("INFO" if msg is not None else "ERROR",
                f"Seizure alert to Discord: {'sent' if msg is not None else err}")
    if cfg.get("ha_webhook_enabled"):
        hok, hdetail = notify_ha_webhook(cfg, url, [], reason="seizure",
                                         diff={"added": lines, "removed": []})
        add_log("INFO" if hok else "ERROR", f"Seizure alert to Home Assistant: {hdetail}")
    if cfg.get("telegram_enabled"):
        tmsg = "\n".join([
            f"🚔 <b>POSSIBLE SEIZURE / TAKEDOWN: {_tg_escape(name)}</b>",
            f"URL: {_tg_escape(url)}",
            f"Matched: {_tg_escape(', '.join(phrases))}", "",
        ] + [f"• {_tg_escape(_trim(b, 400))}" for b in lines])[:3900]
        send_telegram(cfg, tmsg)
        if (cfg.get("keyword_chat_id") or "").strip():
            send_telegram(cfg, tmsg, chat_id=cfg["keyword_chat_id"].strip())


# ── Ops alerts (health, Tor, monitor) ────────

def dc_ops(cfg, title, desc, color, fields=None, content=None):
    if not _dc_enabled(cfg):
        return False, "Discord disabled"
    embed = {"title": _trim(title, 256), "description": _trim(desc, 4000), "color": color,
             "timestamp": _utc_iso(), "footer": _footer()}
    if fields:
        embed["fields"] = fields
    payload = {"embeds": [embed]}
    if content:
        payload["content"] = content
    msg, err = dc_send(cfg, "ops", payload, None, "system", "⚙️ System")
    return msg is not None, (err or "sent")


def _fmt_duration(seconds):
    seconds = max(0, int(seconds))
    d, rem = divmod(seconds, 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    parts = [f"{d}d"] if d else []
    if h:
        parts.append(f"{h}h")
    if m or not parts:
        parts.append(f"{m}m")
    return " ".join(parts)


def _health_strip(entry, n=UPTIME_CHECKS):
    """1.6.1: the dashboard's uptime strip as emoji, oldest on the left.
    Returns (strip, ups, total)."""
    checks = list((entry or {}).get("checks") or [])[-n:]
    ups = sum(1 for c in checks if c.get("up"))
    strip = "⬛" * (n - len(checks)) + "".join("🟩" if c.get("up") else "🟥" for c in checks)
    return strip, ups, len(checks)


def _health_field(entry):
    strip, ups, total = _health_strip(entry)
    return {"name": f"Last {UPTIME_CHECKS} checks (oldest first)",
            "value": f"{strip}\n**{ups}/{total}** up" if total else f"{strip}\nNo checks yet",
            "inline": False}


def record_check_result(cfg, state, url, result, error_msg=None):
    """Track consecutive failures per site and send down / recovered alerts."""
    entry = state.setdefault(url, {})
    name = nickname_for(cfg, url)
    now = datetime.now().isoformat(timespec="seconds")
    if result == "error":
        entry["fail_streak"] = int(entry.get("fail_streak", 0)) + 1
        entry.setdefault("down_since", now)
        if error_msg:
            entry["last_error"] = _trim(error_msg, 300)
        thr = max(1, int(cfg.get("discord_health_threshold", 3) or 3))
        if (entry["fail_streak"] >= thr and not entry.get("down_alerted")
                and cfg.get("discord_health_alerts", True) and _dc_enabled(cfg)):
            ok, detail = dc_ops(
                cfg, f"🔴 {name} is not loading",
                f"**{_md(name)}** failed **{entry['fail_streak']}** checks in a row "
                f"(first failure {_rel(entry['down_since'])}).",
                DC_RED,
                [_health_field(entry),
                 {"name": "Last error", "value": _trim(entry.get("last_error") or "Page only partly loaded", 1000)},
                 {"name": "URL", "value": _trim(url, 1000)}])
            entry["down_alerted"] = True
            _in_background(refresh_discord_names, {u: dict(v) for u, v in state.items()})
            add_log("INFO" if ok else "ERROR", f"Site-down alert for {name}: {detail}")
    elif result in ("ok", "changed", "baseline"):
        if entry.get("down_alerted") and cfg.get("discord_health_alerts", True) and _dc_enabled(cfg):
            since = _epoch(entry.get("down_since") or now) or _now_epoch()
            ok, detail = dc_ops(
                cfg, f"🟢 {name} is back",
                f"**{_md(name)}** loaded again after about **{_fmt_duration(_now_epoch() - since)}** "
                f"({entry.get('fail_streak', 0)} failed checks).", DC_GREEN, [_health_field(entry)])
            add_log("INFO" if ok else "ERROR", f"Recovery alert for {name}: {detail}")
        was_down = entry.get("down_alerted")
        for k in ("fail_streak", "down_since", "down_alerted", "last_error"):
            entry.pop(k, None)
        if was_down:
            _in_background(refresh_discord_names, {u: dict(v) for u, v in state.items()})


def tor_is_active():
    """True / False from systemd, or None if it can't be determined."""
    try:
        r = subprocess.run(["systemctl", "is-active", "tor@default"],
                           capture_output=True, text=True, timeout=10)
        return r.stdout.strip() == "active"
    except Exception:
        return None


_tor_last = None


def watch_tor(cfg):
    global _tor_last
    now = tor_is_active()
    if now is None:
        return
    if cfg.get("discord_tor_alerts", True) and _dc_enabled(cfg):
        if now is False and _tor_last is not False:
            dc_ops(cfg, "🧅 Tor is down",
                   "The Tor service is not running, so .onion sites can't be checked. "
                   "Click the TOR badge in the dashboard to restart it.", DC_RED)
        elif now is True and _tor_last is False:
            dc_ops(cfg, "🧅 Tor is back", "The Tor service is running again.", DC_GREEN)
    _tor_last = now


def dc_monitor_state(running, source="dashboard"):
    cfg = load_config()
    if cfg.get("discord_monitor_state_alerts", True) and _dc_enabled(cfg):
        if running:
            dc_ops(cfg, "▶️ Monitoring started",
                   f"Started from {_md(source)}. Checking {len(cfg.get('urls', []))} site(s) "
                   f"every {int(cfg.get('interval_seconds', 1800)) // 60} min.", DC_BLUE)
        else:
            dc_ops(cfg, "⏹️ Monitoring stopped",
                   f"Stopped from {_md(source)}. No sites will be checked until it is started again.",
                   DC_AMBER)
    dc_update_status_board(cfg, load_state())


# ── Status board (one message, edited in place) ─

def _count_recent(hist, since, until=None):
    n = 0
    for h in hist or []:
        e = _epoch(h.get("ts"))
        if e and e >= since and (until is None or e < until):
            n += len(h.get("added") or [])
    return n


def build_status_embed(cfg, state):
    urls = cfg.get("urls", [])
    paused = set(cfg.get("paused_urls", []))
    tor = tor_is_active()
    day_ago = _now_epoch() - 86400

    head = [f"Monitor: {'🟢 **running**' if wm_engine.monitor_running else '🔴 **stopped**'}"
            f"  ·  Tor: {'🟢 up' if tor else ('🔴 down' if tor is False else '❔ unknown')}"]
    if wm_engine.monitor_running and wm_engine._next_check_at:
        head.append(f"Next check <t:{wm_engine._next_check_at}:R>")
    head.append(f"Updated <t:{_now_epoch()}:R>")

    fields, worst, overflow = [], "ok", []
    for i, u in enumerate(urls):
        s = state.get(u, {}) or {}
        status = "paused" if u in paused else (s.get("status") or "pending")
        if status == "error":
            worst = "error"
        elif status == "changed" and worst != "error":
            worst = "changed"
        new24 = _count_recent(s.get("history"), day_ago)
        prio = "🚨 " if ((cfg.get("sites") or {}).get(u) or {}).get("priority") else ""
        line = f"{STATUS_EMOJI.get(status, '⚪')} {prio}{nickname_for(cfg, u)}"
        if i >= 24:
            overflow.append(_trim(line, 80))
            continue
        strip, ups, total = _health_strip(s, 10)
        val = [strip + (f" {ups}/{total}" if total else ""),
               f"Checked {_rel(s.get('last_checked'))}", f"Changed {_rel(s.get('last_changed'), '-')}"]
        if new24:
            val.append(f"🆕 {new24} new in 24h")
        if s.get("on_backup"):
            val.append("↪️ On the backup address")
        if s.get("fail_streak"):
            val.append(f"⚠️ {s['fail_streak']} failed in a row")
        fields.append({"name": _trim(line, 256), "value": _trim("\n".join(val), 1024), "inline": True})

    desc = "\n".join(head)
    if overflow:
        desc += "\n\n" + "\n".join(overflow)
    if not urls:
        desc += "\n\nNo sites configured yet."
    return {
        "title": "📡 DKrypt webmon status",
        "description": _trim(desc, 4000),
        "color": {"ok": DC_GREEN, "changed": DC_AMBER, "error": DC_RED}[worst],
        "fields": fields,
        "timestamp": _utc_iso(),
        "footer": {"text": f"Live board · edited after every check · v{read_version()}"},
    }


def dc_update_status_board(cfg, state, force_new=False):
    if not _dc_enabled(cfg) or not cfg.get("discord_status_board", True):
        return False, "status board off"
    hook = _dc_hook(cfg, "status")
    payload = {"embeds": [build_status_embed(cfg, state)]}
    hook_id = url_to_filename(hook)
    with _dc_lock:
        sb = (_dc_load_rt().get("status_board") or {})
        if not force_new and sb.get("hook") == hook_id and sb.get("id"):
            msg, err = dc_edit(hook, sb["id"], payload, sb.get("thread_id"))
            if msg is not None:
                return True, "updated"
        msg, err = dc_send(cfg, "status", payload, None, "status", "📊 Status board")
        if msg is None:
            return False, err
        rt = _dc_load_rt()
        rt["status_board"] = {
            "hook": hook_id, "id": msg.get("id"),
            "thread_id": msg.get("channel_id") if _dc_is_forum(cfg, hook) else None,
        }
        _dc_save_rt(rt)
        return True, "posted new board (pin it in Discord)"


# ── Daily digest ─────────────────────────────

def build_digest_embed(cfg, state, hours=24):
    now = _now_epoch()
    since, wk, prev_wk = now - hours * 3600, now - 7 * 86400, now - 14 * 86400
    paused = set(cfg.get("paused_urls", []))
    fields, total_new, total_rem, kw_hits, down = [], 0, 0, [], []
    for u in cfg.get("urls", []):
        s = state.get(u, {}) or {}
        hist = s.get("history") or []
        new_items, rem = [], 0
        for h in hist:
            e = _epoch(h.get("ts"))
            if e and e >= since:
                new_items.extend(h.get("added") or [])
                rem += len(h.get("removed") or [])
        c7, cprev = _count_recent(hist, wk), _count_recent(hist, prev_wk, wk)
        arrow = "📈" if c7 > cprev else ("📉" if c7 < cprev else "➖")
        total_new += len(new_items)
        total_rem += rem
        for k in s.get("keyword_log") or []:
            e = _epoch(k.get("ts"))
            if e and e >= since:
                kw_hits.append(f"🚨 **{_md(k.get('kw'))}** on {_md(nickname_for(cfg, u))}")
        status = "paused" if u in paused else (s.get("status") or "pending")
        if status == "error":
            down.append(nickname_for(cfg, u))
        val = [f"🆕 {len(new_items)} new · 🗑️ {rem} removed",
               f"7 days: {c7} {arrow} (week before: {cprev})"]
        val += [f"• {_md(_trim(b, 90))}" for b in new_items[:3]]
        if len(new_items) > 3:
            val.append(f"…and {len(new_items) - 3} more")
        if len(fields) < 24:
            fields.append({"name": _trim(f"{STATUS_EMOJI.get(status, '⚪')} {nickname_for(cfg, u)}", 256),
                           "value": _trim("\n".join(val), 1024), "inline": False})
    desc = [f"**{total_new}** new and **{total_rem}** removed entries across "
            f"**{len(cfg.get('urls', []))}** site(s) in the last {hours}h."]
    if kw_hits:
        desc += ["", "**Keyword hits**"] + kw_hits[:10]
    if down:
        desc += ["", "**Currently failing:** " + ", ".join(_md(d) for d in down)]
    emb = {
        "title": f"🗞️ Daily digest · {datetime.now().strftime('%a %d %b %Y')}",
        "description": _trim("\n".join(desc), 4000),
        "color": DC_RED if kw_hits else (DC_GREEN if total_new else DC_GREY),
        "fields": fields,
        "timestamp": _utc_iso(),
        "footer": _footer(),
    }
    # Keep inside the 6000-character message cap
    while _embed_len(emb) > DC_EMBED_BUDGET and emb["fields"]:
        emb["fields"].pop()
    return emb


def dc_send_digest(cfg, state=None):
    state = state if state is not None else load_state()
    msg, err = dc_send(cfg, "digest", {"embeds": [build_digest_embed(cfg, state)]},
                       None, "digest", "🗞️ Daily digest")
    return msg is not None, (err or "sent")


def maybe_send_digest(cfg):
    if not _dc_enabled(cfg) or not cfg.get("discord_digest_enabled"):
        return
    now = datetime.now()
    if now.hour < int(cfg.get("discord_digest_hour", 8) or 0):
        return
    today = now.date().isoformat()
    with _dc_lock:
        rt = _dc_load_rt()
        if rt.get("last_digest") == today:
            return
        rt["last_digest"] = today
        _dc_save_rt(rt)
    ok, detail = dc_send_digest(cfg)
    add_log("INFO" if ok else "ERROR", f"Daily digest: {detail}")


# ── Tests from the Discord card ──────────────

_DC_TARGETS = {
    "main": ("site", "discord_webhook_url", "Leak alerts from your sites land here."),
    "keyword": ("keyword", "discord_keyword_webhook_url", "Keyword, priority-site and seizure alerts land here, with your role ping."),
    "ops": ("ops", "discord_ops_webhook_url", "Site down / recovered, Tor and monitor start/stop alerts land here."),
    "status": ("status", "discord_status_webhook_url", "The live status board lives here."),
    "digest": ("digest", "discord_digest_webhook_url", "The daily digest lands here."),
}


def dc_test(cfg, target):
    if target not in _DC_TARGETS:
        return False, "Unknown target"
    kind, key, what = _DC_TARGETS[target]
    if not dc_valid_hook(cfg.get("discord_webhook_url")):
        return False, "Leak alerts webhook is missing or not a Discord webhook URL"
    note = ""
    if target != "main" and not dc_valid_hook(cfg.get(key)):
        names = {"keyword": "loud alerts", "ops": "health", "status": "status board", "digest": "daily digest"}
        note = f" (no {names.get(target, target)} webhook set, so it went to the leak alerts channel)"
    content, allowed = ("", {"parse": []})
    if target == "keyword":
        content, allowed = _dc_mention(cfg)
        content = (content + " ping test").strip() if content else ""
    if _clean_push(cfg) and kind in _silent_kinds(cfg):
        note += " (sent silently: this channel posts without a phone notification)"
    embed = {"title": f"✅ Discord test: {target}", "description": what + note,
             "color": DC_GREEN, "timestamp": _utc_iso(), "footer": _footer()}
    payload = {"embeds": [embed], "allowed_mentions": allowed}
    if content:
        payload["content"] = content
    msg, err = dc_send(cfg, kind, payload, None, "test", "🧪 Tests")
    return (msg is not None), (err or f"Sent{note}")


def dc_sample(cfg):
    """Send a realistic sample change alert (plus a keyword alert if keywords exist)."""
    urls = cfg.get("urls", [])
    state = load_state()
    url = urls[0] if urls else "http://exampleleaksiteexampleleaksite.onion/blog"
    entry = state.get(url, {})
    diff = entry.get("last_diff") if (entry.get("last_diff") or {}).get("added") else {
        "added": ["Acme Logistics Pty Ltd · acmelogistics.com.au · 1.2 TB · Australia",
                  "Example Health Group · examplehealth.com · 640 GB · USA"],
        "removed": ["Old Victim Corp · oldvictim.com"],
        "truncated": False,
    }
    ok, detail = dc_notify_change(cfg, url, diff, entry, test=True)
    if ok and cfg.get("keywords"):
        kw = cfg["keywords"][0]
        dc_notify_keywords(cfg, url, [(kw, f"Sample entry mentioning {kw}")], test=True)
    return ok, detail


# ── Bot posting (REST, so it works from any thread) ──

def _btn(emoji, label, cid, style=2, disabled=False):
    b = {"type": 2, "style": style, "label": _trim(label, 80), "custom_id": f"wm:{cid}"[:100]}
    if emoji:
        b["emoji"] = {"name": emoji}
    if disabled:
        b["disabled"] = True
    return b


def _components(buttons):
    """Pack buttons into action rows (5 per row, 5 rows max)."""
    buttons = buttons[:25]
    return [{"type": 1, "components": buttons[i:i + 5]} for i in range(0, len(buttons), 5)]


def _bot_can_post(cfg):
    return bool(cfg.get("discord_bot_enabled") and cfg.get("discord_bot_alerts", True)
                and (cfg.get("discord_bot_token") or "").strip() and _bot.get("status") == "online")


def _hook_channel(hook):
    """The channel a webhook posts into (cached). Webhook URLs answer GET without auth."""
    hid = url_to_filename(hook)
    with _dc_lock:
        rt = _dc_load_rt()
        ch = (rt.get("hook_channels") or {}).get(hid)
    if ch:
        return ch, None
    info, err = _dc_request("GET", hook)
    if info is None or not info.get("channel_id"):
        return None, err or "webhook has no channel"
    with _dc_lock:
        rt = _dc_load_rt()
        rt.setdefault("hook_channels", {})[hid] = info["channel_id"]
        _dc_save_rt(rt)
    return info["channel_id"], None


def _bot_send(cfg, hook, payload, files, thread_key, thread_name, components, forum):
    token = (cfg.get("discord_bot_token") or "").strip()
    headers = {"Authorization": f"Bot {token}"}
    ch, err = _hook_channel(hook)
    if not ch:
        return None, err
    body = {k: v for k, v in payload.items() if k not in ("username", "avatar_url", "thread_name")}
    body["components"] = components
    if not forum:
        return _dc_request("POST", f"{DISCORD_API}/channels/{ch}/messages", body, files, None, headers)
    key = thread_key or "general"
    tid = ((_dc_load_rt().get("threads")) or {}).get(key)
    if tid:
        msg, err = _dc_request("POST", f"{DISCORD_API}/channels/{tid}/messages", body, files, None, headers)
        if msg is not None or not any(c in (err or "") for c in _THREAD_GONE_CODES):
            return msg, err
    thread, err = _dc_request("POST", f"{DISCORD_API}/channels/{ch}/threads",
                              {"name": _trim(thread_name or key, 100), "message": body}, files, None, headers)
    if thread is None:
        return None, err
    rt = _dc_load_rt()
    rt.setdefault("threads", {})[key] = thread["id"]
    _dc_save_rt(rt)
    first = thread.get("message") or {}
    return {"id": first.get("id", thread["id"]), "channel_id": thread["id"]}, None


# ── Names from other webmon modules ──────────────────────────────
# Imported at the BOTTOM on purpose: by the time another module asks for
# one of this module's names, everything above already exists, so the
# modules can use each other without circular-import errors.
from webmon.core import (
    _in_background, _safe, add_log, DC_AMBER, DC_BLUE, DC_GREEN, DC_GREY, DC_POLICE,
    DC_RED, DISCORD_STATE_FILE, load_config, load_state, nickname_for, read_version,
    url_to_filename,
)  # noqa: E402
from webmon.engine import (
    has_screenshot, screenshot_path,
)  # noqa: E402
from webmon.telegram import (
    _tg_escape, notify_ha_webhook, send_telegram,
)  # noqa: E402
from webmon.deadlines import (
    DISCORD_API, register_entries,
)  # noqa: E402
from webmon.rlive import (
    rl_enabled, rl_enrich_blocks, rl_search, rl_victim_line,
)  # noqa: E402
from webmon.discord_channels import (
    dc_send_group_copy, refresh_discord_names,
)  # noqa: E402
from webmon.records import (
    ITEM_STYLE, build_item_embeds, change_headline, crop_for,
)  # noqa: E402
from webmon.discord_bot import (
    _bot,
)  # noqa: E402
from webmon.board import batch_headline, dc_notify_batch  # noqa: E402
from webmon import engine as wm_engine  # noqa: E402  (_next_check_at, monitor_running change at run time)
