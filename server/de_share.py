"""Germany inside the own Europe picture (server-v2.18, 28.11.2026).

The app's Europe view (api-eun, the default since 12.11.; since app v1.67 the only one - the area follows the map)
showed Germany from its own composite: the DWD layer laid on OPERA and the Europe nowcast. At the same ~300 DWD
10-min gauges, as a user sees it at the same moment (7 days to 28.11.), the Germany instance's served forecast was
clearly better: wet CSI +30/+60/+90/+120 .48/.43/.41/.40 vs .42/.38/.36/.37, the Europe picture ~x1.3 too wet and its
radar data ~4 min older (median 10.7 vs 6.6 min at issue).

So the Germany instance (api) writes its measured pictures (last 75 min, gauge-corrected) and its served own forecast
on api-eun's grid (OPERA LAEA, 2 km) into the shared verify_log volume after every own run (Export), and api-eun lays
them over its own picture and forecast with a soft border (Merge): full weight inside Germany and up to BORDER_KM
beyond it, fading to the Europe picture over FADE_KM, never where the DWD radars do not reach - the same rule the
Germany edition has used to put DWD over OPERA since 2.11. (mosaic.GermanyDwd._set_area, there 50 + 30 km).
Everything api-eun serves and measures (tiles, points, gauges, alerts) then reads the merged grids.
"""
import os
import threading
import time

import cv2
import numpy as np
from pyproj import Transformer

LAEA = "+proj=laea +lat_0=55.0 +lon_0=10.0 +x_0=1950000.0 +y_0=-2100000.0 +units=m +ellps=WGS84"  # = EuropeOpera.LAEA
CELL = 2000.0          # api-eun's grid (EU_KM = 2)
BORDER_KM = 20.0       # full weight up to 20 km beyond the German border
FADE_KM = 40.0         # then fading to the Europe picture over 40 km
OBS_MIN = 75           # measured pictures kept for the Europe timeline (it starts 60 min before its run)
MAX_AGE_MIN = 20       # an export older than this (Germany instance stopped) is not used
NAME = os.path.join("share", "de_own_eu2km.npz")


def path(log_dir):
    return os.path.join(log_dir, NAME)


class Export:
    """In the Germany instance: after every own run, its pictures + served forecast on api-eun's grid."""

    def __init__(self, de, log_dir, log):
        self.de, self.file, self.log = de, path(log_dir), log
        self.maps = None  # (r0, c0, mapx, mapy, weight) once the DWD coverage is known
        self.ver = None   # the coverage version (mosaic.GermanyDwd.cover_ver) the maps were made for

    def _prepare(self):
        de = self.de
        if de.covered is None:
            return None
        w_de = np.clip(1.0 - (de.border_km - BORDER_KM) / FADE_KM, 0.0, 1.0)
        w_de = np.where(de.border_km <= 0.5, w_de, np.minimum(w_de, de.covered)).astype(np.float32)
        # the Europe grid's pixels over the Germany grid's box, then cropped to where the weight is > 0
        to_m = Transformer.from_crs(LAEA, "EPSG:3857", always_xy=True)
        from_m = Transformer.from_crs("EPSG:3857", LAEA, always_xy=True)
        x0, y0, x1, y1 = de.BBOX
        ex, ey = from_m.transform(np.array([x0, x1, x0, x1]), np.array([y0, y0, y1, y1]))
        c0, c1 = int(max(0, np.floor(min(ex) / CELL) - 1)), int(np.ceil(max(ex) / CELL) + 1)
        r0, r1 = int(max(0, np.floor(-max(ey) / CELL) - 1)), int(np.ceil(-min(ey) / CELL) + 1)
        cc, rr = np.meshgrid(np.arange(c0, c1), np.arange(r0, r1))
        mx, my = to_m.transform((cc + 0.5) * CELL, -(rr + 0.5) * CELL)
        col, row = (np.asarray(v, np.float32) for v in de.to_pixels(mx, my))
        w = cv2.remap(w_de, col, row, cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT, borderValue=0)
        rows, cols = np.nonzero(w > 0)
        if not len(rows):
            return None
        a, b, c, d = rows.min(), rows.max() + 1, cols.min(), cols.max() + 1
        return r0 + a, c0 + c, col[a:b, c:d].copy(), row[a:b, c:d].copy(), w[a:b, c:d].copy()

    def write(self, ref):
        ver = getattr(self.de, "cover_ver", 0)
        if self.maps is None or ver != self.ver:  # server-v2.28: again when the DWD radar range grew
            self.maps, self.ver = self._prepare(), ver
            if self.maps is None:
                return
        r0, c0, col, row, w = self.maps
        de = self.de
        with de.lock:
            if de.own_ref != ref or de.ref != ref:
                return
            obs, fo = dict(de.obs), dict(de.fc_own)
        times = [t for t in sorted(obs) if t >= ref - OBS_MIN * 60_000] + sorted(t for t in fo if t > ref)
        out = np.zeros((len(times), *w.shape), np.float16)
        for i, t in enumerate(times):
            g = obs[t] if t in obs else fo[t]
            # 1 km -> 2 km: the mean of 2 x 2 cells, then sampled (no aliasing of single 1 km cells)
            g = cv2.blur(np.maximum(np.asarray(g, np.float32), 0.0), (2, 2))
            out[i] = cv2.remap(g, col, row, cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT, borderValue=0)
        os.makedirs(os.path.dirname(self.file), exist_ok=True)
        tmp = self.file + ".tmp.npz"
        np.savez(tmp, ref=np.int64(ref), times=np.array(times, np.int64), r0=np.int64(r0), c0=np.int64(c0),
                 cell=np.float64(CELL), w=w.astype(np.float16), grids=out)
        os.replace(tmp, self.file)


