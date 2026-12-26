"""2.8: the 2027 live board, batch alerts, big-batch keywords and card timers. No network.

    python3 tests/feature_test_board.py
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import time

tmp = tempfile.mkdtemp(prefix="wmb-")
os.environ.update(WEBMON_CONFIG=f"{tmp}/cfg.json", WEBMON_STATE=f"{tmp}/state.json",
                  WEBMON_SNAPSHOTS=f"{tmp}/snaps", WEBMON_AUTOSTART="0", WEBMON_ENV="prod")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import requests  # noqa: E402

ONION = "http://io5eso7g5lblpq5jq5qyfsqvt45s7t3hsvw2k3wj7rm6ftekn6fadgqd.onion/"
CLEAR = "http://2027-dataleaks.at/"
PAGES, CALLS, DELETED = {}, [], set()
IDS = iter(range(100, 10_000))
THREADS_OK = [True]


# The real page's markup (Dec 2026): timer and PUBLISHED sit in .countdown-timer.
def card(name, tail, text="Exposed files include staff records and invoices."):
    first, *rest = tail.split("|")
    tails = f"<div class='countdown countdown-active countdown-published'><span class='countdown-timer'>{first}</span></div>"
    tails += "".join(f"<span class='dcount small'>{t}</span>" for t in rest)
    return (f"<li><a href='/leak/x/'>{name}</a><div class='summary-wrap is-long'><input type='checkbox' class='summary-check'>"
            f"<p class='summary'>{text}</p><label class='summary-toggle'><span class='when-closed'>show more</span>"
            f"<span class='when-open'>show less</span></label></div>{tails}</li>")


def page(cards):
    strip = ("<div class='unlocked-strip'><span class='unlocked-label'>recently unlocked</span><span class='unlocked-names'>"
             "<a>4Cyte Pathology</a><span class='unlocked-sep'>/</span><a class='unlocked-soon'>ForHealth"
             "<span class='unlocked-eta'>1h</span></a></span></div>")
    return ("<html><body><div class='page'><h1>DATA LEAKS</h1>" + strip + "<ul class='post-list'>"
            + "".join(card(*c) for c in cards) + "</ul></div></body></html>")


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
    body = kw.get("json") or kw.get("data") or {}
    if kw.get("files") and "payload_json" in kw["files"]:
        body = json.loads(kw["files"]["payload_json"][1])
    CALLS.append((m, u, body))
    if "telegram" in u:
        return R(body={"ok": True, "result": {}})
    if u.endswith("/channels") and m == "GET":
        return R(body=[])
    if any(f"/channels/{d}" in u for d in DELETED):
        return R(body={"message": "Unknown Channel", "code": 10003}, code=404)
    if u.endswith("/threads") and not THREADS_OK[0]:
        return R(body={"message": "Missing Permissions", "code": 50013}, code=403)
    ch = re.search(r"/channels/(\d+)/messages", u)
    return R(body={"id": str(next(IDS)), "channel_id": ch.group(1) if ch else "55", "token": "tok", "name": body.get("name", "x")})


requests.request = fake
requests.get = lambda u, **k: fake("GET", u, **k)
requests.post = lambda u, **k: fake("POST", u, **k)


class CP:
    stdout = "active\n"; returncode = 0


subprocess.run = lambda *a, **k: CP()
import webmon_gui  # noqa: E402,F401
from webmon import board, core, engine  # noqa: E402
from webmon.discord_bot import _bot  # noqa: E402

_save = engine.save_snapshot
engine.save_snapshot = lambda url, html, cfg, do_screenshot=True, **k: _save(url, html, cfg, do_screenshot=False)   # no browser

fails = []


def flat(boxes):
    """The board's boxes as one: the first is the description, the rest are sections."""
    return {**boxes[0], "fields": [{"name": e["title"], "value": e["description"]} for e in boxes[1:]], "boxes": boxes}


def build(*a):
    return flat(board.build_board(*a))


def check(name, ok, info=""):
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"   {info}"))
    if not ok:
        fails.append(name)


