"""2.16: one post on INC's new blog, and its file list. No network. The markup
is the real page's (class names), the company and files are made up.

    python3 tests/feature_test_incpost.py
"""
import json
import os
import subprocess
import sys
import tempfile

tmp = tempfile.mkdtemp(prefix="wmi-")
os.environ.update(WEBMON_CONFIG=f"{tmp}/cfg.json", WEBMON_STATE=f"{tmp}/state.json", WEBMON_SNAPSHOTS=f"{tmp}/snaps",
                  WEBMON_DEBUG_DIR=f"{tmp}/dbg", WEBMON_AUTOSTART="0", WEBMON_ENV="prod")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import requests  # noqa: E402

POST, LIST = "http://incx.onion/post/?id=1", "http://incx.onion/"
PAGES, CALLS, DOWN = {}, [], [False]


class R:
    def __init__(s, text="", body=None):
        s.status_code = 500 if DOWN[0] and not text else 200
        s._b = body or {"id": "1", "channel_id": "2", "ok": True}; s.text = text or json.dumps(s._b); s.content = s.text.encode(); s.headers = {}

    def json(s): return s._b
    def raise_for_status(s): pass


def fake(m, u, **kw):
    if u in PAGES:
        return R(PAGES[u])
    CALLS.append((m, u, kw.get("json") or kw.get("data") or {}))
    return R(body={"ok": False, "description": "x"} if DOWN[0] else None)


requests.request = fake
requests.get = lambda u, **k: fake("GET", u, **k)
requests.post = lambda u, **k: fake("POST", u, **k)


class CP:
    stdout = "active\n"; returncode = 0


subprocess.run = lambda *a, **k: CP()
import webmon_gui  # noqa: E402,F401
from webmon import clients, core, engine, incpost  # noqa: E402

_save = engine.save_snapshot
engine.save_snapshot = lambda url, html, cfg, do_screenshot=True, **k: _save(url, html, cfg, do_screenshot=False)
engine.time.sleep = lambda s: None
fails = []


def check(name, ok, info=""):
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"   {str(info)[:900]}"))
    if not ok:
        fails.append(name)


NAV = ("<nav class='SiteHeader__Nav-sc-1 a'><span class='SiteHeader__NavMark-sc-1 b' aria-label=\"Incorporated\"></span>"
       "<a class='SiteHeader__NavLink-sc-1'>News</a></nav>").replace("aria-label=\"Incorporated\"", 'aria-label="Incorporated"')
LOADING = "<div class='BucketBrowser__State-sc-9 x'><span>Loading files…</span><span class='BucketBrowser__Hint-sc-9 y'>Connection problems — retrying…</span></div>"
EMPTY = "<div class='BucketBrowser__State-sc-9 x'><span>This folder is empty</span></div>"


def row(n, s="", tag="div"):
    return f"<{tag} class='BucketBrowser__Row-sc-9'><span><svg></svg>{n}</span><span>{s}</span><span>Dec 20, 2026</span><button>Download</button></{tag}>"


def post(files, views="8,073", text="First line of the write-up.<br>Second line.", photos=3, box=True):
    b = ("<div class='BucketBrowser__Box-sc-9 j'><div class='BucketBrowser__Bar-sc-9 d'><nav class='BucketBrowser__Crumbs-sc-9'><button>Root</button></nav></div>"
         "<div class='BucketBrowser__Cols-sc-9 l'><span>Name</span><span>Size</span><span>Last modified</span><span></span></div>" + files + "</div>") if box else ""
    return (f"<html><body><div>{NAV}<div class='layout__Page-sc-1'><div class='layout__Wrap-sc-1'>"
            f"<header class='ArticleReport__Head-sc-1 l'><div class='ArticleReport__ClientRow-sc-1'><h1>acme.example.com</h1></div>"
            f"<div class='ArticleReport__Meta-sc-1 f'>{views} views<span></span>Dec 3, 2026</div></header>"
            f"<div class='ArticleReport__Profile-sc-1'><div class='ArticleReport__ProfileField-sc-1'><span class='ArticleReport__ProfileLabel-sc-1'>Revenue</span><span>$3M</span></div></div>"
            f"<div class='ArticleReport__Desc-sc-1'><div class='MarkdownBody-styles__Body-sc-1'><p>{text}</p></div></div>"
            + "<div class='PhotoGallery__Track-sc-1'>" + "<div class='PhotoGallery__Slide-sc-1'></div>" * photos + "</div>" + b + "</div></div></div></body></html>")


