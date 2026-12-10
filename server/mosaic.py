"""One seamless, cacheable map for the whole app: map tiles (z/x/y, 256 px, Web Mercator) per time step.

Why tiles: every user gets the very same files for a time step, so a CDN (Cloudflare) serves almost all
requests and the server renders each tile only once per run - instead of one image per user and map view.
Every tile URL carries a key of the data runs it was made from, so a URL never changes its content
("immutable"): new data -> new key -> new URLs.

Rain mosaic (5 min steps, last hour + 2 h):
  Germany  - DWD radar composite with DWD's official 2 h nowcast (RV), fetched here once for all users;
             shown in full up to BORDER_KM beyond the border (and only where the DWD radars reach), then fading
             to 0 over FADE_KM, so there is no seam
  Europe   - EUMETNET OPERA + our nowcast (rainy_server Region "eu")
  USA      - NOAA + our nowcast (Region "us")
  elsewhere on the Meteosat disc - EUMETSAT H SAF satellite estimate (Region "sat"), drawn fainter
Clouds: the cloudiness field of clouds.py (Germany edition: the DWD satellite sunshine of sunny_de.py, as a cloud value),
coloured in the app (sharp edges at every zoom level).

Endpoints (added to rainy_server.Handler):
  GET /api/rain/frames               -> {"key", "frames": [{"ts", "fc"}]}
  GET /api/rain/point?lat=&lon=      -> {"key", "series": [{"ts", "fc", "mmh"}]}   (same data as the map)
  GET /tiles/rain/<key>/<ts>/<z>/<x>/<y>.png
  GET /tiles/cloud/<key>/<ts>/<z>/<x>/<y>.png   (grey = cloudiness, alpha = covered)
"""
import io
import json
import os
import re
import threading
import tarfile
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import cv2
import h5py
import numpy as np
from PIL import Image

import palette
import tileimg
from ptype import NAMES as ptype_names, dwd_grid_maps

WORLD = 20037508.342789244
STEP_MS = 5 * 60_000
PRERENDER_ZOOMS = range(4, 9)  # Germany at zoom 4-8: ~120 tiles per frame; zoom 9-10 (app maximum) on demand
COARSE_M = 750.0       # rain tiles: coarse sampling step in Web Mercator m (~2 samples per 1 km radar cell)
COARSE_MARGIN = 3      # coarse cells around the tile (blur and bicubic upsampling need the neighbours)
CACHE_TILES = 12000            # in-process tile cache (~1-3 KB each); holds all pre-rendered tiles of a run
TILE = 256


def _empty_png():
    buf = io.BytesIO()
    Image.new("RGBA", (TILE, TILE), (0, 0, 0, 0)).save(buf, "PNG")
    return buf.getvalue()


EMPTY_PNG = _empty_png()  # dry rain tile
FADE_KM = 30.0
# The DWD composite reaches 50-190 km beyond the border (Denmark ~55 km, Netherlands ~130 km, Prague ~190 km, measured
# 03.11.). BORDER_KM of it is shown like Germany (no hatching); 0 = Germany only.
BORDER_KM = float(os.environ.get("BORDER_KM", "50"))
COVER_ERODE_KM = 10.0  # stay clear of the ragged outer edge of the radar range
COVER_GROW_PX = 5000   # new data pixels (~1 km each) an RV file must add before the range is recomputed (one radar beyond
                       # the border adds tens of thousands; with 500 the ragged range edge alone grew it 3x in 10 min)
GERMANY_BOX = (5.87, 47.27, 15.04, 55.06)  # lon0, lat0, lon1, lat1
# Europe test instance (EDITION=eu): the OPERA area most people look at, pre-rendered at the overview zooms 3-6 (~100 tiles
# per time step); closer zooms are rendered on demand and cached like the rest
EUROPE_BOX = (-11.0, 35.5, 32.0, 62.0)
EU_PRERENDER_ZOOMS = range(3, 7)


SPECKLE_PX = 10        # isolated echoes below ~10 km2 on the 1 km DWD grid ...
SPECKLE_MMH = 3.0      # ... that are also strong: clutter spikes are 20-60 mm/h, small real drizzle spots are weak


def despeckle(mm5):
    """Remove isolated tiny echoes: wind farms, ground clutter and interference show up as a few 1 km pixels with
    20-60 mm/h in dry surroundings (29.10.: six such spots, no lightning, nothing at WetterOnline). The DWD nowcast
    extrapolates them as standing 'cells', so they are removed in every frame. Small weak spots (drizzle) stay:
    WetterOnline shows them too."""
    wet = (mm5 > 0.05 / 12 / GermanyDwd.GAIN_RV).astype(np.uint8)  # the lowest drawn rate: drizzle fields stay whole
    n, lab, stats, _ = cv2.connectedComponentsWithStats(wet, connectivity=8)
    peak = np.zeros(n, np.float32)
    np.maximum.at(peak, lab.ravel(), mm5.ravel())
    small = np.zeros(n, bool)
    small[1:] = (stats[1:, cv2.CC_STAT_AREA] < SPECKLE_PX) & (peak[1:] * 12 * GermanyDwd.GAIN_RV > SPECKLE_MMH)
    return np.where(small[lab], 0.0, mm5).astype(np.float32)


def merc(lon, lat):
    x = np.asarray(lon, np.float64) * WORLD / 180.0
    y = np.log(np.tan((90.0 + np.asarray(lat, np.float64)) * np.pi / 360.0)) * WORLD / np.pi
    return x, y


def tile_xy(z, x, y, size=TILE):
    """Web Mercator coordinates of the pixel centres of tile z/x/y."""
    span = 2 * WORLD / (1 << z)
    xs = -WORLD + x * span + (np.arange(size) + 0.5) / size * span
    ys = WORLD - y * span - (np.arange(size) + 0.5) / size * span
    return np.meshgrid(xs, ys)