cfg = core.load_config()
cfg.update({"urls": [ONION, CLEAR], "nicknames": {ONION: "2027 Dataleaks", CLEAR: "2027 clearnet"},
            "sites": {ONION: {"group": "2027 Dataleaks"}, CLEAR: {"group": "2027 Dataleaks"}}, "use_browser": False,
            "ignore_selectors": [".Toastify", ".countdown-timer"],      # a global rule once added for Qilin
            "keyword_alerts_enabled": True, "keywords": ["zebra dental"], "keyword_chat_id": "9",
            "telegram_enabled": True, "telegram_bot_token": "1:x", "telegram_chat_id": "5",
            "discord_enabled": True, "discord_webhook_url": "https://discord.com/api/webhooks/1/x",
            "discord_bot_enabled": True, "discord_bot_token": "a.b.c", "discord_bot_guild_id": "7",
            "discord_group_channels": True, "discord_screenshots": False})
core.save_config(cfg); cfg = core.load_config(); state = {}
_bot["status"] = "online"

# ── Timers ──
t = engine.card_time_left
check("'42h left' is 42 to 43 hours", t("42h left") == (42 * 3600, 43 * 3600))
check("'2d 4h left' and clocks are read", t("2d 4h left") == (187200, 190800) and t("unlocks in 23:57:54") == (86274, 86275))
check("times that count up aren't deadlines", not any(map(t, ["Published 26h ago", "-5h left", "213 downloads", "overdue 3h", "15k files left"])))

# ── Baseline: old victims aren't new ──
OLD = [("Golden Steps ABA", "42h left"), ("PsychPlus", "90h left"), ("Everlight Radiology", "PUBLISHED|213 downloads"),
       ("Latrobe Health", "PUBLISHED|160 downloads", "Records from Victoria, Australia."), ("Tonkin", "12h left")]
PAGES[ONION] = PAGES[CLEAR] = page(OLD)
engine._check_one(ONION, cfg, state)
made = [c for c in CALLS if c[0] == "POST" and c[1].endswith("/guilds/7/channels") and "2027-board" in c[2].get("name", "")]
check("#2027-board is made once", len(made) == 1)
engine._check_one(CLEAR, cfg, state)
check("...and shared by both addresses", len([c for c in CALLS if "2027-board" in str(c[2].get("name", ""))]) == 1)
b = build(cfg, "2027", state)
check("both addresses' victims counted once", "**5** listed" in b["description"], b["description"])
check("victims already there aren't new", "**0** new today" in b["description"], b["description"])
check("published + timers counted", "**3** counting down" in b["description"] and "**2** published" in b["description"], b["description"])
check("sections in order", [f["name"] for f in b["fields"]] == ["🆕 Latest AU + NZ", "⏳ Publishing next AU + NZ", "📊 Total AU + NZ"], b["fields"])
nxt = str([v["name"] for v in board._views(cfg, board._victims(cfg, "2027"))["due"][1]])
check("soonest first", nxt.index("Tonkin") < nxt.index("Golden Steps") < nxt.index("PsychPlus"), nxt)

# ── Quiet tick: same page, timer an hour on ──
CALLS.clear()
PAGES[ONION] = page([(n, "41h left" if x == "42h left" else x, *r) for n, x, *r in OLD])
engine._check_one(ONION, cfg, state)
check("a ticking timer alerts nobody", not [c for c in CALLS if "telegram" in c[1] or "/webhooks/" in c[1]], CALLS)
check("...but the board is edited in place", [c[0] for c in CALLS if "/messages/" in c[1]] == ["PATCH"], CALLS)

