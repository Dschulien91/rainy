"""What a user would notice, measured by the server itself - so that it does not take a user to find it.

Until 10.11. only forecast skill was measured (fcverify.py, sunny_de.SunVerify). Everything the user reported in the
days before was outside those numbers: a break between the last measured image and the first forecast step, a jump of
the sunny map at sunset (70 % -> 96 % cloudy in 30 min), an area flipping sunny - overcast - sunny, and - unnoticed by
anyone for 5 h - the Europe instance being killed every 10 min (out of memory) and a model shadow failing every minute.
Three records, all in verify_log, summed up by score_jumps.py and daily_report.py:

  timeline_<day>.jsonl  one row per run and product: how much the map changes from each step of the timeline to the
                        next (measured frames, the step at "now", every forecast step). A step that changes far more
                        than its neighbours is a jump a user sees when moving the timeline.
                          rain: "area" = wet cells (>= 0.1 mm/h, ~3 km), "chg" = share of the wet area that differs;
                                since server-v2.54 also "big" = cells of the largest connected area >= HEAVY mm/h and
                                "max" = the highest rate on the map (10.12.2026: fake heavy cores in the second hour and
                                OPERA's 95 dBZ echo, 15 000 mm/h, were on the map for days and in no number)
                          sun:  "area" = sunny share of the map (displayed value >= 0.5), "chg" = mean |change| of the
                                displayed value (0 = overcast .. 1 = clear)
  starts_<day>.jsonl    one row per server start (edition, version): a crash loop shows as dozens of starts
  health_<day>.jsonl    every 5 min: age of the newest rain and sunny image, memory, and the error messages logged
                        since the last row (counted by text with the numbers removed)
"""
import json
import os
import re
import threading
import time
from collections import Counter
from datetime import datetime, timezone

import numpy as np

LOG_DIR = os.environ.get("VERIFY_LOG_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "verify_log"))
EDITION, TAG = "", ""   # set by start()
HEALTH_EVERY_S = 300
ERROR_WORDS = re.compile(r"fail|error|refused|traceback|exception|timed out|not saved", re.I)
_lock = threading.Lock()
_errors = Counter()


def _append(name, row, ts_ms=None, log_dir=None):
    day = datetime.fromtimestamp((ts_ms or time.time() * 1000) / 1000, timezone.utc).strftime("%Y%m%d")
    d = log_dir or LOG_DIR
    with _lock:
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, f"{name}_{day}.jsonl"), "a") as f:
            f.write(json.dumps(row) + "\n")


def note(msg):
    """Called with every log line: error messages are counted for the health rows."""
    if ERROR_WORDS.search(msg):
        text = re.sub(r"^\[[\d:]+\]\s*", "", msg.strip().splitlines()[0])
        with _lock:
            _errors[re.sub(r"\d+(\.\d+)?", "N", text)[:140]] += 1


BLOCK = 12  # sun: cells per side of the blocks for the regional change ("blk", server-v2.42)


HEAVY = 2.5  # rain: mm/h of the "big" areas (server-v2.54)
SPIKE = 0.3  # sun: a frame whose block changes this much from both neighbours ("spk")


