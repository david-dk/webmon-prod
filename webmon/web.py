"""webmon.web: The Flask dashboard: routes, the in-app updater, Tor helpers, main().

Split out of webmon_gui.py in 2.5.0: the code was moved, not changed.
"""

import os
import subprocess
import threading
import time

from flask import Flask, jsonify, render_template_string, request

# Needed while this module loads (core never imports anything at the top).
from webmon.core import (
    BASE_DIR,
)

# ─────────────────────────────────────────────
# FLASK APP
# ─────────────────────────────────────────────

app = Flask(__name__)

# 2.5.0: the dashboard page lives in templates/index.html (read once at start-up).
HTML_TEMPLATE = (BASE_DIR / "templates" / "index.html").read_text(encoding="utf-8")


@app.route("/")
def index():
    page = HTML_TEMPLATE
    if IS_DEV:
        page = (page.replace("<!--ENV_TITLE-->", " [DEV]")
                    .replace("<!--ENV_BADGE-->", '<span class="dev-badge">DEV</span>'))
    page = page.replace("<!--ENV_TITLE-->", "").replace("<!--ENV_BADGE-->", "")
    return render_template_string(page)


# ─────────────────────────────────────────────
# 1.5.2: in-app update (runs update.sh)
# ─────────────────────────────────────────────
UPDATE_SCRIPT = BASE_DIR / "update.sh"
UPDATE_LOG = BASE_DIR / ".update.log"
_update_cache = {"at": 0, "data": None}
_update_lock = threading.Lock()


def _git(*args, timeout=60):
    r = subprocess.run(["git", "-C", str(BASE_DIR), *args],
                       capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).strip() or "git failed")
    return r.stdout.strip()


def update_status(force=False):
    """Is there a newer commit on GitHub for the branch we're on? Cached 10 min."""
    with _update_lock:
        if not force and _update_cache["data"] and time.time() - _update_cache["at"] < 600:
            return _update_cache["data"]
        try:
            branch = _git("symbolic-ref", "--short", "-q", "HEAD", timeout=10) or "main"
        except Exception:
            branch = "main"
        try:
            _git("fetch", "--quiet", "origin", branch, timeout=60)
            behind = int(_git("rev-list", "--count", f"HEAD..origin/{branch}", timeout=10) or 0)
            latest = _git("log", "-1", "--format=%s", f"origin/{branch}", timeout=10) if behind else ""
            data = {"ok": True, "branch": branch, "behind": behind, "latest": latest}
        except Exception as e:
            data = {"ok": False, "branch": branch, "behind": 0, "error": str(e)[:300]}
        _update_cache.update(at=time.time(), data=data)
        return data


def _restart_allowed():
    """update.sh restarts the service with sudo; check it can do that without a password."""
    import shutil
    sc = shutil.which("systemctl") or "/usr/bin/systemctl"
    try:
        r = subprocess.run(["sudo", "-n", "-l", sc, "restart", "webmon"],
                           capture_output=True, text=True, timeout=10)
        return r.returncode == 0, sc
    except Exception:
        return False, sc


@app.route("/api/update/check", methods=["GET"])
def update_check():
    return jsonify({**update_status(force=request.args.get("force") == "1"),
                    "version": read_version()})