# ── A big drop: 60 new, keyword at number 58 ──
new = [(f"Company {i:02d} Holdings", "70h left") for i in range(1, 58)]
new += [("Zebra Dental", "72h left"), ("wattle.com.au", "30h left"), ("Northwind", "22h left")]
CALLS.clear()
PAGES[ONION] = page(new + OLD)
engine._check_one(ONION, cfg, state)
kw = [c for c in CALLS if "telegram" in c[1] and "KEYWORD MATCH" in str(c[2].get("text"))]
check("keyword at entry 58 of 60 is caught", len(kw) == 1)
loud = [c for c in CALLS if c[0] == "POST" and c[2].get("content", "").startswith("🆕") and not c[2].get("flags")]
check("one message per channel (main + group)", len(loud) == 2, [c[2].get("content") for c in loud])
head = loud[0][2]["content"]
check("headline", head == "🆕 2027 · 60 new · 1 keyword match · 1 AU · first publishes in 22h", head)
desc = loud[0][2]["embeds"][0]["description"]
check("keyword first, then AU, then soonest", desc.index("Zebra") < desc.index("wattle") < desc.index("Northwind") < desc.index("Company"))
th = [i for i, c in enumerate(CALLS) if c[1].endswith("/threads")]
check("one thread, under the group's copy", len(th) == 1)
full = [c for c in CALLS[th[0] + 1:] if "Full list" in str(c[2])]
txt = "\n".join(e["description"] for c in full for e in c[2]["embeds"])
check("every victim is in the thread", all(n[0].replace("_", "\\_") in txt for n in new), len(txt))
check("the thread is silent and within limits", all(c[2]["flags"] == 4096 and len(c[2]["embeds"][0]["description"]) <= 4096 for c in full))
tg = [c for c in CALLS if "telegram" in c[1] and "2027 · 60 new" in str(c[2].get("text"))]
check("Telegram: one message, same headline", len(tg) == 1 and len(tg[0][2]["text"]) < 4096)
b = [c for c in CALLS if c[0] == "PATCH" and "/channels/" in c[1] and "/messages/" in c[1]][-1][2]["embeds"]
size = sum(len(e["title"]) + len(e["description"]) + len(e.get("footer", {}).get("text", "")) for e in b)
b = flat(b)
check("board within Discord's limits", size <= 6000 and len(b["boxes"]) <= 10 and all(0 < len(f["value"]) <= 4096 for f in b["fields"]), size)
check("board counts the drop", "**65** listed" in b["description"] and "**60** new today" in b["description"], b["description"])
CALLS.clear()
PAGES[CLEAR] = page(new + OLD)
engine._check_one(CLEAR, cfg, state)
check("the same drop on the clearnet copy isn't alerted again", not [c for c in CALLS if str(c[2].get("content", "")).startswith("🆕")])
check("...or counted twice", "**65** listed" in build(cfg, "2027", state)["description"])

# ── Buttons ──
def press(arg):
    CALLS.clear()
    board.board_button(arg, "1", "tok", "dk")
    return next(c[2] for c in CALLS if c[1].endswith("/callback"))


r = press("all:2027:0")
check("All victims: private, paged", r["type"] == 4 and r["data"]["flags"] == 64 and "page 1 of 3" in str(r["data"]), str(r)[:200])
r = press("all:2027:1:p")
check("Next turns the page in place", r["type"] == 7 and "page 2 of 3" in str(r["data"]))
r = press("home:2027:0")
check("Australia lists .au and named-in-text", "wattle" in str(r) and "Latrobe" in str(r) and "Northwind" not in str(r), str(r)[:300])
check("an unknown board answers politely", "isn't in webmon" in str(press("all:gone:0")))

# ── Published, small change, removal ──
CALLS.clear()
state_new = [(n, "PUBLISHED|0 downloads" if n == "Northwind" else x) for n, x in new]
PAGES[ONION] = page(state_new + OLD)
engine._check_one(ONION, cfg, state)
heads = [c[2].get("content", "") for c in CALLS if "Northwind" in str(c[2].get("content", ""))]
check("one victim published: the usual alert, no batch", heads and all("Published" in h for h in heads), heads)
from webmon.deadlines import add_deadline  # noqa: E402
d, need = add_deadline(ONION, "Tonkin · Exposed files include staff records and invoices.")
check("⏰ knows the deadline without asking", d is not None and abs(d["due"] - time.time() - 12 * 3600) < 4000, need)
gone = [o for o in OLD if o[0] != "PsychPlus"]
PAGES[ONION] = page(state_new + gone)
engine._check_one(ONION, cfg, state)
check("still listed while the other address has it", "**65** listed" in build(cfg, "2027", state)["description"])
PAGES[CLEAR] = page(state_new + gone)
engine._check_one(CLEAR, cfg, state)
dsc = build(cfg, "2027", state)["description"]
check("removed once every address drops it", "**64** listed" in dsc and "**1** removed" in dsc, dsc)

