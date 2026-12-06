"""Smoke test / behaviour snapshot for webmon (2.5.0).

Runs a fixed scenario (two checks of a fake leak site, alerts, status board,
digest, deadlines, the dashboard's routes) with the network, systemd and
threads mocked, and writes a normalised JSON record of every outgoing request
and return value. Nothing leaves the machine; config and state go to a temp
folder.

    python3 tests/smoke_test.py . pkg /tmp/after.json

Exit code 1 if any step raised. To check a refactor changed nothing, run it
before and after and diff the two JSON files (2.5.0's split was checked this
way against the single-file 2.4.1: identical).
"""
import importlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import types

repo, mode, out_path = sys.argv[1], sys.argv[2], sys.argv[3]
tmp = tempfile.mkdtemp(prefix="wmh-")
os.environ.update(
    WEBMON_CONFIG=f"{tmp}/cfg.json", WEBMON_STATE=f"{tmp}/state.json",
    WEBMON_SNAPSHOTS=f"{tmp}/snaps", WEBMON_AUTOSTART="0", WEBMON_ENV="prod",
)
sys.path.insert(0, repo)

# ── mocks ───────────────────────────────────────────────
import requests

CALLS = []
PAGES = {"n": 0}
HTML_V1 = """<html><body><div class="list">
<div class="card"><h3>Acme Logistics Pty Ltd</h3><p>acmelogistics.com.au</p><p>1.2 TB</p><p>Australia</p></div>
<div class="card"><h3>Beta Health Group</h3><p>betahealth.com</p><p>640 GB</p><p>Deadline: 2030-01-10 12:00 UTC</p></div>
<div class="card"><h3>Gamma Foods Inc</h3><p>gammafoods.com</p><p>Published</p></div>
<div class="card"><h3>Delta Mining Ltd</h3><p>deltamining.com.au</p><p>3 TB</p></div>
<div class="card"><h3>Epsilon Bank</h3><p>epsilonbank.co.nz</p><p>800 GB</p></div>
<div class="card"><h3>Zeta Retail</h3><p>zetaretail.com</p><p>120 GB</p></div>
<div class="card"><h3>Eta Legal LLP</h3><p>etalegal.co.uk</p><p>50 GB</p></div>
<div class="card"><h3>Theta Pty Ltd</h3><p>theta.com.au</p><p>1 TB</p></div>
<div class="card"><h3>Iota Council</h3><p>iota.gov.au</p><p>2 TB</p></div>
</div></body></html>"""
HTML_V2 = HTML_V1.replace(
    '<div class="list">',
    '<div class="list">\n<div class="card"><h3>Kappa Partnered Health</h3><p>kappahealth.com.au</p>'
    '<p>900 GB</p><p>Deadline: 2030-02-01 08:00 UTC</p><p>Australia</p></div>'
    '\n<div class="card"><h3>Lambda Engineering</h3><p>lambdaeng.co.nz</p><p>Data published</p></div>'
).replace('<div class="card"><h3>Zeta Retail</h3><p>zetaretail.com</p><p>120 GB</p></div>', "")


class Resp:
    def __init__(self, status=200, body=None, text=None):
        self.status_code = status
        self._body = body if body is not None else {"id": "111", "channel_id": "222", "ok": True}
        self.text = text if text is not None else json.dumps(self._body)
        self.content = self.text.encode()
        self.headers = {}

    def json(self):
        return self._body

    def raise_for_status(self):
        pass


def _record(method, url, kw):
    rec = {"m": method.upper(), "u": url}
    for k in ("json", "data", "params"):
        if kw.get(k) is not None:
            rec[k] = kw[k]
    if kw.get("files"):
        fl = {}
        for name, v in kw["files"].items():
            if isinstance(v, tuple):
                fname, data = v[0], v[1]
                if hasattr(data, "read"):
                    data = data.read()
                if isinstance(data, (bytes, bytearray)):
                    data = f"<{len(data)} bytes>"
                fl[name] = [fname, data]
        rec["files"] = fl
    CALLS.append(rec)


