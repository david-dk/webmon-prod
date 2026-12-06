"""2.6.0 feature test: head start (#head-start) and the morning brief.

Mocks ransomware.live and Discord, builds a small history, then checks:
  - the first ransomware.live poll only fills the claims log (no backlog races)
  - a claim webmon saw 2h earlier scores a ⚡ win of ~2h
  - a claim webmon never saw waits, then becomes a ❌ miss after 48h
  - claims from groups you don't monitor aren't raced
  - a victim already on the page at baseline isn't raced
  - the brief's sections hold what they should and fit Discord's limits
  - ✅ Reviewed / Mark all reviewed change the untriaged count
  - the brief sends once a day inside its hour window

    python3 tests/feature_test_brief_race.py

Exit code 1 on any failed check. Nothing leaves the machine.
"""
import json
import os
import sys
import tempfile
import time
from datetime import datetime, timezone

tmp = tempfile.mkdtemp(prefix="wm26-")
os.environ.update(WEBMON_CONFIG=f"{tmp}/cfg.json", WEBMON_STATE=f"{tmp}/state.json",
                  WEBMON_SNAPSHOTS=f"{tmp}/snaps", WEBMON_AUTOSTART="0")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import requests  # noqa: E402

NOW = int(time.time())
RECENT = []          # what /victims/recent returns
SEARCH = {}          # domain -> /victims/search results
POSTS = []


def iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")


class Resp:
    def __init__(self, body, status=200):
        self.status_code, self._b = status, body
        self.text = json.dumps(body)
        self.content = self.text.encode()

    def json(self):
        return self._b


def fake(method, url, **kw):
    if "ransomware.live" in url:
        if "/victims/recent" in url:
            return Resp(RECENT)
        if "/victims/search" in url:
            return Resp(SEARCH.get((kw.get("params") or {}).get("q"), []))
        return Resp([])
    POSTS.append({"m": method, "u": url, "json": kw.get("json"), "params": kw.get("params")})
    return Resp({"id": str(len(POSTS)), "channel_id": "999"})


requests.request = fake
requests.get = lambda u, **k: fake("GET", u, **k)
requests.post = lambda u, **k: fake("POST", u, **k)

from webmon import core, brief, race, rlive, discord_out  # noqa: E402

FAILS = []


def check(label, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + label + (f"  ({detail})" if detail and not cond else ""))
    if not cond:
        FAILS.append(label)


AKIRA = "http://akiraaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.onion/"
HOOK = "https://discord.com/api/webhooks/123456789012345678/abcDEF_token"
cfg = core.load_config()
cfg.update({
    "urls": [AKIRA], "nicknames": {AKIRA: "Akira"},
    "discord_enabled": True, "discord_webhook_url": HOOK, "discord_digest_webhook_url": HOOK + "d",
    "rlive_enabled": True, "rlive_api_key": "k", "rlive_keyword_watch": False,
    "rlive_race_feed": True, "morning_brief_enabled": True,
})
core.save_config(cfg)
cfg = core.load_config()


def at(epoch):
    return datetime.fromtimestamp(epoch).isoformat(timespec="seconds")


# Akira's page: baseline victim already there, then two changes.
os.makedirs(f"{tmp}/snaps", exist_ok=True)
with open(os.path.join(f"{tmp}/snaps", core.url_to_filename(AKIRA) + ".txt"), "w") as f:
    f.write("Old Baseline Holdings\noldbaseline.com\nKappa Partnered Health\nkappahealth.com.au\n")
state = {AKIRA: {"hash": "x", "status": "changed", "history": [
    {"ts": at(NOW - 3 * 3600), "added": ["Kappa Partnered Health", "kappahealth.com.au", "900 GB",
                                         "Deadline: " + iso(NOW + 6 * 3600)[:16] + " UTC", "Australia"],
     "removed": [], "truncated": False},
    {"ts": at(NOW - 10 * 86400), "added": ["Sigma Freight", "sigmafreight.com"], "removed": [], "truncated": False},
]}}
core.save_state(state)


def claim(i, name, group, web, cc, disc):
    return {"id": i, "victim": name, "group": group, "website": web, "country": cc,
            "discovered": iso(disc), "permalink": f"https://www.ransomware.live/id/{i}", "activity": "Healthcare"}


# 1. first poll: backlog only
RECENT[:] = [claim("c0", "Backlog Pty Ltd", "akira", "backlog.com.au", "AU", NOW - 5 * 3600)]
rlive.rl_watch_keywords(cfg, force=True)
log, started = race.claims_log()
check("first poll fills the claims log", "c0" in log and started)
check("first poll races nothing", not race.race_results())

# 2. second poll: a win, a pending, an unmonitored group, a baseline victim
RECENT[:] = [
    claim("c1", "Kappa Partnered Health", "akira", "kappahealth.com.au", "AU", NOW - 1 * 3600),
    claim("c2", "Omega Water Board", "akira", "omegawater.co.nz", "NZ", NOW - 1800),
    claim("c3", "Qilin Victim Co", "qilin", "qv.com.au", "AU", NOW - 1200),
    claim("c4", "Old Baseline Holdings", "akira", "oldbaseline.com", "US", NOW - 600),
    claim("c5", "Sigma Freight", "akira", "sigmafreight.com", "US", NOW - 900),
] + RECENT
SEARCH["omegawater.co.nz"] = [{"victim": "Omega Water Board", "group": "lockbit5", "website": "omegawater.co.nz",
                               "discovered": iso(NOW - 40 * 86400)}]
