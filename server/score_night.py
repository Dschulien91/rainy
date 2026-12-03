"""The sunny night map at sunrise and sunset (server/sunny_de.py SunVerify._night, rows from server-v2.32 on).

Sunrise: the map shown at the last slot with the sun below SUN_ELEV, against the sun share once the sun has reached
NIGHT_TRUTH_ELEV (at most 2 h later). Sunset: the map shown at the first night slot, against the last sun share with the
sun at NIGHT_TRUTH_ELEV or higher. "Sunny" means a share >= 0.5. "correct" is the share of pixels where the night map
got "sunny or not" right. "shown/real" is the sunny area the night map showed / the real one (below 1: too cloudy at
night, as in the Po valley on 03.12.2026, see sunny_de.CLM_GATE).

  python score_night.py [--hours 24 | --all | --day 20261203] [--dir verify_log] [--prefix eu]
"""
import glob
import json
import os
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone

args = sys.argv[1:]
opt = lambda name, default: args[args.index(name) + 1] if name in args else default
hours = float(opt("--hours", 24))
log_dir = opt("--dir", os.environ.get("VERIFY_LOG_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "verify_log")))
prefix = opt("--prefix", "")
since, until, span = (time.time() - hours * 3600) * 1000 if "--all" not in args else 0, float("inf"), f"last {hours:.0f} h" if "--all" not in args else "all rows"
if "--day" in args:  # one UTC day
    since = datetime.strptime(opt("--day", ""), "%Y%m%d").replace(tzinfo=timezone.utc).timestamp() * 1000
    until, span = since + 86400_000, opt("--day", "") + " UTC"

sums = defaultdict(lambda: [0, 0, 0, 0, 0])  # (kind, area) -> n, correct, real sunny, shown sunny, slots
versions = set()
for fp in glob.glob(os.path.join(log_dir, f"{prefix}sunnight_*.jsonl")):
    for line in open(fp):
        try:
            r = json.loads(line)
        except ValueError:  # a line cut off by a kill
            continue
        if not since <= r["valid"] < until:
            continue
        versions.add(r.get("v", "?"))
        for area, vals in [("all", [r["n"], r["ok"], r["obs"], r["fcn"]])] + list((r.get("by") or {}).items()):
            s = sums[(r["kind"], area)]
            for i, v in enumerate(vals):
                s[i] += v
            s[4] += 1
if not sums:
    print(f"night map: no rows ({span})")
    sys.exit()
print(f"night map vs the sun right after sunrise / before sunset, {span}, {', '.join(sorted(versions))}")
print("  kind  area   correct  shown/real   pixels  slots")
for kind in ("rise", "set"):
    for area in ["all"] + sorted(a for k, a in sums if k == kind and a != "all"):
        if (kind, area) not in sums:
            continue
        n, ok, real, shown, slots = sums[(kind, area)]
        print(f"  {kind:4s}  {area:5s}  {ok / max(n, 1):7.3f}  {shown / max(real, 1):10.2f}  {n:7d}  {slots:5d}"
              + ("   (few pixels)" if n < 2000 else ""))
