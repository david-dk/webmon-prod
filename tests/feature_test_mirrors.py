"""2.7.6: two addresses in one group (onion + clearnet mirror). No network.

    python3 tests/feature_test_mirrors.py
"""
import json
import os
import subprocess
import sys
import tempfile

tmp = tempfile.mkdtemp(prefix="wmm-")
os.environ.update(WEBMON_CONFIG=f"{tmp}/cfg.json", WEBMON_STATE=f"{tmp}/state.json",
                  WEBMON_SNAPSHOTS=f"{tmp}/snaps", WEBMON_AUTOSTART="0", WEBMON_ENV="prod")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import requests  # noqa: E402

A = "http://" + "a" * 56 + ".onion/"
B = "http://example-mirror.test/"
CARDS = ["Northwind Traders", "Contoso Health", "Fabrikam Foods", "Litware Legal", "Tailspin Air", "Adatum Bank"]
PAGES = {A: [CARDS[:5], CARDS], B: [CARDS[:5], CARDS]}
seen = {A: 0, B: 0}
CALLS = []


def page(names):
    return "<html><body>" + "".join(f"<div class='card'><h3>{n}</h3><p>{n.lower().replace(' ', '')}.com</p>"
                                    f"<p>120 GB</p></div>" for n in names) + "</body></html>"


class R:
    def __init__(s, text="", body=None):
        s.status_code = 200; s._b = body if body is not None else {"id": "1", "channel_id": "2"}
        s.text = text or json.dumps(s._b); s.content = s.text.encode(); s.headers = {}

    def json(s): return s._b
    def raise_for_status(s): pass


def fake(m, u, **kw):
    for site in (A, B):
        if u.startswith(site):
            i = min(seen[site], 1); seen[site] += 1
            return R(text=page(PAGES[site][i]), body={})
    CALLS.append((u, kw.get("json") or kw.get("data")))
    return R(body={"ok": True, "result": {}} if "telegram" in u else None)


requests.request = fake
requests.get = lambda u, **k: fake("GET", u, **k)
requests.post = lambda u, **k: fake("POST", u, **k)


class CP:
    stdout = "active\n"; returncode = 0


subprocess.run = lambda *a, **k: CP()
import webmon_gui  # noqa: E402,F401
from webmon import core, engine  # noqa: E402
from webmon.discord_channels import _group_icon  # noqa: E402

cfg = core.load_config()
cfg.update({"urls": [A, B], "nicknames": {A: "Demo", B: "Demo clearnet"},
            "sites": {A: {"group": "Demo"}, B: {"group": "demo"}}, "use_browser": False,
            "telegram_enabled": True, "telegram_bot_token": "1:x", "telegram_chat_id": "5",
            "discord_enabled": True, "discord_webhook_url": "https://discord.com/api/webhooks/1/x",
            "discord_screenshots": False})
core.save_config(cfg); cfg = core.load_config(); state = {}
fails = []


def check(name, ok):
    print(("PASS " if ok else "FAIL ") + name)
    if not ok:
        fails.append(name)


for site in (A, B):
    engine._check_one(site, cfg, state)          # baseline both
CALLS.clear()
engine._check_one(A, cfg, state)                 # Adatum Bank appears on the onion
first = [c for c in CALLS if "telegram" in c[0] and "sendMessage" in c[0]]
check("first address alerts", any("Adatum Bank" in (c[1] or {}).get("text", "") for c in first))
check("Telegram first line is site · type · name",
      bool(first) and (first[0][1] or {}).get("text", "").split("\n")[0] == "🆕 Demo · New · Adatum Bank")
CALLS.clear()
engine._check_one(B, cfg, state)                 # same victim on the clearnet mirror
check("mirror does not alert it again", not [c for c in CALLS if "telegram" in c[0] or "discord" in c[0]])
check("mirror still records the change", state[B]["status"] == "changed")

state[A]["down_alerted"] = True
check("one address down, one up: 🟢", _group_icon(cfg, [A, B], state) == "🟢")
state[B]["down_alerted"] = True
check("all addresses down: 🔴", _group_icon(cfg, [A, B], state) == "🔴")
state[A]["down_alerted"] = state[B]["down_alerted"] = False
check("all up: 🟢", _group_icon(cfg, [A, B], state) == "🟢")

print("\nall passed" if not fails else f"\n{len(fails)} failed")
sys.exit(1 if fails else 0)
