"""Jumps a user sees when moving the timeline, summed up from monitor.py's timeline rows (verify_log/timeline_*.jsonl).

Per product (rain: dwd = DWD's forecast, own = ours, eu = Europe; sun: de, eu) how much the map changes from one step
to the next - between measured images, at "now" (last measured image -> first forecast step) and inside the forecast -
and the single steps that stand out. Rain: share of the wet area that differs (only with enough rain, MIN_AREA cells);
sun: mean change of the displayed value (0 = overcast .. 1 = clear).
  break at "now":   the step at "now" changes clearly more than the steps between measured images
  jump:             a measured step far above the usual one (sunset method switch, a bad satellite or radar image)
  forecast step:    one lead whose step is always larger than the others (two methods handing over) AND larger
                    than the usual change between two measured images (12.11.: our own forecast was flagged every
                    day at +10 min with 0.30 against 0.31 measured -> measured - its first steps still carry the
                    radar's detail, the later ones are smoother; nothing a user sees as a step)

  python score_jumps.py [--hours 24 | --day 20261110] [--dir verify_log]
"""
import glob
import json
import os
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from statistics import median

args = sys.argv[1:]
opt = lambda name, default: args[args.index(name) + 1] if name in args else default
log_dir = opt("--dir", os.environ.get("VERIFY_LOG_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "verify_log")))
hours = float(opt("--hours", 24))
since, until = (time.time() - hours * 3600) * 1000, float("inf")
if "--day" in args:
    since = datetime.strptime(opt("--day", ""), "%Y%m%d").replace(tzinfo=timezone.utc).timestamp() * 1000
    until = since + 86400_000
MIN_AREA = 500                           # rain: wet cells needed for a step to count
FLOOR = {"rain": 0.35, "sun": 0.08}      # a step below this is never called a jump
SPIKE = 0.3                              # sun: block change in and out (sunny_de.SPIKE_BLK)
SPIKE_SKIP = 0.2                         # sun: ... and over both steps at most this x that (sunny_de.SPIKE_SKIP)
NAMES = {("rain", "dwd"): "Regen DWD-Vorhersage", ("rain", "own"): "Regen eigene Vorhersage", ("rain", "eu"): "Regen Europa",
         ("sun", "de"): "sunny Deutschland", ("sun", "eu"): "sunny Europa"}

runs = defaultdict(list)
for fp in glob.glob(os.path.join(log_dir, "timeline_*.jsonl")):
    for line in open(fp):
        r = json.loads(line)
        if since <= r["ref"] < until:
            runs[(r["kind"], r["product"])].append(r)
if not runs:
    print("(noch keine Zeitachsen-Daten)")
hm = lambda ms: datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%d.%m. %H:%MZ")
q = lambda v, p: sorted(v)[min(len(v) - 1, int(p * len(v)))]
for (kind, product), rs in sorted(runs.items()):
    ok = lambda r, i: (r["chg"][i] is not None and
                       (kind == "sun" or max(r["area"][i], r["area"][i - 1]) >= MIN_AREA))
    measured = {}                      # valid time of the later image -> (change, ref): the newest run counts
    now, ratio, fc = [], [], defaultdict(list)
    for r in sorted(rs, key=lambda r: r["ref"]):
        n = r["n_obs"]
        for i in range(1, len(r["chg"])):
            if not ok(r, i):
                continue
            if i < n:
                measured[r["ref"] + r["t"][i] * 60_000] = r["chg"][i]
            elif i == n:
                now.append((r["chg"][i], r["ref"]))
                a0, a1 = r["area"][i - 1], r["area"][i]
                if a0 is not None and a1 is not None:
                    ratio.append(a1 / max(a0, 1) if kind == "rain" else a1 - a0)
            else:
                fc[r["t"][i]].append(r["chg"][i])
    print(f"{NAMES.get((kind, product), kind + ' ' + product)}: {len(rs)} Läufe")
    if not measured or not now:
        print("  (zu wenig Regen bzw. Daten für eine Aussage)")
        continue
    m = median(measured.values())
    mn = median(c for c, _ in now)
    what = "Regenfläche x" if kind == "rain" else "sonniger Anteil "
    print(f"  gemessen -> gemessen:        median {m:.3f}, 90 % unter {q(list(measured.values()), 0.9):.3f}")
    print(f"  jetzt -> erster Vorhersageschritt: median {mn:.3f}, 90 % unter {q([c for c, _ in now], 0.9):.3f}"
          f"   ({what}{median(ratio):{'.2f' if kind == 'rain' else '+.3f'}})"
          + ("   <-- BRUCH bei 'jetzt'" if mn > 1.5 * m and mn > 0.5 * FLOOR[kind] else ""))
    med = {lead: median(v) for lead, v in fc.items() if len(v) >= 5}
    if med:
        allm = median(med.values())
        top = max(med, key=med.get)
        print(f"  Vorhersage Schritt zu Schritt: median {allm:.3f}, größter bei +{top} min ({med[top]:.3f})"
              + ("   <-- STUFE in der Vorhersage" if med[top] > 1.6 * allm and med[top] > 0.5 * FLOOR[kind]
                 and med[top] > 1.2 * m else ""))  # a step no larger than measured -> measured is no visible step
    limit = max(3 * m, FLOOR[kind])
    # A jump is ONE step far above its neighbours (a bad image). A whole stretch of high steps is weather: on 22.11.
    # 03-05Z small fast showers (wet area ~1000 cells) changed 0.6-0.75 per step for two hours and were flagged as 23
    # "jumps". Neighbours = the measured steps up to 10 min before and after.
    def isolated(t, c):
        nb = [measured[t + d] for d in (-600_000, -300_000, 300_000, 600_000) if t + d in measured]
        return kind != "rain" or not nb or c > 1.5 * median(nb)  # sun: the sunset switch is a stretch, keep it
    # rain, server-v2.54: heavy rain that only the forecast shows - its largest area >= 2.5 mm/h against the largest one
    # really on the map at that time, and values no rain reaches (a broken radar pixel)
    if kind == "rain" and any("big" in r for r in rs):
        real, fcbig, wild = {}, defaultdict(list), []
        for r in rs:
            for i, (b, v) in enumerate(zip(r.get("big") or [], r.get("max") or [])):
                valid = r["ref"] + r["t"][i] * 60_000
                if i < r["n_obs"]:
                    real[valid] = b
                elif r["t"][i] in (30, 60, 90, 120):
                    fcbig[r["t"][i]].append((valid, b))
                if v > 150:
                    wild.append((v, valid, i < r["n_obs"]))
        cells, fake = [], False
        for lead in sorted(fcbig):
            pairs = [(b, real[t]) for t, b in fcbig[lead] if t in real]
            if len(pairs) >= 5:
                f, o = sum(b for b, _ in pairs) / len(pairs), sum(o for _, o in pairs) / len(pairs)
                cells.append(f"+{lead}: {f:.0f}/{o:.0f}")
                fake |= o >= 20 and f > 2.0 * o
        if cells:
            print("  größte Starkregen-Fläche (>= 2.5 mm/h, Zellen), Vorhersage/echt: " + " | ".join(cells)
                  + ("   <-- !! ERFUNDENE STARKREGEN-KERNE" if fake else ""))
        if wild:
            v, t, obs = max(wild)
            print(f"  !! UNMÖGLICHE REGENWERTE (> 150 mm/h): {len(wild)} Bilder, größter {v:.0f} mm/h "
                  f"({'gemessen' if obs else 'Vorhersage'}, {hm(t)})")
    high = [(c, t) for t, c in measured.items() if c > limit]
    odd = sorted(((c, t) for c, t in high if isolated(t, c)), reverse=True)
    if odd:
        print(f"  SPRÜNGE zwischen gemessenen Bildern (> {limit:.2f}, deutlich über den Nachbarschritten): {len(odd)}, "
              "die größten: " + ", ".join(f"{hm(t)} {c:.2f}" for c, t in odd[:6]))
    if len(high) > len(odd):
        span = sorted(t for c, t in high if not isolated(t, c))
        print(f"  (Wetter, kein Sprung: {len(high) - len(odd)} Schritte > {limit:.2f} in Folge, {hm(span[0])}-{hm(span[-1])}"
              " - schnelle kleine Schauer)")
    # sun, server-v2.42: regional spikes - one block (~100 km Europe, ~50 km Germany) changes by SPIKE or more into a
    # frame and out of it, while the frames before and after differ there by at most SPIKE_SKIP of that (a cloud that
    # comes and goes; user 04.12.2026: "a huge cloud over Austria, briefly"). Moving cloud edges change in and out too,
    # but keep changing over both steps (sunny_de.SPIKE_SKIP).
    if kind == "sun" and any("blk" in r for r in rs):
        vals, spikes = [], {}
        for r in rs:
            vals += [v for v in (r.get("blk") or []) if v is not None]
            at = r.get("blk_at") or []
            for i, cin, cout, skip in r.get("spk") or []:
                if skip <= SPIKE_SKIP * min(cin, cout) and i < len(at) and at[i]:
                    t = r["ref"] + r["t"][i] * 60_000
                    spikes.setdefault((t, tuple(at[i])), []).append((r["ref"], min(cin, cout)))
        print(f"  regional (Blöcke): größte Änderung je Schritt median {median(vals):.3f}, 99 % unter "
              f"{q(vals, 0.99):.3f}; AUFBLITZEN (Wolke kommt und geht in einem Bild, >= {SPIKE}): {len(spikes)}"
              + ("" if not spikes else ", " + ", ".join(
                  f"{hm(t)} bei {a[0]} N {a[1]} E ({len(v)} Läufe, {max(c for _, c in v):.2f})"
                  for (t, a), v in sorted(spikes.items(), key=lambda kv: -max(c for _, c in kv[1]))[:5])))