def lst(names):
    return f"<html><body>{NAV}" + "".join(f"<a class='PostCard__Card-sc-4'><div class='PostCard__Title-sc-4'>{n}</div><div class='PostCard__Excerpt-sc-4'>About {n}</div><span class='lc-views'>5</span></a>" for n in names) + "</body></html>"


# ── The file list ──
fl = lambda x, **k: incpost.file_list(incpost._soup(post(x, **k)))
check("still loading, or an error, is unknown", fl(LOADING)[0] == "unknown" and "Connection problems" in fl(LOADING)[2])
check("an empty list", fl(EMPTY)[0] == "empty" and fl("")[0] == "empty" and fl("<p>No files yet</p>")[0] == "empty" and fl("<div>0 objects</div>")[0] == "empty")
check("wording it doesn't know isn't called empty", fl("<div class='BucketBrowser__State-sc-9'>Tuesday</div>")[0] == "unknown")
check("no list on the page", fl("", box=False)[0] == "none")
want = ["finance", "data.7z (12.4 GB)"]
check("rows", fl(row("finance") + row("data.7z", "12.4 GB"))[:2] == ("files", want), fl(row("finance") + row("data.7z", "12.4 GB")))
check("rows in a wrapper", fl("<div class='BucketBrowser__List-sc-9'>" + row("finance") + row("data.7z", "12.4 GB") + "</div>")[1] == want)
check("a table", fl("<table><tbody>" + "<tr><td>finance</td><td>-</td></tr><tr><td>data.7z</td><td>12.4 GB</td></tr>" + "</tbody></table>")[1] == want,
      fl("<table><tbody><tr><td>finance</td><td>-</td></tr><tr><td>data.7z</td><td>12.4 GB</td></tr></tbody></table>"))
check("a single row, alone or wrapped", fl(row("data.7z", "12.4 GB"))[1] == want[1:] and fl("<div>" + row("data.7z", "12.4 GB") + "</div>")[1] == want[1:], fl(row("data.7z", "12.4 GB")))
check("a file whose name has 'empty' or 'error' in it", fl(row("error_log.txt", "3 KB") + row("empty.zip", "1 KB"))[1] == ["error_log.txt (3 KB)", "empty.zip (1 KB)"])
check("rows still there while more load", fl(row("data.7z", "12.4 GB") + LOADING)[0] == "files")

# ── Which pages it applies to ──
check("a post is a post, the list is still the list", engine.detect_profile(post(EMPTY)) == "inc_post" and engine.detect_profile(lst("abcdef")) == "inc_news")
c0 = core.load_config()
listed = engine.with_profile(engine.effective_cfg(c0, LIST), lst("abcdef"))
check("the list's settings didn't change", listed["render_min_blocks"] == 5 and not listed.get("post_page") and engine.format_signature(listed) == "ebe3e9eb3898", engine.format_signature(listed))
check("header first, post after", engine.with_profile(listed, post(EMPTY)).get("post_page") and not engine.with_profile(listed, post(EMPTY)).get("block_selectors"))

# ── Checks ──
cfg = core.load_config()
cfg.update({"urls": [POST, LIST], "nicknames": {POST: "INC post", LIST: "INC"}, "use_browser": False, "telegram_enabled": True,
            "telegram_bot_token": "1:x", "telegram_chat_id": "5", "keyword_chat_id": "9", "discord_enabled": True,
            "discord_webhook_url": "https://discord.com/api/webhooks/1/main", "discord_keyword_webhook_url": "https://discord.com/api/webhooks/2/loud",
            "discord_screenshots": False})
core.save_config(cfg); cfg = core.load_config(); state = {}


def go(files, url=POST, **k):
    CALLS.clear()
    PAGES[POST] = post(files, **k) if isinstance(files, str) else PAGES[POST]
    return engine._check_one(url, cfg, state)


