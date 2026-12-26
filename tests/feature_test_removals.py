"""2.6.4: removal alerts. No network.

A whole entry removed, and a line removed from under an entry that stays
(e.g. its 2027 deadline), each with "Alert on removals" on and off.

    python3 tests/feature_test_removals.py
"""
import os
import subprocess
import sys

here = os.path.dirname(os.path.abspath(__file__))
repo = os.path.dirname(here)
fails = []


def run(scenario, removals_on):
    env = {**os.environ, "REM": "1" if removals_on else "0"}
    out = subprocess.run([sys.executable, "-I", os.path.join(here, "_removal_scenario.py"), repo, scenario],
                         capture_output=True, text=True, env=env, timeout=300).stdout
    tg = next((ln for ln in out.splitlines() if ln.startswith("TG")), "")
    dc = [ln for ln in out.splitlines() if ln.startswith("DC")]
    return tg, dc


def check(name, ok):
    print(("PASS " if ok else "FAIL ") + name)
    if not ok:
        fails.append(name)


tg, dc = run("whole", True)
check("whole entry: Telegram names it", "<b>Zeta Retail</b> <i>removed</i>" in tg)
check("whole entry: Discord sent", any("Zeta Retail" in d for d in dc))
tg, dc = run("whole", False)
check("whole entry, removals off: Discord held back", not dc)
check("whole entry, removals off: Telegram still sent", "Zeta Retail" in tg)
for on in (True, False):
    tg, dc = run("line", on)
    sw = "on" if on else "off"
    check(f"line under a company ({sw}): Telegram names the company",
          "<b>Beta Health Group</b> <i>updated</i>" in tg and "Deadline: 2027-01-10" in tg)
    check(f"line under a company ({sw}): Discord sent", any("Beta Health Group" in d for d in dc))

print("\nall passed" if not fails else f"\n{len(fails)} failed")
sys.exit(1 if fails else 0)
