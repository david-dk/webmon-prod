"""webmon.discord_bot: The optional discord.py bot: slash commands and buttons.

Split out of webmon_gui.py in 2.5.0: the code was moved, not changed.
"""

import asyncio
import base64
import io
import re
import threading
from typing import Optional

import requests

# ─────────────────────────────────────────────
# DISCORD BOT (optional slash commands: pip install discord.py)
# ─────────────────────────────────────────────
# Runs in its own thread with its own asyncio loop, next to Flask and the
# monitor. Webhook alerts work without it; the bot adds two-way control:
#   /status  /check [site]  /pause site  /resume site  /priority site  /screenshot site
#   /track entry  /untrack  /deadlines   (1.7) plus buttons on bot-sent alerts
#   /changes site  /digest  /monitor start|stop  /keyword add|remove|list

_bot = {"thread": None, "loop": None, "client": None, "status": "stopped", "detail": ""}
_bot_lock = threading.Lock()


def bot_installed():
    try:
        import discord  # noqa: F401
        return True
    except ImportError:
        return False


def bot_invite_url(token):
    """The first part of a bot token is the bot's ID in base64: build the invite link from it."""
    try:
        first = (token or "").strip().split(".")[0]
        first += "=" * (-len(first) % 4)
        cid = base64.urlsafe_b64decode(first).decode()
        if cid.isdigit():
            # 1.7: View Channel, Send Messages, Embed Links, Attach Files, Read Message
            # History, Create Public Threads, Send Messages in Threads (forum posts)
            # 1.8: + Manage Channels and Manage Webhooks (channel per group, country feed)
            # 1.9: + Manage Messages (pin the deadline board), Manage Threads (thread icons)
            perms = (16 | 1024 | 2048 | 8192 | 16384 | 32768 | 65536 | (1 << 29) | (1 << 34)
                     | (1 << 35) | (1 << 38))
            return (f"https://discord.com/oauth2/authorize?client_id={cid}"
                    f"&scope=bot+applications.commands&permissions={perms}")
    except Exception:
        pass
    return ""


def bot_status():
    cfg = load_config()
    alive = bool(_bot["thread"] and _bot["thread"].is_alive())
    status = _bot["status"] if (alive or _bot["status"] == "error") else "stopped"
    if not bot_installed():
        status, detail = "missing", "discord.py is not installed: pip install discord.py"
    elif not cfg.get("discord_bot_enabled"):
        status, detail = ("stopped" if not alive else status), "Bot is turned off under ⚙ › Discord Bot"
    else:
        detail = _bot["detail"]
    return {"status": status, "detail": detail, "installed": bot_installed(),
            "invite_url": bot_invite_url(cfg.get("discord_bot_token"))}


def start_bot():
    cfg = load_config()
    token = (cfg.get("discord_bot_token") or "").strip()
    if not cfg.get("discord_bot_enabled"):
        return False, "Bot is turned off under ⚙ › Discord Bot"
    if not token:
        return False, "No bot token set"
    if not bot_installed():
        _bot.update(status="missing", detail="pip install discord.py")
        return False, "discord.py is not installed (pip install discord.py)"
    with _bot_lock:
        if _bot["thread"] and _bot["thread"].is_alive():
            return True, "Bot already running"
        t = threading.Thread(target=_bot_thread, args=(token,), daemon=True)
        _bot.update(thread=t, status="starting", detail="Connecting to Discord…")
        t.start()
    add_log("INFO", "Discord bot starting…")
    return True, "Bot starting"


def stop_bot():
    loop, client, t = _bot["loop"], _bot["client"], _bot["thread"]
    if loop and client and loop.is_running():
        try:
            asyncio.run_coroutine_threadsafe(client.close(), loop).result(timeout=15)
        except Exception:
            pass
    if t and t.is_alive():
        t.join(timeout=15)
    _bot.update(thread=None, loop=None, client=None, status="stopped", detail="")


def restart_bot():
    stop_bot()
    return start_bot()


