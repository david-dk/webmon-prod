#!/usr/bin/env python3
"""Zip webmon's debug records for one site so they can be sent on.

    python3 debug_bundle.py 2027            newest 5 records for sites whose URL contains "2027"
    python3 debug_bundle.py 2027 --last 10

Prints the path of the zip it wrote (in your home folder). See webmon/debuglog.py.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("WEBMON_AUTOSTART", "0")

from webmon.debuglog import bundle  # noqa: E402  (after sys.path)

args = sys.argv[1:]
last = 5
if "--last" in args:
    i = args.index("--last")
    last = int(args[i + 1])
    del args[i:i + 2]
if not args:
    print(__doc__)
    sys.exit(0)
path, msg = bundle(args[0], last)
print(path if path else msg)
if path:
    print(msg)
sys.exit(0 if path else 1)
