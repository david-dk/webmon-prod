"""2.7 new-URL watch: linking sites to ransomware.live groups and alerting on
new URLs. The API and Discord are faked (no network).

    python3 tests/feature_test_urlwatch.py
"""
import os
import sys
import tempfile

tmp = tempfile.mkdtemp(prefix="wmu-")
os.environ.update(WEBMON_CONFIG=f"{tmp}/cfg.json", WEBMON_STATE=f"{tmp}/state.json",
                  WEBMON_SNAPSHOTS=f"{tmp}/snaps", WEBMON_AUTOSTART="0", WEBMON_ENV="prod")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import webmon_gui  # noqa: E402,F401
from webmon import rlive  # noqa: E402
from webmon.core import load_config, save_config, save_state  # noqa: E402

fails = []


def check(name, got, want):
    ok = got == want
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"\n   got:  {got!r}\n   want: {want!r}"))
    if not ok:
        fails.append(name)


OLD, NEW, MIRROR = "genesisold.onion", "genesisnew.onion", "akiramirror.onion"
# PRO shape: /groups has names only, /groups/<name> has the locations
API = {"/groups": [
    {"group": "genesis", "locations": [{"fqdn": OLD, "slug": f"http://{OLD}", "available": False}]},
    {"group": "akira", "altname": "Akira Ransomware",
     "locations": [{"fqdn": "akira1.onion", "slug": "http://akira1.onion/", "available": True}]},
]}
CALLS = []


def fake_get(cfg, path, params=None, ttl=600):
    CALLS.append(path)
    if path == "/groups":
        return [{"group": g["group"], "altname": g.get("altname"), "victims": 1} for g in API["/groups"]], None
    name = path.rsplit("/", 1)[-1]
    for g in API["/groups"]:
        if g["group"] == name:
            return g, None
    return [], None


sent = []
rlive.rl_get = fake_get
real_notify = rlive.rl_notify_new_url
rlive.rl_notify_new_url = lambda cfg, g, loc, down=False, added=False, site=None: sent.append((g, loc["host"], down, added))

cfg = load_config()
cfg.update(rlive_enabled=True, rlive_api_key="k", rlive_url_watch=True,
           urls=[f"http://{OLD}/blog", "http://akira1.onion/", "http://manual.onion/"])
cfg.setdefault("sites", {})["http://manual.onion/"] = {"rl_group": "akira"}
cfg["nicknames"] = {f"http://{OLD}/blog": "Genesis", "http://akira1.onion/": "Akira blog"}
save_config(cfg)
cfg = load_config()

check("group list has names only", rlive.rl_groups_index(cfg)[0][0], {"name": "akira", "alt": "Akira Ransomware"})
check("group URLs come from the group record", [x["host"] for x in rlive.rl_group_urls(cfg, "genesis")[0]], [OLD])
check("flat string locations work", rlive._rl_locations({"locations": ["http://x.onion/a"]})[0]["host"], "x.onion")
rlive.rl_resolve_auto_links(cfg)
n = len([c for c in CALLS if c != "/groups"])
rlive.rl_resolve_auto_links(cfg)
check("auto links are kept (no group lookups the second time)", len([c for c in CALLS if c != "/groups"]), n)
links = rlive.rl_site_links(cfg)
check("auto link by host", links[f"http://{OLD}/blog"], {"group": "genesis", "auto": True})
check("manual link wins", links["http://manual.onion/"], {"group": "akira", "auto": False})

check("first run is quiet", rlive.rl_url_watch(cfg, force=True), 0)

API["/groups"][0]["locations"].append({"fqdn": NEW, "slug": f"http://{NEW}", "available": True})
check("new genesis URL alerts", rlive.rl_url_watch(cfg, force=True), 1)
check("alert names the group and host", sent[-1][:2], ("genesis", NEW))
check("same URL doesn't alert twice", rlive.rl_url_watch(cfg, force=True), 0)

API["/groups"][1]["locations"].append({"fqdn": "akira1.onion", "slug": "http://akira1.onion/x"})
check("a URL you already monitor doesn't alert", rlive.rl_url_watch(cfg, force=True), 0)

# throttle: not forced, checked just now -> skipped
API["/groups"][1]["locations"].append({"fqdn": MIRROR, "slug": f"http://{MIRROR}", "available": True})
check("throttled between checks", rlive.rl_url_watch(cfg), 0)

# a fresh link to a group whose site is down: live URL alerts on the first run
os.remove(rlive.RLIVE_STATE_FILE)
save_state({f"http://{OLD}/blog": {"down_alerted": True}})
cfg["rlive_urlwatch_autoadd"] = True
save_config(cfg)
cfg = load_config()
cfg["urls"] = [f"http://{OLD}/blog"]
save_config(cfg)
cfg = load_config()
check("down site: live URL alerts on first run", rlive.rl_url_watch(cfg, force=True), 1)
check("…and is added to webmon", sent[-1][2:], (True, True))
cfg = load_config()
check("added site is linked to the group", (cfg["sites"].get(f"http://{NEW}") or {}).get("rl_group"), "genesis")
check("added site nickname", cfg["nicknames"].get(f"http://{NEW}"), "genesis (new URL)")

# 2.7.2: the alert goes to the group's channel, else the keyword channel
posts = []
rlive.dc_send_group_copy = lambda cfg, url, payload, files=None, components=None: (posts.append(("group", url)) or ({"id": 1}, None))
rlive.dc_send = lambda cfg, kind, payload, *a, **k: (posts.append((kind, None)) or ({"id": 2}, None))
rlive._dc_enabled = lambda cfg: True
loc = {"url": "http://n.onion", "host": "n.onion"}
real_notify(dict(cfg, discord_group_channels=True), "genesis", loc, site_url=f"http://{OLD}/blog")
check("alert goes to the group channel", posts[-1], ("group", f"http://{OLD}/blog"))
real_notify(dict(cfg, discord_group_channels=False), "genesis", loc, site_url=f"http://{OLD}/blog")
check("no group channels: keyword channel", posts[-1], ("keyword", None))

print(f"\n{'ALL PASS' if not fails else str(len(fails)) + ' FAILED'}")
sys.exit(1 if fails else 0)