def _bot_thread(token):
    import discord
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    client = None
    try:
        client = _build_bot()
        _bot.update(loop=loop, client=client)
        loop.run_until_complete(client.start(token))
        _bot.update(status="stopped", detail="")
    except discord.LoginFailure:
        _bot.update(status="error", detail="Discord rejected the bot token (reset it in the Developer Portal)")
        add_log("ERROR", "Discord bot: invalid token")
    except Exception as e:
        _bot.update(status="error", detail=str(e)[:300])
        add_log("ERROR", f"Discord bot stopped: {e}")
    finally:
        try:
            if client is not None and not client.is_closed():
                loop.run_until_complete(client.close())
        except Exception:
            pass
        loop.close()
        _bot.update(loop=None, client=None)


def _resolve_site(cfg, value):
    urls = cfg.get("urls", [])
    v = str(value or "").strip()
    if not v:
        return None
    if v.isdigit() and int(v) < len(urls):
        return urls[int(v)]
    vl = v.lower()
    for u in urls:
        if u == v or nickname_for(cfg, u).lower() == vl:
            return u
    for u in urls:
        if vl in nickname_for(cfg, u).lower() or vl in u.lower():
            return u
    return None


def _build_bot():
    import discord
    from discord import app_commands

    client = discord.Client(intents=discord.Intents.default())
    tree = app_commands.CommandTree(client)

    def allowed(inter):
        cfg = load_config()
        gid = (cfg.get("discord_bot_guild_id") or "").strip()
        if gid and str(inter.guild_id) != gid:
            return False
        rid = (cfg.get("discord_bot_role_id") or "").strip()
        if rid:
            roles = getattr(inter.user, "roles", None) or []
            if not any(str(r.id) == rid for r in roles):
                return False
        return True

    async def deny(inter):
        await inter.response.send_message("⛔ You're not allowed to control webmon.", ephemeral=True)

    async def site_ac(inter, current):
        cfg = load_config()
        paused = set(cfg.get("paused_urls", []))
        cur = (current or "").lower()
        out = []
        for i, u in enumerate(cfg.get("urls", [])):
            nm = nickname_for(cfg, u)
            if not cur or cur in nm.lower() or cur in u.lower():
                out.append(app_commands.Choice(name=_trim(("⏸️ " if u in paused else "") + nm, 100), value=str(i)))
        return out[:25]

    async def kw_ac(inter, current):
        cur = (current or "").lower()
        return [app_commands.Choice(name=_trim(k, 100), value=_trim(k, 100))
                for k in load_config().get("keywords", []) if cur in k.lower()][:25]

    def emb(d):
        return discord.Embed.from_dict(d)

    # ── Commands ──
    @tree.command(name="status", description="Status of every monitored site")
    async def status_cmd(inter: discord.Interaction):
        if not allowed(inter):
            return await deny(inter)
        await inter.response.send_message(embed=emb(build_status_embed(load_config(), load_state())))

    @tree.command(name="check", description="Run a check now (one site, or every active site)")
    @app_commands.describe(site="Site to check (leave empty for all)")
    @app_commands.autocomplete(site=site_ac)
    async def check_cmd(inter: discord.Interaction, site: Optional[str] = None):
        if not allowed(inter):
            return await deny(inter)
        cfg = load_config()
        url = _resolve_site(cfg, site) if site else None
        if site and not url:
            return await inter.response.send_message("Unknown site.", ephemeral=True)
        start_manual_check([url] if url else None, source=f"Discord /check by {inter.user}")
        what = f"**{nickname_for(cfg, url)}**" if url else "every active site"
        await inter.response.send_message(f"⟳ Checking {what} now. Alerts will post as usual if anything changed.")

    @tree.command(name="pause", description="Pause a site")
    @app_commands.autocomplete(site=site_ac)
    async def pause_cmd(inter: discord.Interaction, site: str):
        if not allowed(inter):
            return await deny(inter)
        cfg = load_config()
        url = _resolve_site(cfg, site)
        if not url:
            return await inter.response.send_message("Unknown site.", ephemeral=True)
        set_paused(url, True)
        await inter.response.send_message(f"⏸️ Paused **{nickname_for(cfg, url)}**")
        _in_background(dc_update_status_board, load_config(), load_state())

    @tree.command(name="resume", description="Resume a paused site")
    @app_commands.autocomplete(site=site_ac)
    async def resume_cmd(inter: discord.Interaction, site: str):
        if not allowed(inter):
            return await deny(inter)
        cfg = load_config()
        url = _resolve_site(cfg, site)
        if not url:
            return await inter.response.send_message("Unknown site.", ephemeral=True)
        set_paused(url, False)
        await inter.response.send_message(f"▶️ Resumed **{nickname_for(cfg, url)}**")
        _in_background(dc_update_status_board, load_config(), load_state())

    @tree.command(name="priority", description="Turn priority on/off for a site (every change escalates)")
    @app_commands.autocomplete(site=site_ac)
    @app_commands.choices(state=[app_commands.Choice(name="on", value="on"),
                                 app_commands.Choice(name="off", value="off")])
    async def priority_cmd(inter: discord.Interaction, site: str, state: app_commands.Choice[str]):
        if not allowed(inter):
            return await deny(inter)
        cfg = load_config()
        url = _resolve_site(cfg, site)
        if not url:
            return await inter.response.send_message("Unknown site.", ephemeral=True)
        on = set_priority(url, state.value == "on")
        await inter.response.send_message(
            f"🚨 Priority **ON** for **{nickname_for(cfg, url)}**: every change now escalates"
            if on else f"Priority off for **{nickname_for(cfg, url)}**")

    @tree.command(name="screenshot", description="Latest screenshot of a site")
    @app_commands.autocomplete(site=site_ac)
    async def screenshot_cmd(inter: discord.Interaction, site: str):
        if not allowed(inter):
            return await deny(inter)
        cfg = load_config()
        url = _resolve_site(cfg, site)
        if not url:
            return await inter.response.send_message("Unknown site.", ephemeral=True)
        await inter.response.defer(thinking=True)
        files, ref = await asyncio.to_thread(_dc_screenshot_files, cfg, url, False)
        if not files:
            return await inter.followup.send("No screenshot yet. Run a check first.")
        s = load_state().get(url, {})
        e = {"title": f"📸 {_trim(nickname_for(cfg, url), 240)}", "color": DC_BLUE,
             "description": f"Captured at last check {_rel(s.get('last_checked'))}",
             "image": {"url": ref}, "footer": _footer()}
        await inter.followup.send(embed=emb(e),
                                  files=[discord.File(io.BytesIO(b), filename=n) for n, b, _ in files])

    @tree.command(name="changes", description="Latest change recorded for a site")
    @app_commands.autocomplete(site=site_ac)
    async def changes_cmd(inter: discord.Interaction, site: str):
        if not allowed(inter):
            return await deny(inter)
        cfg = load_config()
        url = _resolve_site(cfg, site)
        if not url:
            return await inter.response.send_message("Unknown site.", ephemeral=True)
        s = load_state().get(url, {})
        if not s.get("last_diff"):
            return await inter.response.send_message(f"No changes recorded for **{nickname_for(cfg, url)}** yet.")
        embeds, overflow = build_change_embeds(cfg, url, s["last_diff"], s.get("last_changed"), s.get("history"))
        kwargs = {"embeds": [emb(e) for e in embeds]}
        if overflow:
            kwargs["file"] = discord.File(io.BytesIO(overflow.encode("utf-8")), filename="changes.txt")
        await inter.response.send_message(**kwargs)

    @tree.command(name="digest", description="Summary of the last 24 hours")
    async def digest_cmd(inter: discord.Interaction):
        if not allowed(inter):
            return await deny(inter)
        await inter.response.send_message(embed=emb(build_digest_embed(load_config(), load_state())))

    @tree.command(name="brief", description="Preview today's morning brief (only you see it)")
    async def brief_cmd(inter: discord.Interaction):
        if not allowed(inter):
            return await deny(inter)
        await inter.response.defer(ephemeral=True, thinking=True)
        b = await asyncio.to_thread(build_brief, load_config())
        await inter.followup.send(embeds=[emb(e) for e in b["embeds"]], ephemeral=True)

    @tree.command(name="headstart", description="Head start scoreboard: webmon vs ransomware.live")
    async def headstart_cmd(inter: discord.Interaction):
        if not allowed(inter):
            return await deny(inter)
        await inter.response.send_message(embed=emb(build_race_board()))

    @tree.command(name="monitor", description="Start or stop scheduled monitoring")
    @app_commands.choices(action=[app_commands.Choice(name="start", value="start"),
                                  app_commands.Choice(name="stop", value="stop")])
    async def monitor_cmd(inter: discord.Interaction, action: app_commands.Choice[str]):
        if not allowed(inter):
            return await deny(inter)
        src = f"Discord /monitor by {inter.user}"
        if action.value == "start":
            changed = start_monitor(src)
            msg = "▶️ Monitoring started" if changed else "Monitoring was already running"
        else:
            changed = stop_monitor(src)
            msg = "⏹️ Monitoring stopped" if changed else "Monitoring was already stopped"
        await inter.response.send_message(msg)

    kw = app_commands.Group(name="keyword", description="Manage keyword watch")

    @kw.command(name="add", description="Watch for a company name or domain")
    async def kw_add(inter: discord.Interaction, keyword: str):
        if not allowed(inter):
            return await deny(inter)
        keyword = keyword.strip()
        cfg = load_config()
        ok, err = await asyncio.to_thread(set_client, keyword, None, "Discord")
        if not ok:
            return await inter.response.send_message(f"{err}.", ephemeral=True)
        note = "" if cfg.get("keyword_alerts_enabled") else "\n⚠️ Keyword watch is turned off in webmon."
        await inter.response.send_message(f"🔎 Now watching **{_md(keyword)}**{note}")

    @kw.command(name="remove", description="Stop watching a keyword")
    @app_commands.autocomplete(keyword=kw_ac)
    async def kw_remove(inter: discord.Interaction, keyword: str):
        if not allowed(inter):
            return await deny(inter)
        if not await asyncio.to_thread(remove_client, keyword, "Discord"):
            return await inter.response.send_message("Not watching that.", ephemeral=True)
        await inter.response.send_message(f"🗑️ Stopped watching **{_md(keyword)}**")

    @kw.command(name="list", description="Show watched keywords")
    async def kw_list(inter: discord.Interaction):
        if not allowed(inter):
            return await deny(inter)
        cfg = load_config()
        kws = cfg.get("keywords", [])
        state = load_state()
        lines = []
        for k in kws:
            fired = [nickname_for(cfg, u) for u, s in state.items()
                     if any(f.lower() == k.lower() for f in (s or {}).get("keywords_fired", []))]
            lines.append(f"• **{_md(k)}**" + (f" (fired on {_md(', '.join(fired))})" if fired else ""))
        e = {"title": "🔎 Keyword watch", "color": DC_RED if cfg.get("keyword_alerts_enabled") else DC_GREY,
             "description": _trim("\n".join(lines) or "No keywords yet. Add one with /keyword add.", 4000),
             "footer": {"text": "Watch is ON" if cfg.get("keyword_alerts_enabled") else "Watch is OFF in webmon"}}
        await inter.response.send_message(embed=emb(e))

    tree.add_command(kw)

    @tree.error
    async def on_tree_error(inter, error):
        add_log("ERROR", f"Discord command error: {error}")
        try:
            if inter.response.is_done():
                await inter.followup.send(f"⚠️ {error}", ephemeral=True)
            else:
                await inter.response.send_message(f"⚠️ {error}", ephemeral=True)
        except Exception:
            pass

    # ── 1.7: alert buttons + deadline commands ──
    def _url_by_hash(h):
        cfg = load_config()
        for u in cfg.get("urls", []):
            if url_to_filename(u)[:12] == h:
                return u
        u = (cfg.get("moved_urls") or {}).get(h)      # 2.9: the address was changed since
        return u if u in cfg.get("urls", []) else None

    def _due_text(d):
        return f"<t:{d['due']}:F> (<t:{d['due']}:R>)"

    def _tracking_msg(user, d):
        return (f"⏰ {user.mention} is tracking **{_md(_trim(d['victim'], 80))}** on **{_md(d['site'])}**: "
                f"deadline {_due_text(d)}. Reminders at 24h, 1h and when it passes.")

    class DueModal(discord.ui.Modal, title="Publication deadline"):
        when = discord.ui.TextInput(label="Deadline (UTC)", placeholder="2026-12-05 03:55   or   2d 4h",
                                    max_length=40)

        def __init__(self, ekey):
            super().__init__()
            self.ekey = ekey

        async def on_submit(self, inter2: discord.Interaction):
            ent = get_entry(self.ekey)
            due = parse_user_due(str(self.when.value))
            if not ent or not due:
                return await inter2.response.send_message(
                    "Couldn't read that. Try `2026-12-05 03:55` (UTC) or `2d 4h`.", ephemeral=True)
            d, _ = add_deadline(ent["url"], ent["block"], due, added_by=str(inter2.user), seen_iso=ent.get("ts"))
            await inter2.response.send_message(_tracking_msg(inter2.user, d))

    async def track_entry(inter, key, ent):
        """2.15: watch a post. Opening the site takes longer than Discord waits
        for an answer, so say so first and follow up."""
        args = (ent["url"], ent["block"], None, str(inter.user), ent.get("ts"))
        d, need = await asyncio.to_thread(watch_post, *args, False)
        if not d and need == "slow":
            await inter.response.defer(thinking=True)
            d, need = await asyncio.to_thread(watch_post, *args)
        send = inter.followup.send if inter.response.is_done() else inter.response.send_message
        if d:
            return await send(_tracking_msg(inter.user, d))
        if need == "published":
            return await send("🔴 This post is already published.")
        if not inter.response.is_done():
            return await inter.response.send_modal(DueModal(key))
        view = discord.ui.View(timeout=None)
        view.add_item(discord.ui.Button(label="Enter the time", emoji="⏰", custom_id=f"wm:T:{key}"))
        await send("I couldn't find a timer on the site for this post.", view=view)

    @client.event
    async def on_interaction(inter: discord.Interaction):
        if inter.type != discord.InteractionType.component:
            return
        cid = (inter.data or {}).get("custom_id", "") or ""
        if not cid.startswith("wm:"):
            return
        if not allowed(inter):
            return await deny(inter)
        act, _, arg = cid[3:].partition(":")
        try:
            if act == "t":
                ent = get_entry(arg)
                if not ent:
                    return await inter.response.send_message("webmon no longer has this entry.", ephemeral=True)
                d = find_deadline(arg)
                if d:
                    return await inter.response.send_message(f"Already tracking: deadline {_due_text(d)}", ephemeral=True)
                await track_entry(inter, arg, ent)
            elif act == "T":          # 2.15: the timer couldn't be read, enter it by hand
                await inter.response.send_modal(DueModal(arg))
            elif act == "r":
                view = discord.ui.View.from_message(inter.message)
                for item in view.children:
                    if (getattr(item, "custom_id", None) or "").startswith("wm:r"):
                        item.disabled = True
                        item.label = "Reviewed"
                content = ((inter.message.content or "")
                           + f"\n✅ Reviewed by **{_md(inter.user.display_name)}** <t:{_now_epoch()}:R>")
                await inter.response.edit_message(content=content[:2000], view=view)
                # 2.6.1: new alerts no longer have this button; kept so older alerts' buttons still work
                add_log("INFO", f"Alert marked reviewed in Discord by {inter.user}")
            elif act == "p":
                url = _url_by_hash(arg)
                if not url:
                    return await inter.response.send_message("That site isn't in webmon any more.", ephemeral=True)
                set_paused(url, True)
                await inter.response.send_message(f"⏸️ {inter.user.mention} paused **{_md(nickname_for(load_config(), url))}**")
                _in_background(dc_update_status_board, load_config(), load_state())
            elif act == "c":
                url = _url_by_hash(arg)
                if not url:
                    return await inter.response.send_message("That site isn't in webmon any more.", ephemeral=True)
                start_manual_check([url], source=f"Discord button by {inter.user}")
                await inter.response.send_message(f"⟳ Checking **{_md(nickname_for(load_config(), url))}** now.", ephemeral=True)
            elif act == "b":          # 2.8: live board buttons (answered over REST, see board.py)
                await asyncio.to_thread(board_button, arg, str(inter.id), inter.token, str(inter.user))
            elif act == "u":
                remove_deadline(arg, by=str(inter.user))
                await inter.response.send_message(f"🗑️ {inter.user.mention} stopped tracking this deadline.")
        except Exception as e:
            add_log("ERROR", f"Discord button '{act}' failed: {e}")
            try:
                if not inter.response.is_done():
                    await inter.response.send_message(f"⚠️ {e}", ephemeral=True)
            except Exception:
                pass

    async def entry_ac(inter, current):
        cur = (current or "").lower()
        with _dl_lock:
            ents = _dl_load()["entries"]
        cfg = load_config()
        rows = sorted(ents.items(), key=lambda kv: kv[1].get("ts", ""), reverse=True)
        out = []
        for k, e in rows:
            label = f"{nickname_for(cfg, e['url'])}: {e['block']}"
            if not cur or cur in label.lower():
                out.append(app_commands.Choice(name=_trim(label, 100), value=k))
            if len(out) >= 25:
                break
        return out

    async def deadline_ac(inter, current):
        cur = (current or "").lower()
        return [app_commands.Choice(name=_trim(f"{d['site']}: {d['victim']}", 100), value=d["key"])
                for d in list_deadlines(include_done=False)
                if not cur or cur in (d["site"] + " " + d["victim"]).lower()][:25]

    @tree.command(name="track", description="Track a victim's publication deadline (reminders at 24h, 1h, passed)")
    @app_commands.describe(entry="A recent new entry (start typing the victim)",
                           deadline="Only if webmon can't read it: 2026-12-05 03:55 (UTC) or 2d 4h")
    @app_commands.autocomplete(entry=entry_ac)
    async def track_cmd(inter: discord.Interaction, entry: str, deadline: Optional[str] = None):
        if not allowed(inter):
            return await deny(inter)
        ent = get_entry(entry)
        if not ent:
            return await inter.response.send_message("Pick an entry from the list.", ephemeral=True)
        due = parse_user_due(deadline) if deadline else None
        if deadline and not due:
            return await inter.response.send_message("Couldn't read that deadline.", ephemeral=True)
        if not due:
            return await track_entry(inter, entry, ent)
        d, _ = add_deadline(ent["url"], ent["block"], due, added_by=str(inter.user), seen_iso=ent.get("ts"))
        await inter.response.send_message(_tracking_msg(inter.user, d))

    @tree.command(name="untrack", description="Stop tracking a deadline")
    @app_commands.autocomplete(deadline=deadline_ac)
    async def untrack_cmd(inter: discord.Interaction, deadline: str):
        if not allowed(inter):
            return await deny(inter)
        remove_deadline(deadline, by=str(inter.user))
        await inter.response.send_message("🗑️ Stopped tracking that deadline.")

    @tree.command(name="deadlines", description="Tracked publication deadlines")
    async def deadlines_cmd(inter: discord.Interaction):
        if not allowed(inter):
            return await deny(inter)
        dls = list_deadlines(include_done=False)
        lines = [f"⏰ <t:{d['due']}:R> · **{_md(_trim(clean_label(d['victim']), 70))}** · {_md(d['site'])}" for d in dls]
        e = {"title": "⏰ Tracked deadlines", "color": DC_AMBER if dls else DC_GREY,
             "description": _trim("\n".join(lines) or "Nothing tracked. Press ⏰ on a new entry, or use /track.", 4000),
             "footer": _footer()}
        await inter.response.send_message(embed=emb(e))

    # ── 1.7: ransomware.live + history search ──
    @tree.command(name="search", description="Search webmon history and ransomware.live for a victim name or domain")
    @app_commands.describe(query="Company name or domain")
    async def search_cmd(inter: discord.Interaction, query: str):
        if not allowed(inter):
            return await deny(inter)
        await inter.response.defer(thinking=True)
        cfg, state = load_config(), load_state()
        q = query.strip().lower()
        local = []
        for u, s_ in state.items():
            for h in (s_ or {}).get("history") or []:
                for b in h.get("added") or []:
                    if q in b.lower():
                        local.append(f"🆕 **{_md(_trim(b, 90))}** · {_md(nickname_for(cfg, u))} · {str(h.get('ts', ''))[:10]}")
                for b in h.get("removed") or []:
                    if q in b.lower():
                        local.append(f"🗑️ ~~{_md(_trim(b, 90))}~~ · {_md(nickname_for(cfg, u))} · removed {str(h.get('ts', ''))[:10]}")
        desc = ["**In webmon**"] + (local[:10] or ["Nothing in your sites' history."])
        if rl_enabled(cfg):
            found, err = await asyncio.to_thread(rl_search, cfg, query.strip(), 10)
            desc += ["", "**On ransomware.live**"]
            desc += ([rl_victim_line(v) for v in found] if found else [err or "No claims found."])
        e = {"title": _trim(f"🔎 {query}", 256), "description": _trim("\n".join(desc), 4000),
             "color": DC_RED if local else DC_BLUE, "footer": _footer()}
        await inter.followup.send(embed=emb(e))

    @tree.command(name="group", description="A ransomware group's profile from ransomware.live")
    @app_commands.describe(name="Group name, e.g. akira, qilin, lockbit3")
    async def group_cmd(inter: discord.Interaction, name: str):
        if not allowed(inter):
            return await deny(inter)
        cfg = load_config()
        if not rl_enabled(cfg):
            return await inter.response.send_message("Set up ransomware.live under ⚙ in webmon first.", ephemeral=True)
        await inter.response.defer(thinking=True)
        g, err = await asyncio.to_thread(rl_group, cfg, name)
        if not g:
            return await inter.followup.send(f"⚠️ {err or 'Not found'}")
        recent, _ = await asyncio.to_thread(lambda: rl_get(cfg, "/victims/", {"group": name.strip().lower()}))
        recent = sorted(_rl_list(recent), key=lambda v: str(_v(v, "discovered")), reverse=True)[:5]
        locs = g.get("locations") or []
        sites = []
        for l in locs[:8]:
            if isinstance(l, dict):
                fq = l.get("fqdn") or l.get("slug") or ""
                up = l.get("available")
                sites.append(f"{'🟢' if up else '🔴' if up is False else '⚪'} `{_trim(fq, 70)}`")
        fields = [
            {"name": "Victims", "value": str(g.get("victims") if not isinstance(g.get("victims"), list) else len(g["victims"])) or "-", "inline": True},
            {"name": "First seen", "value": str(g.get("firstseen") or "-")[:10], "inline": True},
            {"name": "Last seen", "value": str(g.get("lastseen") or "-")[:10], "inline": True},
        ]
        if sites:
            fields.append({"name": "Leak sites", "value": _trim("\n".join(sites), 1024)})
        if recent:
            fields.append({"name": "Latest victims", "value": _trim("\n".join(rl_victim_line(v) for v in recent), 1024)})
        e = {"title": _trim(f"🏴 {g.get('name') or g.get('group') or name}", 256),
             "description": _trim(_md(re.sub(r"<[^>]+>", "", str(g.get("description") or ""))), 1500),
             "url": f"https://www.ransomware.live/group/{requests.utils.quote(name.strip().lower())}",
             "color": DC_PURPLE, "fields": fields, "footer": {"text": "Source: ransomware.live"}}
        await inter.followup.send(embed=emb(e))

    rlw = app_commands.Group(name="rlwatch", description="Watch list for the ransomware.live feed")

    @rlw.command(name="add", description="Alert in #rl-watch when ransomware.live lists this name or domain")
    async def rlw_add(inter: discord.Interaction, keyword: str):
        if not allowed(inter):
            return await deny(inter)
        cfg = load_config()
        kws = cfg.get("rlive_watch_keywords", [])
        if any(k.lower() == keyword.strip().lower() for k in kws):
            return await inter.response.send_message("Already on the watch list.", ephemeral=True)
        cfg["rlive_watch_keywords"] = kws + [keyword.strip()]
        save_config(cfg)
        add_log("INFO", f"ransomware.live watch added from Discord: {keyword}")
        note = "" if rl_enabled(cfg) else "\n⚠️ The ransomware.live feed is off in webmon (⚙ › ransomware.live feed)."
        await inter.response.send_message(f"👀 Watching ransomware.live for **{_md(keyword)}**{note}")

    async def rlw_ac(inter, current):
        cur = (current or "").lower()
        return [app_commands.Choice(name=_trim(k, 100), value=_trim(k, 100))
                for k in load_config().get("rlive_watch_keywords", []) if cur in k.lower()][:25]

    @rlw.command(name="remove", description="Remove a name from the ransomware.live watch list")
    @app_commands.autocomplete(keyword=rlw_ac)
    async def rlw_remove(inter: discord.Interaction, keyword: str):
        if not allowed(inter):
            return await deny(inter)
        cfg = load_config()
        cfg["rlive_watch_keywords"] = [k for k in cfg.get("rlive_watch_keywords", []) if k.lower() != keyword.lower()]
        save_config(cfg)
        await inter.response.send_message(f"🗑️ No longer watching ransomware.live for **{_md(keyword)}**")

    @rlw.command(name="list", description="Show the ransomware.live watch list")
    async def rlw_list(inter: discord.Interaction):
        if not allowed(inter):
            return await deny(inter)
        cfg = load_config()
        kws = cfg.get("rlive_watch_keywords", [])
        e = {"title": "👀 ransomware.live watch list", "color": DC_BLUE,
             "description": _trim("\n".join(f"• **{_md(k)}**" for k in kws) or "Empty. Add with /rlwatch add.", 4000),
             "footer": {"text": f"Checked every {rl_interval(cfg) // 60} min · hits go to #rl-watch"}}
        await inter.response.send_message(embed=emb(e))

    tree.add_command(rlw)

    async def setup_hook():
        gid = (load_config().get("discord_bot_guild_id") or "").strip()
        if gid.isdigit():
            guild = discord.Object(id=int(gid))
            tree.copy_global_to(guild=guild)
            await tree.sync(guild=guild)      # instant in your server
        else:
            await tree.sync()                 # global: can take up to an hour to appear

    client.setup_hook = setup_hook

    @client.event
    async def on_ready():
        _bot.update(status="online", detail=f"Online as {client.user}")
        add_log("INFO", f"Discord bot online as {client.user}")

    return client