POSTS.clear()
rlive.rl_watch_keywords(cfg, force=True)
res = {r["id"]: r for r in race.race_results()}
check("webmon 2h earlier = win", res.get("c1", {}).get("r") == "win", res.get("c1"))
lead = res.get("c1", {}).get("lead") or 0
check("win lead is about 2h", 2 * 3600 - 120 <= lead <= 2 * 3600 + 120, lead)
check("unseen claim waits (pending)", "c2" in (rlive._rl_load()["race"]["pending"]))
check("unmonitored group not raced", "c3" not in res and "c3" not in rlive._rl_load()["race"]["pending"])
check("baseline victim not raced", "c4" not in res and "c4" not in rlive._rl_load()["race"]["pending"])
check("webmon saw it 10 days earlier = re-listing, not raced", "c5" not in res)
posted = [p for p in POSTS if p["m"] == "POST" and (p["json"] or {}).get("embeds")]
check("results posted to Discord", any("⚡" in json.dumps(p["json"], ensure_ascii=False) for p in posted))
check("scoreboard posted", any("Head start: webmon vs ransomware.live" in json.dumps(p["json"], ensure_ascii=False)
                               for p in POSTS if p["json"]))

# 3. 48h later, still unseen -> miss
st = rlive._rl_load()
st["race"]["pending"]["c2"]["d"] = NOW - 49 * 3600
rlive._rl_save(st)
race.race_after_poll(cfg, [])
res = {r["id"]: r for r in race.race_results()}
check("unseen after 48h = miss", res.get("c2", {}).get("r") == "miss", res.get("c2"))
board = race.build_race_board()
check("board counts", "⚡ 1" in board["description"] and "❌ 1" in board["description"], board["description"][:200])

# 4. the brief
cfg = core.load_config()
b = brief.build_brief(cfg, core.load_state())
emb = b["embeds"]
text = json.dumps(emb, ensure_ascii=False)
total = sum(discord_out._embed_len(e) for e in emb)
check("7 embeds (header + 6 sections)", len(emb) == 7, len(emb))
check("fits in one Discord message", total <= 6000, total)
check("AU/NZ: Kappa (webmon + ransomware.live)", "Kappa Partnered Health" in emb[1]["description"])
check("AU/NZ: Omega (ransomware.live only)", "Omega Water Board" in emb[1]["description"])
check("AU/NZ: webmon first marker", "webmon first" in emb[1]["description"])
check("AU/NZ: US victims left out", "Old Baseline" not in emb[1]["description"])
check("deadline in next 24h listed", "Kappa" in emb[2]["description"], emb[2]["description"])
check("untriaged counts Kappa", b["counts"]["untriaged"] >= 1)
check("cross-group: Omega also lockbit5", "lockbit5" in emb[5]["description"], emb[5]["description"])
check("relisting: Sigma Freight", "Sigma Freight" in emb[5]["description"], emb[5]["description"])
check("coverage line", "Your sites cover" in emb[6]["description"] and "qilin" in emb[6]["description"].lower(),
      emb[6]["description"])
check("head-start line in coverage", "Head start" in emb[6]["description"])
check("thread name has the counts", "⏰ 1" in b["thread_name"], b["thread_name"])

# 5. triage
n_before = len(brief.untriaged(cfg, core.load_state()))
brief.mark_reviewed(core.url_to_filename(AKIRA)[:12], NOW - 2 * 3600)
n_after = len(brief.untriaged(cfg, core.load_state()))
check("✅ Reviewed covers older entries", n_after < n_before or n_before == 0, (n_before, n_after))
brief.mark_all_reviewed(cfg)
check("Mark all reviewed empties the list", not brief.untriaged(cfg, core.load_state()))

# 6. schedule: once a day inside the window
tz = brief.brief_tz(cfg)
hour_now = datetime.now(tz).hour
core.save_config({**cfg, "morning_brief_hour": hour_now})
cfg = core.load_config()
core._in_background = lambda fn, *a, **k: fn(*a, **k)
brief._in_background = core._in_background
POSTS.clear()
first = brief.maybe_send_brief(cfg)
second = brief.maybe_send_brief(cfg)
check("sends inside the window", first is True)
check("only once a day", second is False)
check("posted (digest fallback without the bot)", any("Morning brief" in json.dumps(p["json"] or {}, ensure_ascii=False)
                                                       for p in POSTS))
core.save_config({**cfg, "morning_brief_hour": (hour_now + 6) % 24})
rt = discord_out._dc_load_rt()
rt.pop("last_brief_date", None)
discord_out._dc_save_rt(rt)
check("doesn't send outside the window", brief.maybe_send_brief(core.load_config()) is False)

print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