# ── 2.10.2: dates and names for victims listed before the board ──
from datetime import datetime, timedelta  # noqa: E402
os.remove(core.BOARD_FILE)
def field(b, word):
    return next(f["value"] for f in b["fields"] if word in f["name"])


long = "Hearing Australia’s 6,458-file archive exposes appointment rows across 732 exports and staff notes."
day_ago = (datetime.now() - timedelta(hours=30)).isoformat(timespec="seconds")
st = {ONION: {"history": [{"ts": day_ago, "added": [long], "removed": []}]}}
html = page([("hearing.com.au", "1h left", long), ("alpha.co.nz", "0h left"), ("Beta Co", "PUBLISHED|3 downloads"), ("Gamma Co", "9h left")])
sc = core.effective_cfg(cfg, ONION)
board.board_note(cfg, ONION, html, sc, None, st, False)
b = build(cfg, "2027", st)
check("an old alert that only had the write-up still dates the victim", "**0** new today · **1** this week" in b["description"], b["description"])
check("the name is the whole name", "Hearing Australia" in field(b, "Publishing next"), b["fields"])
nx = field(b, "Publishing next").split("\n")
check("0h left reads 'any minute now', on top", nx[:3] == ["**any minute now**", "🇳🇿 alpha.co.nz", ""] and nx[3].startswith("**<t:") and nx[4:] == ["🇦🇺 Hearing Australia"], nx)
check("only AU and NZ in the lists", "Gamma" not in str(b["fields"]) and "Beta" not in str(b["fields"]))
check("totals per country", field(b, "Total") == "🇦🇺 **1** listed · **1** counting down · **0** published\n"
      "🇳🇿 **1** listed · **1** counting down · **0** published", field(b, "Total"))
check("no dangling words when there's nothing to say", not re.search(r"listed$|· $", "\n".join(f["value"] for f in b["fields"]), re.M))
data = json.load(open(core.BOARD_FILE)); vs = data["2027"]["victims"]
old = vs.pop("hearingaustralia"); old["name"] = "Hearing"; vs["hearing"] = old
json.dump(data, open(core.BOARD_FILE, "w"))
board.board_note(cfg, ONION, html, sc, None, st)
vs = json.load(open(core.BOARD_FILE))["2027"]["victims"]
check("a better name replaces the old one, keeping its date", len(vs) == 4 and vs["hearingaustralia"]["first"] == old["first"], vs)
v0 = json.load(open(core.BOARD_FILE)); [v0["2027"]["victims"][k].pop("published", None) for k in v0["2027"]["victims"]]
json.dump(v0, open(core.BOARD_FILE, "w"))
board.board_note(cfg, ONION, html, sc, None, st)
check("already published before we could tell: no made-up time", json.load(open(core.BOARD_FILE))["2027"]["victims"]["betaco"]["published"] == 1)

# ── 2.13: grouping ──
now = int(time.time())
def vic(n, cc, days, hit=False):
    return {"id": n, "name": n, "country": cc, "due": [now + int(days * 86400), now + int(days * 86400) + 3600], "hit": hit}


text, shown = board._grouped([vic("A", "AU", 2), vic("B", "NZ", 5.9), vic("C", "AU", 6.1), vic("fmg", "NZ", 6.2, True), vic("D", "AU", 8)], board._due)
check("same time shown once, one name per line, 🚨 kept",
      re.sub(r"<t:\d+:R>", "T", text) == "**T**\n🇦🇺 A\n\n**T**\n🇳🇿 B\n🇦🇺 C\n🇳🇿 fmg 🚨\n\n**T**\n🇦🇺 D", text)