# ── Names from other webmon modules ──────────────────────────────
# Imported at the BOTTOM on purpose: by the time another module asks for
# one of this module's names, everything above already exists, so the
# modules can use each other without circular-import errors.
from webmon.core import (
    _in_background, add_log, DC_AMBER, DC_BLUE, DC_GREY, DC_PURPLE, DC_RED,
    load_config, load_state, nickname_for, save_config, url_to_filename,
)  # noqa: E402
from webmon.engine import (
    set_paused, set_priority, start_manual_check, start_monitor, stop_monitor,
)  # noqa: E402
from webmon.discord_out import (
    _dc_screenshot_files, _footer, _md, _now_epoch, _rel, _trim, build_change_embeds,
    build_digest_embed, build_status_embed, dc_update_status_board,
)  # noqa: E402
from webmon.deadlines import (
    _dl_load, _dl_lock, add_deadline, clean_label, find_deadline, get_entry,
    list_deadlines, parse_user_due, remove_deadline,
)  # noqa: E402
from webmon.rlive import (
    _rl_list, _v, rl_enabled, rl_get, rl_group, rl_interval, rl_search, rl_victim_line,
)  # noqa: E402
from webmon.brief import build_brief  # noqa: E402
from webmon.board import board_button  # noqa: E402
from webmon.clients import remove_client, set_client, watch_post  # noqa: E402
from webmon.race import build_race_board  # noqa: E402