tele = lambda chat=None: [c[2].get("text", "") for c in CALLS if "sendMessage" in c[1] and (chat is None or str(c[2].get("chat_id")) == chat)]
loud = lambda: [c for c in CALLS if "/webhooks/2/" in c[1] and "Files published" in str(c[2])]
check("the post counts as up", go(LOADING) == "baseline" and state[POST]["checks"][-1]["up"], state.get(POST))
check("list not read yet: nothing claimed", state[POST]["files"].get("state") is None and state[POST]["files"]["fails"] == 1 and not tele())
check("view counter: no change", go(LOADING, views="9,999") == "ok")
go(LOADING)
check("told after 3 unread checks", len([t for t in tele() if "can't be read" in t and "never read" in t]) == 1, tele())
go(LOADING); check("...once", not tele())
check("then empty: up, no change alert", go(EMPTY) == "ok" and state[POST]["files"]["state"] == "empty" and any("can be read again" in t for t in tele()), tele())
go(EMPTY); check("still empty: quiet", not tele() and not loud())
check("files appear", go(row("finance") + row("data.7z", "12.4 GB")) == "changed" and len(loud()) == 1 and any("Files published: acme.example.com (2 listed)" in t and "data.7z (12.4 GB)" in t for t in tele("9")), (tele(), CALLS[:2]))
check("...and the history has them", state[POST]["last_diff"]["added"] == ["File: finance", "File: data.7z (12.4 GB)"], state[POST]["last_diff"])
rec = [d for _, ds, _ in os.walk(f"{tmp}/dbg") for d in ds]
check("the page is kept for a debug bundle", any(d.endswith("-files") for d in rec), rec)
check("list doesn't load next time: files aren't 'removed'", go(LOADING) == "ok" and not tele() and state[POST]["files"]["state"] == "files", (state[POST]["last_diff"], tele()))
check("section gone: same", go("", box=False) == "ok" and not tele(), tele())
check("one more file: a change, not a second loud alert", go(row("finance") + row("data.7z", "12.4 GB") + row("hr.zip", "2 GB")) == "changed" and not loud() and state[POST]["last_diff"]["added"] == ["File: hr.zip (2 GB)"], state[POST]["last_diff"])
check("many files go: reported, not taken for a bad load", go(EMPTY) == "changed" and len(state[POST]["last_diff"]["removed"]) == 3)
check("and published again: loud again", go(row("data.7z", "12.4 GB")) == "changed" and len(loud()) == 1)
check("an edit to the write-up", go(row("data.7z", "12.4 GB"), text="First line of the write-up.<br>Changed line.") == "changed" and "Changed line." in state[POST]["last_diff"]["added"])
check("more photos", go(row("data.7z", "12.4 GB"), text="First line of the write-up.<br>Changed line.", photos=5) == "changed" and state[POST]["last_diff"]["added"] == ["Photos: 5"])

state.pop(POST); engine.forget = None
for f in os.listdir(core.SNAPSHOT_DIR):
    os.path.isfile(p := os.path.join(core.SNAPSHOT_DIR, f)) and os.remove(p)
check("files already there on the first check: still told", go(row("data.7z", "12.4 GB")) == "baseline" and len(loud()) == 1)
state[POST]["files"] = {"state": "empty"}; DOWN[0] = True
go(row("data.7z", "12.4 GB")); a = state[POST]["files"]["state"]; DOWN[0] = False
go(row("data.7z", "12.4 GB"))
check("alert that didn't get through is sent on the next check", a == "empty" and len(loud()) == 1 and state[POST]["files"]["state"] == "files", (a, state[POST]["files"]))
PAGES[POST] = f"<html><body>{NAV}</body></html>"
check("only the header loads: down, last copy kept", go(None) == "error" and state[POST]["files"]["state"] == "files")

# ── Client Watch and the list page ──
clients.set_client("acme.example", "*")
go(EMPTY); r = next(x for x in clients.table(state=state) if x["name"] == "acme.example")
check("client on a post: posted", r["status"] == "posted", r)
go(row("data.7z", "12.4 GB")); r = next(x for x in clients.table(state=state) if x["name"] == "acme.example")
check("client on a post with files: data published", r["status"] == "published", r)
PAGES[LIST] = lst(["Alpha", "Bravo", "Charlie", "Delta", "Echo"]); engine._check_one(LIST, cfg, state)
PAGES[LIST] = lst(["Foxtrot", "Alpha", "Bravo", "Charlie", "Delta", "Echo"])
check("the list page works as before", engine._check_one(LIST, cfg, state) == "changed" and state[LIST]["last_items"][0]["name"] == "Foxtrot" and "files" not in state[LIST])

print(f"\n{'ALL PASS' if not fails else str(len(fails)) + ' FAILED: ' + '; '.join(fails)}")
sys.exit(1 if fails else 0)