text, shown = board._grouped([vic(f"A fairly long company name {i}", "AU", 6) for i in range(200)], board._due)
check("a very long list is cut between names", len(text) <= 1600 and text.endswith(f"…and {200 - len(shown)} more"), text[-80:])
keep, cfg["keywords"] = cfg["keywords"], ["hearing", "gamma"]
b = build(cfg, "2027", st)
check("keyword box only for matches outside the lists", "Gamma" in field(b, "Keyword") and "Hearing" not in field(b, "Keyword")
      and "Hearing Australia 🚨" in field(b, "Publishing next"), b["fields"])
cfg["keywords"] = keep

# ── 2.12: deadline changed, 1 hour reminder ──
os.remove(core.BOARD_FILE)


def look(*cards):
    CALLS.clear()
    board.board_note(cfg, ONION, page(list(cards)), sc, None, st)
    return pings()


def pings():
    return [c[2].get("content") or c[2].get("text") for c in CALLS if "⏰" in str(c[2].get("content") or c[2].get("text"))]


def remind(shift):
    """Run the reminder as if `shift` seconds had passed."""
    CALLS.clear()
    real = board._now_epoch
    board._now_epoch = lambda: int(time.time()) + shift
    try:
        board.board_reminders(cfg)
    finally:
        board._now_epoch = real
    return pings()


FH, US, NZ = "ForHealth Group Australia", "Plain Corp", "kiwi.co.nz"
look((FH, "5h left"), (US, "5h left"), (NZ, "5h left"))
check("no reminder with 5 hours to go", not remind(0))
check("rounding isn't a change", not look((FH, "4h left"), (US, "5h left"), (NZ, "5h left")) and not look((FH, "5h left"), (US, "5h left"), (NZ, "5h left")))
p = look((FH, "29h left"), (US, "29h left"), (NZ, "5h left"))
check("extended: main, group and Telegram each told once", len(p) == 3 and all("⏰ 2027 · Deadline extended · " + FH in x for x in p), p)
check("...with old and new time, Telegram in plain words", "extended by about 24h" in str(CALLS) and "<t:" not in p[-1] and "→" in p[-1], p[-1])
check("other countries stay quiet", US not in str(p))
check("the same timer again says nothing", not look((FH, "29h left"), (US, "29h left"), (NZ, "5h left")))
check("an address still showing the old time doesn't flip-flop", not look((FH, "5h left"), (US, "29h left"), (NZ, "5h left"))
      and not look((FH, "29h left"), (US, "29h left"), (NZ, "5h left")))
p = look((FH, "3h left"), (US, "29h left"), (NZ, "5h left"), ("wattle.com.au", "3h left"))
check("cut short", len(p) == 3 and "Deadline cut short" in p[0], p)
p = remind(2 * 3600 + 5)
check("1 hour reminder, shared by those due together", len(p) == 3 and "⏰ 2027 · 1 hour left · " in p[0] and FH in p[0] and "wattle" in p[0] and NZ not in p[0], p)
check("reminded once", not remind(2 * 3600 + 60))
check("the NZ one gets its own later", NZ in str(remind(4 * 3600 + 5)))
look((FH, "50h left"), (US, "29h left"), (NZ, "5h left"))
check("a new deadline gets a new reminder", FH in str(remind(49 * 3600 + 5)))
d, _ = add_deadline(ONION, FH + " · Exposed files include staff records and invoices.")
look((FH, "80h left"), (US, "29h left"), (NZ, "5h left"))
from webmon.deadlines import list_deadlines  # noqa: E402
mine = [x for x in list_deadlines(False) if FH in x["block"]]
check("a hand-set reminder follows the new time", len(mine) == 1 and abs(mine[0]["due"] - time.time() - 80 * 3600) < 60, mine)
check("...and isn't doubled", not remind(79 * 3600 + 5))
look((FH, "PUBLISHED|0 downloads"), (US, "29h left"), (NZ, "5h left"))
check("published: no reminder", FH not in str(remind(79 * 3600 + 5)))

