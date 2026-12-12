"""2.6.3 phone notifications: push_text() and phone_ready(). No network.

    python3 tests/feature_test_push.py
"""
import os
import sys
import tempfile

tmp = tempfile.mkdtemp(prefix="wmp-")
os.environ.update(WEBMON_CONFIG=f"{tmp}/cfg.json", WEBMON_STATE=f"{tmp}/state.json",
                  WEBMON_SNAPSHOTS=f"{tmp}/snaps", WEBMON_AUTOSTART="0", WEBMON_ENV="prod")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import webmon_gui  # noqa: E402,F401  (loads every module in order)
from webmon.discord_out import DC_SILENT, phone_ready, push_text  # noqa: E402

fails = []


def check(name, got, want):
    ok = got == want
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"\n   got:  {got!r}\n   want: {want!r}"))
    if not ok:
        fails.append(name)


check("ping moves to the end, markdown goes",
      push_text("<@&123456> 🚨 Keyword match **acme** on **INC Ransom**"),
      "🚨 Keyword match acme on INC Ransom <@&123456>")
check("@here moves to the end", push_text("@here 🚔 Possible seizure of **LockBit**"),
      "🚔 Possible seizure of LockBit @here")
check("escaped characters show plainly", push_text(r"🆕 **Foo\_Bar \*Ltd\***: 1 new"), "🆕 Foo_Bar *Ltd*: 1 new")
check("timestamps and code ticks go", push_text("Checked <t:1700000000:R> on `Akira`"), "Checked on Akira")

cfg = {"discord_clean_push": True}
check("group copy notifies (2.6.5)", phone_ready(cfg, "group", {"content": "a"}).get("flags"), None)
check("ops is silent", phone_ready(cfg, "ops", {"embeds": [{"title": "x"}]}).get("flags"), DC_SILENT)
check("site alert notifies", phone_ready(cfg, "site", {"content": "a"}).get("flags"), None)
check("loud embed-only post gets a text line",
      phone_ready(cfg, "keyword", {"embeds": [{"title": "✅ **Discord** test"}]}).get("content"), "✅ Discord test")
check("silent embed-only post gets no text line", "content" in phone_ready(cfg, "ops", {"embeds": [{"title": "x"}]}),
      False)
check("sender name per kind", phone_ready(cfg, "keyword", {"content": "a"}).get("username"), "Keyword hit")
check("explicit sender name wins", phone_ready(cfg, "keyword", {"content": "a", "username": "Possible seizure"})
      .get("username"), "Possible seizure")
check("empty silent list: nothing silent",
      phone_ready({**cfg, "discord_silent_kinds": []}, "ops", {"content": "a"}).get("flags"), None)
check("typed names off", "username" in phone_ready({**cfg, "discord_typed_names": False}, "site", {"content": "a"}),
      False)
check("all off: payload untouched",
      phone_ready({"discord_clean_push": False}, "ops", {"content": "**a**"}), {"content": "**a**"})

print("\nall passed" if not fails else f"\n{len(fails)} failed")
sys.exit(1 if fails else 0)
