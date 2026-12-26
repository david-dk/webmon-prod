"""2.15: Client Watch, watched posts, wildcards and #client-watch. No network.

    python3 tests/feature_test_clients.py
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import time

tmp = tempfile.mkdtemp(prefix="wmc-")
os.environ.update(WEBMON_CONFIG=f"{tmp}/cfg.json", WEBMON_STATE=f"{tmp}/state.json",
                  WEBMON_SNAPSHOTS=f"{tmp}/snaps", WEBMON_AUTOSTART="0", WEBMON_ENV="prod")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import requests  # noqa: E402

T27, GEN, QIL, INC = "http://2027x.onion/", "http://genesisx.onion/blog", "http://qilinx.onion/", "http://incx.onion/list"
PAGES, CALLS, GONE = {}, [], set()
IDS = iter(range(100, 10_000))


class R:
    def __init__(s, text="", body=None, code=200):
        s.status_code = code; s._b = body if body is not None else {}
        s.text = text or json.dumps(s._b); s.content = s.text.encode(); s.headers = {}

    def json(s): return s._b
    def raise_for_status(s): pass


def fake(m, u, **kw):
    if u in PAGES:
        if PAGES[u] is None:
            raise OSError("site down")
        return R(text=PAGES[u])
    if ".onion" in u:
        raise OSError("no such page")
    body = kw.get("json") or kw.get("data") or {}
    CALLS.append((m, u, body))
    if "telegram" in u:
        return R(body={"ok": True, "result": {}})
    if "ransomware.live" in u:
        return R(body={"victims": RL if "search" in u else []})
    if u.endswith("/channels") and m == "GET":
        return R(body=[])
    if any(g in u for g in GONE):
        return R(body={"message": "Unknown", "code": 10015 if "webhooks/" in u and "/messages/" not in u else (
            10015 if "webhooks/" in u else 10003)}, code=404)
    n = str(next(IDS))
    return R(body={"id": n, "channel_id": "55", "token": f"tok{n}", "name": body.get("name", "x")})


RL = []
requests.request = fake
requests.get = lambda u, **k: fake("GET", u, **k)
requests.post = lambda u, **k: fake("POST", u, **k)


class CP:
    stdout = "active\n"; returncode = 0


subprocess.run = lambda *a, **k: CP()
import webmon_gui  # noqa: E402,F401
from webmon import clients, core, deadlines, engine, web  # noqa: E402
from webmon.discord_bot import _bot  # noqa: E402
from webmon.telegram import kw_hit, match_keywords  # noqa: E402

_save = engine.save_snapshot
engine.save_snapshot = lambda url, html, cfg, do_screenshot=True, **k: _save(url, html, cfg, do_screenshot=False)
NOW = [int(time.time())]
for mod in (clients, deadlines, engine, sys.modules["webmon.board"], sys.modules["webmon.records"], sys.modules["webmon.discord_out"]):
    mod._now_epoch = lambda: NOW[0]
# Background jobs run at once, so results don't depend on timing.
for mod in (clients, deadlines, web):
    mod._in_background = lambda fn, *a, **k: core._safe(fn, *a, **k)

fails = []


def check(name, ok, info=""):
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"   {str(info)[:700]}"))
    if not ok:
        fails.append(name)


H, D = 3600, 86400


def cards27(cs):      # 2027: cards with the timer in .countdown-timer
    return ("<html><body><ul class='post-list'>" + "".join(
        f"<li class='post'><a href='/leak/{i}/'>{n}</a><div><p class='summary'>{t}</p></div>"
        f"<div class='countdown'><span class='countdown-timer'>{left}</span></div></li>" for i, (n, t, left) in enumerate(cs))
        + "</ul></body></html>")


def generic(cs):      # an ordinary site: the timer is in a class webmon strips
    return ("<html><body><nav><a href='/'>Home</a></nav><div class='list'>" + "".join(
        f"<div class='card'><h3><a href='/post/{i}'>{n}</a></h3><p>{t}</p><p>12 GB</p>{tail}</div>" for i, (n, t, tail) in enumerate(cs))
        + "</div></body></html>")


def timer(x):
    return f"<div class='timer_publicated'>Time till publication: <span class='countdown-timer'>{x}</span></div>"


def qilin(names):     # only the title is read; the timer is on the post's own page
    return "<html><body>" + "".join(f"<div class='item_box'><a class='item_box-title' href='/site/view?uuid={i}'>{n}</a>"
                                    f"<p class='item_box-info'>Legal</p></div>" for i, n in enumerate(names)) + "</body></html>"


# ── Wildcards ──
check("willow medical finds it run together, hyphenated and as a domain", all(kw_hit(x, ["willow medical"]) for x in (
    "Willow Medical", "WillowMedical Group", "willow-medical", "www.willowmedical.com.au")))
check("willowmedical finds it written apart", kw_hit("The Willow Medical Centre", ["willowmedical"]))
check("* spans words", kw_hit("Willow Family Medical", ["willow*medical"]) and not kw_hit("Willow Family Medical", ["willow medical"]))
check("* doesn't span a whole write-up", not kw_hit("willow " + "x" * 80 + " medical", ["willow*medical"]))
check("short names aren't matched across words", not kw_hit("in c lass", ["inc"]) and kw_hit("Zinc Ltd", ["inc"]))
check("special characters are plain text", kw_hit("Smith (AU) + Co", ["smith (au) + co"]) and not kw_hit("abc", ["***"]) and not kw_hit("abc", [""]))
check("alerts use the same matching", match_keywords(["x", "Willow-Medical | 5 GB"], ["willow medical"]) == [("willow medical", "Willow-Medical | 5 GB")])

cfg = core.load_config()
cfg.update({"urls": [T27, GEN, QIL, INC], "nicknames": {T27: "2027", GEN: "Genesis", QIL: "Qilin", INC: "INC"}, "use_browser": False,
            "sites": {T27: {"auto_cards": True, "board": "2027"}, QIL: {"block_selectors": ["a.item_box-title"]},
                      INC: {"api_url": "http://incapi.onion/list", "api_format": "inc_list"}},
            "keyword_alerts_enabled": True, "keywords": ["maddox", "Harbour Trustees"], "keyword_chat_id": "9",
            "telegram_enabled": True, "telegram_bot_token": "1:x", "telegram_chat_id": "5",
            "discord_enabled": True, "discord_webhook_url": "https://discord.com/api/webhooks/1/x",
            "discord_bot_enabled": True, "discord_bot_token": "b", "discord_bot_guild_id": "7", "rlive_enabled": True, "rlive_api_key": "k"})
core.save_config(cfg)
cfg = core.load_config()
state = {}
_bot["status"] = "online"


def go(url):
    global cfg
    cfg = core.load_config()
    r = engine._check_one(url, cfg, state)
    core.save_state(state)
    return r


def row(name):
    return next((r for r in clients.table() if r["name"].lower() == name.lower() or (not r["name"] and r["post"] == name)), None)


# ── Statuses, including posts that were already listed ──
BASE = [("Alpha Dental", "Patient files", "42h left"), ("Harbour Trustees", "Wills and estates", "18h left"),
        ("Bravo Homes", "Contracts", "PUBLISHED"), ("Charlie Foods", "Payroll", "90h left")]
GB = [("Delta Pty", "Files", timer("2h : 22m")), ("Willow Family Medical", "Patients", timer("3d 4h")),
      ("Echo Legal", "Files", "<p>Published</p>"), ("Foxtrot", "Files", "")]
PAGES[T27], PAGES[GEN], PAGES[QIL] = cards27(BASE), generic(GB), qilin(["Hotel Group", "India Law", "Juliet Homes"])
PAGES["http://incapi.onion/list"] = json.dumps({"payload": {"announcements": [
    {"company": {"company_name": "Kilo%20Health", "country": "AU"}, "leakAt": (NOW[0] + 5 * D) * 1000, "description": ["x"], "categories": ["Proof"]},
    {"company": {"company_name": "Lima"}, "leakAt": (NOW[0] - 100 * D) * 1000, "description": ["y"], "categories": []}]}})
check("before any check: can't check", row("maddox")["status"] == "blind", row("maddox"))
check("all four sites are read", [go(u) for u in (T27, GEN, QIL, INC)] == ["baseline"] * 4)
r = row("Harbour Trustees")
check("an already listed client shows its time left", r["status"] == "left" and abs(r["due"] - NOW[0] - 18 * H) < 60 and r["group"] == "2027", r)
check("not posted", row("maddox")["status"] == "none", row("maddox"))
check("webmon's own reading of the page is unchanged", "countdown" not in str(state[GEN]) and not any("22m" in b for b in engine.content_blocks(PAGES[GEN], engine.effective_cfg(cfg, GEN))))
by = {p["n"]: p for u in (GEN, INC, QIL) for p in clients.posts_of(cfg, u)["posts"]}
check("timer read where webmon strips it", by["Willow Family Medical"]["due"][0] == NOW[0] + 76 * H, by["Willow Family Medical"])
check("each card gets its own timer", by["Delta Pty"]["due"][0] == NOW[0] + 2 * H + 22 * 60 and by["Foxtrot"]["due"] is None, by["Foxtrot"])
check("a PUBLISHED label is read", by["Echo Legal"]["pub"] and not by["Foxtrot"]["pub"])
check("INC's exact time is read", by["Kilo Health (AU)"]["due"][0] == NOW[0] + 5 * D and by["Lima"]["due"][0] < NOW[0])
check("a post's own link is kept", by["India Law"]["h"] == "http://qilinx.onion/site/view?uuid=1", by["India Law"])

app = web.app.test_client()
post = lambda p, **b: app.post(p, json=b).get_json()
check("add a client with a wildcard and a group", post("/api/clients", name="willow*medical", scope="Genesis", add=True)["ok"])
r = row("willow*medical")
check("...found straight away, without waiting for a check", r["status"] == "left" and r["post"] == "Willow Family Medical", r)
check("same name twice is refused", not post("/api/clients", name="Maddox", add=True)["ok"])
check("unknown group is refused", not post("/api/clients", name="maddox", scope="nope")["ok"])
check("a client on another group isn't shown for the chosen one", post("/api/clients", name="willow*medical", scope="Qilin")["ok"] and row("willow*medical")["status"] == "none")
post("/api/clients", name="willow*medical", scope="*")
check("all groups: says which one", row("willow*medical")["group"] == "Genesis" and row("willow*medical")["scope"] == "*")
RL[:] = [{"victim": "Maddox Grove Clinic", "group": "akira", "discovered": "2026-03-02 10:00:00", "website": ""},
         {"victim": "Something else", "group": "lynx", "discovered": "2026-04-02 10:00:00"}]
post("/api/clients", name="maddox", scope="*rl")
r = row("maddox")
check("ransomware.live match shows as posted, with its group", r["status"] == "posted" and r["group"] == "akira" and "ransomware.live" in r["note"], r)
n = len([c for c in CALLS if "victims/search" in c[1]])
clients.rl_refresh()
check("one search a day per client", n == 1 and len([c for c in CALLS if "victims/search" in c[1]]) == 1, n)
post("/api/clients", name="maddox", scope="2027")
check("order: soonest first, not posted last", [x["name"] for x in clients.table()] == ["Harbour Trustees", "willow*medical", "maddox"], clients.table())

# ── Watching without typing a time ──
def block(url, name):
    return next(p["b"][0] for p in clients.posts_of(cfg, url)["posts"] if p["n"] == name)


d = post("/api/deadlines", url=GEN, block=block(GEN, "Delta Pty"))
check("⏰ reads the timer itself", d["ok"] and d["deadline"]["due"] == NOW[0] + 2 * H + 22 * 60, d)
PAGES["http://qilinx.onion/site/view?uuid=1"] = "<html><head><title>Q</title></head><body><h1>India Law</h1><div id='countdown'>1d 02:00:00</div></body></html>"
d = post("/api/deadlines", url=QIL, block=block(QIL, "India Law"))
check("⏰ opens the post's page when the list has no timer", d["ok"] and d["deadline"]["due"] == NOW[0] + 26 * H and d["deadline"]["via"] == "link", d)
d = post("/api/deadlines", url=QIL, block=block(QIL, "Hotel Group"))
check("only then asks for a time", d.get("need_date"), d)
check("...and takes it", post("/api/deadlines", url=QIL, block=block(QIL, "Hotel Group"), due="2d 4h")["ok"])
d = post("/api/deadlines", url=GEN, block=block(GEN, "Echo Legal"))
check("a published post says so", "already published" in (d.get("error") or ""), d)
check("a pasted link on another site is refused", "monitor" in post("/api/watch_link", link="http://127.0.0.1:5000/api/config")["error"])
check("a pasted link that's already listed", post("/api/watch_link", link="http://genesisx.onion/post/1")["deadline"]["due"] == NOW[0] + 76 * H)
PAGES["http://qilinx.onion/site/view?uuid=77"] = "<html><body><h1>Mike Mining</h1><p>Files will be published in 5 days</p></body></html>"
d = post("/api/watch_link", link="http://qilinx.onion/site/view?uuid=77")
check("a pasted link that isn't on the list", d["ok"] and d["deadline"]["due"] == NOW[0] + 5 * D, d)
check("watched posts are in the table", row("Mike Mining")["watching"] and row("Delta Pty")["name"] == "" and row("willow*medical")["watching"])
check("...a watched client has one row", sum("Willow" in r["post"] for r in clients.table()) == 1)
s = app.get("/api/posts?q=india*law").get_json()
check("post search", s["total"] == 1 and s["posts"][0]["name"] == "India Law", s)

# ── Following a watched post ──
heads = lambda: [e.get("title", "") for c in CALLS for e in (c[2].get("embeds") or []) if isinstance(c[2], dict)]
CALLS.clear()
NOW[0] += 600
GB[0] = ("Delta Pty", "Files", timer("2h : 12m"))
PAGES[GEN] = generic(GB); go(GEN)
check("a ticking timer is not a change", not any("Deadline" in h for h in heads()) and not state[GEN].get("history"), heads())
GB[0] = ("Delta Pty", "Files", timer("3d 2h"))
PAGES[GEN] = generic(GB); go(GEN)
check("extended: alert, and the new time is used", any("Deadline extended: Delta Pty" in h for h in heads()) and row("Delta Pty")["due"] == NOW[0] + 74 * H, heads())
CALLS.clear(); go(GEN)
check("...told once", not any("Delta" in h for h in heads()), heads())
GB[0] = ("Delta Pty", "Files", timer("20h : 5m"))
PAGES[GEN] = generic(GB); go(GEN)
check("cut short", any("Deadline cut short: Delta Pty" in h for h in heads()), heads())
CALLS.clear()
GB[0] = ("Delta Pty", "Files", "<p>Data published</p>")
PAGES[GEN] = generic(GB); go(GEN)
check("published: alert and status", any("Data published: Delta Pty" in h for h in heads()) and row("Delta Pty")["status"] == "published", (heads(), row("Delta Pty")))
CALLS.clear(); go(GEN)
check("...told once", not any("Delta" in h for h in heads()), heads())
CALLS.clear()
PAGES["http://qilinx.onion/site/view?uuid=1"] = "<html><body><h1>India Law</h1><div id='countdown'>4d 02:00:00</div></body></html>"
go(QIL)
check("a timer on the post's own page is re-read", any("extended: India Law" in h for h in heads()), heads())
CALLS.clear()
PAGES[QIL] = qilin(["Hotel Group", "Juliet Homes", "November Co"]); go(QIL)
first = any("Post removed" in h for h in heads()); go(QIL)
check("removed: only after two checks", not first and any("Post removed: India Law" in h for h in heads()) and row("India Law")["status"] == "removed", heads())

# 2027: the board's own deadline code and this one must not both alert
post("/api/deadlines", url=T27, block=block(T27, "Alpha Dental"))
CALLS.clear()
BASE[0] = ("Alpha Dental", "Patient files", "130h left"); PAGES[T27] = cards27(BASE); go(T27)
said = [str(c[2].get("text")) for c in CALLS if "telegram" in c[1] and "Alpha Dental" in str(c[2])]
check("2027: any watched post is told about once", len(said) == 1 and "extended" in said[0], [(c[1], str(c[2])[:150]) for c in CALLS])
check("...and follows the new time", abs(row("Alpha Dental")["due"] - NOW[0] - 130 * H) < 60, row("Alpha Dental"))

# ── Client goes away, comes back ──
gone = [c for c in BASE if c[0] != "Harbour Trustees"]
PAGES[T27] = cards27(gone); go(T27)
check("missing once: status is kept", row("Harbour Trustees")["status"] == "left")
go(T27)
check("missing twice: removed", row("Harbour Trustees")["status"] == "removed", row("Harbour Trustees"))
PAGES[T27] = cards27(BASE); go(T27)
check("back again", row("Harbour Trustees")["status"] == "left")
ev = [e[1] for e in clients.detail(cfg, "Harbour Trustees")["posts"][0]["events"]]
check("the pop-up has its history", ev[:3] == ["Listed again", "No longer listed", "Seen on the page"], ev)
PAGES[T27] = None; go(T27)
check("site down: a posted client keeps its status, others can't be checked", row("Harbour Trustees")["status"] == "left" and row("maddox")["status"] == "blind")
NOW[0] += 20 * H
check("time runs out", row("Harbour Trustees")["status"] == "ended", row("Harbour Trustees"))
NOW[0] -= 20 * H
PAGES[T27] = cards27(BASE); go(T27)

# ── Extra checks near the end ──
now, st = NOW[0], {GEN: {"last_checked": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(NOW[0] - 420))}}
deadlines._dl_save({"deadlines": [], "entries": {}})
deadlines.add_deadline(GEN, "Foxtrot · Files", now + 3000)
check("last hour: every 5 minutes", clients._next_fast(cfg, st, now) == GEN and clients._next_fast(cfg, st, now - 200) is None)
deadlines._dl_save({"deadlines": [], "entries": {}})
deadlines.add_deadline(GEN, "Foxtrot · Files", now + 5 * H)
check("last 6 hours: every 10 minutes", clients._next_fast(cfg, st, now) is None and clients._next_fast(cfg, st, now + 200) == GEN)
check("a day out: normal checks only", clients._next_fast(cfg, st, now - D) is None)
check("not on a paused site", clients._next_fast({**cfg, "paused_urls": [GEN]}, st, now + 200) is None)
check("stops 6 hours after the time ran out", clients._next_fast(cfg, st, now + 12 * H) is None and clients._next_fast(cfg, st, now + 10 * H) == GEN)
engine.monitor_running = True
core.save_state({**state, GEN: {**state[GEN], **st[GEN]}})
deadlines._dl_save({"deadlines": [], "entries": {}})
deadlines.add_deadline(GEN, "Foxtrot · Files", now + 3000)
before = core.load_state()[GEN]["last_checked"]
with core.check_run():
    clients.fast_checks()
check("never during another check", core.load_state()[GEN]["last_checked"] == before)
clients.fast_checks()
check("the extra check runs and is saved", core.load_state()[GEN]["last_checked"] != before and core.load_state()[T27].get("history") == state[T27].get("history"))
engine.monitor_running = False

# ── #client-watch ──
rt = lambda: json.load(open(core.DISCORD_STATE_FILE))
mk = lambda: [c for c in CALLS if c[0] == "POST" and c[1].endswith("/guilds/7/channels") and "client-watch" in c[2].get("name", "")]
live = lambda: [c for c in CALLS if any("Client Watch" in e.get("title", "") for e in c[2].get("embeds") or [])]
ent = rt()["country_channels"]["_clients"]
check("the channel was made in the webmon category", ent.get("channel_id") and ent.get("webhook_url"))
CALLS.clear()
check("nothing is sent when nothing changed", clients.update_client_board()[1] in ("no change", "updated") and clients.update_client_board()[1] == "no change")
CALLS.clear()
post("/api/clients", name="Oscar Rail", scope="Genesis", add=True)
txt = live()[-1][2]["embeds"][0]["description"]
check("same rows as the page, edited in place", len(live()) == 1 and live()[0][0] == "PATCH" and not mk(), live())
check("live countdown, group and status", re.search(r"\*\*Harbour Trustees\*\* · \S+ · publishes <t:\d+:R>", txt.replace("\\", "")) and "Oscar Rail** · Genesis · not posted" in txt, txt)
GONE.update({ent["webhook_url"].split("/")[-2], f"channels/{ent['channel_id']}"})
CALLS.clear()
app.delete("/api/clients", json={"name": "Oscar Rail"})
check("a deleted channel is made again", len(mk()) == 1 and rt()["country_channels"]["_clients"]["channel_id"] != ent["channel_id"], [c[:2] for c in CALLS])
cfg = core.load_config(); cfg["discord_client_channel"] = False; core.save_config(cfg)
check("can be switched off", clients.update_client_board() == (False, "off"))
check("removing a client also re-arms its alert", "Oscar Rail" not in core.load_config()["keywords"] and "oscar rail" not in core.load_config()["client_groups"])

# ── Address change keeps the client's history ──
from webmon.moves import change_url  # noqa: E402
ok, _ = change_url(GEN, "http://genesisnew.onion/blog")
check("a new address keeps clients", ok and row("willow*medical")["url"] == "http://genesisnew.onion/blog", row("willow*medical"))
page = app.get("/").get_data(as_text=True)
check("the page loads", "Client Watch" in page and "deadlinesCard" not in page)

print(f"\n{'ALL PASS' if not fails else str(len(fails)) + ' FAILED: ' + '; '.join(fails)}")
sys.exit(1 if fails else 0)