def fake_request(method, url, **kw):
    _record(method, url, kw)
    if "api.telegram.org" in url:
        return Resp(body={"ok": True, "result": {}})
    if url.endswith(".onion/") or ".onion" in url:
        PAGES["n"] += 1
        return Resp(text=HTML_V1 if PAGES["n"] == 1 else HTML_V2, body={})
    return Resp()


requests.request = fake_request
requests.get = lambda url, **kw: fake_request("GET", url, **kw)
requests.post = lambda url, **kw: fake_request("POST", url, **kw)


class FakeCP:
    stdout = "active\n"
    returncode = 0


subprocess.run = lambda *a, **k: FakeCP()

# ── load the build ──────────────────────────────────────
if mode == "mono":
    M = importlib.import_module("webmon_gui")
    MODS = [M]
else:
    importlib.import_module("webmon_gui")
    import pkgutil
    import webmon
    MODS = [importlib.import_module(f"webmon.{m.name}") for m in pkgutil.iter_modules(webmon.__path__)]


def owner(name):
    hits = [m for m in MODS if name in m.__dict__ and not isinstance(m.__dict__[name], types.ModuleType)
            and getattr(m.__dict__[name], "__module__", m.__name__) in (m.__name__, None)]
    if not hits:
        hits = [m for m in MODS if name in m.__dict__]
    return hits[0]


def G(name):
    return getattr(owner(name), name)


def patch(name, value):
    old = G(name)
    for m in MODS:   # the split build binds names in every module that uses them
        if m.__dict__.get(name) is old:
            setattr(m, name, value)


# run background work inline so the order of calls is deterministic
patch("_in_background", lambda fn, *a, **k: G("_safe")(fn, *a, **k))

OUT = {}


def norm(x):
    s = json.dumps(x, sort_keys=True, default=str)
    s = re.sub(r"\d{4}-\d{2}-\d{2}[T ]\d{2}[:-]\d{2}[:-]\d{2}(\.\d+)?(\+00:00|Z)?", "<TS>", s)
    s = re.sub(r"<t:\d+", "<t:N", s)
    s = re.sub(r"\b1[6-9]\d{8}(\.\d+)?\b", "1000000000", s)
    s = re.sub(r"(Sun|Mon|Tue|Wed|Thu|Fri|Sat) \d\d (Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) \d{4}", "<DATE>", s)
    s = re.sub(tmp, "<TMP>", s)
    return json.loads(s)


def step(label, fn, *a, **k):
    CALLS.clear()
    try:
        r = fn(*a, **k)
        err = None
    except Exception as e:  # record, don't stop
        r, err = None, f"{type(e).__name__}: {e}"
    OUT[label] = norm({"ret": r, "err": err, "calls": list(CALLS)})


HOOK = "https://discord.com/api/webhooks/123456789012345678/abcDEF_token"
SITE = "http://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.onion/"
cfg = G("load_config")()
cfg.update({
    "urls": [SITE, "http://bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb.onion/blog"],
    "nicknames": {SITE: "Akira"},
    "paused_urls": ["http://bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb.onion/blog"],
    "use_browser": False, "keywords": ["partnered health"], "keyword_alerts_enabled": True,
    "telegram_enabled": True, "telegram_bot_token": "1:x", "telegram_chat_id": "5", "keyword_chat_id": "6",
    "discord_enabled": True, "discord_webhook_url": HOOK, "discord_keyword_webhook_url": HOOK + "k",
    "discord_ops_webhook_url": HOOK + "o", "discord_status_webhook_url": HOOK + "s",
    "discord_digest_webhook_url": HOOK + "d", "discord_screenshots": False,
})
G("save_config")(cfg)
cfg = G("load_config")()
state = {}

