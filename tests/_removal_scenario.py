"""Helper for feature_test_removals.py: one fake site, two checks, prints what was sent."""
import json, os, sys, tempfile, importlib
repo = sys.argv[1]; scenario = sys.argv[2]
tmp = tempfile.mkdtemp(prefix="wmr-")
os.environ.update(WEBMON_CONFIG=f"{tmp}/cfg.json", WEBMON_STATE=f"{tmp}/state.json",
                  WEBMON_SNAPSHOTS=f"{tmp}/snaps", WEBMON_AUTOSTART="0", WEBMON_ENV="prod")
sys.path.insert(0, repo)
import requests, subprocess
CARDS = [("Acme Logistics Pty Ltd","acmelogistics.com.au","1.2 TB","Australia"),
         ("Beta Health Group","betahealth.com","640 GB","Deadline: 2027-01-10 12:00 UTC"),
         ("Gamma Foods Inc","gammafoods.com","Published"),
         ("Delta Mining Ltd","deltamining.com.au","3 TB"),
         ("Epsilon Bank","epsilonbank.co.nz","800 GB"),
         ("Zeta Retail","zetaretail.com","120 GB"),
         ("Eta Legal LLP","etalegal.co.uk","50 GB")]
def page(cards):
    return "<html><body><div class='list'>" + "".join(
        "<div class='card'><h3>%s</h3>%s</div>" % (c[0], "".join("<p>%s</p>" % x for x in c[1:])) for c in cards) + "</div></body></html>"
V1 = page(CARDS)
if scenario == "whole":
    V2 = page([c for c in CARDS if c[0] != "Zeta Retail"])
else:
    V2 = page([c if c[0] != "Beta Health Group" else c[:3] for c in CARDS])
CALLS=[]; N={"n":0}
class R:
    def __init__(s, text=None, body=None):
        s.status_code=200; s._b=body if body is not None else {"id":"1","channel_id":"2"}; s.text=text or json.dumps(s._b); s.content=s.text.encode(); s.headers={}
    def json(s): return s._b
    def raise_for_status(s): pass
def fake(m, u, **kw):
    if ".onion" in u:
        N["n"]+=1; return R(text=V1 if N["n"]==1 else V2, body={})
    pj = kw.get("json") or kw.get("data")
    if kw.get("files") and "payload_json" in kw["files"]: pj = json.loads(kw["files"]["payload_json"][1])
    CALLS.append((m, u, pj)); return R(body={"ok":True,"result":{}} if "telegram" in u else None)
requests.request=fake; requests.get=lambda u,**k: fake("GET",u,**k); requests.post=lambda u,**k: fake("POST",u,**k)
class CP: stdout="active\n"; returncode=0
subprocess.run=lambda *a,**k: CP()
importlib.import_module("webmon_gui")
from webmon import core, engine
logs=[]
orig=core.add_log
def cap(level,msg,*a,**k): logs.append(f"{level} {msg}")
for mod in list(sys.modules.values()):
    if getattr(mod,"__name__","").startswith("webmon") and hasattr(mod,"add_log"): mod.add_log=cap
SITE="http://"+"a"*56+".onion/"
cfg=core.load_config()
cfg.update({"urls":[SITE],"nicknames":{SITE:"Qilin"},"use_browser":False,"telegram_enabled":True,
 "telegram_bot_token":"1:x","telegram_chat_id":"5","discord_enabled":True,
 "discord_webhook_url":"https://discord.com/api/webhooks/1/x","discord_screenshots":False, "discord_alert_removals": os.environ.get("REM","1")=="1"})
core.save_config(cfg); cfg=core.load_config(); state={}
engine._check_one(SITE,cfg,state); engine._check_one(SITE,cfg,state)
print("diff:", state[SITE].get("last_diff")); print("items:", [(i["type"], i["name"]) for i in state[SITE].get("last_items") or []])
for l in logs:
    if any(w in l for w in ("Discord","Telegram","CHANGE","removed","ERROR","WARN")): print("LOG", l[:200])
for m,u,p in CALLS:
    if "telegram" in u and "🔗" in (p or {}).get("text",""): print("TG", (p or {}).get("text","")[:400].replace("\n"," | "))
    elif "discord" in u: print("DC", (p or {}).get("content"), "|", [e.get("title") for e in (p or {}).get("embeds",[])])
