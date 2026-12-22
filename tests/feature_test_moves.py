"""2.9: changing a site's address keeps its settings and history. No network.

    python3 tests/feature_test_moves.py
"""
import json
import os
import subprocess
import sys
import tempfile

tmp = tempfile.mkdtemp(prefix="wmv-")
os.environ.update(WEBMON_CONFIG=f"{tmp}/cfg.json", WEBMON_STATE=f"{tmp}/state.json",
                  WEBMON_SNAPSHOTS=f"{tmp}/snaps", WEBMON_DEBUG_DIR=f"{tmp}/debug",
                  WEBMON_RLIVE_STATE=f"{tmp}/rl.json", WEBMON_DEADLINES=f"{tmp}/dl.json",
                  WEBMON_AUTOSTART="0", WEBMON_ENV="prod")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import requests  # noqa: E402

OLD, NEW = "http://" + "a" * 56 + ".onion/", "http://" + "b" * 56 + ".onion/blog"
OTHER = "http://other.test/"
NAMES = ["Northwind Traders", "Contoso Health", "Fabrikam Foods", "Litware Legal", "Tailspin Air"]
FETCHED, SENT = [], []


class R:
    status_code, headers = 200, {}

    def __init__(s, text):
        s.text, s.content = text, text.encode()

    def json(s): return json.loads(s.text)
    def raise_for_status(s): pass


def fake(m, u, **kw):
    if ".onion" in u or "other.test" in u:
        FETCHED.append(u)
        return R("<html><body>" + "".join(f"<div class='card'><h3>{n}</h3><p>120 GB</p></div>" for n in NAMES) + "</body></html>")
    SENT.append(json.dumps(kw.get("json") or kw.get("data") or {}))
    return R('{"ok": true, "result": {}, "id": "1", "channel_id": "2"}')


requests.request = fake
requests.get = lambda u, **k: fake("GET", u, **k)
requests.post = lambda u, **k: fake("POST", u, **k)


class CP:
    stdout = "active\n"; returncode = 0


subprocess.run = lambda *a, **k: CP()
import webmon_gui  # noqa: E402,F401
from webmon import board, core, deadlines, discord_out, engine, rlive  # noqa: E402
from webmon.web import app  # noqa: E402

fails = []


def check(name, ok):
    print(("PASS " if ok else "FAIL ") + name)
    if not ok:
        fails.append(name)


web = app.test_client()


def put(url, new):
    return web.put("/api/urls", json={"url": url, "new_url": new}).get_json()


cfg = core.load_config()
cfg.update({"urls": [OLD, OTHER], "nicknames": {OLD: "Demo"}, "paused_urls": [OLD], "use_browser": False,
            "sites": {OLD: {"group": "Demo", "priority": True, "board": "Demo"}},
            "telegram_enabled": True, "telegram_bot_token": "1:x", "telegram_chat_id": "5"})
core.save_config(cfg); cfg = core.load_config(); state = {}
engine._check_one(OLD, cfg, state)
NAMES.append("Adatum Bank")
engine._check_one(OLD, cfg, state)
core.save_state(state)
h_old, h_new = core.url_to_filename(OLD), core.url_to_filename(NEW)
shots = engine.shot_history_dir(OLD)
os.makedirs(shots)
open(f"{shots}/2026-12-22T10-00-00.png", "w").close()
discord_out._dc_save_rt({"threads": {f"site:{h_old}": "99"}})
board._save({"Demo": {"victims": {"x": {"name": "X", "urls": {OLD: 5}}}, "pages": {OLD: 5}}})
rlive._rl_save({"auto_links": {OLD: {"group": "demo", "t": 1}},
                "race": {"pending": {"c": {"sites": [h_old[:12]]}}}})
d, _ = deadlines.add_deadline(OLD, "Adatum Bank", due=4000000000)

