"""2.7.5: company names, page furniture and the phone headline. No network.

Cases come from real alerts (The Cabal, 2027 Dataleaks, INC, Genesis and a
countdown site), rebuilt with made-up companies.

    python3 tests/feature_test_names.py
"""
import os
import sys
import tempfile

tmp = tempfile.mkdtemp(prefix="wmn-")
os.environ.update(WEBMON_CONFIG=f"{tmp}/cfg.json", WEBMON_STATE=f"{tmp}/state.json",
                  WEBMON_SNAPSHOTS=f"{tmp}/snaps", WEBMON_AUTOSTART="0", WEBMON_ENV="prod")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import webmon_gui  # noqa: E402,F401
from webmon.engine import _is_noise_block, compute_change  # noqa: E402
from webmon.records import _DESCRIPTOR_RE, change_headline, record_facts  # noqa: E402

fails = []


def check(name, got, want):
    ok = got == want
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"\n   got:  {got!r}\n   want: {want!r}"))
    if not ok:
        fails.append(name)


def name_of(lines):
    return record_facts(lines)["name"]


check("entry number is not the name",
      name_of(["Nº 0008", "Acme Freight — Sample Pack (10 datasets)", "Pending", "7.7 MB", "19·XII·2026"]),
      "Acme Freight")
check("name from the domain inside a write-up",
      name_of(["tailoredwidgets.com", "Tailored Widgets’s exposed archive contains 10,012 files."]),
      "Tailored Widgets")
check("company suffix kept", name_of(["farrow.co.uk", "Farrow & Co has 4,610 files exposing family disputes."]),
      "Farrow & Co")
check("foreign write-up falls back to the domain",
      name_of(["klinik-beispiel.de", "Wir, die MitarbeiterInnen der fusionierten Krankenhäuser, möchten uns äußern."]),
      "klinik-beispiel.de")
check("'Stolen:' line is a label", name_of(["examplemgt.com", "Stolen: 840Gb 215,468 Files", "DATA Analysis"]),
      "examplemgt.com")
check("www. dropped", name_of(["www.example-institute.be", "About the institute"]), "example-institute.be")
check("plain names untouched", name_of(["Northwind Traders", "A full service CPA firm."]), "Northwind Traders")

check("page total is not an entry", _is_noise_block("6 entries held · 1147.7 GB under seal"), True)
check("other totals", _is_noise_block("42 victims listed"), True)
check("countdown block", _is_noise_block("unlocks in 1d 00:04:48"), True)
check("ticker banner", _is_noise_block("recently unlocked Alpha / Beta / Gamma"), True)
check("a real name is not noise", _is_noise_block("12 Tribes Holdings"), False)
check("old snapshot's total and countdown don't show as removed",
      compute_change(["5 entries held · 1 GB under seal", "unlocks in 23:57:54", "Alpha"],
                     ["6 entries held · 2 GB under seal", "unlocks in 23:01:02", "Alpha", "Beta"]),
      {"added": ["Beta"], "removed": [], "truncated": False, "added_all": ["Beta"], "removed_all": []})

check("description is not a victim", bool(_DESCRIPTOR_RE.match("Provider of insurance and financial services")), True)
check("'A trade association.' too", bool(_DESCRIPTOR_RE.match("A trade association.")), True)
check("'A10 Networks' is a name", bool(_DESCRIPTOR_RE.match("A10 Networks")), False)

it = lambda t, n: {"type": t, "name": n}  # noqa: E731
check("headline: one type", change_headline(None, [it("removed", "Acme Logistics")]), "🗑️ Removed · Acme Logistics")
check("headline: mixed, +more",
      change_headline(None, [it("new", "A"), it("new", "B"), it("removed", "C"), it("removed", "D")]),
      "🆕 2 new, 2 removed · A, B, C +1 more")
check("headline: with site", change_headline("The Cabal", [it("new", "Acme")]), "🆕 **The Cabal** · New · Acme")

print("\nall passed" if not fails else f"\n{len(fails)} failed")
sys.exit(1 if fails else 0)