@app.route("/api/update/apply", methods=["POST"])
def update_apply():
    if IS_DEV:
        return jsonify({"ok": False, "error": "Updates from the app are for prod only. Use update.sh."})
    if not UPDATE_SCRIPT.exists():
        return jsonify({"ok": False, "error": "update.sh not found"})
    try:
        if _git("status", "--porcelain", "--untracked-files=no", timeout=10):
            return jsonify({"ok": False, "error": "Local edits on the server. Run: git status"})
    except Exception as e:
        return jsonify({"ok": False, "error": f"git: {e}"})
    allowed, sc = _restart_allowed()
    if not allowed:
        user = os.environ.get("USER") or subprocess.run(["id", "-un"], capture_output=True, text=True).stdout.strip()
        return jsonify({"ok": False, "error": (
            "Can't restart the service without a password. On the server run: "
            f"echo '{user} ALL=(root) NOPASSWD: {sc} restart webmon' | sudo tee /etc/sudoers.d/webmon-update")})
    add_log("INFO", f"Update requested from the app (v{read_version()}), running update.sh")
    # Own session so it outlives this process when update.sh restarts the service.
    with open(UPDATE_LOG, "w") as log:
        subprocess.Popen(["bash", str(UPDATE_SCRIPT)], cwd=str(BASE_DIR),
                         stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    _update_cache["data"] = None
    return jsonify({"ok": True})


@app.route("/api/update/log", methods=["GET"])
def update_log():
    try:
        return jsonify({"log": UPDATE_LOG.read_text(errors="replace")[-4000:]})
    except Exception:
        return jsonify({"log": ""})


@app.route("/api/version", methods=["GET"])
def get_version():
    return jsonify({"version": read_version()})


@app.route("/api/config", methods=["GET"])
def get_config():
    cfg = load_config()
    state = load_state()
    screenshots = {url: has_screenshot(url) for url in cfg.get("urls", [])}
    return jsonify({
        "config": cfg,
        "state": state,
        "screenshots": screenshots,
        "running": wm_engine.monitor_running,
        "version": read_version(),
    })


@app.route("/api/config", methods=["POST"])
def update_config():
    cfg = load_config()
    data = request.json or {}
    bot_keys_changed = False
    for key in data:
        if key in cfg:
            if key.startswith("discord_bot") and cfg.get(key) != data[key]:
                bot_keys_changed = True
            cfg[key] = data[key]
    save_config(cfg)
    if bot_keys_changed:
        # 1.6: token / server / on-off changed: (re)start or stop the bot to match.
        _in_background(restart_bot if cfg.get("discord_bot_enabled") else stop_bot)
    if any(k in data for k in ("rlive_country_feed", "rlive_countries", "rlive_enabled", "rlive_api_key",
                               "rlive_global_feed")):
        _in_background(ensure_country_channels)
    if any(k in data for k in ("discord_channel_icons", "discord_channel_down_icon", "discord_group_channels")):
        _in_background(refresh_discord_names)
    if any(k in data for k in ("discord_deadline_channel", "discord_deadline_webhook_url")):
        _in_background(update_deadline_board)
    if any(k in data for k in ("discord_client_channel", "keywords")):
        _in_background(update_client_board)
    if any(k in data for k in ("morning_brief_enabled", "rlive_race_feed")):
        _in_background(ensure_feature_channels)
    return jsonify({"ok": True})


@app.route("/api/urls", methods=["POST"])
def add_url():
    cfg = load_config()
    data = request.json
    url = data.get("url", "").strip()
    nickname = (data.get("nickname") or "").strip()
    rl_grp = (data.get("rl_group") or "").strip()
    if not url:
        return jsonify({"ok": False, "error": "Empty URL"})
    if url in cfg["urls"]:
        return jsonify({"ok": False, "error": "URL already exists"})
    if url in all_addresses(cfg):
        return jsonify({"ok": False, "error": "That address is already the backup of another site"})
    forget_files(url)          # 2.10: copies left over from a site removed earlier
    cfg["urls"].append(url)
    if nickname:
        cfg.setdefault("nicknames", {})[url] = nickname
    if rl_grp:
        cfg.setdefault("sites", {}).setdefault(url, {})["rl_group"] = rl_grp
    save_config(cfg)
    add_log("INFO", f"Site added: {nickname + ' ' if nickname else ''}({url})")
    if cfg.get("discord_group_channels"):
        _in_background(sync_group_channels)
    return jsonify({"ok": True})


@app.route("/api/urls/order", methods=["POST"])
def reorder_urls():
    """Save a new site order (drag to reorder). Must be the same set of URLs,
    so a stale page can't drop or resurrect a site. The order is also the
    check order and the gallery order."""
    cfg = load_config()
    new = [u for u in (request.json or {}).get("urls", []) if isinstance(u, str)]
    if sorted(new) != sorted(cfg["urls"]):
        return jsonify({"ok": False, "error": "Site list changed, reload the page and try again"})
    cfg["urls"] = new
    save_config(cfg)
    add_log("INFO", "Site order updated")
    return jsonify({"ok": True})


@app.route("/api/urls", methods=["DELETE"])
def remove_url():
    cfg = load_config()
    data = request.json
    idx = data.get("index", -1)
    if 0 <= idx < len(cfg["urls"]):
        removed = cfg["urls"].pop(idx)
        backup = backup_of(cfg, removed)
        cfg.get("nicknames", {}).pop(removed, None)
        # dev 1.39: also drop the per-site overrides, so a removed site doesn't
        # leave orphaned api_url/priority settings behind in the config.
        cfg.get("sites", {}).pop(removed, None)
        if removed in cfg.get("paused_urls", []):
            cfg["paused_urls"].remove(removed)
        save_config(cfg)
        state = load_state()
        state.pop(removed, None)
        save_state(state)
        forget_files(removed)
        if backup:
            forget_files(backup)
        add_log("INFO", f"Site removed: {removed}")
        if cfg.get("discord_group_channels"):
            _in_background(sync_group_channels)
    return jsonify({"ok": True})


@app.route("/api/urls", methods=["PUT"])
def edit_url():
    """2.9: change a site's address, keeping its settings and history."""
    data = request.json or {}
    ok, msg = change_url(data.get("url"), data.get("new_url"))
    return jsonify({"ok": True, "note": msg} if ok else {"ok": False, "error": msg})


@app.route("/api/site_backup", methods=["POST"])
def site_backup():
    """2.10: set, change or ("") clear a site's backup address."""
    data = request.json or {}
    ok, msg = set_backup(data.get("url"), data.get("backup_url"))
    return jsonify({"ok": True, "note": msg} if ok else {"ok": False, "error": msg})


@app.route("/api/nickname", methods=["POST"])
def set_nickname():
    cfg = load_config()
    data = request.json
    url = (data.get("url") or "").strip()
    nickname = (data.get("nickname") or "").strip()
    if url not in cfg["urls"]:
        return jsonify({"ok": False, "error": "Unknown URL"})
    cfg.setdefault("nicknames", {})
    if nickname:
        cfg["nicknames"][url] = nickname
    else:
        cfg["nicknames"].pop(url, None)  # clearing the nickname
    save_config(cfg)
    add_log("INFO", f"Nickname for {url} set to '{nickname or '(none)'}'")
    if cfg.get("discord_group_channels"):
        _in_background(sync_group_channels)
    return jsonify({"ok": True})


@app.route("/api/pause", methods=["POST"])
def toggle_pause():
    data = request.json
    url = (data.get("url") or "").strip()
    now_paused = set_paused(url)
    if now_paused is None:
        return jsonify({"ok": False, "error": "Unknown URL"})
    _in_background(dc_update_status_board, load_config(), load_state())
    return jsonify({"ok": True, "paused": now_paused})


@app.route("/api/priority", methods=["POST"])
def toggle_priority():
    """Turn the priority flag on/off for one site (dev 1.39).

    Stored under cfg["sites"][url] so it travels with the site's other
    overrides and can never leak onto another site.
    """
    data = request.json
    url = (data.get("url") or "").strip()
    now_priority = set_priority(url)
    if now_priority is None:
        return jsonify({"ok": False, "error": "Unknown URL"})
    _in_background(dc_update_status_board, load_config(), load_state())
    return jsonify({"ok": True, "priority": now_priority})


@app.route("/api/site", methods=["GET"])
def site_detail():
    url = request.args.get("url", "")
    cfg = load_config()
    state = load_state()
    s = state.get(url, {})
    return jsonify({
        "url": url,
        "nickname": nickname_for(cfg, url),
        "status": s.get("status", "pending"),
        "last_checked": s.get("last_checked"),
        "last_changed": s.get("last_changed"),
        "last_diff": s.get("last_diff"),
        "history": s.get("history", []),
        "has_screenshot": has_screenshot(url),
        "shot_history": list_shot_history(url),
        "paused": url in cfg.get("paused_urls", []),
    })


@app.route("/api/telegram/test", methods=["POST"])
def test_telegram():
    cfg = load_config()
    ok, detail = send_telegram(cfg, f"✅ {APP_LABEL} test message - notifications are working!")
    return jsonify({"ok": ok, "error": detail if not ok else None})


@app.route("/api/keyword/test", methods=["POST"])
def test_keyword_chat():
    cfg = load_config()
    chat = (cfg.get("keyword_chat_id") or "").strip()
    if not chat:
        return jsonify({"ok": False, "error": "No keyword chat ID set"})
    kws = ", ".join(cfg.get("keywords", [])) or "(none yet)"
    ok, detail = send_telegram(
        cfg,
        "🚨🚨 <b>KEYWORD CHANNEL TEST</b>\n\nThis is the channel that alerts when a "
        f"watched name appears.\nCurrently watching: <b>{_tg_escape(kws)}</b>\n\n"
        "Do not mute this chat.",
        chat_id=chat,
    )
    return jsonify({"ok": ok, "error": detail if not ok else None})


@app.route("/api/keyword/reset", methods=["POST"])
def keyword_reset():
    """Re-arm a fired keyword. Body: {"keyword": "bupa"} for one keyword,
    {} for every keyword; optional "url" limits it to one site."""
    data = request.json or {}
    kw = (data.get("keyword") or "").strip() or None
    url = (data.get("url") or "").strip() or None
    n = reset_keyword(kw, url)
    add_log("INFO", f"Keyword re-armed: {kw or 'all keywords'}"
                    + (f" on {nickname_for(load_config(), url)}" if url else "")
                    + f" ({n} site{'s' if n != 1 else ''} cleared)")
    return jsonify({"ok": True, "cleared": n})


@app.route("/api/ha/test", methods=["POST"])
def test_ha_webhook():
    cfg = load_config()
    ok, detail = notify_ha_webhook(cfg, "", [], test=True)
    if ok:
        add_log("INFO", "HA webhook test fired")
    else:
        add_log("WARN", f"HA webhook test failed: {detail}")
    return jsonify({"ok": ok, "error": detail if not ok else None})


# ── Discord routes (1.6) ──

def _dc_result(ok, detail):
    return jsonify({"ok": bool(ok), "detail": detail if ok else None, "error": None if ok else detail})


@app.route("/api/discord/test", methods=["POST"])
def discord_test():
    target = (request.json or {}).get("target", "main")
    return _dc_result(*dc_test(load_config(), target))


@app.route("/api/debug/bundle", methods=["GET"])
def api_debug_bundle():
    """2.7.7: the debug bundle as a download, so no SSH is needed.
    ?url=<site address> (empty = every site), ?last=<records per site, 1-20>."""
    from flask import after_this_request, send_file
    match = (request.args.get("url") or "").strip()
    try:
        last = max(1, min(20, int(request.args.get("last", 3))))
    except ValueError:
        last = 3
    path, msg = bundle(match, last)
    if not path:
        return jsonify({"ok": False, "error": msg}), 404

    @after_this_request
    def _cleanup(resp):
        try:
            os.remove(path)
        except OSError:
            pass
        return resp
    return send_file(path, mimetype="application/zip", as_attachment=True,
                     download_name=os.path.basename(path))


@app.route("/api/discord/sample", methods=["POST"])
def discord_sample():
    cfg = load_config()
    if not dc_valid_hook(cfg.get("discord_webhook_url")):
        return _dc_result(False, "Set the leak alerts webhook first")
    ok, detail = dc_sample(cfg)
    return _dc_result(ok, "Sample alert sent" if ok else detail)


@app.route("/api/discord/statusboard", methods=["POST"])
def discord_statusboard():
    cfg = load_config()
    if not _dc_enabled(cfg):
        return _dc_result(False, "Turn Discord on and set the leak alerts webhook first")
    if not cfg.get("discord_status_board", True):
        return _dc_result(False, "Live status board is switched off")
    return _dc_result(*dc_update_status_board(cfg, load_state()))


@app.route("/api/discord/digest", methods=["POST"])
def discord_digest():
    cfg = load_config()
    if not dc_valid_hook(cfg.get("discord_webhook_url")):
        return _dc_result(False, "Set the leak alerts webhook first")
    ok, detail = dc_send_digest(cfg)
    return _dc_result(ok, "Digest sent" if ok else detail)


@app.route("/api/discord/brief", methods=["POST"])
def discord_brief():
    cfg = load_config()
    if not dc_valid_hook(cfg.get("discord_webhook_url")):
        return _dc_result(False, "Set the leak alerts webhook first")
    ok, detail = send_brief(cfg, by_hand=True)
    return _dc_result(ok, detail)


@app.route("/api/discord/headstart", methods=["POST"])
def discord_headstart():
    cfg = load_config()
    if not rl_enabled(cfg):
        return _dc_result(False, "Turn on ransomware.live first (it's what webmon is compared with)")
    if not cfg.get("rlive_race_feed"):
        return _dc_result(False, "Tick Head start under ransomware.live first")
    return _dc_result(*update_race_board(cfg))


@app.route("/api/discord/reset", methods=["POST"])
def discord_reset():
    with _dc_lock:
        rt = _dc_load_rt()
        rt.pop("threads", None)
        rt.pop("status_board", None)
        _dc_save_rt(rt)
    add_log("INFO", "Discord threads + status board reset")
    return _dc_result(True, "Forgot saved threads and status board")


@app.route("/api/deadlines", methods=["GET"])
def deadlines_list():
    dls = [{**d, "victim": clean_label(d.get("victim"))} for d in list_deadlines()]
    return jsonify({"deadlines": dls, "now": _now_epoch()})


@app.route("/api/deadlines", methods=["POST"])
def deadlines_add():
    data = request.json or {}
    url, block = (data.get("url") or "").strip(), data.get("block") or ""
    if not url or not block:
        return jsonify({"ok": False, "error": "Missing entry"})
    due = None
    if data.get("due"):
        due = parse_user_due(str(data["due"]))
        if not due:
            return jsonify({"ok": False, "error": "Couldn't read that date. Try 2026-12-05 03:55 (UTC) or 2d 4h"})
    return _watch_result(*watch_post(url, block, due, seen_iso=data.get("seen")))


def _watch_result(d, need, **more):
    if d:
        return jsonify({"ok": True, "deadline": d})
    if need == "need_date":
        return jsonify({"ok": False, "need_date": True, **more})
    return jsonify({"ok": False, "error": "This post is already published" if need == "published" else need})


@app.route("/api/watch_link", methods=["POST"])
def watch_link_add():
    """2.15: watch a post by its own address. Reads the timer from the page."""
    data = request.json or {}
    due = parse_user_due(str(data["due"])) if data.get("due") else None
    if data.get("due") and not due:
        return jsonify({"ok": False, "error": "Couldn't read that date. Try 2026-12-05 03:55 (UTC) or 2d 4h"})
    d, need, url, block = watch_link(data.get("link"), due)
    return _watch_result(d, need, url=url, block=block)


@app.route("/api/posts", methods=["GET"])
def posts_list():
    """2.15: every post listed right now, to pick one to watch."""
    posts, total = search_posts(load_config(), request.args.get("q", ""), request.args.get("url", ""))
    return jsonify({"posts": posts, "total": total})


# ── 2.15: Client Watch ──

@app.route("/api/clients", methods=["GET"])
def clients_list():
    cfg = load_config()
    return jsonify({"rows": client_table(cfg), "groups": [g for g, _ in groups_of(cfg)],
                    "rlive": rl_enabled(cfg), "alerts": bool(cfg.get("keyword_alerts_enabled"))})


@app.route("/api/clients", methods=["POST"])
def clients_set():
    """Add a client, or change its group. Body: {"name", "scope", "add"}."""
    data = request.json or {}
    cfg = load_config()
    if data.get("add") and any(k.strip().lower() == str(data.get("name") or "").strip().lower() for k in cfg.get("keywords", [])):
        return jsonify({"ok": False, "error": "Already on the list"})
    scope = str(data.get("scope") or "*")
    if scope not in ("*", "*rl") and scope not in [g for g, _ in groups_of(cfg)]:
        return jsonify({"ok": False, "error": "Unknown group"})
    ok, err = set_client(data.get("name"), scope)
    return jsonify({"ok": ok, "error": err})


@app.route("/api/clients", methods=["DELETE"])
def clients_remove():
    return jsonify({"ok": remove_client((request.json or {}).get("name"))})


@app.route("/api/clients/detail", methods=["GET"])
def clients_detail():
    return jsonify(client_detail(load_config(), request.args.get("name", "")))


@app.route("/api/clients/check", methods=["POST"])
def check_some():
    """Check named sites now (Client Watch's "Check now")."""
    cfg = load_config()
    urls = [u for u in (request.json or {}).get("urls", []) if u in cfg["urls"]]
    if urls:
        start_manual_check(urls)
    return jsonify({"ok": bool(urls), "error": None if urls else "No site to check"})


@app.route("/api/deadlines", methods=["DELETE"])
def deadlines_remove():
    ok = remove_deadline((request.json or {}).get("id", ""), by="dashboard")
    return jsonify({"ok": ok})


@app.route("/api/site_group", methods=["POST"])
def set_site_group():
    """1.8: the Discord channel a site posts to. Sites with the same name share one."""
    cfg = load_config()
    data = request.json or {}
    url = (data.get("url") or "").strip()
    if url not in cfg["urls"]:
        return jsonify({"ok": False, "error": "Unknown URL"})
    site = cfg.setdefault("sites", {}).setdefault(url, {})
    g = (data.get("group") or "").strip()
    if g and g != nickname_for(cfg, url):
        site["group"] = g
    else:
        site.pop("group", None)
    save_config(cfg)
    if cfg.get("discord_group_channels"):
        _in_background(sync_group_channels)
    return jsonify({"ok": True, "channel": _slug(site_group(cfg, url))})


@app.route("/api/discord/autosetup", methods=["POST"])
def discord_autosetup():
    ok, detail = auto_setup_discord(load_config())
    return jsonify({"ok": ok, "detail": detail if ok else None, "error": None if ok else detail})


@app.route("/api/discord/channels/sync", methods=["POST"])
def discord_channels_sync():
    ok, detail = sync_group_channels(load_config())
    return jsonify({"ok": ok, "detail": detail if ok else None, "error": None if ok else detail})


@app.route("/api/rlive/test", methods=["POST"])
def rlive_test():
    cfg = load_config()
    if not (cfg.get("rlive_api_key") or "").strip():
        return jsonify({"ok": False, "error": "Paste your API key first"})
    ok, detail = rl_validate(cfg)
    return jsonify({"ok": ok, "detail": detail if ok else None, "error": None if ok else detail})


@app.route("/api/rlive/groups", methods=["GET"])
def rlive_groups():
    """2.7: every group ransomware.live tracks, with its URLs (for the pickers)."""
    cfg = load_config()
    if not rl_enabled(cfg):
        return jsonify({"ok": False, "error": "Turn on ransomware.live and add your API key in ⚙ first"})
    groups, err = rl_groups_index(cfg)
    if groups is None:
        return jsonify({"ok": False, "error": err})
    return jsonify({"ok": True, "groups": groups})


@app.route("/api/rlive/links", methods=["GET"])
def rlive_links():
    """2.7: which ransomware.live group each site is linked to."""
    cfg = load_config()
    if not rl_enabled(cfg):
        return jsonify({"ok": True, "links": {}})
    links = rl_site_links(cfg)
    if any(not ln["group"] for ln in links.values()):
        _in_background(rl_resolve_auto_links, cfg)   # finds auto links (a few calls, kept a day)
    return jsonify({"ok": True, "links": links})


@app.route("/api/rlive/group_urls", methods=["GET"])
def rlive_group_urls():
    """2.7.1: one group's URLs (the PRO group list has names only)."""
    cfg = load_config()
    if not rl_enabled(cfg):
        return jsonify({"ok": False, "error": "ransomware.live is off"})
    urls, err = rl_group_urls(cfg, request.args.get("name", ""))
    if urls is None:
        return jsonify({"ok": False, "error": err})
    return jsonify({"ok": True, "urls": urls})


@app.route("/api/site_rlgroup", methods=["POST"])
def set_site_rlgroup():
    """2.7: link a site to a ransomware.live group by hand ("" = back to automatic)."""
    cfg = load_config()
    data = request.json or {}
    url = (data.get("url") or "").strip()
    if url not in cfg["urls"]:
        return jsonify({"ok": False, "error": "Unknown URL"})
    site = cfg.setdefault("sites", {}).setdefault(url, {})
    g = (data.get("rl_group") or "").strip()
    if g:
        site["rl_group"] = g
    else:
        site.pop("rl_group", None)
    save_config(cfg)
    if not g:   # back to automatic: look again now, not tomorrow
        st = _rl_load()
        (st.get("auto_links") or {}).pop(url, None)
        _rl_save(st)
        _in_background(rl_resolve_auto_links)
    add_log("INFO", f"ransomware.live group for {nickname_for(cfg, url)}: {g or 'automatic'}")
    return jsonify({"ok": True})


@app.route("/api/discord/bot", methods=["GET"])
def discord_bot_status():
    return jsonify(bot_status())


@app.route("/api/discord/bot/restart", methods=["POST"])
def discord_bot_restart():
    ok, detail = restart_bot()
    return _dc_result(ok, detail)


@app.route("/api/monitor/toggle", methods=["POST"])
def toggle_monitor():
    if wm_engine.monitor_running:
        stop_monitor("dashboard")
    else:
        start_monitor("dashboard")
    return jsonify({"running": wm_engine.monitor_running})


@app.route("/api/monitor/check", methods=["POST"])
def check_now():
    start_manual_check(None, source="dashboard")
    return jsonify({"ok": True})


@app.route("/api/log", methods=["GET"])
def get_log():
    return jsonify({"lines": list(LOG_LINES)})


@app.route("/api/log", methods=["DELETE"])
def clear_log():
    LOG_LINES.clear()
    return jsonify({"ok": True})


@app.route("/api/snapshot")
def get_snapshot():
    url = request.args.get("url", "")
    html = load_snapshot(url)
    if html:
        return html, 200, {"Content-Type": "text/html; charset=utf-8"}
    return "No snapshot available yet. Run a check first.", 200, {"Content-Type": "text/plain"}


@app.route("/api/screenshot")
def get_screenshot():
    from flask import send_file
    url = request.args.get("url", "")
    shot = request.args.get("shot", "")
    if shot:
        # 1.5.6: one of the kept screenshots; name is validated, never a path
        if not _SHOT_NAME_RE.match(shot):
            return "Bad screenshot name.", 400
        path = os.path.join(shot_history_dir(url), shot)
    else:
        path = screenshot_path(url)
    if os.path.exists(path):
        return send_file(path, mimetype="image/png")
    return "No screenshot available yet.", 404


def check_tor():
    """Check if Tor is running, start it if not."""
    try:
        result = subprocess.run(
            ["systemctl", "is-active", "tor@default"],
            capture_output=True, text=True, timeout=10
        )
        if result.stdout.strip() == "active":
            add_log("INFO", "Tor is running")
            return True
    except Exception:
        pass

    add_log("WARN", "Tor is not running, attempting to start…")
    try:
        subprocess.run(["sudo", "systemctl", "start", "tor"], capture_output=True, timeout=30)
        for _ in range(30):
            time.sleep(1)
            r = subprocess.run(
                ["systemctl", "is-active", "tor@default"],
                capture_output=True, text=True, timeout=10
            )
            if r.stdout.strip() == "active":
                add_log("INFO", "Tor started successfully")
                return True
        add_log("ERROR", "Tor failed to start within 30s")
        return False
    except Exception as e:
        add_log("ERROR", f"Could not start Tor: {e}")
        return False


@app.route("/api/tor/status", methods=["GET"])
def tor_status():
    try:
        r = subprocess.run(
            ["systemctl", "is-active", "tor@default"],
            capture_output=True, text=True, timeout=10
        )
        return jsonify({"running": r.stdout.strip() == "active"})
    except Exception:
        return jsonify({"running": False})


@app.route("/api/tor/start", methods=["POST"])
def tor_start():
    return jsonify({"ok": check_tor()})


def main():
    """Start webmon (called by webmon_gui.py)."""
    # Prod deliberately does NOT auto-import any legacy config file. A fresh
    # install starts with an empty site list; sites are added through the GUI
    # so every baseline is created by this build, not inherited from an older
    # one with a different block format.
    cfg = load_config()

    # In the background: if Tor is down this can take 30s, and the UI should
    # be reachable meanwhile (the first check cycle just fails and retries).
    threading.Thread(target=check_tor, daemon=True).start()
    add_log("INFO", f"{APP_LABEL} v{read_version()} started, open http://localhost:{PORT}")
    add_log("INFO", f"Config: {CONFIG_FILE} | State: {STATE_FILE} | Snapshots: {SNAPSHOT_DIR}")

    # 1.2: running as a service means a reboot must bring monitoring back on
    # its own, not wait for someone to press START.
    if AUTOSTART and cfg.get("urls"):
        start_monitor("service start")
        add_log("INFO", "Monitor started automatically (WEBMON_AUTOSTART=1)")

    # 1.7: deadline reminders run whether or not monitoring is started
    start_deadline_loop()

    # 1.6: optional Discord slash-command bot
    if cfg.get("discord_bot_enabled"):
        ok, detail = start_bot()
        if not ok:
            add_log("WARN", f"Discord bot not started: {detail}")

    app.run(host=HOST, port=PORT, debug=False)


# ── Names from other webmon modules ──────────────────────────────
# Imported at the BOTTOM on purpose: by the time another module asks for
# one of this module's names, everything above already exists, so the
# modules can use each other without circular-import errors.
from webmon.core import (
    _in_background, add_log, APP_LABEL, AUTOSTART, CONFIG_FILE, HOST, IS_DEV,
    load_config, load_state, LOG_LINES, nickname_for, PORT, read_version,
    reset_keyword, save_config, save_state, SNAPSHOT_DIR, STATE_FILE,
)  # noqa: E402
from webmon.engine import (
    _SHOT_NAME_RE, has_screenshot, list_shot_history, load_snapshot, screenshot_path,
    set_paused, set_priority, shot_history_dir, start_manual_check, start_monitor,
    stop_monitor,
)  # noqa: E402
from webmon.backup import all_addresses, backup_of, set_backup  # noqa: E402
from webmon.moves import change_url, forget_files  # noqa: E402
from webmon.telegram import (
    _tg_escape, notify_ha_webhook, send_telegram,
)  # noqa: E402
from webmon.discord_out import (
    _dc_enabled, _dc_load_rt, _dc_lock, _dc_save_rt, _now_epoch, dc_sample,
    dc_send_digest, dc_test, dc_update_status_board, dc_valid_hook,
)  # noqa: E402
from webmon.deadlines import (
    clean_label, list_deadlines, parse_user_due, remove_deadline,
    start_deadline_loop, update_deadline_board,
)  # noqa: E402
from webmon.rlive import (
    rl_enabled, rl_group_urls, rl_groups_index, rl_resolve_auto_links, rl_site_links,
    rl_validate, _rl_load, _rl_save,
)  # noqa: E402
from webmon.discord_channels import (
    _slug, auto_setup_discord, ensure_country_channels, refresh_discord_names,
    site_group, sync_group_channels,
)  # noqa: E402
from webmon.discord_bot import (
    bot_status, restart_bot, start_bot, stop_bot,
)  # noqa: E402
from webmon import engine as wm_engine  # noqa: E402  (monitor_running change at run time)
from webmon.brief import ensure_feature_channels, send_brief  # noqa: E402
from webmon.race import update_race_board  # noqa: E402
from webmon.clients import (  # noqa: E402
    detail as client_detail, groups_of, remove_client, search_posts, set_client, table as client_table,
    update_client_board, watch_link, watch_post,
)
from webmon.debuglog import bundle  # noqa: E402  (2.7.7: dashboard download)
