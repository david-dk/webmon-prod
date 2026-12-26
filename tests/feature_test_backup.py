"""2.10: a main and a backup address for one site. No network.

    python3 tests/feature_test_backup.py
"""
import json
import os
import subprocess
import sys
import tempfile

tmp = tempfile.mkdtemp(prefix="wmb-")
os.environ.update(WEBMON_CONFIG=f"{tmp}/cfg.json", WEBMON_STATE=f"{tmp}/state.json",
                  WEBMON_SNAPSHOTS=f"{tmp}/snaps", WEBMON_DEBUG_DIR=f"{tmp}/debug",
                  WEBMON_AUTOSTART="0", WEBMON_ENV="prod")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import requests  # noqa: E402

M, B, S = "http://" + "a" * 56 + ".onion/", "http://clearweb.test/", "http://slow.test/"
NAMES = [f"{a} {b}" for a in ("Northwind", "Contoso", "Fabrikam", "Litware", "Tailspin", "Adatum", "Woodgrove")
         for b in ("Traders", "Health", "Foods", "Legal", "Bank")]          # 35 victims
UP = {M: True, B: True, S: True}
SHOW = {M: NAMES, B: NAMES, S: NAMES}
FETCHED, SENT = [], []


def onion(names):
    return "<html><body><h1>Blog</h1>" + "".join(
        f"<div class='card'><h3>{n}</h3><p>{n.lower().replace(' ', '')}.com</p><p>120 GB</p></div>" for n in names) + "</body></html>"


def clear(names):       # same victims, nothing else alike
    return ("<html><body><ul><li><a>Home</a></li><li><a>Press room</a></li><li><a>Contacts</a></li></ul><table>"
            + "".join(f"<tr class='row'><td>{n.upper()}</td><td>Leaked files of the company</td></tr>" for n in names)
            + "</table><p>Mirror of our blog, welcome</p></body></html>")


LAYOUT = {M: onion, B: clear, S: onion}


class R:
    status_code, headers = 200, {}

    def __init__(s, text):
        s.text, s.content = text, text.encode()

    def json(s): return json.loads(s.text)
    def raise_for_status(s): pass


def fake(m, u, **kw):
    if u in LAYOUT:
        FETCHED.append(u)
        if not UP[u]:
            raise requests.ConnectionError("dead")
        return R(LAYOUT[u](SHOW[u]) if isinstance(SHOW[u], list) else SHOW[u])
    SENT.append((u, json.dumps(kw.get("json") or kw.get("data") or {}, ensure_ascii=False)))
    return R('{"ok": true, "result": {}, "id": "1", "channel_id": "2"}')


requests.request = fake
requests.get = lambda u, **k: fake("GET", u, **k)
requests.post = lambda u, **k: fake("POST", u, **k)


class CP:
    stdout = "active\n"; returncode = 0


subprocess.run = lambda *a, **k: CP()
import webmon_gui  # noqa: E402,F401
from webmon import core, engine  # noqa: E402
from webmon.web import app  # noqa: E402

web = app.test_client()
fails = []


def check(name, ok, extra=""):
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"   {extra}"))
    if not ok:
        fails.append(name)


def run(url):
    SENT.clear(); FETCHED.clear()
    cfg, state = core.load_config(), core.load_state()
    r = engine._check_one(url, cfg, state)
    core.save_state(state)
    return r


def tg():
    return [b for u, b in SENT if "telegram" in u and "📷" not in b]


def said(text):
    return any(text in b for _, b in SENT)


def backup(url, b):
    return web.post("/api/site_backup", json={"url": url, "backup_url": b}).get_json()


def fresh_start(**kw):
    cfg = core.load_config()
    cfg.update({"urls": [M], "nicknames": {M: "Demo"}, "sites": {}, "use_browser": False,
                "telegram_enabled": True, "telegram_bot_token": "1:x", "telegram_chat_id": "5",
                "discord_enabled": True, "discord_webhook_url": "https://discord.com/api/webhooks/1/x",
                "discord_ops_webhook_url": "https://discord.com/api/webhooks/2/ops",
                "discord_screenshots": False, "keyword_alerts_enabled": True, "keyword_chat_id": "6",
                "keywords": ["contoso health"], **kw})
    core.save_config(cfg); core.save_state({})
    for u in UP:
        UP[u], SHOW[u] = True, NAMES[:]