PAGES[ONION] = page(state_new + gone); os.remove(core.BOARD_FILE); PAGES[CLEAR] = PAGES[ONION]
for u in (ONION, CLEAR):
    engine._check_one(u, cfg, state)

# ── 2.14.1: removed victims don't stick ──
def gone_test(clock=0, urls=None, items=None, times=1):
    """Listed on both addresses, then gone from the onion page."""
    os.path.exists(core.BOARD_FILE) and os.remove(core.BOARD_FILE)
    rest = [(US, "5h left"), (NZ, "5h left"), ("Other Co", "5h left")]
    both, left, c2 = page([(FH, "5h left")] + rest), page(rest), {**cfg, "urls": urls or cfg["urls"]}
    board.board_note(cfg, CLEAR, both, sc, None, st)
    board.board_note(cfg, ONION, both, sc, None, st)
    CALLS.clear()
    real = board._now_epoch
    for i in range(times):
        board._now_epoch = lambda: int(time.time()) + clock + i * 600
        board.board_note(c2, ONION, left, sc, items if i == 0 else None, st)
    board._now_epoch = real
    v = json.load(open(core.BOARD_FILE))["2027"]["victims"]["forhealthgroupaustralia"]
    return bool(v.get("removed")), len([c for c in CALLS if "Removed" in str(c[2].get("content") or c[2].get("text"))])


item = [{"type": "removed", "name": FH}]
check("the other address was just read and has it: stays", gone_test(items=item, times=3) == (False, 0))
check("...its look is hours old (down): removed, no second alert", gone_test(clock=4 * 3600, items=item) == (True, 0))
check("...it was deleted from webmon: removed, no second alert", gone_test(urls=[ONION], items=item) == (True, 0))
check("missing once, nothing reported: wait", gone_test(urls=[ONION]) == (False, 0))
check("missing twice: removed, one alert per channel", gone_test(urls=[ONION], times=4) == (True, 3), gone_test(urls=[ONION], times=4))
os.remove(core.BOARD_FILE)
PAGES[ONION] = page(state_new + gone); PAGES[CLEAR] = PAGES[ONION]
for u in (ONION, CLEAR):
    engine._check_one(u, cfg, state)

# ── Things going wrong ──
PAGES[CLEAR] = None
CALLS.clear()
engine._check_one(CLEAR, cfg, state)
b = [c for c in CALLS if c[0] == "PATCH" and "/channels/" in c[1] and "/messages/" in c[1]][-1][2]["embeds"][0]["description"]
check("a down address shows red, victims stay", "🔴 Clearnet" in b and "🟢 Onion" in b and "**64** listed" in b, b)
ent = core.json.load(open(core.DISCORD_STATE_FILE))["boards"]["2027"]
DELETED.add(ent["channel_id"])
CALLS.clear()
engine._check_one(ONION, cfg, state)
check("a deleted board channel is made again", core.json.load(open(core.DISCORD_STATE_FILE))["boards"]["2027"]["channel_id"] != ent["channel_id"])
THREADS_OK[0] = False
CALLS.clear()
more = [(f"Second Drop {i} Pty", "50h left") for i in range(6)]
PAGES[ONION] = page(more + state_new + gone)
engine._check_one(ONION, cfg, state)
check("no thread permission: list posted silently under the alert",
      any("Full list" in str(c[2]) and c[2].get("flags") == 4096 for c in CALLS))
_bot["status"] = "offline"
cfg["discord_bot_enabled"] = False
CALLS.clear()
PAGES[ONION] = page([(f"Third Drop {i} Pty", "50h left") for i in range(6)] + more + state_new + gone)
engine._check_one(ONION, cfg, state)
check("no bot: batch alert still goes out by webhook", any("6 new" in str(c[2].get("content")) for c in CALLS))

print(f"\n{'ALL PASS' if not fails else str(len(fails)) + ' FAILED: ' + ', '.join(fails)}")
sys.exit(bool(fails))