# refused, and nothing touched
check("bad address refused", not put(OLD, "not a url")["ok"])
check("duplicate refused", put(OLD, OTHER)["error"] == "URL already exists")
check("unknown site refused", not put("http://nope.test/", NEW)["ok"])
with core.check_run():
    check("refused while a check runs", "running" in put(OLD, NEW)["error"])
check("refusals change nothing", core.load_config()["urls"] == [OLD, OTHER])

# the move
check("move accepted", put(OLD, NEW)["ok"])
cfg, state = core.load_config(), core.load_state()
check("same place in the list", cfg["urls"] == [NEW, OTHER])
check("nickname", cfg["nicknames"] == {NEW: "Demo"})
check("paused", cfg["paused_urls"] == [NEW])
check("site settings", cfg["sites"][NEW]["priority"] is True and OLD not in cfg["sites"])
check("history", len(state[NEW]["history"]) == 1 and OLD not in state)
check("snapshot", "Adatum Bank" in engine.load_snapshot(NEW) and engine.load_snapshot(OLD) is None)
check("screenshots", len(engine.list_shot_history(NEW)) == 1 and not os.path.exists(shots))
check("debug records", os.path.isdir(f"{tmp}/debug/{h_new}") and not os.path.exists(f"{tmp}/debug/{h_old}"))
check("Discord thread", discord_out._dc_load_rt()["threads"] == {f"site:{h_new}": "99"})
b = board._load()["Demo"]
check("live board", b["pages"] == {NEW: 5} and b["victims"]["x"]["urls"] == {NEW: 5})
rl = rlive._rl_load()
check("ransomware.live link", NEW in rl["auto_links"] and rl["race"]["pending"]["c"]["sites"] == [h_new[:12]])
check("old Discord buttons", cfg["moved_urls"] == {h_old[:12]: NEW})

again, _ = deadlines.add_deadline(NEW, "Adatum Bank")
check("deadline follows, not doubled", again["id"] == d["id"] and len(deadlines.list_deadlines()) == 1)
check("old entry key gives the new address", deadlines.get_entry(d["key"])["url"] == NEW)
deadlines.remove_deadline(d["key"])
check("old 'Stop tracking' button works", not deadlines.list_deadlines())

# next checks
SENT.clear(); FETCHED.clear()
check("same page at the new address: no change", engine._check_one(NEW, cfg, state) == "ok" and not SENT)
check("new address is fetched", set(FETCHED) == {NEW})
NAMES.append("Woodgrove Labs")
check("next victim still alerts", engine._check_one(NEW, cfg, state) == "changed"
      and any("Woodgrove Labs" in s for s in SENT) and not any("Northwind" in s for s in SENT))
core.save_state(state)

# back again
check("move back", put(NEW, OLD)["ok"])
cfg = core.load_config()
check("no button loop", cfg["moved_urls"] == {h_new[:12]: OLD})
check("history after moving back", len(core.load_state()[OLD]["history"]) == 2)

# API sites
A2 = "http://api-old.test/list"
cfg["urls"].append(A2)
cfg["sites"][A2] = {"api_url": "http://api-old.test/api/v1?x=1", "api_format": "inc_list"}
core.save_config(cfg)
st = core.load_state(); st[A2] = {"fmt": engine.format_signature(core.effective_cfg(cfg, A2))}; core.save_state(st)
r = put(A2, "http://api-new.test/list")
cfg = core.load_config()
check("API on the site's own host follows", cfg["sites"]["http://api-new.test/list"]["api_url"] == "http://api-new.test/api/v1?x=1" and not r["note"])
check("and keeps its baseline", core.load_state()["http://api-new.test/list"]["fmt"]
      == engine.format_signature(core.effective_cfg(cfg, "http://api-new.test/list")))
cfg["sites"]["http://api-new.test/list"]["api_url"] = "http://separate.test/api"
core.save_config(cfg)
check("separate API address is pointed out", "separate.test" in put("http://api-new.test/list", "http://third.test/")["note"])

print("\nall passed" if not fails else f"\n{len(fails)} failed")
sys.exit(1 if fails else 0)