# ── main dies, backup takes over ──
fresh_start()
run(M)
check("backup saved", backup(M, B)["ok"])
run(M)
check("backup left alone while the main works", FETCHED == [M])
UP[M] = False
r = run(M)
check("main dead: backup is read", FETCHED[-1] == B and r == "baseline", (r, FETCHED))
check("35 known victims in another layout: nothing sent", not SENT, SENT[:1])
check("site counts as up", core.load_state()[M]["checks"][-1]["up"] and not core.load_state()[M].get("fail_streak"))
SHOW[B] = ["Wingtip Toys", "Proseware Inc"] + NAMES
run(M)
check("2 new on the backup: one alert with those 2", len(tg()) == 1 and all(n in tg()[0] for n in ("WINGTIP TOYS", "PROSEWARE INC"))
      and "NORTHWIND" not in tg()[0].upper(), tg())
run(M)
check("told once after 3 failures: using the backup", said("using the backup address"))
run(M)
check("not told again", not SENT, SENT)

# ── main comes back ──
UP[M], SHOW[M] = True, ["Wingtip Toys", "Proseware Inc"] + NAMES
run(M)
check("back on main: told once", said("back on the main address") and len(SENT) == 1, SENT)
check("victims already alerted from the backup aren't repeated", not tg())
SHOW[M] = ["Fourth Coffee"] + SHOW[M]
run(M)
check("next new victim on main alerts", len(tg()) == 1 and "Fourth Coffee" in tg()[0], tg())
SHOW[M] = [n for n in SHOW[M] if n != "Contoso Bank"]
run(M)
check("a removal still alerts", said("Contoso Bank"))

# ── both dead, or the backup is something else ──
UP[M] = UP[B] = False
for _ in range(3):
    r = run(M)
check("both dead: site-down alert", r == "error" and said("is not loading"))
fresh_start(); run(M); backup(M, B)
UP[M], SHOW[B] = False, "<html><body><h1>Checking your browser</h1><p>This domain may be for sale</p></body></html>"
check("backup without any known victim counts as down", run(M) == "error" and not tg())

# ── first look already has news ──
fresh_start(); run(M); backup(M, B)
UP[M], SHOW[B] = False, ["Wingtip Toys"] + NAMES
run(M)
check("new victim on the very first look: only that one", len(tg()) == 1 and "WINGTIP TOYS" in tg()[0]
      and "NORTHWIND" not in tg()[0], tg())
check("no menu or footer lines in it", not said("Press room") and not said("Mirror of our blog"))
check("a watched name that was already listed doesn't fire", not said("KEYWORD"))

# ── swap ──
r = web.put("/api/urls", json={"url": M, "new_url": B}).get_json()
cfg, st = core.load_config(), core.load_state()
check("swap", r["ok"] and cfg["urls"] == [B] and cfg["sites"][B]["backup_url"] == M and cfg["nicknames"] == {B: "Demo"})
check("each address keeps its own copy", st[B]["hash"] and st[B]["backup"]["url"] == M and st[B]["backup"]["hash"])
check("nothing sent after a swap", run(B) == "ok" and FETCHED == [B] and not SENT, SENT)

# ── two sites become one ──
fresh_start(urls=[M, B], nicknames={M: "Demo", B: "Demo web"})
run(M); run(B)
check("a site of its own can become the backup", "one" in backup(M, B)["note"] and core.load_config()["urls"] == [M])
UP[M] = False
check("its saved copy is used", run(M) == "ok" and not SENT, SENT)
check("a backup can't be added as a site too", not web.post("/api/urls", json={"url": B}).get_json()["ok"])
with core.check_run():
    check("refused while a check runs", not backup(M, "")["ok"])
check("cleared", backup(M, "")["ok"] and not core.load_state()[M].get("backup") and run(M) == "error")

# ── edited address, other layout (the 35 alerts) ──
fresh_start(); run(M)
web.put("/api/urls", json={"url": M, "new_url": B})
check("address changed to another layout: nothing sent", run(B) == "baseline" and not SENT, SENT[:1])

# ── first load of a new site incomplete ──
fresh_start(urls=[S], nicknames={}); SHOW[S] = NAMES[:4]
run(S); SHOW[S] = NAMES[:]
check("rest of a half-loaded first page: nothing sent", run(S) == "baseline" and not SENT, SENT[:1])
SHOW[S] = [f"Batch {i} Holdings" for i in range(20)] + NAMES
check("a real batch later on alerts", run(S) == "changed" and tg())

print("\nall passed" if not fails else f"\n{len(fails)} failed")
sys.exit(1 if fails else 0)