class GermanyDwd:
    """DWD radar composite plus DWD's own nowcast (RV) on a fixed Web Mercator grid.

    Source: the DWD open data RV composite (opendata.dwd.de/weather/radar/composite/rv): one file per 5-min run with
    the analysis and 24 forecast steps to +120 min as real values (mm per 5 min, 1 km). The DWD WMS (colour images
    in 15 classes) is only the fallback: it stalled for hours on 29.10. while open data kept updating."""
    RV = "https://opendata.dwd.de/weather/radar/composite/rv/"
    # Open data RV analysis against ~300 DWD 10-min gauges (1.9 days, server/check_rain_gauges.py --source rv): 0.67 of
    # the measured rain like the WMS; x1.5 matches the gauge totals (1.01) with the best CSI (>= 1 mm/h: 0.42)
    GAIN_RV = 1.5
    name = "de"
    WMS = "https://maps.dwd.de/geoserver/dwd/wms"
    LAYER = "dwd:Niederschlagsradar"
    BBOX = (*merc(2.0, 46.0), *merc(19.0, 56.0))   # x0, y0, x1, y1
    CELL = 1500.0                                   # ~0.95 km on the ground at 51 N
    KM_PER_PX = 0.95
    # The WMS radar is not gauge-adjusted: against ~300 DWD 10-min gauges it shows 0.65-0.67 of the measured rain
    # (2.5 days and 22 h, server/check_rain_gauges.py); x1.5 matches the gauge totals and gives the best CSI.
    GAIN = 1.5
    # legend colour -> representative mm/h (same table as the app's DWD fallback)
    CLASSES = {"33ffff": 0.14, "1acc9a": 0.28, "019934": 0.63, "4db31b": 1.4, "99cc01": 2.4, "cce601": 3.9,
               "ffff01": 6.1, "ffc401": 8.7, "ff8901": 12, "ff4501": 21, "fe0000": 37, "e5004c": 58,
               "cc0098": 87, "6600cb": 120, "0000fe": 160}

    def __init__(self, fetch, log):
        self.fetch, self.log = fetch, log
        x0, y0, x1, y1 = self.BBOX
        self.nx, self.ny = int(round((x1 - x0) / self.CELL)), int(round((y1 - y0) / self.CELL))
        self.lock = threading.Lock()
        self.obs, self.fc, self.ref = {}, {}, None
        self.obs_raw = {}  # measured frames as DWD sent them (self.obs: with the gauge corrections of the newest run)
        # The last KEEP_RUNS runs: a tile URL names its run in the key and is cached as immutable, so it must show that
        # run, not whatever is current when it is first requested. Rendering the current data under an older key mixed
        # two runs (and DWD with our own forecast) in one timeline: areas jumped, vanished and came back (08.11.).
        self.snaps = OrderedDict()  # ref -> (obs, fc)
        self.own_snaps = {}         # ref -> our own forecast frames of that run
        self.fc_own, self.own_ref, self.fc_shadow = {}, None, {}  # our own nowcast (rainy_server.OwnNowcast) for the same runs
        self.rgb = np.array([[int(h[i:i + 2], 16) for i in (0, 2, 4)] for h in self.CLASSES], np.int32)
        self.val = np.array(list(self.CLASSES.values()), np.float32)
        self.rv_maps = None
        self.border_km = self._border_km()
        self.covered = None   # where the DWD radars reach (union of the RV files' ranges); until then: everywhere
        # server-v2.28: the range grows when an RV file covers more than all files before it. Until then it came from
        # the FIRST file only: started on 30.11.2026 10:36Z while Boostedt was out, the Germany instance (and the
        # Germany part of the own Europe picture, de_share) lacked that radar's range beyond the border for 27 hours.
        self.cover_valid, self.cover_ver = None, 0  # union of the no-data masks (DWD grid); bumped on every change
        self._cover_lock = threading.Lock()
        self._set_area()
        self.pool = ThreadPoolExecutor(4)

    def _border_km(self):
        """km beyond the German border per pixel (0 inside; Natural Earth outline, public domain)."""
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "germany.json"), encoding="utf-8") as f:
            polys = json.load(f)["coordinates"]
        mask = np.zeros((self.ny, self.nx), np.uint8)
        for poly in polys:
            ring = np.array(poly[0], np.float64)
            col, row = self.to_pixels(*merc(ring[:, 0], ring[:, 1]))
            cv2.fillPoly(mask, [np.stack([col, row], 1).round().astype(np.int32)], 1)
        dist_px = cv2.distanceTransform((1 - mask).astype(np.uint8), cv2.DIST_L2, 5)
        return (dist_px * self.CELL * np.cos(np.radians(51.0)) / 1000.0).astype(np.float32)

    def _set_area(self):
        """weight: 1 up to BORDER_KM beyond the border, fading to 0 over FADE_KM, 0 where the radars do not reach.
        inside (no hatching): the full-weight area."""
        weight = np.clip(1.0 - (self.border_km - BORDER_KM) / FADE_KM, 0.0, 1.0)
        if self.covered is not None:  # never inside Germany: the composite has gaps there (Black Forest, Bavarian Forest)
            weight = np.where(self.border_km <= 0.5, weight, np.minimum(weight, self.covered))
        self.weight = weight.astype(np.float32)
        # the outline leaves estuaries (Elbe, Weser) and lagoons out as sea, so close gaps up to ~10 km - inland
        # waters must not look like "no data"
        inside = (self.weight > 0.99).astype(np.uint8)
        self.inside = cv2.morphologyEx(inside, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (11, 11))).astype(np.float32)
        if self.covered is not None:  # Germany itself always counts as covered
            self.inside = np.maximum(self.inside, (self.border_km <= 0.5).astype(np.float32))

    def _set_coverage(self, valid, maps):
        """Radar range from an RV file's no-data mask, eroded by COVER_ERODE_KM and softened over FADE_KM."""
        v = cv2.remap(valid.astype(np.float32), *maps, cv2.INTER_NEAREST, borderMode=cv2.BORDER_CONSTANT, borderValue=0)
        km_in = cv2.distanceTransform((v > 0.5).astype(np.uint8), cv2.DIST_L2, 5) * self.KM_PER_PX
        self.covered = np.clip((km_in - COVER_ERODE_KM) / FADE_KM, 0.0, 1.0).astype(np.float32)
        self._set_area()

    def _grow_coverage(self, valid, maps):
        """valid: an RV file's data mask (DWD grid). The radar range = the union of all files seen; recomputed only
        when this file adds more than COVER_GROW_PX pixels (a radar back after an outage at the start)."""
        with self._cover_lock:
            if self.cover_valid is not None:
                if int((valid & ~self.cover_valid).sum()) <= COVER_GROW_PX:
                    return
                valid = valid | self.cover_valid
            self.cover_valid = valid
            self._set_coverage(valid, maps)
            self.cover_ver += 1
            if self.cover_ver > 1:
                self.log(f"DWD radar range grew (now {int(valid.sum())} pixels with data)")

    def to_pixels(self, x, y):
        x0, y0, x1, y1 = self.BBOX
        return (np.asarray(x) - x0) / self.CELL - 0.5, (y1 - np.asarray(y)) / self.CELL - 0.5

    def _snap(self):
        """Remember the current run (call with self.lock held, after obs/fc/ref changed)."""
        if self.ref is None:
            return
        self.snaps[self.ref] = (self.obs, self.fc)
        self.snaps.move_to_end(self.ref)
        while len(self.snaps) > KEEP_RUNS:
            self.snaps.popitem(last=False)
        for r in [r for r in self.own_snaps if r not in self.snaps]:
            del self.own_snaps[r]

    def set_own(self, ref, grids):
        """Our own forecast for run ref (call with self.lock held)."""
        self.fc_own, self.own_ref = grids, ref
        self.own_snaps[ref] = grids

    def has_run(self, ref):
        with self.lock:
            return ref in self.snaps

    def frames(self, run=None):
        """Frames of the current run, or of an earlier one that is still kept (run = its ref)."""
        with self.lock:
            obs, fc, ref = (*self.snaps[run], run) if run in self.snaps else (self.obs, self.fc, self.ref)
            return ([{"ts": t, "fc": False} for t in sorted(obs)] +
                    [{"ts": t, "fc": True} for t in sorted(fc)]), ref

    def grid(self, ts, variant="dwd", run=None, own=None):
        """Rate grid of a frame: measured frames are the same for both variants; forecast frames come from the DWD
        nowcast or from our own (variant "own", when it exists for the run, else DWD).
        run: the run a tile key names (None or no longer kept: the current one). own: False = the DWD forecast even
        for variant "own" (key made before our own forecast was ready), True/None = our own when it exists."""
        with self.lock:
            if run in self.snaps:
                obs, fc = self.snaps[run]
                fo = self.own_snaps.get(run)
            else:
                obs, fc = self.obs, self.fc
                fo = self.fc_own if self.own_ref == self.ref else None
            if ts in obs:
                return obs[ts]
            if variant == "own" and own is not False and fo and ts in fo:
                return fo[ts]
            # shadow variants of our own forecast (rainy_server.OwnNowcast, e.g. "model"): the current run only,
            # recorded at the gauges since server-v1.73; None = not there (the caller records NaN)
            if variant in self.fc_shadow and run is None and self.own_ref == self.ref:
                return self.fc_shadow[variant].get(ts)
            return fc.get(ts)

    def _latest_run(self):
        xml = self.fetch(f"{self.WMS.rsplit('/', 1)[0]}/Niederschlagsradar/ows?service=WMS&version=1.3.0&request=GetCapabilities").decode("utf-8", "ignore")
        # newest run in the list of available runs: the "default" attribute now and then names a run hours old
        m = re.search(r'<Dimension name="REFERENCE_TIME"[^>]*>([^<]+)<', xml)
        runs = [int(datetime.strptime(v.strip()[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp() * 1000)
                for v in m.group(1).split(",") if v.strip()[:2] == "20"]
        now = time.time() * 1000
        return max(t for t in runs if t <= now + 300_000)

    def _load(self, ts, ref=None):
        x0, y0, x1, y1 = self.BBOX
        iso = lambda t: datetime.fromtimestamp(t / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        url = (f"{self.WMS}?service=WMS&version=1.1.1&request=GetMap&layers={self.LAYER}&styles=&srs=EPSG:3857"
               f"&bbox={x0},{y0},{x1},{y1}&width={self.nx}&height={self.ny}&format=image/png&transparent=true&time={iso(ts)}"
               + (f"&DIM_REFERENCE_TIME={iso(ref)}" if ref else ""))
        for attempt in range(4):  # the WMS now and then answers with a random service exception: ask again
            try:
                px = np.asarray(Image.open(io.BytesIO(self.fetch(url, timeout=120))).convert("RGBA"), np.int32)
                break
            except OSError:
                if attempt == 3:
                    raise
                time.sleep(2 + 3 * attempt)
        rate = np.zeros((self.ny, self.nx), np.float32)
        wet = px[..., 3] > 200
        d2 = ((px[wet][:, :3][:, None, :] - self.rgb[None]) ** 2).sum(-1)
        rate[wet] = np.where(d2.min(-1) <= 3 * 30 * 30, self.val[d2.argmin(-1)], 0.0)  # outline etc. -> 0
        return (rate * self.GAIN).astype(np.float16)

    def _rv_runs(self):
        names = re.findall(r"composite_rv_(\d{8}_\d{4})\.tar", self.fetch(self.RV, timeout=60).decode("latin-1"))
        return sorted({int(datetime.strptime(n, "%Y%m%d_%H%M").replace(tzinfo=timezone.utc).timestamp() * 1000) for n in names})

    def _load_rv(self, run):
        """{ts: rate grid (mm/h, float16)} for the analysis and the 24 forecast steps of one RV run."""
        name = datetime.fromtimestamp(run / 1000, timezone.utc).strftime("composite_rv_%Y%m%d_%H%M.tar")
        out = {}
        with tarfile.open(fileobj=io.BytesIO(self.fetch(self.RV + name, timeout=120))) as tar:
            for m in tar.getmembers():
                lead = int(m.name.rsplit("_", 1)[1].split("-")[0])
                with h5py.File(io.BytesIO(tar.extractfile(m).read()), "r") as f:
                    if self.rv_maps is None:
                        self.rv_maps = dwd_grid_maps(f, self)
                    w = f["dataset1/data1/what"].attrs
                    raw = f["dataset1/data1/data"][:]
                    if BORDER_KM > 0 and (self.covered is None or lead == 0):
                        self._grow_coverage(raw != w["nodata"], self.rv_maps)
                    mm5 = despeckle(np.where(raw == w["nodata"], 0.0, np.maximum(raw * float(w["gain"]) + float(w["offset"]), 0.0)).astype(np.float32))
                g = cv2.remap(mm5 * 12.0 * self.GAIN_RV, *self.rv_maps, cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT, borderValue=0)
                out[run + lead * 60_000] = g.astype(np.float16)
        return out

    def update(self):
        if getattr(self, "frozen", False):  # devtools.py test scenario in place
            return 0
        try:
            return self._update_rv()
        except Exception as e:
            self.log(f"de: open data RV failed ({e}), using the WMS")
            return self._update_wms()

    def _update_rv(self):
        runs = self._rv_runs()
        ref = runs[-1]
        if ref == self.ref:
            return 0
        obs_t = [ref - k * STEP_MS for k in range(12, -1, -1)]
        got = self._load_rv(ref)
        raw = {t: g for t, g in self.obs_raw.items() if t in obs_t}
        raw[ref] = got[ref]
        n = 25
        for t in obs_t:  # history (first start): the analysis of each earlier run
            if t not in raw and t in runs:
                raw[t] = self._load_rv(t)[t]
                n += 1
        # gauges.py: drizzle the gauges measure below the radar beam, and weak echoes aloft that never reach the dry
        # gauges. Applied with the same gauge state to every frame of the timeline, past ones included: corrected
        # only in the frame that was newest at the time, weak areas came and went from one 5-min step to the next
        # (08.11. Leipzig; after a restart the reloaded history had no corrections at all)
        grids = {t: g.copy() for t, g in raw.items()}
        grids.update({t: g for t, g in got.items() if t > ref})
        if getattr(self, "drizzle", None) is not None:
            self.drizzle.apply(grids, ref)
            self.vetoed = self.drizzle.veto(grids, ref, raw, motion=rain_motion(raw, ref))
        with self.lock:
            self.obs_raw = raw
            self.obs = {t: grids[t] for t in raw}
            self.fc, self.ref = {t: g for t, g in grids.items() if t > ref}, ref
            self._snap()
        return n

    def _update_wms(self):
        ref = self._latest_run()
        if self.ref and ref < self.ref:  # the capabilities now and then announce an old run as the default
            return 0
        obs_t = [ref - k * STEP_MS for k in range(12, -1, -1)]
        fc_t = [ref + k * STEP_MS for k in range(1, 25)]
        new_obs = [t for t in obs_t if t not in self.obs]
        new_fc = fc_t if ref != self.ref else []
        if not new_obs and not new_fc:
            return 0
        got_obs = dict(zip(new_obs, self.pool.map(self._load, new_obs)))
        got_fc = dict(zip(new_fc, self.pool.map(lambda t: self._load(t, ref), new_fc)))
        with self.lock:
            self.obs = {t: g for t, g in {**self.obs, **got_obs}.items() if t in obs_t}
            if got_fc:
                self.fc, self.ref = got_fc, ref
            self._snap()
        return len(new_obs) + len(new_fc)


class Mosaic:
    def __init__(self, regions, de, clouds, sample, paint, log, de_only=False, ptype=None):
        self.regions, self.de, self.clouds, self.sample, self.paint, self.log = regions, de, clouds, sample, paint, log
        self.ptype = ptype  # precipitation type from the DWD radar (Germany), or None
        self.de_only = de_only  # Germany edition: DWD only, fading out 30 km beyond the border, no satellite estimate
        self.cache, self.cache_lock = OrderedDict(), threading.Lock()  # small in-process cache; the CDN does the rest
        self.data_cache = OrderedDict()  # data tiles for the WebGL map (rain_data_tile)
        self.render_stats = {}  # zoom -> [tiles, dry tiles, seconds, max seconds] (rain tiles)

    # ---------- timeline ----------
    def key(self, variant="dwd"):
        refs = [self.de.ref] + [self.regions[n].ref for n in ("eu", "us", "sat")]
        k = "-".join(str((r or 0) // 60_000) for r in refs)
        # own forecast: the key changes again once it is ready for the run (tiles before that show the DWD forecast)
        return k + ("-o1" if self.de.own_ref == self.de.ref else "-o0") if variant == "own" else k

    def frames(self):
        now = int(time.time() * 1000)
        eu_ref = self.regions["eu"].ref or self.de.ref or now
        run = max(self.de.ref or 0, eu_ref)
        # The timeline starts 60 min before the run (server-v1.79), not 60 min before "now": with "now" it moved by one
        # step ~3.5 min after every run, so the data tiles warmed for (run - 60, 37 steps) were not the ones the app
        # asked for (run - 55, 36) during most of each 5 minutes - they were drawn on demand (audit 20.11.2026). A stale
        # run (> 15 min: the regions keep their images ~75 min back from now) keeps the old start.
        start = ((run if now - run <= 15 * 60_000 else now) - 60 * 60_000) // STEP_MS * STEP_MS
        end = run + 120 * 60_000
        last_obs = min(t for t in (self.de.ref, self.regions["eu"].ref) if t) if (self.de.ref or self.regions["eu"].ref) else now
        return [{"ts": t, "fc": t > last_obs} for t in range(start, end + 1, STEP_MS)]

    @staticmethod
    def key_run(key):
        """(DWD run in ms, own) named by a tile key: "<de ref min>-<eu>-<us>-<sat>[-o0|-o1]"; own None without suffix."""
        p = key.split("-")
        try:
            run = int(p[0]) * 60_000
        except ValueError:
            return None, None
        return run, {"o1": True, "o0": False}.get(p[-1])

    def key_known(self, key):
        """The key's run is still kept: its tiles can be cached as immutable."""
        run, _ = self.key_run(key)
        if self.de_only:
            return run is not None and self.de.has_run(run)
        return key in (self.key(), self.key("own"))

    def _nearest_de(self, ts, variant, tol_ms=150_000, run=None, own=None):
        frames, _ = self.de.frames(run)
        if not frames:
            return None
        best = min(frames, key=lambda f: abs(f["ts"] - ts))
        return self.de.grid(best["ts"], variant, run, own) if abs(best["ts"] - ts) <= tol_ms else None

    @staticmethod
    def _nearest(src, ts, tol_ms):
        frames, _ = src.frames()
        if not frames:
            return None
        best = min(frames, key=lambda f: abs(f["ts"] - ts))
        return src.grid(best["ts"]) if abs(best["ts"] - ts) <= tol_ms else None

    # ---------- composite ----------
    def rain(self, ts, X, Y, use_de=True, variant="dwd", run=None, own=None):
        """Rain rate and a 'faint' flag (satellite estimate) at Web Mercator points X, Y.
        use_de=False: OPERA + our nowcast only (recorded in parallel to decide whether DWD is worth keeping)."""
        rate = np.zeros(X.shape, np.float32)
        covered = np.zeros(X.shape, bool)
        for name, tol in (("eu", 150_000), ("us", 180_000)):
            g = self._nearest(self.regions[name], ts, tol)
            if g is not None:
                r, cov = self.sample(self.regions[name], g, X, Y)
                rate[cov] = r[cov]
                covered |= cov
        g = self._nearest_de(ts, variant, run=run, own=own) if use_de else None
        if g is not None:
            col, row = (v.astype(np.float32) for v in self.de.to_pixels(X, Y))
            d = cv2.remap(g.astype(np.float32), col, row, cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT, borderValue=0)
            w = cv2.remap(self.de.weight, col, row, cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT, borderValue=0)
            rate = np.where(covered, w * d + (1 - w) * rate, w * d if self.de_only else np.where(w > 0, d, rate))
            covered |= w > 0
        faint = np.zeros(X.shape, bool) if self.de_only else ~covered
        if faint.any():
            g = self._nearest(self.regions["sat"], ts, 360_000)
            if g is not None:
                r, _ = self.sample(self.regions["sat"], g, X, Y)
                rate[faint] = r[faint]
        return rate, faint

    def _cached(self, key, make):
        with self.cache_lock:
            if key in self.cache:
                self.cache.move_to_end(key)
                return self.cache[key]
        png = make()
        with self.cache_lock:
            self.cache[key] = png
            while len(self.cache) > CACHE_TILES:
                self.cache.popitem(last=False)
        return png

    def rain_tile(self, key, ts, z, x, y, use_de=True, variant="dwd", prerender=False):
        """Rain tile PNG in the stepped look (palette.paint): the rate is sampled on a coarse grid (~2 samples per
        radar cell, at most one per tile pixel, plus a margin for the blur and the bicubic upsampling) and painted
        2x supersampled. Dry tiles are one shared transparent PNG.
        Requests from users (prerender=False) mark the renderer busy for a moment; the pre-render loop pauses while
        users are waiting, so on-demand tiles (zoom 9-10 and new runs) are not queued behind ~10,000 pre-renders."""
        if not prerender:
            self.user_busy_until = time.monotonic() + USER_PRIORITY_S
        run, own = self.key_run(key)

        def make():
            started = time.perf_counter()
            span = 2 * WORLD / (1 << z)
            n = max(8, int(np.ceil(span / max(span / TILE, COARSE_M))))
            step = span / n
            idx = np.arange(-COARSE_MARGIN, n + COARSE_MARGIN) + 0.5
            X, Y = np.meshgrid(-WORLD + x * span + idx * step, WORLD - y * span - idx * step)
            rate, faint = self.rain(ts, X, Y, use_de, variant, run, own)
            rgba = self.paint(rate, self.kind(ts, X, Y), faint, n, COARSE_MARGIN, TILE)
            if rgba is None:
                png = EMPTY_PNG
            else:
                buf = io.BytesIO()
                Image.fromarray(rgba, "RGBA").save(buf, "PNG", compress_level=6)
                png = buf.getvalue()
            self.stats(z, time.perf_counter() - started, rgba is None)
            return png
        if not prerender and not self.key_known(key):  # drawn from other data than the key names: never cached
            return make()
        return self._cached(f"{'r' if use_de else 're'}{variant}/{key}/{ts}/{z}/{x}/{y}", make)

    def rain_data_tile(self, key, t0, n, z, x, y, use_de=True, variant="dwd", fmt="png", margin=None):
        """Data tile PNG or lossless WebP (fmt, tileimg.py; see DATA_SIZE) of the time steps t0, t0 + 5 min, ... (n of them) for the WebGL map; the
        timeline's first step is part of the URL, so a tile never changes for its URL (cacheable like the pictures).
        margin: the neighbours' cells around each step's cell (DATA_MARGIN; DATA_MARGIN_WIDE for app v1.60+)."""
        if not (z in DATA_ZOOMS and 1 <= n <= DATA_COLS * DATA_ROWS):
            return None
        run, own = self.key_run(key)
        margin = DATA_MARGIN if margin is None else margin  # (defined below the class)

        def make():
            span = 2 * WORLD / (1 << z)
            step = span / DATA_SIZE
            idx = np.arange(-margin, DATA_SIZE + margin) + 0.5
            X, Y = np.meshgrid(-WORLD + x * span + idx * step, WORLD - y * span - idx * step)
            S = DATA_SIZE + 2 * margin
            # only as many rows / columns as the steps need (server-v1.68): the app's first request per tile is the
            # shown step alone (n = 1), a 132 x 132 image instead of a mostly empty 924 x 792 one; the layout of
            # step i stays (i // DATA_COLS, i % DATA_COLS), the app reads the texture size from the image
            img = np.zeros((S * -(-n // DATA_COLS), S * min(n, DATA_COLS), 3), np.uint8)
            for i in range(n):
                ts = t0 + i * STEP_MS
                rate, faint = self.rain(ts, X, Y, use_de, variant, run, own)
                kind = self.kind(ts, X, Y)
                r, c = divmod(i, DATA_COLS)
                cell = img[r * S:(r + 1) * S, c * S:(c + 1) * S]
                cell[..., 0] = class_q(rate)
                if kind is not None:
                    cell[..., 1] = np.asarray(kind, np.uint8) * 40
                cell[..., 2] = np.where(faint, 255, 0)
            return tileimg.encode(Image.fromarray(img, "RGB"), fmt, "rain", 6)
        if not self.key_known(key):
            return make()
        ck = f"{'d' if use_de else 'de'}{variant}/{key}/{t0}/{n}/{z}/{x}/{y}/{fmt}/m{margin}"
        with self.cache_lock:
            if ck in self.data_cache:
                self.data_cache.move_to_end(ck)
                return self.data_cache[ck]
        png = make()
        with self.cache_lock:
            self.data_cache[ck] = png
            while len(self.data_cache) > DATA_CACHE:
                self.data_cache.popitem(last=False)
        return png

    def stats(self, z, seconds, dry):
        """Render time per tile and zoom (GET /api/health -> tiles): keeps an eye on the server CPU."""
        with self.cache_lock:
            s = self.render_stats.setdefault(z, [0, 0, 0.0, 0.0])  # tiles, dry tiles, total s, max s
            s[0] += 1
            s[1] += dry
            s[2] += seconds
            s[3] = max(s[3], seconds)

    def render_summary(self):
        with self.cache_lock:
            return {z: {"tiles": n, "dry": d, "avg_ms": round(t / n * 1000, 1), "max_ms": round(m * 1000, 1)}
                    for z, (n, d, t, m) in sorted(self.render_stats.items()) if n}

    def cloud_tile(self, key, ts, z, x, y, fmt="png"):
        span = 2 * WORLD / (1 << z)
        bbox = (-WORLD + x * span, WORLD - (y + 1) * span, -WORLD + (x + 1) * span, WORLD - y * span)
        run = int(key) if key.isdigit() else None  # the cloud key is the run's ref (ms)
        if hasattr(self.clouds, "image_atlas"):  # sunny_de: PNG or WebP itself
            make = lambda: self.clouds.image(ts, bbox, TILE, TILE, run=run, fmt=fmt)
        else:  # EUMETSAT clouds (clouds.py) make PNGs only
            make = lambda: tileimg.transcode(self.clouds.image(ts, bbox, TILE, TILE, run=run), fmt)
        if not self.cloud_key_known(key):  # e.g. just after a restart, before the run is loaded again: never cached
            return make()
        return self._cached(f"c/{key}/{ts}/{z}/{x}/{y}/{fmt}", make)

    def cloud_data_tile(self, key, t0, n, z, x, y, fmt="png", margin=0):
        """All sunny frames t0 .. t0 + (n - 1) x 10 min of one tile as one atlas PNG / WebP (SunnyDE.image_atlas)."""
        if not hasattr(self.clouds, "image_atlas") or not (1 <= n <= 40) or z > 8:
            return None
        span = 2 * WORLD / (1 << z)
        bbox = (-WORLD + x * span, WORLD - (y + 1) * span, -WORLD + (x + 1) * span, WORLD - y * span)
        run = int(key) if key.isdigit() else None
        make = lambda: self.clouds.image_atlas(t0, n, bbox, TILE, TILE, run=run, fmt=fmt, margin=margin)
        if not self.cloud_key_known(key):
            return make()
        return self._cached(f"ca/{key}/{t0}/{n}/{z}/{x}/{y}/{fmt}" + (f"/m{margin}" if margin else ""), make)

    def cloud_key_known(self, key):
        """The cloud key's run is still kept (or the source keeps no runs): its tiles can be cached as immutable."""
        if not hasattr(self.clouds, "has_run"):
            return True
        return key.isdigit() and self.clouds.has_run(int(key))

    def kind(self, ts, X, Y):
        """Precipitation type per point (ptype kinds) or None outside the data / without the classification."""
        if self.ptype is None:
            return None
        obs = [t for t, _ in self.de.obs.items()] if self.de.obs else []
        return self.ptype.kind(ts, X, Y, forecast=not obs or ts > max(obs))

    def covered(self, lat, lon):
        """Inside the area the map shows without hatching (Germany edition: Germany + BORDER_KM within radar range;
        the other editions: where the newest radar image has data, as /api/radar/mask, or a satellite estimate exists).
        Until server-v1.79 the other editions always said True: places without radar (Istanbul, Moscow, Alaska,
        Hawaii, Puerto Rico, Mexico) got a series of zeros - "dry for 2 hours" under the hatching, while the weather
        model had rain there (audit 20.11.2026). The point API now sends no series there (rainy_server.py), so the app
        takes the weather model, as it does without radar."""
        col, row = (int(round(float(v))) for v in self.de.to_pixels(*merc(lon, lat)))
        ok = 0 <= row < self.de.ny and 0 <= col < self.de.nx
        if self.de_only:
            return bool(ok and self.de.inside[row, col] > 0.5)
        X, Y = (np.full((1, 1), v, np.float64) for v in merc(lon, lat))
        for name in ("eu", "us", "sat"):  # the same sources as rain(); "sat" only where it really has an estimate
            src = self.regions.get(name)
            frames = src.frames()[0] if src is not None else []
            obs = [f["ts"] for f in frames if not f.get("fc")]
            g = src.grid(max(obs)) if obs else None
            if g is not None and self.sample(src, g, X, Y)[1].all():
                return True
        return bool(ok and self.de.ref is not None and self.de.weight[row, col] > 0)

    def rain_point(self, lat, lon, use_de=True, variant="dwd"):
        """Same composite as the map, mean over ~3 km around the place."""
        cx, cy = merc(lon, lat)
        d = np.array([-1500.0, 0.0, 1500.0]) / np.cos(np.radians(lat))
        X, Y = np.meshgrid(cx + d, cy + d)
        out = []
        for f in self.frames():
            rate, faint = self.rain(f["ts"], X, Y, use_de, variant)
            e = {"ts": f["ts"], "fc": f["fc"], "mmh": round(float(rate.mean()), 3), "est": bool(faint.all())}
            k = self.kind(f["ts"], X, Y)
            if k is not None and (rate >= 0.1).any():  # most frequent type where it is wet
                name = ptype_names[int(np.bincount(k[rate >= 0.1].ravel(), minlength=6).argmax())]
                # the Europe instances know the kind only inside DWD's radar area and "rain" is also "unknown" there:
                # not sent, the app then goes by the place's temperature (server-v2.60)
                if name != "rain" or self.de_only:
                    e["kind"] = name
            out.append(e)
        return out


# ---------- data tiles (the app's WebGL map, "Darstellung: WebGL") ----------
# Instead of a picture per time step and zoom, one image per tile holds every time step of the timeline as data; the
# app draws it on the GPU in the same look (palette colours, contours) at any zoom, and the timeline is instant.
# Only what the map shows is sent: the display class (palette.BANDS) in steps of 1/DATA_Q class - enough for smooth,
# round outlines - not the rain rate itself, plus the precipitation kind and the "faint" flag. RGB PNG:
#   R = class * DATA_Q (0 = dry; class k from R = k * DATA_Q; between FLOOR and the first band R rises 0 -> DATA_Q, so
#       edges fade like the pictures)   G = kind * 40 (ptype.NAMES order)   B = 255 where faint (satellite estimate)
# Layout: DATA_COLS x DATA_ROWS cells, time step i in cell (i // DATA_COLS, i % DATA_COLS), each DATA_SIZE cells plus
# DATA_MARGIN on every side (bilinear/bicubic sampling across tile edges without seams).
DATA_SIZE = 128
DATA_MARGIN = 2
# server-v2.05 / app v1.60 ("<t0>-<n>m4"): 4 cells. The app's smoothing reaches 1.5 cells from a point and the B-spline
# sampling 1.5 more: with 2 cells it was clamped near the tile edge, a little differently on either side, and a band
# boundary running along a tile edge broke off in a straight line (Tivoli, 26.11.2026)
DATA_MARGIN_WIDE = 4
DATA_COLS, DATA_ROWS = 7, 6     # up to 42 time steps (the timeline has 36-37)
DATA_Q = 8
DATA_ZOOMS = range(3, 9)        # the app asks for zoom 3-8 (closer in: zoom 8, enlarged on the GPU)
DATA_CACHE = 400                # data tiles kept in memory (~20-150 KB each)
_LOG_EDGES = np.concatenate([[np.log(palette.FLOOR)], palette.LOG_BANDS,
                             [palette.LOG_BANDS[-1] + (palette.LOG_BANDS[-1] - palette.LOG_BANDS[-2])]])


def rain_motion(raw, ref, back_min=30, down=4):
    """Mean motion of the rain (radar pixels per minute) between the analysis back_min ago and ref: phase correlation
    of the log rain fields on a grid `down` times coarser. None when it cannot be told (dry, missing frame, weak peak)."""
    a, b = raw.get(ref - back_min * 60_000), raw.get(ref)
    if a is None or b is None:
        return None
    prep = lambda g: cv2.resize(np.log1p(np.maximum(np.asarray(g, np.float32), 0) * 10), None, fx=1 / down, fy=1 / down,
                                interpolation=cv2.INTER_AREA)
    pa, pb = prep(a), prep(b)
    if pa.max() <= 0 or pb.max() <= 0:
        return None
    win = cv2.createHanningWindow(pa.shape[::-1], cv2.CV_32F)
    (dx, dy), peak = cv2.phaseCorrelate(pa, pb, win)
    if peak < 0.05:
        return None
    return dx * down / back_min, dy * down / back_min


def class_q(rate):
    """Display class as uint8 R channel (see DATA_Q): log-linear between the band edges."""
    lg = np.log(np.maximum(rate, palette.FLOOR))
    q = np.interp(lg, _LOG_EDGES, np.arange(len(_LOG_EDGES), dtype=np.float64))
    return np.clip(np.round(q * DATA_Q), 0, 255).astype(np.uint8)


KEEP_RUNS = 3  # runs kept for tile keys of the last ~15 min (the app reloads every 5 min)
USER_PRIORITY_S = 0.4  # after a user's tile request the pre-render loop pauses this long (user tiles first)


def _yield_to_users(mosaic):
    """Pause pre-rendering while users are requesting tiles (the GIL would otherwise share the CPU with them)."""
    waited = 0.0
    while time.monotonic() < getattr(mosaic, "user_busy_until", 0.0) and waited < 10.0:
        time.sleep(0.05)
        waited += 0.05


# PRERENDER (server-v1.78, 20.11.2026): measured per thread over 5 min, the prerender loops took 0.77 of the 1.77
# cores all four instances used (Germany 0.33, North America 0.32, Europe 0.12) - mostly the per-step PICTURE tiles
# (/tiles/rain|raineu, ~12k per Germany run, 6.7k per North America run), which only the no-WebGL fallback loads, and
# the WebGL data tiles were warmed as PNG of DWD's forecast while browsers ask for WebP (tileimg) and, since app v1.28,
# for our own forecast in Germany. Now only what the app loads first: the shown step alone (n = 1) and the whole
# timeline, as WebP, for the served variants. PRERENDER_RASTER=1 brings the picture tiles back.
PRERENDER_RASTER = os.environ.get("PRERENDER_RASTER", "0") == "1"
PRERENDER_FMTS = ("webp",)


def prerender_loop(mosaic, log):
    """Render the German rain tiles of every frame (zoom PRERENDER_ZOOMS) as soon as a new radar run is in, so no
    user waits for them (~120 tiles per frame). The app asks for tiles up to zoom 10 (enlarges them above); zoom 9 and
    10 are rendered on demand and cached here and by the CDN like the others."""
    done = None
    while True:
        try:
            key = mosaic.key() + "|" + mosaic.key("own")
            if key != done and mosaic.de.ref:
                started, n = time.time(), 0
                m = (BORDER_KM + FADE_KM) / 111.0  # Germany + the shown border zone
                lon0, lat0, lon1, lat1 = GERMANY_BOX
                (x0, x1), (y0, y1) = merc(np.array([lon0 - m * 1.6, lon1 + m * 1.6]), np.array([lat0 - m, lat1 + m]))
                now = time.time() * 1000
                for f in sorted(mosaic.frames(), key=lambda f: abs(f["ts"] - now)) if PRERENDER_RASTER else ():
                    for z in PRERENDER_ZOOMS:
                        k = (1 << z) / (2 * WORLD)
                        for x in range(int((x0 + WORLD) * k), int((x1 + WORLD) * k) + 1):
                            for y in range(int((WORLD - y1) * k), int((WORLD - y0) * k) + 1):
                                _yield_to_users(mosaic)
                                mosaic.rain_tile(mosaic.key(), f["ts"], z, x, y, prerender=True)
                                n += 1
                                if f["fc"] and mosaic.de.own_ref == mosaic.de.ref:  # our own forecast, once ready
                                    mosaic.rain_tile(mosaic.key("own"), f["ts"], z, x, y, variant="own", prerender=True)
                                    n += 1
                    if mosaic.key() + "|" + mosaic.key("own") != key:  # newer run or own forecast: start over
                        break
                if mosaic.key() + "|" + mosaic.key("own") == key:  # the WebGL map's data tiles
                    box = (lon0 - m * 1.6, lat0 - m, lon1 + m * 1.6, lat1 + m)
                    if mosaic.de.own_ref == mosaic.de.ref:  # our own forecast: the Germany default since app v1.28
                        n += prerender_data(mosaic, mosaic.key("own"), box, range(5, 9), variant="own")
                    n += prerender_data(mosaic, mosaic.key(), box, range(5, 9))
                done = key
                log(f"[{datetime.now():%H:%M:%S}] prerender: {n} tiles in {time.time() - started:.0f}s")
        except Exception as e:
            log(f"prerender failed: {e}")
        time.sleep(15)


def prerender_data(mosaic, key, box, zooms, use_de=True, variant="dwd"):
    """Warm the WebGL map's data tiles (rain_data_tile, all time steps per tile) for a lon/lat box: ~0.15 s per tile,
    ~80 tiles for Germany at zoom 5-8. The URL names the timeline's first step, as the app computes it now."""
    frames = mosaic.frames()
    if not frames:
        return 0
    t0, n = frames[0]["ts"], min(len(frames), DATA_COLS * DATA_ROWS)
    shown = max((f["ts"] for f in frames if not f["fc"]), default=None)  # the app opens on "now": that step alone first
    lon0, lat0, lon1, lat1 = box
    (x0, x1), (y0, y1) = merc(np.array([lon0, lon1]), np.array([lat0, lat1]))
    done = 0
    for first, count in ([(shown, 1)] if shown is not None else []) + [(t0, n)]:
        for z in zooms:
            k = (1 << z) / (2 * WORLD)
            for x in range(int((x0 + WORLD) * k), int((x1 + WORLD) * k) + 1):
                for y in range(int((WORLD - y1) * k), int((WORLD - y0) * k) + 1):
                    for fmt in PRERENDER_FMTS:
                        _yield_to_users(mosaic)
                        mosaic.rain_data_tile(key, first, count, z, x, y, use_de=use_de, variant=variant, fmt=fmt,
                                              margin=DATA_MARGIN_WIDE)
                        done += 1
    return done


def prerender_box_loop(mosaic, log, box, zooms, use_de=False):
    """Like prerender_loop for any lon/lat box (the Europe test instance: OPERA only, use_de False = the app's
    /tiles/raineu/ tiles): every time step of each new run, the steps near "now" first, pausing for user requests."""
    done = None
    while True:
        try:
            key = mosaic.key()
            if key != done and mosaic.regions["eu"].ref:
                started, n = time.time(), 0
                lon0, lat0, lon1, lat1 = box
                (x0, x1), (y0, y1) = merc(np.array([lon0, lon1]), np.array([lat0, lat1]))
                now = time.time() * 1000
                for f in sorted(mosaic.frames(), key=lambda f: abs(f["ts"] - now)) if PRERENDER_RASTER else ():
                    for z in zooms:
                        k = (1 << z) / (2 * WORLD)
                        for x in range(int((x0 + WORLD) * k), int((x1 + WORLD) * k) + 1):
                            for y in range(int((WORLD - y1) * k), int((WORLD - y0) * k) + 1):
                                _yield_to_users(mosaic)
                                mosaic.rain_tile(key, f["ts"], z, x, y, use_de=use_de, prerender=True)
                                n += 1
                    if mosaic.key() != key:  # newer run: start over
                        break
                if mosaic.key() == key:
                    n += prerender_data(mosaic, key, box, range(3, 7), use_de=use_de)
                done = key
                log(f"[{datetime.now():%H:%M:%S}] prerender: {n} tiles in {time.time() - started:.0f}s")
        except Exception as e:
            log(f"prerender failed: {e}")
        time.sleep(15)


def de_loop(de, log, ptype=None):
    while True:
        started = time.time()
        try:
            n = de.update()
            if n:
                log(f"[{datetime.now():%H:%M:%S}] de: +{n} DWD frames, run "
                    f"{datetime.fromtimestamp(de.ref / 1000, timezone.utc):%H:%M}Z, {time.time() - started:.0f}s")
        except Exception as e:  # keep serving the last good data
            log(f"de update failed: {e}")
        if ptype is not None and not getattr(de, "frozen", False):
            try:
                ptype.update(list(de.obs))
            except Exception as e:
                log(f"ptype update failed: {e}")
        time.sleep(60)