class Merge:
    """In api-eun: lay the Germany instance's grids over the own picture and forecast (see the module doc)."""

    def __init__(self, log_dir, log, cell):
        self.file, self.log, self.cell = path(log_dir), log, cell
        self.mtime, self.data = None, None
        # measured step -> (its own sub-grid before the first merge, the merged array, the sub-grid's box): exact fade
        # band. The box is kept since server-v2.28: an export with another box (the Germany instance restarted with
        # another radar range; 30.11. and 01.12.2026: 469 vs 486 rows) failed with "operands could not be broadcast"
        # for the next hour and the measured steps showed the Europe composite over Germany meanwhile.
        self.orig = {}
        self.state = None    # last logged state ("on" / why not)
        self.lock = threading.Lock()

    def _load(self):
        try:
            m = os.path.getmtime(self.file)
        except OSError:
            return None
        if m != self.mtime:
            z = np.load(self.file)
            if float(z["cell"]) != self.cell:
                return None
            self.data = {"ref": int(z["ref"]), "times": {int(t): i for i, t in enumerate(z["times"])},
                         "r0": int(z["r0"]), "c0": int(z["c0"]), "w": z["w"].astype(np.float32), "grids": z["grids"]}
            self.mtime = m
        return self.data

    def _note(self, state):
        if state != self.state:
            self.state = state
            self.log(f"[{time.strftime('%H:%M:%S')}] Germany from the Germany instance: {state}")

    @staticmethod
    def _mix(sub, d, w):
        """sub: the own picture's values (NODATA < 0 outside coverage), d: Germany's, w: weight."""
        return np.where(sub >= 0, w * d + (1 - w) * sub, np.where(w > 0, d, sub))

    def apply(self, region, fc, last_t):
        """fc: the run's forecast steps (list, last_t + 5 min, + 10 min ...), changed in place; region.obs: the
        measured steps, replaced by merged copies (under region.lock). Never raises."""
        try:
            with self.lock:
                s = self._load()
                if s is None:
                    return self._note("no export")
                if s["ref"] < last_t - MAX_AGE_MIN * 60_000:
                    return self._note(f"export too old ({(last_t - s['ref']) // 60_000} min)")
                r0, c0, w, grids, times = s["r0"], s["c0"], s["w"], s["grids"], s["times"]
                h, wd = w.shape
                sl = (slice(r0, r0 + h), slice(c0, c0 + wd))
                n = 0
                for k, g in enumerate(fc):
                    i = times.get(last_t + (k + 1) * 300_000)
                    if i is not None:
                        g[sl] = self._mix(np.asarray(g[sl], np.float32), grids[i].astype(np.float32), w)
                        n += 1
                with region.lock:
                    for t in [t for t in self.orig if t not in region.obs]:
                        del self.orig[t]
                    for t in list(region.obs):
                        i = times.get(t)
                        if i is None:
                            continue
                        cur = region.obs[t]
                        box = (r0, c0, h, wd)
                        if t not in self.orig or self.orig[t][1] is not cur:  # new step, or loaded again (OPERA late)
                            self.orig[t] = (np.array(cur[sl], np.float32), None, box)
                        elif self.orig[t][2] != box:  # another export box: put the own values back, take them anew
                            o_sub, _, (a0, b0, ah, aw) = self.orig[t]
                            base = cur.copy()
                            base[a0:a0 + ah, b0:b0 + aw] = o_sub.astype(base.dtype)
                            cur = base
                            self.orig[t] = (np.array(cur[sl], np.float32), None, box)
                        g = cur.copy()
                        g[sl] = self._mix(self.orig[t][0], grids[i].astype(np.float32), w)
                        region.obs[t] = g
                        self.orig[t] = (self.orig[t][0], g, box)
                self._note("on" if n else "no matching steps")
        except Exception as e:
            self._note(f"failed: {e}")