def _block_max(d, ok, b=BLOCK):
    """The largest mean of d over b x b blocks with at least half their cells ok, and its block (row, col)."""
    h, w = (d.shape[0] // b) * b, (d.shape[1] // b) * b
    if not h or not w:
        return 0.0, None
    s = np.where(ok, d, 0.0)[:h, :w].reshape(h // b, b, w // b, b).sum(axis=(1, 3))
    n = ok[:h, :w].reshape(h // b, b, w // b, b).sum(axis=(1, 3))
    m = np.where(n >= b * b / 2, s / np.maximum(n, 1), 0.0)
    r, c = np.unravel_index(int(np.argmax(m)), m.shape)
    return float(m[r, c]), (int(r), int(c))


def _largest(wet):
    """Cells of the largest connected area."""
    if not wet.any():
        return 0
    import cv2
    _, _, stats, _ = cv2.connectedComponentsWithStats(wet.astype(np.uint8), connectivity=8)
    return int(stats[1:, cv2.CC_STAT_AREA].max())


def _block_mean(d, ok, at, b=BLOCK):
    sl = (slice(at[0] * b, (at[0] + 1) * b), slice(at[1] * b, (at[1] + 1) * b))
    o = ok[sl]
    return float(d[sl][o].mean()) if o.any() else 0.0


def timeline(kind, product, ref, offsets, frames, mask, n_obs, log_dir=None, latlon=None):
    """One timeline row (see the module text). frames: the run's maps in timeline order (rain: mm/h; sun: displayed
    value 0..1, NaN = unknown), offsets: their time in minutes relative to ref, n_obs: how many of them are measured.
    latlon (sun, server-v2.42): the cells' (lat, lon); then also "blk" / "blk_at", per step the largest mean change in
    one block of BLOCK x BLOCK cells and where, and "spk": [step, change in, change out, change from the frame before
    to the one after] in that block where in and out are both >= SPIKE - a flicker when the last is small. The
    whole-map mean "chg" hides a cloud the size of Austria that comes and goes in one frame (user 04.12.2026, 21:57
    local). Returns the row."""
    area, chg, prev = [], [None], None
    blk, blk_at, spk, before, pend = [None], [None], [], None, None
    big, top = [], []
    for g in frames:
        if kind == "rain":
            cur = (g >= 0.1) & mask
            a = int(cur.sum())
            if prev is not None:
                chg.append(round(float((cur ^ prev[0]).sum()) / max(a, prev[1], 1), 4))
            prev = (cur, a)
            area.append(a)
            v = np.where(mask & np.isfinite(g), g, 0)
            big.append(_largest(v >= HEAVY))
            top.append(round(float(v.max()), 1))
        else:
            ok = mask & np.isfinite(g)
            n = int(ok.sum())
            area.append(round(float((g[ok] >= 0.5).mean()), 4) if n else None)
            if prev is not None:
                both = ok & prev[1]
                chg.append(round(float(np.abs(g[both] - prev[0][both]).mean()), 4) if both.any() else None)
                if latlon is not None:
                    if pend is not None:  # the block of the last step: its change out, and over both steps
                        j, v0, at0 = pend
                        out = _block_mean(np.abs(np.nan_to_num(g - prev[0])), both, at0)
                        if out >= SPIKE:
                            skip = _block_mean(np.abs(np.nan_to_num(g - before[0])), ok & before[1], at0)
                            spk.append([j, round(v0, 3), round(out, 3), round(skip, 3)])
                    v, at = _block_max(np.abs(np.nan_to_num(g - prev[0])), both)
                    blk.append(round(v, 3))
                    c = (at[0] * BLOCK + BLOCK // 2, at[1] * BLOCK + BLOCK // 2) if at else None
                    blk_at.append([round(float(latlon[0][c]), 1), round(float(latlon[1][c]), 1)] if c else None)
                    pend = (len(blk) - 1, v, at) if at and v >= SPIKE else None
            before, prev = prev, (g, ok)
    row = {"kind": kind, "product": product, "ref": int(ref), "v": TAG, "t": [int(o) for o in offsets],
           "n_obs": int(n_obs), "area": area, "chg": chg}
    if kind == "rain":
        row.update(big=big, max=top)
    if latlon is not None:
        row.update(blk=blk, blk_at=blk_at, spk=spk)
    _append("timeline", row, ref, log_dir)
    return row


def start(edition, version, status):
    """status(): {"rss": MB, "rain_age": minutes since the newest radar image, "sun_age": ... satellite image}."""
    global EDITION, TAG
    EDITION, TAG = edition, version
    _append("starts", {"ts": int(time.time() * 1000), "edition": edition, "v": version})

    def loop():
        while True:
            time.sleep(HEALTH_EVERY_S)
            try:
                with _lock:
                    errors = dict(_errors)
                    _errors.clear()
                _append("health", {"ts": int(time.time() * 1000), "edition": edition, "v": version, **status(),
                                   "errors": errors})
            except Exception:
                pass
    threading.Thread(target=loop, daemon=True).start()