step("eff_cfg", lambda: G("effective_cfg")(cfg, SITE).get("render_wait_until"))
step("blocks_v1", G("segment_blocks"), HTML_V1, G("effective_cfg")(cfg, SITE))
step("records_v2", G("extract_records"), HTML_V2, G("effective_cfg")(cfg, SITE))
step("parse_deadline", G("parse_deadline"), "Deadline: 2030-01-10 12:00 UTC")
step("clean_label", G("clean_label"), "Acme · Time remaining: 0d 17h 51m 55s")
step("facts", G("record_facts"), ["Kappa Partnered Health", "kappahealth.com.au", "900 GB", "Australia"], SITE)
step("check1", G("_check_one"), SITE, cfg, state)
step("check2", G("_check_one"), SITE, cfg, state)
step("state_after", lambda: {k: {kk: vv for kk, vv in v.items() if kk != "hash"} for k, v in state.items()})
G("save_state")(state)
step("status_embed", G("build_status_embed"), cfg, state)
step("digest_embed", G("build_digest_embed"), cfg, state)
step("digest_send", G("dc_send_digest"), cfg, state)
step("status_board", G("dc_update_status_board"), cfg, state)
for t in ("main", "keyword", "ops", "status", "digest"):
    step(f"dc_test_{t}", G("dc_test"), cfg, t)
step("dc_sample", G("dc_sample"), cfg)
step("tg_fmt", G("format_diff_for_telegram"), "Akira", SITE, state[SITE]["last_diff"])
step("dl_add", lambda: G("add_deadline")(SITE, "Beta Health Group · Deadline: 2030-01-10 12:00 UTC")[0])
step("dl_board", G("build_deadline_board"))
step("dl_check", G("check_deadlines"), cfg)
step("seen_by", G("_seen_by_webmon"), state, cfg, {"victim": "Kappa Partnered Health", "website": "kappahealth.com.au"})
step("rl_line", G("rl_victim_line"), {"victim": "X Corp", "group": "qilin", "discovered": "2026-12-01 10:00:00", "country": "AU"})
step("ops", G("dc_ops"), cfg, "t", "d", 0x00FF88)
step("seizure", G("notify_seizure"), cfg, SITE, ["seized"], ["This site has been seized"])

app = G("app")
c = app.test_client()


def http(method, path, body=None):
    r = getattr(c, method)(path, json=body) if body is not None else getattr(c, method)(path)
    data = r.get_data(as_text=True)
    try:
        data = json.loads(data)
        if isinstance(data, dict) and "lines" in data:
            data["lines"] = len(data["lines"])
    except Exception:
        data = {"len": len(data), "head": data[:200], "tail": data[-200:]}
    return {"status": r.status_code, "data": data}


for m, p, b in [
    ("get", "/", None), ("get", "/api/version", None), ("get", "/api/config", None),
    ("get", f"/api/site?url={SITE}", None), ("get", "/api/deadlines", None),
    ("post", "/api/config", {"interval_seconds": 600}), ("post", "/api/discord/test", {"target": "ops"}),
    ("post", "/api/nickname", {"url": SITE, "nickname": "Akira2"}),
    ("post", "/api/pause", {"url": SITE}), ("post", "/api/pause", {"url": SITE}),
    ("post", "/api/discord/statusboard", {}), ("post", "/api/discord/digest", {}),
    ("post", "/api/discord/reset", {}), ("get", "/api/tor/status", None),
    ("get", "/api/discord/bot", None), ("post", "/api/urls", {"url": "http://cccc.onion/x", "nickname": "C"}),
    ("delete", "/api/urls", {"index": 2}), ("get", "/api/log", None),
]:
    step(f"http_{m}_{p}", http, m, p, b)

with open(out_path, "w") as f:
    json.dump(OUT, f, indent=1, sort_keys=True)
errs = [k for k, v in OUT.items() if v.get("err")]
print(f"{len(OUT)} steps, errors in: {errs}")
sys.exit(1 if errs else 0)
