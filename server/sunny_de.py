"""Sunshine now and for the next 2 h over Germany ("sunny" in the Germany edition), from DWD satellite data.

Observation: DWD's satellite direct radiation, opendata.dwd.de/weather/satellite/radiation/sid/SIDhr<stamp>EUv4.nc.bz2
(SPECMAGIC_now from Meteosat/MTG, every 10 min, ~17-20 min behind, netCDF3, regular lat/lon grid 0.015 deg = ~1 x 1.7 km,
35.5-59.8 N / 13 W-26 E, int16 W/m2, fill -1, bz2 ~3 MB by day). It holds SID (direct irradiance on the horizontal) and
DNI (direct normal irradiance); the WMO defines sunshine as DNI > 120 W/m2, so DNI is used (SID = DNI * sin(elevation):
the same clear-sky index either way).
Low sun and night: below DAY_ELEV the radiation retrieval says nothing about clouds, so DWD's infrared cloud top height
(opendata.dwd.de/weather/satellite/clouds/CTH/CTHin<stamp>nEU.nc.bz2, MTG FCI IR10.5, every 10 min, 0.03 deg, netCDF3,
metres, works day and night) stands in: low "tops" are the (cold) ground or low fog, high tops are cloud. It keeps the
map's clouds at night and lets the forecast know the clouds that drift into the morning sun. Its "opa" (opacity) field
is 100 % almost everywhere in November and told sunny from cloudy pixels worse (80 % vs 90 % agreement with DNI by day).
Not used: SIS/SISin (global radiation: diffuse light, not sunshine), CAL (cloud albedo: SID already contains it),
SIDin...DEv3 (the same data on a coarse 0.05 deg grid), TS (thunderstorm severity, 800 MB HDF5) and SISfc - an hourly
global radiation forecast for Germany (0.05 deg, +18 h, issued hourly; see server/replay_sun.py for its score): hourly
global radiation cannot tell 10-minute sunshine.

Method (separates the weather from the sun's geometry):
  1. clear-sky index k = DNI / DNI_clear(elevation) (simple clear-sky beam model, air mass after Kasten & Young)
  2. motion: dense optical flow (OpenCV Farneback, as server/clouds.py) between the k fields ~30 min apart, smoothed
  3. extrapolation of k along the motion in 10 min steps to +150 min, blurred with lead time (small clouds are not
     predictable for long)
  4. sunshine at each forecast time from the advected k and that time's sun: DNI = k * DNI_clear(elevation(t)),
     soft threshold around 120 W/m2 -> "sun share" 0..1 (fraction of the 10 min with sunshine); none below SUN_ELEV
Shadows (scored, not served): "pers" (the analysis stays), "kpers" (k stays, only the sun moves), "model" (fading into
the weather model's sunshine in the second hour), "nwp" (weather model only: Open-Meteo minutely_15 sunshine_duration,
self-hosted, best match = ICON-D2 in Germany), "lowf03" / "lowf10" (the other low-sun clear beam factor, see
LOW_F), "metfog" (Europe: IR k capped around airports reporting fog, see METAR_URL). The served forecast changes only
when a shadow wins (server/score_sun.py).
Replay 07.+08.11. (server/replay_sun.py, 94 runs, daytime): station MAE +60/+120 sat 0.089/0.124, persistence
0.106/0.145, kpers 0.102/0.139, model blend 0.089/0.175, model alone 0.230/0.241 (far too sunny, bias +0.2); grid CSI
+60/+120 sat 0.87/0.77, persistence 0.83/0.71. So the model is not mixed in (to be re-checked with the live logs).

Verification (like server/fcverify.py for rain): every run's leads LEADS are compared with the later SID analysis on
a ~3 km grid inside the shown area (sunny = share >= 0.5, ~9 km tolerance) -> verify_log/sungrid_<YYYYMMDD>.jsonl, and
with DWD's 10-minute station sunshine duration (SD_10, ~70 stations, CDC open data "now" files) ->
verify_log/sunstation_<YYYYMMDD>.jsonl. Daytime only (sun >= SCORE_ELEV at the valid time).

Served by server/rainy_server.py in the Germany edition through the same API as the full edition's clouds.py, so the
app's sunny mode works unchanged:
  GET /api/cloud/frames          -> {"frames": [{"ts", "fc"}], "ref": ms}
  GET /api/cloud/point?lat=&lon= -> {"series": [{"ts", "fc", "cloud": 0..1, "sun": 0..1}], "ref": ms}  ([] outside)
  GET /tiles/cloud/<key>/<ts>/<z>/<x>/<y>.png -> grey = cloud value, alpha = inside the shown area
"cloud" is encoded so that the app's sunShare(cloud) = 1 - (cloud - 0.05) / 0.8 gives the sun share back by day; "sun"
is the sun share itself (0 below SUN_ELEV). /api/health reports "sunny": frames, ref, age, stations.
Env: SUNNY_DE=0 disables it; VERIFY_LOG_DIR as for fcverify.
Memory (measured, 4 h replay): 3 h of observed shares + map values, the k fields of the last 40 min, one forecast
(float16 / uint8 on a ~1.9 km grid, 631 x 593) and the pending verification grids: ~50 MB; ~150 MB transient while a
file is read (bz2 -> 17 MB netCDF). CPU: ~1.3 s per 10-min slot on the x86 dev machine (unpack, regrid, IR, forecast,
shadows); downloads ~3 MB (SID) + ~0.9 MB (CTH, only when the sun is low somewhere) per 10 min, stations ~70 small files
per ~30 min. No lock is shared with the rain processing.
"""
import bz2
import csv
import gzip
import io
import json
import math
import os
import re
import threading
import time
import urllib.parse
import urllib.request
import zipfile
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, TimeoutError, as_completed
from datetime import datetime, timezone

import cv2
import numpy as np
from PIL import Image
from scipy.io import netcdf_file

import gauges
import monitor
import tileimg
from clouds import sun_elevation
from fcverify import Pending
from mosaic import GermanyDwd, WORLD, merc

SID_URL = "https://opendata.dwd.de/weather/satellite/radiation/sid/"
CTH_URL = "https://opendata.dwd.de/weather/satellite/clouds/CTH/"
SOLAR = "https://opendata.dwd.de/climate_environment/CDC/observations_germany/climate/10_minutes/solar/now/"
LOG_DIR = os.environ.get("VERIFY_LOG_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "verify_log"))

STEP_MS = 600_000
CELL = 2 * GermanyDwd.CELL     # 3000 m Web Mercator = ~1.9 km on the ground (the satellite has ~1 x 1.7 km)
OBS_KEEP_MS = 3 * 3600_000     # observed frames kept (the app shows the last hour; verification needs 2 h)
K_KEEP_MS = 40 * 60_000        # k fields kept for the motion
FC_LEADS = range(10, 151, 10)  # minutes after the newest image (it is ~20 min old): covers "now + 2 h"
POLL_S = 120                   # new files every 10 min
CTH_WAIT_AREA = 0.5            # night / twilight: a slot waits for its own CTH file (SunnyDE._wait_cth) ...
CTH_WAIT_S = 15 * 60           # ... at most this long after its SIDhr file appeared
# DWD's CTH files without the cloud mask (found 05.12.2026): every pixel got a cloud top, clear ground too (its own
# temperature read as a height of 2-5 km), so the night map drew all of Germany overcast for one image and half of
# Europe's IR area (the regional spike check caught 23:50, 03:10 and 17:00Z; the user's cloud over Austria on 04.12.
# ~20:57Z was likely one). Of the 288 files of 03.-05.12. six had no clear pixels (share of CTH 0 .008-.010, only the
# outermost rows; daily at 11:30, 11:40 and 23:50Z), all others .306 or more. More such files come first and are
# replaced ~5 min later: live the IR clear share was 0.0 at 03:10, 07:10, 07:20, 09:10-09:40 and 17:00Z on 05.12., the
# files listed now are fine (17:00 taken at 17:17:49, replaced at 17:22:21). Such a file is not used (CTH_CLEAR_MIN):
# at night / twilight the slot waits for the replacement at most CTH_FIX_S, then takes the neighbouring CTH file (cloud
# tops 10 min older rather than none); only when all near files are broken the nearest is used as before.
CTH_CLEAR_MIN = 0.1
CTH_FIX_S = 8 * 60
# A second kind of broken CTH file (found 06.12.2026, server-v2.49): CTHin202612060330nEU carried a whole scan swath
# 39.5-44.4 N, 19.6 W - 27.5 E (14 % of the pixels) of values far outside the file's valid_range 0..25000 (down to
# -19459, opa 100); k_from_cth read them as "no cloud top" = clear, so Europe's night map showed a straight clear band
# for one image (regional spike 43.8 N 18.5 W, IR clear share .281 -> .323 -> .278). DWD kept that version. read_nc now
# turns values outside valid_range into no data, and a file with more than CTH_BAD_MAX of them counts as broken like
# one without its cloud mask (wait for a replacement at night, else the neighbouring file).
CTH_BAD_MAX = 0.01
# DWD's SIDhr (DNI) files stopped at 07:00Z on 24.11.2026 while the CTH (IR cloud top) files kept coming: sunny Germany
# AND Europe froze on the 07:00Z picture for hours (the app showed a "forecast" that ended in the past). When the
# newest CTH slot is IR_FALLBACK_MS newer than the newest SIDhr slot, the newer slots are made without the DNI: the
# weather model's clear-sky index stands in for it by day and the CTH cloud tops at low sun and night (blended between
# SUN_ELEV and DAY_ELEV as usual). The cloud tops alone were useless by day: 24.11.2026 09:50-10:10Z at 261 DE/AT/CH
# sunshine stations (87 % sunny under thin high cloud) IR-only MAE 0.55-0.62 (bias -0.6), the model 0.13. Such slots
# are never a grid truth (obs_share) and a SIDhr file that arrives later replaces them. SUNNY_IR_FALLBACK=0: off.
IR_FALLBACK = os.environ.get("SUNNY_IR_FALLBACK", "1") != "0"
IR_FALLBACK_MS = 30 * 60_000
# 01.12.2026 08:50-12:10Z: the SIDhr files AND the 10-min CTH files ("nEU", both from the rapid scan) stopped together,
# so the fallback above found no CTH slot and did nothing; once SIDhr came back, everything before 12:10Z was older
# than OBS_KEEP_MS and the app's timeline showed no clouds for its whole past hour (the user saw it). DWD's 15-min
# full-disc files kept coming all along: SIDin<T>FDv3.nc (full disc, 0.05 deg, ~27 MB, uncompressed) with SID (the
# direct irradiance on the level = DNI x sin(elevation)), and CTHin<T>.nc.bz2 (35-63 N / 20 W-28 E). The fallback now
# takes every 10-min slot one of them has (:00 and :30) - the DNI from SID by day, the cloud tops from either CTH file.
# (SIDin<T>DEv3.nc, the same values cut to 5-16 E / 46-57 N, 100 kB, is NOT used: the sunny area reaches beyond it, and
# where it ends the map switched to the IR cloud tops along two straight north-south lines.) SID / sin(elev) is far too
# sunny next to SIDhr (v3 vs v4 retrieval, worst at low sun), hence SIDIN_F, fitted 01.12.2026 on 30.11. + 01.12. (DEv3
# at :00 / :30 vs the DWD sunshine stations, SD_10 of the next 10 min, sun >= 5 deg, 1163 values): MAE / bias at factor
# 1.0 .135 / +.069, 0.7 .101 / +.020, 0.55 .086 / -.005, 0.4 .078 / -.032 - and on the map against SIDhr at 08:00 / 08:30
# / 12:30 the best match too (12:30 mean share .38 vs .39, sunny or not agree .95; FDv3 there = DEv3 exactly). The
# served SIDhr analysis had MAE .070 on those days, the weather model (nwp +10) .163.
SIDIN_RE = r"SIDin(\d{12})FDv3\.nc(?!\.)"
CTH15_RE = r"CTHin(\d{12})\.nc\.bz2"
SIDIN_F = 0.4
# Beyond SIDhr's area (35.5-59.8 N, 13 W-26 E) the Europe map had only EUMETSAT's yes/no cloud mask by day: thin cloud
# counted as overcast there, and a dead-straight edge stood at 26 E all day (audit 10.12.2026: Bucharest and Istanbul
# overcast while the airports reported clear; jump in the shown sun .15-.30 on the line, .03 beside it). DWD's 10-min
# full-disc file SIDin<T>EAv4 (38 S-65 N, 20 W-60 E, 0.025 deg, 12.8 MB, listed ~6 min after SIDhr) has the same DNI
# (10.12. 12:50Z, 1.1 million pixels in both: correlation .997, sunny or not agree .987, also at 23-26 E and at a low
# sun). Every slot takes the newest one at most EXT_MAX_MS old - normally 10 min - as clear-sky index for the pixels
# SIDhr does not have; it also stands in for SIDhr itself in _ir_fallback. SUNNY_EXT=0: off (server-v2.58).
SUNNY_SNOW = os.environ.get("SUNNY_SNOW", "1") != "0"
SNOW_ELEV = 10.0
EXT_RE = r"SIDin(\d{12})EAv4\.nc\.bz2"
EXT_MAX_MS = 30 * 60_000
EXT_BOX = (34.0, 66.0, -20.0, 34.0)  # lat min, lat max, lon min, lon max read from it
SUNNY_EXT = os.environ.get("SUNNY_EXT", "1") != "0"
# sun geometry
SUN_ELEV = 3.0                 # below: no sunshine (the beam is too weak and the retrieval unreliable)
DAY_ELEV = 8.0                 # above: k from DNI alone; between SUN_ELEV and DAY_ELEV it fades into the IR cloud top height
DNI_SUN = 120.0                # WMO sunshine threshold, W/m2
# The map shows clouds vs clear sky, not the sunshine that is left of a low sun: below DISP_ELEV its value is the share
# the sky's k would give at DISP_ELEV. Before (share at the real sun, and k at 15 deg only below DAY_ELEV) every clear
# area turned grey in the late afternoon (no beam > 120 W/m2 below ~8 deg) and yellow again at ~5 deg - Hannover 09.11.
# showed "sunny, overcast, sunny" while the sky stayed clear (WetterOnline's cloud map, DWD station Hannover 0/8).
# The sunshine itself (point "sun", the hours, the verification) still uses the real sun.
DISP_ELEV = 15.0
CS_A = 0.72                    # clear-sky beam transmittance per air mass (fitted to the clearest DWD pixels, 08.11.)
K_MAX = 1.3
# soft threshold: share = clip((DNI - (DNI_SUN - RAMP)) / (2 RAMP)); against SD_10 (replay_sun.py --calib, 08.11., 2467
# station values): RAMP 40 + 3 x 3 mean MAE 0.072, hit 0.929 (RAMP 20-80 within 0.001, 200: MAE 0.22)
RAMP = 40.0
# IR cloud top height (m) -> k: clear below CTH0, cloud above CTH1. Fitted against daytime DNI on 08.11. (scratch replay,
# 320k pixels, server/replay_sun.py --calib): 90 % agreement on sunny / not sunny; recheck in summer (warm ground, other heights for clear sky)
CTH0, CTH1 = 3000.0, 4000.0
# nowcast
FLOW_DOWN = 3                  # optical flow on a ~6 km grid: large-scale motion only
FLOW_SIGMA = 10.0              # flow smoothing (down pixels, ~55 km)
BLUR = 1.2                     # blur sigma (px) at 10 min lead, grows with sqrt(lead)
# ... but only from SHARP_MIN on in full: before 10.11. the first step (+10) was blurred at once and small clouds
# vanished exactly at "now" (a visible break). Now the blur ramps up over the first hour; the old way is the scored
# shadow "satold".
SHARP_MIN = 60
# model shadow (Open-Meteo)
MODEL_DEG, MODEL_BATCH, MODEL_REFRESH_S = 0.1, 2000, 30 * 60
MODEL_START, MODEL_END, MODEL_END_W = 60, 120, 0.5   # satellite weight 1 until +60, 0.5 at +120 (shadow "model")
# verification
LEADS = (10, 30, 60, 90, 120)
VERIFY_DOWN = 1.5              # verification grid = sunny grid / 1.5 = ~2.8 km (the rain verification's ~3 km)
TOL_PX = 3                     # ~9 km position tolerance
# small clouds (29.11.2026, the user again: "small clouds vanish too fast in sunny - Schaefchenwolken can stay all
# day"): every grid row also holds "ss" = [sum f^2, sum o^2, sum f*o] of the share's structure below ~15 km (the share
# minus its blur with SMALL_SIG verification pixels, ~6 km in Germany) in forecast f and analysis o - score_sun.py:
# "kept" (how much small structure the map still shows), "corr" (how much of it is at the right place) and "best"
# (the share of the moved structure worth keeping: what the "sharp" rows say about the blur)
SMALL_SIG = 2.0
# fractions skill score (server-v2.23, 29.11.2026): the 9 km-tolerant CSI rewards blur (section 5 of EVALUATION.md) and
# kept the fix for "too sunny in broken cloud" undecided from 19.11. on (shblur better at every station truth, worse on
# that CSI). Every grid row also holds "fss" = {window width: [sum (Pf - Po)^2, sum Pf^2 + Po^2]} of the sunny
# fraction (share >= SUNNY) in square windows of FSS_N verification pixels (~8 / 20 / 42 km in Germany): a forecast
# that loses the small clouds gets the local sunny fraction wrong and loses there, a slightly misplaced sharp one
# does not lose twice. score_sun.py prints FSS = 1 - sum / sum per window.
FSS_N = (3, 7, 15)
# shadow "keep" (server-v2.22, 29.11.2026, for the same wish): replay 28.11. 07-16Z + 29.11. 07-11Z (replay_sun.py, plain
# advection, 69 runs; score_sun.py small clouds): the real field keeps its small structure ("sharp" kept .97/.95/.95 at
# +60/+90/+120) while the served blur shows .61/.55/.51 of it, and in broken cloud it turns too sunny (station bias
# +.22/+.25/+.21; 7 days live +.06); single small clouds are at the right place for ~30 min only (corr .26 at +30, .11
# at +60, .04 at +120). keep = (1 - KEEP_A) * shblur + KEEP_A * sharp (the blurred share keeps the local sun fraction,
# KEEP_A of the moved small clouds stay visible): with 0.75 kept .77/.75/.73, station MAE .195/.225/.265 (served blur
# .201/.230/.261), broken-cloud bias +.08, grid CSI .86/.78/.71 (.84/.77/.70). Judge live (with the model blend on top,
# as served) after >= 5 daylight days: score_sun.py sat keep satadv sharp shblur pers --hours 120 --broken
KEEP_A = 0.75
# SUNNY_KEEP=1 SERVES "keep" (server-v2.34, 03.12.2026, api-eu first: 5 daylight days of fixed truth 28.11.-02.12., grid
# +120 CSI .80 vs .78, FSS w15 .871 vs .859, eusd / eusy / DE stations better, AT/CH stations -.001..-.01 where the
# analysis reads snow as cloud): every step's share AND map value are the keep mix (the map from the shares at
# DISP_ELEV, mixed alike); the forecast served before (blurred k, + the model blend with SUNNY_NWP) stays scored as
# "satblur". Roll back = remove SUNNY_KEEP from the service's environment.
SUNNY_KEEP = os.environ.get("SUNNY_KEEP", "0") == "1"
SCORE_ELEV = 5.0              # daytime only
MIN_PX = 300                   # fewer daytime pixels: no grid line
SUNNY = 0.5                    # "sunny" = share >= 0.5
# The night map (server-v2.32). On 03.12.2026 the Po valley showed overcast all night under a clear sky (CLM_GATE).
# Nothing measured it, because the grid and station rows are daytime only. Now, where the sun has just reached
# NIGHT_TRUTH_ELEV, the map shown at the last slot with the sun below SUN_ELEV (at most NIGHT_MAX_MS earlier) is checked
# against the sun share now. At sunset it is the other way round: the first night slot against the last one with the
# sun >= NIGHT_TRUTH_ELEV. "Sunny" means a share >= SUNNY. One row per new image and kind (rise / set), with
# NIGHT_BOXES regions in "by": <prefix>sunnight_<day>.jsonl, summed up by score_night.py.
NIGHT_TRUTH_ELEV = 10.0
NIGHT_MAX_MS = 120 * 60_000
NIGHT_BOXES = {"po": (44.3, 46.0, 7.3, 12.8), "de": (47.3, 55.0, 6.0, 15.0), "fr": (43.0, 50.0, -2.0, 7.0),
               "ib": (36.5, 43.5, -9.0, 3.0), "pl": (49.5, 54.5, 15.0, 24.0), "uk": (50.0, 58.5, -8.0, 2.0),
               "alps": (45.8, 47.8, 6.0, 15.0), "balt": (53.0, 59.5, 20.5, 32.0), "east": (43.5, 53.0, 25.5, 32.0),
               "nord": (59.5, 66.8, 4.0, 32.0)}  # lat min, lat max, lon min, lon max
# The night map against the airports (server-v2.36): the sunrise / sunset check above uses the sun as truth, so it sees
# the night map only at its ends. METAR_NIGHT: every slot with the sun below SUN_ELEV at the station, the map shown
# against each METAR (metar_sky: low cloud or fog / clear) taken within 5 min of the slot's scan, for the slot
# METAR_NIGHT_LAG_MS before the newest (the reports come in ~10-30 min late). Phases: dusk (the sun >= SUN_ELEV in the
# 3 h before), dawn (in the 3 h after), night. Rows <prefix>sunmetar_<day>.jsonl, summed up by score_night.py.
METAR_NIGHT = os.environ.get("SUNNY_METAR_NIGHT", "1") != "0"
# Regional spikes on the timeline (server-v2.42, SunVerify._spike): the user saw a cloud the size of Austria appear on
# the Europe map for a moment and vanish (04.12.2026 ~20:57Z); the run was gone, the whole-map change of every run
# normal. Now each run's block changes (monitor.timeline "blk" / "spk", ~100 km blocks on the Europe grid, ~50 km on
# Germany's) are checked. The first rule (in and out >= 0.3) also caught fast moving cloud edges (Bavaria 21:20Z).
# 05.12.2026: the real flickers (CTH files without their cloud mask, see CTH_CLEAR_MIN; Lithuania after a restart)
# had .00-.04 of the change in / out over both steps, narrow cloud bands and drifting open cells in forecast frames
# .22-.42 (the Atlantic at 60 N, Lower Saxony +130 min): 0.5 -> 0.2.
SPIKE_SKIP = 0.2   # flicker: the frames before and after differ in that block by at most this x the change in / out
METAR_NIGHT_LAG_MS = 40 * 60_000
STATION_WAIT_MS = 4 * 3600_000 # station values are 20-110 min behind; give up on a forecast after this
STATION_LAG_MS = 10 * 60_000   # SD_10 stamped T covers (T-10, T]; the satellite slot S scans Germany ~S+5..S+9
# Bad slots: now and then one SIDhr file shows sun almost everywhere (08.11. 14:50Z: DNI > 120 W/m2 on 91 % of Germany,
# 15 % ten minutes before and 29 % after; the stations saw no such thing). A slot whose daytime sun share differs from
# the previous image by more than JUMP_MAX on average is skipped; after JUMP_ACCEPT skipped slots in a row it counts.
JUMP_MAX = 0.35
JUMP_ACCEPT = 2
# The same at night (server-v2.28): the check above looks at the daytime share only, so a bad slot after sunset went
# through. 01.12.2026 17:00Z, 21:10Z and 23:50Z single images showed Germany almost fully overcast (clear part of the
# displayed map 0.36 -> 0.02 -> 0.36; 23:50Z: DWD's CTH file itself read cloud on 99.6 % of its area) and stayed in the
# timeline for three hours. Measured on the displayed share (what the map shows at night) where the sun is below
# SUN_ELEV: mean |change| per 10 min over 20.11.-01.12. p50 .02, p99 .14, largest normal .145; the bad ones .17-.34.
NIGHT_JUMP_MAX = 0.16
ODD_DIAG = 0.04  # a low-sun slot whose shown clear share moves more than this (and by half) keeps its inputs (_slot_diag)
TRUTH_KEEP_MS = 8 * 3600_000
# Low sun: CS_A is fitted to the clearest pixels of an image, but at a low sun the beam through the usual haze is far
# weaker. Where the IR cloud tops said "clear" (07.-09.11., 4 M pixels at sunrise/sunset) the beam was sunny in only
# 26-40 % at 3-9 deg, 55 % at 9-12, 87 % at 12-16, 97 % above 16; k (old model) median 0.2-0.35 below 12 deg, 0.9 above
# 16. So sunrise runs (k from IR = 1) forecast sun for ~5x the area that got it (09.11. morning). The clear beam is
# scaled down by LOW_F at <= LOW_E0, fading out at LOW_E1. The analysis is unaffected (share = f(k * clear_dni) = f(DNI)).
# Germany: switched off (LOW_F_DE = 1, server-v1.79, 20.11.2026). k = DNI / clear_dni was ~3x too high at 3-10 deg,
# and the map (k shown at DISP_ELEV) cleared up every afternoon ~30 min before IR took over and closed again (Germany
# 20.11. clear share 13:30 .28, 14:00 .36, 14:30 .40, 15:00 .19; with 1: .25/.30/.29/.14); the forecast lost the sun of
# a setting sun (live 14.-20.11., valid 13-16 UTC, +60: sunny stations forecast 659 vs observed 988, bias -0.086). The
# satellite's own clear beam at a low sun is not weaker than CS_A says: the 99th percentile of DNI per 2 deg (19./20.11.,
# all of DWD's area) is 1.1-1.3x clear_dni(1) at 2-12 deg in the morning and 0.8-1.0x in the afternoon. Replay 19.+20.11.
# (replay_sun.py, 158 slots, ICON-D2), DWD stations MAE / bias / hit (sunny fc:obs) at +60 and +120, 0.3 -> 1:
#   07-09 UTC  +60 .077/-.033/.927 -> .055/-.016/.950   +120 .065/-.057/.942 -> .052/-.021/.956
#   09-13 UTC  +60 .098/+.028/.903 -> .092/+.015/.909   +120 .131/+.035/.873 -> .109/-.004/.896
#   13-16 UTC  +60 .115/-.083/.893 (x0.28) -> .130/-.028/.873 (x0.83)   +120 .122/-.083/.887 -> .126/-.031/.886
#   all day    +60 .098 -> .094, +120 .116 -> .102; grid CSI +60/+120 .715/.554 -> .755/.604 (13-16 UTC .586/.435 ->
#   .710/.614, sunny area x0.63/0.50 -> 0.89/0.88; 07-09 UTC .332/.152 -> .578/.461)
# (the afternoon's slightly lower station MAE with 0.3 is the hedging of a forecast that drops the sun).
# Europe and the Americas keep 0.3: in the Alps the low sun is behind the mountains, and 0.3 stands in for that.
# Europe replay 20.11. (ICON-EU, DWD + 265 GeoSphere TAWES stations), MAE at +60 / +120, 0.3 -> 1:
#   Austria  07-09 UTC .185/.136 -> .178/.187   13-17 UTC .155/.149 -> .226/.248 (bias -.047 -> +.069)
#   Germany  07-09 UTC .138/.115 -> .095/.088   13-17 UTC .146/.160 -> .140/.158
#   grid CSI +60 07-09 .761 -> .872, 13-16 .833 -> .902, but sunny area x1.10-1.14 in the afternoon
# A clear IR sky scaled down instead (IR_F 0.3 with LOW_F 1) helped the Austrian mornings (+60 .145) but lost in
# Germany (+60 07-09 .066 vs .055) and on the grid. Each instance scores the other value as the shadow
# "lowf03" / "lowf10" (low_f_shadow).
LOW_E0, LOW_E1 = 10.0, 18.0
LOW_F = float(os.environ.get("SUNNY_LOW_F", "0.3"))  # Europe, the Americas, tools (env only for replays)
LOW_F_DE = float(os.environ.get("SUNNY_LOW_F", "1.0"))  # the Germany instance (SunnyDE without an area)
# IR "clear" is a hazy clear: the IR k (k_from_cth, after the fog caps) times IR_F, i.e. a clear IR sky gives the beam
# clear_dni * IR_F (env only for replays, server/replay_sun.py --ir-f; see LOW_F)
IR_F = float(os.environ.get("SUNNY_IR_F", "1.0"))
# Fog and low stratus: their tops are about as warm as the ground, so the IR cloud top height calls them "clear" (CTH
# near 0) and sunny showed full sunshine under fog at sunrise (Stuttgart 09.11.: fog, visibility ~1 km, gauges 0 sun;
# ICON-D2 had 90-100 % low cloud). Where k comes from IR (low sun, night) it is capped by the weather model's low cloud
# cover: k <= 1 - LOWCC_W * low cover. Env only for replays (0 = without).
LOWCC_W = float(os.environ.get("SUNNY_LOWCC_W", "1.0"))
# ... but ICON-EU (the Europe instance's model) misses shallow valley fog: Po valley 20.11.2026 night, METAR LIML / LIMC
# 0500 FG, LIPE 0200 FG VV001, LIPX 0400 FG VV001, ICON-EU low cloud 0-51 % (ICON-D2 100 % at Bologna only), the map
# clear (cloud 0.05). Airport reports - aviationweather.gov's global METAR file, the one the North America instance
# reads - of fog (FG / FZFG, visibility < 1 km) or a ceiling / vertical visibility at or below 300 ft cap the IR k
# around the station: 0 within METAR_FOG_R0 km, no cap beyond METAR_FOG_R1 km (server-v1.79, Europe instance only).
# Scored as the shadow "metfog" (the forecast from the capped k; equal to "sat" when no fog is reported); the served
# map and forecast change only with SUNNY_METAR_FOG=1 (after the shadow has won on foggy mornings).
METAR_URL = "https://aviationweather.gov/data/cache/metars.cache.csv.gz"
METAR_BOX = (34.0, 72.0, -25.0, 45.0)    # lat min, lat max, lon min, lon max
METAR_FOG_R0, METAR_FOG_R1 = 10.0, 20.0  # km
METAR_FOG_AGE_MS = 75 * 60_000           # a report counts for the slots up to this far from its time
METAR_EVERY_S = 600
METAR_FOG_SERVE = os.environ.get("SUNNY_METAR_FOG", "0") == "1"
# Weather-model blend beyond +30 min (scored shadow "satnwp", 17.11.2026): the advected satellite loses skill with the
# lead, the weather model does not, but the raw model is far too sunny (live 7 days: station bias +0.16, grid sunny area
# x1.7) - so the "model" shadows mixed in that bias. Here the model's clear-sky index (Open-Meteo minutely_15
# direct_normal_irradiance / clear_dni) is first quantile-mapped onto the satellite's k at ref, over the whole area
# (the same mapping for every lead), and then mixed into the served share: (1 - w) * sat + w * model, w = 0 until
# NWP_START min, linear to NWP_W120 at +120. NWP_LAG_MS: the satellite slot S shows the sky at ~S+7 min.
# Offline (server/tune_sun.py, 08./15./16.11., 162 runs, ICON-D2 15-min runs as old as they were then, model sampled
# like the live 0.1 deg points), station MAE / hit and grid MAE at +60/+90/+120:
#   sat (served)   .128/.155/.168  hit .874/.851/.841   grid .118/.143/.163  sunny area x1.02/1.04/1.06
#   model raw      .233/.236/.240  hit .763/.760/.754   grid .217/.221/.226  x1.67-1.72 (the live "nwp")
#   model qm alone .140/.152/.161  hit .863/.850/.842   grid .149/.157/.166
#   blend 30/0.55  .124/.143/.152  hit .878/.856/.859   grid .120/.142/.158  x1.02/1.04/1.01
# Weights: w 0.1-0.8 at each lead and five schedules; stations want more model (best w ~0.5-0.6 at +120), the grid less
# (~0.3); 30/0.55 is the best of both. Blending in k instead of the share was as good on the grid but x1.16 too sunny;
# the model's Lagrangian trend added to the advected k (+0.5 / +1.0) was worse (+120 station MAE .176 / .201). Other
# motion fields (flow smoothing 5 / 20, finer flow grid, DIS, mean of 3 pairs, 60 min pair, semi-Lagrangian
# trajectories) all scored within +-0.003 of the served one - the motion is not what limits +60..+120.
# SUNNY_NWP=1 serves it (the map's k is blended alike); the plain advection then stays scored as "satadv".
NWP_START = float(os.environ.get("SUNNY_NWP_START", "30"))
NWP_W120 = float(os.environ.get("SUNNY_NWP_W120", "0.55"))
NWP_LAG_MS = 7 * 60_000
SUNNY_NWP = os.environ.get("SUNNY_NWP", "0") == "1"
# The model's skill today: the corrected model's sun share at ref against the analysis (daylight pixels, mean abs.
# error, median 0.14 in the test). The weight is scaled by clip(1 - (error - NWP_SKILL_A) / NWP_SKILL_B, 0, 1): full
# below 0.10, none above 0.20. Offline that turned the blend's one bad day (08.11.: +120 station MAE .121 -> .133) into
# no harm (.121) and was better on all leads (+60/+90/+120 station .124/.143/.148 hit .877/.855/.874, grid
# .117/.138/.152, sunny area x1.02/1.03/0.96). With ICON-EU (the Europe instance's model; archived runs 3-6 h old)
# the ungated blend was worse on 08.11. (+120 .128 -> .197), gated it helped overall (+120 station .177 -> .161, hit
# .832 -> .867, grid .168 -> .160). ICON-D2-RUC (hourly, not on the local Open-Meteo) was a little better than ICON-D2.
NWP_SKILL_A, NWP_SKILL_B = 0.10, 0.10
# shadow "satkp" (22.11.2026, see SunnyDE.forecast): share of the stationary k in the satellite part, 0 until
# KP_START min, linear to KP_W120 at +120
KP_START = float(os.environ.get("SUNNY_KP_START", "30"))
KP_W120 = float(os.environ.get("SUNNY_KP_W120", "0.5"))
# SUNNY_KP=1 (server-v2.39, Germany instance): satkp SERVED - the moved k mixed with the k that stays where it is, at
# every step (map, points, the model blend on top). Evidence (queue kp, 03./04.12.2026): 264 h at the DWD stations MAE
# +90/+120 .168/.188 vs .170/.189, grid CSI .75/.67 vs .74/.66, FSS w15 .837/.777 vs .830/.771, broken cloud .318/.313
# vs .326/.321; 120 h to 04.12. the same (FSS w15 +120 .774 vs .767, stations .103 vs .106). The old served (moved k
# only) stays scored as the shadow "satmv". Roll back = remove SUNNY_KP from the compose file.
SUNNY_KP = os.environ.get("SUNNY_KP", "0") == "1"
# The Germany instance's weather model (model k, the NWP blend, the fog cap's low cloud) - ICON by name (server-v2.39).
# Until then the requests had no "models" = Open-Meteo's best match per place, and since our own Open-Meteo also keeps
# UKMO UK 2 km (and MET Nordic) for the app (21.11.2026), best match answered with UKMO in a box 49.25-53.75 N,
# 2.25-7.5 E (Benelux, NRW, Saarland, western Rhineland-Palatinate) and MET Nordic north of ~55 N: 04.12.2026 UKMO
# had full sun there under the stratus ICON-D2 and the satellite showed, and the sunny forecast grew a straight-edged
# clear rectangle (edges 7.6 E / 49.4 N) from +60 on. icon_seamless = ICON-D2 here (the same values), ICON-EU / global
# beyond its area or hours.
DE_MODELS = os.environ.get("SUNNY_DE_MODELS", "icon_seamless")


def nwp_weight(lead):
    """Weather-model weight in the "satnwp" blend at a lead (minutes)."""
    return 0.0 if lead <= NWP_START else NWP_W120 * min(1.0, (lead - NWP_START) / max(1e-6, 120.0 - NWP_START))


def quantile_map(src, ref, n=50_000):
    """A function x -> ref's value at x's mid-rank in src (src, ref: 1-d samples of the same pixels), or None when
    there are too few. Mid-ranks keep ties (a model's many k = 0 pixels) at the middle of their range."""
    if len(src) < 500:
        return None
    sel = np.linspace(0, len(src) - 1, min(n, len(src))).astype(np.int64)
    s, r = np.sort(np.asarray(src, np.float32)[sel]), np.sort(np.asarray(ref, np.float32)[sel])
    m = len(s)

    def f(x):
        x = np.asarray(x, np.float32)
        p = np.searchsorted(s, x, side="left") + np.searchsorted(s, x, side="right")
        return np.where(np.isfinite(x), r[np.clip(p // 2, 0, m - 1)], np.nan).astype(np.float32)
    return f


def clear_dni(elev, low_f=None):
    """Clear-sky direct normal irradiance (W/m2) for a solar elevation in degrees (array): Meinel-type
    transmittance CS_A ** (AM ** 0.678) with the Kasten & Young air mass, lowered at a low sun by low_f (default LOW_F).
    Only its shape over elevation matters for the forecast (the index k is divided by it and multiplied back with it at
    the forecast time)."""
    low_f = LOW_F if low_f is None else low_f
    e = np.maximum(np.asarray(elev, np.float32), 0.5)
    am = 1.0 / (np.sin(np.radians(e)) + 0.50572 * (e + 6.07995) ** -1.6364)
    low = low_f + (1.0 - low_f) * np.clip((e - LOW_E0) / (LOW_E1 - LOW_E0), 0.0, 1.0)
    return (1361.0 * CS_A ** (am ** 0.678) * low).astype(np.float32)


def share_from_k(k, elev, low_f=None):
    """Sun share 0..1 from the clear-sky index and the solar elevation (NaN where k is unknown)."""
    s = np.clip((k * clear_dni(elev, low_f) - (DNI_SUN - RAMP)) / (2 * RAMP), 0.0, 1.0)
    return np.where(elev < SUN_ELEV, np.where(np.isfinite(k), 0.0, np.nan), s).astype(np.float32)


def metar_sky(text, vis):
    """The sky of one METAR (its observation part, padded with spaces; vis in statute miles or None) for the night check
    (METAR_NIGHT): 1 = low cloud (a BKN / OVC layer or a vertical visibility at or below 10000 ft, or fog: FG / FZFG,
    visibility below 1 km), 0 = clear (CAVOK, NSC, NCD, SKC, CLR, or FEW / SCT only), None = only higher BKN / OVC
    (cirrus or altostratus may or may not hide the sun) or no sky group."""
    if (vis is not None and vis < 0.62) or re.search(r" [+-]?(FZ)?FG ", text):
        return 1
    layers = [int(h) for h in re.findall(r" (?:BKN|OVC|VV)(\d{3})", text)]
    if layers:
        return 1 if min(layers) <= 100 else None
    if re.search(r" (?:CAVOK|NSC|NCD|SKC|CLR)\b", text) or re.search(r" (?:FEW|SCT)\d{3}", text):
        return 0
    return None


def metar_fog(raw, box=METAR_BOX):
    """{station: (lat, lon, observation time ms, fog, sky)} of the METARs inside box in aviationweather.gov's cache file
    (gzip csv). fog: visibility below 1 km (FG / FZFG when the visibility is missing; not MIFG / BCFG / PRFG / VCFG:
    shallow, patches, nearby; "AUTO 9999 FG" neither), or a BKN / OVC layer or a vertical visibility at or below 300 ft.
    sky: metar_sky."""
    rows = list(csv.reader(gzip.decompress(raw).decode("utf-8", "replace").splitlines()))
    if not rows or rows[0][0] != "raw_text":
        return {}
    col = {name: i for i, name in enumerate(rows[0]) if name not in ("sky_cover", "cloud_base_ft_agl")}
    out = {}
    for r in rows[1:]:
        try:
            lat, lon = float(r[col["latitude"]]), float(r[col["longitude"]])
            if not (box[0] <= lat <= box[1] and box[2] <= lon <= box[3]):
                continue
            t = int(datetime.strptime(r[col["observation_time"]][:19], "%Y-%m-%dT%H:%M:%S")
                    .replace(tzinfo=timezone.utc).timestamp() * 1000)
            vis = r[col["visibility_statute_mi"]].rstrip("+")
            vis = float(vis) if vis else None
        except (ValueError, IndexError, KeyError):
            continue
        text = " " + re.split(r" (?:RMK|TEMPO|BECMG|NOSIG)\b", r[0])[0] + " "  # the observation, not its trend
        fog = ((vis is not None and vis < 0.62)
               or (vis is None and re.search(r" [+-]?(FZ)?FG ", text) is not None)
               or any(int(h) <= 3 for h in re.findall(r" (?:BKN|OVC|VV)(\d{3})", text)))
        sid = r[col["station_id"]]
        if sid not in out or t > out[sid][2]:
            out[sid] = (lat, lon, t, fog, metar_sky(text, vis))
    return out


def k_from_cth(cth):
    """Clear-sky index estimated from the IR cloud top height (m)."""
    return np.clip((CTH1 - cth) / (CTH1 - CTH0), 0.0, 1.0).astype(np.float32)


def cth_clear_share(data):
    """Share of the pixels without a cloud top (CTH 0) in a CTH file, None if it cannot be read (CTH_CLEAR_MIN);
    0.0 when more than CTH_BAD_MAX of its pixels are outside the valid range (a broken swath, see CTH_BAD_MAX)."""
    try:
        _, _, c = read_nc(data, ["CTH"], bad_share=True)
    except Exception:
        return None
    a = c["CTH"]
    if c.get("CTH_bad", 0.0) > CTH_BAD_MAX:
        return 0.0
    ok = np.isfinite(a)
    return float((a[ok] == 0).mean()) if ok.any() else None


def read_nc(data, names, bad_share=False, box=None):
    """(lat, lon, {name: float32 grid with NaN for fill values}) of a (bz2) netCDF3 file with a regular lat/lon grid.
    box: only (lat min, lat max, lon min, lon max) of it.
    Values outside the variable's valid_range are NaN too (unscaled variables only, see CTH_BAD_MAX); bad_share adds
    {name + "_bad": share of such values}."""
    if data[:3] == b"BZh":
        data = bz2.decompress(data)
    f = netcdf_file(io.BytesIO(data), "r", mmap=False)
    lat, lon = np.array(f.variables["lat"][:], np.float64), np.array(f.variables["lon"][:], np.float64)
    out, part = {}, (slice(None), slice(None))
    if box is not None:
        r, c = np.flatnonzero((lat >= box[0]) & (lat <= box[1])), np.flatnonzero((lon >= box[2]) & (lon <= box[3]))
        part = (slice(r[0], r[-1] + 1), slice(c[0], c[-1] + 1))
        lat, lon = lat[part[0]], lon[part[1]]
    for n in names:
        v = f.variables[n]
        a = np.array((v[0] if len(v.shape) == 3 else v[:])[part], np.float32)
        fill = getattr(v, "_FillValue", None)
        if fill is not None:
            a[a == float(fill)] = np.nan
        vr = getattr(v, "valid_range", None)
        if vr is not None and len(vr) == 2 and float(getattr(v, "scale_factor", 1.0)) == 1.0                 and float(getattr(v, "add_offset", 0.0)) == 0.0:
            with np.errstate(invalid="ignore"):
                bad = (a < float(vr[0])) | (a > float(vr[1]))
            if bad_share:
                out[n + "_bad"] = float(bad.mean())
            a[bad] = np.nan
        out[n] = a
    f.close()
    return lat, lon, out


def stamp_ts(stamp):
    return int(datetime.strptime(stamp, "%Y%m%d%H%M").replace(tzinfo=timezone.utc).timestamp() * 1000)


def ts_stamp(ts):
    return datetime.fromtimestamp(ts / 1000, timezone.utc).strftime("%Y%m%d%H%M")


KEEP_RUNS = 3  # runs (10 min apart) whose map frames stay available for tile keys (the app reloads every 5 min)

# sunny for all of Europe (the Europe test instance, server EDITION=eu): DWD's satellite files already cover
# 35.5-59.8 N, 13 W-26 E; the grid is 4 km Web Mercator (~2.6 km on the ground at 50 N: 4x the Germany area's pixels
# for ~11x its area), the weather model (fog cap, shadows) on a 0.25 deg grid from ICON-EU (on the server's disk; the
# fog cap also from ICON-D2, see CLM_GATE).
# Verified against the later analysis on the whole area and at the DWD stations (Germany) - files eusungrid_* and
# eusunstation_* next to the Germany edition's.
# Europe up to 66.8 N and from 25 W (15.11.2026, user: Norway, Sweden, Iceland were missing): DWD's SID / CTH end at
# 59.8 N / 13 W (CTH: 63 N / 20 W); beyond them EUMETSAT's cloud mask fills in (clm_cloud). Further north Meteosat's
# mask has no data (67 N: 40 %, 68 N: 0) - that would need polar-orbiting satellites.
_ex, _ey = merc(np.array([-25.0, 32.0]), np.array([35.6, 66.8]))
EUROPE = {"bbox": (float(_ex[0]), float(_ey[0]), float(_ex[1]), float(_ey[1])), "cell": 4000.0,
          # The model on the whole map (server-v2.59). Until then its box was 36-59.5 N, 12 W-25.5 E, and the fog cap
          # ended on its edges: at night and in the morning stratus was cut off dead straight at 25.5 E (Baltic states to
          # Romania), 59.5 N (Scandinavia) and 12 W. Nights 08.-10.12.2026, hourly SYNOP cover outside the old box:
          # overcast shown cloudy .84 -> .96 (n 3086), clear shown clear .70 -> .65 (n 1239).
          "model": {"lats": (35.5, 67.0), "lons": (-25.0, 32.0), "deg": 0.25, "models": "icon_eu",
                    "low_models": "icon_seamless"}, "prefix": "eu", "clm": True}  # low cloud: see CLM_GATE (v2.37)
CLM_WMS = "https://view.eumetsat.int/geoserver/wms"   # EUMETView, public (no account), PNG maps of MSG products
CLM_CAPS = "https://view.eumetsat.int/geoserver/msg_fes/clm/ows?service=WMS&version=1.3.0&request=GetCapabilities"
CLM_BOX, CLM_DEG = (-25.0, 35.5, 32.0, 67.5), 0.04     # lon0, lat0, lon1, lat1
# The cloud mask also checks DWD's cloud tops (server-v2.31, Europe instance; Germany from v2.37). CTHin...nEU is a one-channel product
# ("cloud_top_height_FCI_IR10.5"): it reads cold clear ground at night as a cloud and puts the top where the
# temperature profile is as cold. Po valley 03.12.2026 night: CTH 4.5-5 km on 85 % of the valley; EUMETSAT's
# multi-channel mask 91 % clear; the airports' ceilometers NCD; the first sun's DNI 1.8-2.7x clear sky at Piacenza,
# Verona and Bologna. The map and the morning forecast showed overcast (user, Piacenza, 08:30 local). The CTH k now
# counts as clear where the mask says clear. The fog cap comes after it and still catches the fog the mask misses
# (Linate FZFG). Test: the last IR-only slot before sunrise (or the first after sunset) held until the first (or last)
# DNI-only slot with the sun >= 10 deg, at most 120 min apart, sunny yes/no. 02.12. sunrise, 01. + 02.12. sunset.
# Accuracy, served (CTH + ICON-EU cap) -> gated:
#   Europe  rise .713 -> .750  set .751 -> .783  (sunny area x0.46 -> 0.91, x0.59 -> 0.90)
#   Po      rise .245 -> .761  set .155 -> .727  (the mask alone .823 / .840)
#   France  .725 -> .766 / .837 -> .842   Iberia .575 -> .641 / .675 -> .708   Poland .517 -> .597 / .611 -> .689
#   Germany .926 -> .913 / .816 -> .819   UK .847 -> .855 / .896 -> .898   Alps .562 -> .541 / .562 -> .581
# The fog cap's ICON-EU was the other half of it: 100 % low cloud at Piacenza all night, ICON-D2 0 (the sky clear). The
# Europe instance now caps with the lower of ICON-EU and icon_seamless (= ICON-D2 in its area, ICON-EU beyond:
# SunModel low_models): fog only where both models have it. Gated, ICON-EU cap -> ICON-D2 alone -> the lower of both:
#   Europe  rise .750 / .753 / .750   set .783 / .791 / .788
#   Po      rise .761 / .657 / .795   set .727 / .855 / .860
#   Germany rise .913 / .936 / .915   set .819 / .844 / .845   Poland .597 / .634 / .588, .689 / .698 / .686
# Served now: Europe rise .713 -> .750, set .751 -> .788; Po .245 -> .795, .155 -> .860.
# server-v2.37 (04.12.2026): icon_seamless alone, the gate in Germany too, the fog cap also at dusk. The first live
# sunset rows (03.12.) showed the night map far too sunny where low stratus lay (Poland: sunny area x13, Germany x2.5):
# the mask misses stratus at night, DWD's CTH reads it as clear (below CTH0), and the cap was off at dusk. Against the
# airports (METAR_NIGHT; replay 02.12. 12Z - 04.12. 07:30Z, 763 stations, 38911 night reports, balanced accuracy, low
# cloud hit / clear hit), the "both models" rule missed much of the stratus:
#   Europe  served .697 (.70 / .70)  ->  gate + icon_seamless cap, also at dusk  .738 (.80 / .68)
#           dusk .731 -> .758, night .687 -> .730, dawn .708 -> .751
#   Germany .515 -> .586 (the Germany instance, no gate: .556)  France .521 -> .568  UK .781 -> .818  Alps .580 -> .675
#   Poland .829 -> .838  Iberia .615 -> .614  Po .512 -> .512 (both miss the Po airports' fog: cloud hit .04)
# Sunrise / sunset against the sun (as above), the lower of both -> icon_seamless alone: Europe 03.12. rise .738 -> .748,
# 01. / 02. / 03.12. set +.002 / +.002 / +.001 (02.12. rise +.003); Po -.015 / -.138 (02.12. rise: ICON-D2's false
# fog), sets -.012 / 0 / -.004. Germany box with the gate, Germany instance (cth + ICON-D2) -> gated: rise 02. / 03.12.
# .924 -> .936, .896 -> .908, set 01. / 02. / 03.12. .777 -> .783, .893 -> .904, .943 -> .936, airports .556 -> .586.
# Tried and left out: the last daylight k held into the night for 6 h (-.002 on top; dusk +.002, UK -.016), and a fog
# signal of EUMETSAT's Fog / Low Clouds RGB (BTD 10.8 - 3.9 >= 2..4 K as cloud: low cloud hit up to .96 but clear hit
# .23 - .46; as a veto of the model fog where BTD < 0.5..2 K: -.001 .. -.002).
CLM_GATE = os.environ.get("SUNNY_CLM_GATE", "1") != "0"
CLM_GATE_MS = 20 * 60_000      # the mask image nearest the slot's scan (slot T ~T+7 min, mask image C ~C+11), at most
CLM_KEEP_MS = OBS_KEEP_MS      # mask images kept for late slots
CLM_EVERY_S = 180              # image T is listed ~T+18 min: in the cache by ~T+21
# Without a mask the gate was skipped, and DWD's false cloud over cold clear ground came back for that one slot: a
# large cloud for one frame (04.12.2026 21:10Z over the Baltic states, slot taken right after a restart with the mask
# cache still empty - the user had seen such a cloud over Austria at ~20:57Z). Now an older mask (up to CLM_STALE_MS;
# a 15 / 30 min older one scored as well at sunset, see CLM_GATE) is used before none, and after a start the slot loop
# waits for the first mask and the weather model's low cloud (READY_WAIT_S; without the model there is no fog cap).
CLM_STALE_MS = 75 * 60_000
READY_WAIT_S = (150, 360)      # at most: the mask, the model


def clm_latest(fetch):
    """Time (ms) of EUMETSAT's newest cloud mask image on EUMETView, or None. From the layer's own capabilities (~7 kB):
    EUMETView answers a GetMap for a time it does not have yet with its nearest image (nearestValue), so asking by the
    clock filed the image 15 min older under the newer time, about one fetch in five (04.12.2026: image T is listed
    ~T+18 min)."""
    m = re.search(rb'<Dimension name="time"[^>]*>[^<]*/(\d{4}-\d\d-\d\dT\d\d:\d\d)', fetch(CLM_CAPS, timeout=25))
    if m is None:
        return None
    return int(datetime.strptime(m.group(1).decode(), "%Y-%m-%dT%H:%M").replace(tzinfo=timezone.utc).timestamp() * 1000)


def clm_cloud(fetch, t):
    """EUMETSAT's MSG cloud mask image of time t (ms, one that clm_latest lists) as the cloud fraction on a regular
    lat/lon grid: (lat ascending, lon, float32 1 = cloud / 0 = clear / NaN = no data, t), or None."""
    lon0, lat0, lon1, lat1 = CLM_BOX
    w, h = int(round((lon1 - lon0) / CLM_DEG)), int(round((lat1 - lat0) / CLM_DEG))
    iso = time.strftime("%Y-%m-%dT%H:%M:00.000Z", time.gmtime(t / 1000))
    url = (f"{CLM_WMS}?service=WMS&version=1.3.0&request=GetMap&layers=msg_fes:clm&styles=&crs=EPSG:4326"
           f"&bbox={lat0},{lon0},{lat1},{lon1}&width={w}&height={h}&format=image/png&time={iso}")
    a = np.asarray(Image.open(io.BytesIO(fetch(url, timeout=25))).convert("RGBA"))
    data = a[..., 3] > 128
    if data.mean() < 0.2:
        return None
    cloud = data & (a[..., 0] > 200) & (a[..., 1] > 200) & (a[..., 2] > 200)   # white = cloud; green / blue = clear
    frac = np.where(data, cloud.astype(np.float32), np.nan)[::-1]
    return lat0 + (np.arange(h) + 0.5) * CLM_DEG, lon0 + (np.arange(w) + 0.5) * CLM_DEG, frac, t


class SunGrid:
    """The sunny grid: a Web Mercator box (default GermanyDwd's at twice its cell size; EUROPE: see there)."""

    def __init__(self, bbox=GermanyDwd.BBOX, cell=CELL):
        self.BBOX, self.cell = bbox, cell
        x0, y0, x1, y1 = self.BBOX
        self.nx, self.ny = int(round((x1 - x0) / cell)), int(round((y1 - y0) / cell))
        xs = x0 + (np.arange(self.nx) + 0.5) * cell
        ys = y1 - (np.arange(self.ny) + 0.5) * cell
        lon = xs / WORLD * 180.0
        lat = np.degrees(2 * np.arctan(np.exp(ys / WORLD * np.pi)) - np.pi / 2)
        self.lat, self.lon = (a.astype(np.float32) for a in np.meshgrid(lat, lon, indexing="ij"))
        self.gx, self.gy = np.meshgrid(np.arange(self.nx, dtype=np.float32), np.arange(self.ny, dtype=np.float32))
        self.maps = {}  # source grid -> (crop rows, crop cols, remap tables)

    def to_pixels(self, x, y):
        x0, _, _, y1 = self.BBOX
        return (np.asarray(x) - x0) / self.cell - 0.5, (y1 - np.asarray(y)) / self.cell - 0.5

    def elev(self, ts):
        return sun_elevation(ts, self.lat, self.lon).astype(np.float32)

    def regrid(self, lat, lon, a, sigma=(0.0, 0.0)):
        """A field on a regular lat/lon grid onto the sunny grid (bilinear; optional blur in source pixels first, so a
        finer source is averaged rather than sampled)."""
        key = (lat[0], lat[-1], len(lat), lon[0], lon[-1], len(lon))
        if key not in self.maps:
            dlat, dlon = (lat[-1] - lat[0]) / (len(lat) - 1), (lon[-1] - lon[0]) / (len(lon) - 1)
            fy, fx = (self.lat - lat[0]) / dlat, (self.lon - lon[0]) / dlon
            r0, r1 = max(int(np.floor(fy.min())) - 3, 0), min(int(np.ceil(fy.max())) + 4, len(lat))
            c0, c1 = max(int(np.floor(fx.min())) - 3, 0), min(int(np.ceil(fx.max())) + 4, len(lon))
            self.maps[key] = (slice(r0, r1), slice(c0, c1), (fx - c0).astype(np.float32), (fy - r0).astype(np.float32))
        rows, cols, mx, my = self.maps[key]
        crop = np.ascontiguousarray(a[rows, cols], np.float32)
        valid = np.isfinite(crop)
        filled = np.where(valid, crop, 0.0).astype(np.float32)
        w = valid.astype(np.float32)
        if sigma[0] or sigma[1]:
            filled = cv2.GaussianBlur(filled, (0, 0), sigmaX=sigma[0] or 0.01, sigmaY=sigma[1] or 0.01)
            w = cv2.GaussianBlur(w, (0, 0), sigmaX=sigma[0] or 0.01, sigmaY=sigma[1] or 0.01)
        v = cv2.remap(filled, mx, my, cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT, borderValue=0)
        n = cv2.remap(w, mx, my, cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT, borderValue=0)
        return np.where(n > 0.5, v / np.maximum(n, 1e-6), np.nan).astype(np.float32)


def _move(a, mx, my):
    """a moved along the flow (cv2.remap at mx / my). Where the source lies outside the grid the pixel keeps its own
    value (persistence): the old BORDER_REPLICATE took the edge row at the trajectory's column, which slides along the
    edge from one lead to the next - at the Europe grid's north edge (66.8 N) and west edge (25 W) the forecast frames
    showed diagonal clear / cloud streaks that flipped every 10 min (07.12.2026: about half of the day's regional
    "spikes", 66-67 N and 25 W at +90..+140 min)."""
    v = cv2.remap(a, mx, my, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
    h, w = a.shape
    out = (mx < 0) | (mx > w - 1) | (my < 0) | (my > h - 1)
    return np.where(out, a, v).astype(a.dtype) if out.any() else v


def fill_nan(a, sigma=15.0):
    """Unknown pixels from their surroundings (normalised blur), what stays unknown -> 0.5."""
    ok = np.isfinite(a)
    if ok.all():
        return a
    w = cv2.GaussianBlur(ok.astype(np.float32), (0, 0), sigma)
    v = cv2.GaussianBlur(np.where(ok, a, 0).astype(np.float32), (0, 0), sigma)
    return np.where(ok, a, np.where(w > 1e-3, v / np.maximum(w, 1e-3), 0.5)).astype(np.float32)


class SunModel:
    """Weather model sunshine share (Open-Meteo minutely_15 sunshine_duration / 900 s) on a 0.1 deg grid over the
    shown area, for the "model" and "nwp" shadows."""

    def __init__(self, grid, url, available, log, lats=(46.0, 56.0), lons=(2.0, 19.0), deg=MODEL_DEG, models=None,
                 low_models=None):
        """low_models: Open-Meteo models for the low cloud cover in place of models' (the fog cap, see CLM_GATE)."""
        self.grid, self.url, self.available, self.log = grid, url, available, log
        self.deg, self.models, self.low_models = deg, models, low_models
        self.lock = threading.Lock()
        self.times = self.share = None   # (T,) ms at the middle of each 15 min interval; (T, nlat, nlon)
        self.low_times = self.low = None  # hourly low cloud cover 0..1 (T, nlat, nlon), for fog under "clear" IR
        self.dni = None                   # direct normal irradiance W/m2 (T, nlat, nlon), same times as share (NWP blend)
        self.at = 0.0
        self.lats = np.arange(lats[0], lats[1] + 1e-6, deg)
        self.lons = np.arange(lons[0], lons[1] + 1e-6, deg)
        self.points = None
        self.maps = (((grid.lon - self.lons[0]) / deg).astype(np.float32),
                     ((grid.lat - self.lats[0]) / deg).astype(np.float32))
        # server-v2.06: the grid's pixels outside the model's box get NaN, not the box's edge values: replicated, they
        # drew straight stripes into the sunny map west of 12 W and north of 59.5 N (Europe, 26.11.2026)
        self.covers = ((self.maps[0] >= 0) & (self.maps[0] <= len(self.lons) - 1)
                       & (self.maps[1] >= 0) & (self.maps[1] <= len(self.lats) - 1))

    def refresh(self, inside, past_steps=4, forecast_steps=14):
        if not self.available() or time.time() - self.at < MODEL_REFRESH_S:
            return 0
        la, lo = (v.ravel() for v in np.meshgrid(self.lats, self.lons, indexing="ij"))
        if self.points is None:  # only where the map shows sunny (plus a margin)
            near = cv2.dilate((inside > 0).astype(np.uint8), np.ones((15, 15), np.uint8))
            col, row = (np.round(v).astype(int) for v in self.grid.to_pixels(*merc(lo, la)))
            ok = (col >= 0) & (col < self.grid.nx) & (row >= 0) & (row < self.grid.ny)
            ok[ok] = near[row[ok], col[ok]] > 0
            self.points = np.flatnonzero(ok)
        la, lo = la[self.points], lo[self.points]
        times, vals, low_times, low = None, None, None, None
        for i in range(0, len(la), MODEL_BATCH):
            body = urllib.parse.urlencode({
                "latitude": ",".join(f"{v:.2f}" for v in la[i:i + MODEL_BATCH]),
                "longitude": ",".join(f"{v:.2f}" for v in lo[i:i + MODEL_BATCH]),
                "minutely_15": "sunshine_duration,direct_normal_irradiance", "past_minutely_15": str(past_steps),
                "forecast_minutely_15": str(forecast_steps),
                "hourly": "cloud_cover_low", "past_hours": str(past_steps // 4 + 2),
                "forecast_hours": str(forecast_steps // 4 + 2), "timeformat": "unixtime",
                **({"models": self.models} if self.models else {})}).encode()
            req = urllib.request.Request(f"{self.url}/v1/forecast", data=body,
                                         headers={"Content-Type": "application/x-www-form-urlencoded"})
            with urllib.request.urlopen(req, timeout=600) as r:
                d = json.loads(r.read())
            d = d if isinstance(d, list) else [d]
            if times is None:
                times = np.array(d[0]["minutely_15"]["time"], np.int64) * 1000 - 450_000  # value = previous 15 min
                vals = np.zeros((len(times), len(la)), np.float32)
                dni = np.full((len(times), len(la)), np.nan, np.float32)
            if low_times is None:
                low_times = np.array(d[0]["hourly"]["time"], np.int64) * 1000  # instantaneous value at the full hour
                low = np.full((len(low_times), len(la)), np.nan, np.float32)
            for j, e in enumerate(d):
                vals[:, i + j] = [min(1.0, (v or 0.0) / 900.0) for v in e["minutely_15"]["sunshine_duration"]]
                if e["minutely_15"].get("direct_normal_irradiance"):
                    dni[:, i + j] = [np.nan if v is None else v for v in e["minutely_15"]["direct_normal_irradiance"]]
                low[:, i + j] = [np.nan if v is None else v / 100.0 for v in e["hourly"]["cloud_cover_low"]]
            if self.low_models:
                body = urllib.parse.urlencode({
                    "latitude": ",".join(f"{v:.2f}" for v in la[i:i + MODEL_BATCH]),
                    "longitude": ",".join(f"{v:.2f}" for v in lo[i:i + MODEL_BATCH]),
                    "hourly": "cloud_cover_low", "past_hours": str(past_steps // 4 + 2),
                    "forecast_hours": str(forecast_steps // 4 + 2), "timeformat": "unixtime",
                    "models": self.low_models}).encode()
                req = urllib.request.Request(f"{self.url}/v1/forecast", data=body,
                                             headers={"Content-Type": "application/x-www-form-urlencoded"})
                with urllib.request.urlopen(req, timeout=600) as r:
                    d2 = json.loads(r.read())
                for j, e in enumerate(d2 if isinstance(d2, list) else [d2]):
                    v2 = [np.nan if v is None else v / 100.0 for v in e["hourly"]["cloud_cover_low"]]
                    if len(v2) == len(low_times):  # these models' (NaN: models')
                        v2 = np.array(v2, np.float32)
                        low[:, i + j] = np.where(np.isfinite(v2), v2, low[:, i + j])
        share = np.full((len(times), len(self.lats) * len(self.lons)), np.nan, np.float32)
        share[:, self.points] = vals
        share = share.reshape(len(times), len(self.lats), len(self.lons))
        dni_g = np.full((len(times), len(self.lats) * len(self.lons)), np.nan, np.float32)
        dni_g[:, self.points] = dni
        dni_g = dni_g.reshape(len(times), len(self.lats), len(self.lons))
        low_g = np.full((len(low_times), len(self.lats) * len(self.lons)), np.nan, np.float32)
        low_g[:, self.points] = low
        low_g = low_g.reshape(len(low_times), len(self.lats), len(self.lons))
        with self.lock:
            self.times, self.share, self.dni = times, share, dni_g
            self.low_times, self.low = low_times, low_g
        self.at = time.time()
        return len(la)

    def field(self, ts, what="share"):
        """Model sunshine share ("share"), low cloud cover ("low", 0..1) or direct normal irradiance ("dni", W/m2) on
        the sunny grid at ts (NaN outside the model's box); None outside its times."""
        with self.lock:
            times, share = {"share": (self.times, self.share), "low": (self.low_times, self.low),
                            "dni": (self.times, self.dni)}[what]
        if share is None or not times[0] <= ts <= times[-1]:
            return None
        k = min(int(np.searchsorted(times, ts, side="right")) - 1, len(times) - 2)
        f = (ts - times[k]) / (times[k + 1] - times[k])
        m = ((1 - f) * share[k] + f * share[k + 1]).astype(np.float32)
        v = cv2.remap(fill_nan(m, 3.0), *self.maps, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
        return np.where(self.covers, v, np.nan).astype(np.float32)


class SunStations:
    """DWD 10-minute station sunshine duration (SD_10, hours per 10 min -> share = SD_10 * 6), read politely like
    gauges.GaugeDrizzle: one listing request every gauges.LIST_EVERY_S shows which files changed, only those are read,
    gauges.PACE_S apart per worker, stopping after gauges.MAX_ERRORS failures in a row, with an overall deadline."""

    def __init__(self, fetch, log):
        self.fetch, self.log = fetch, log
        self.lock = threading.Lock()
        self.stations = {}  # id -> (lat, lon)
        self.values = {}    # id -> {end time ms: share}
        self.errors = 0
        self.seen, self.listed_day = {}, None

    def _station_list(self):
        text = self.fetch(f"{SOLAR}zehn_now_sd_Beschreibung_Stationen.txt", timeout=60).decode("latin-1")
        recent = time.strftime("%Y%m%d", time.gmtime(time.time() - 3 * 86400))
        out = {}
        for line in text.splitlines()[2:]:
            p = line.split()
            if len(p) >= 6 and p[0].isdigit() and p[2] >= recent:
                out[p[0]] = (float(p[4]), float(p[5]))
        return out

    def _read_one(self, sid):
        if self.errors >= gauges.MAX_ERRORS:
            return None
        time.sleep(gauges.PACE_S)
        try:
            z = zipfile.ZipFile(io.BytesIO(self.fetch(f"{SOLAR}10minutenwerte_SOLAR_{sid}_now.zip", timeout=30, tries=1)))
            rows = z.read(z.namelist()[0]).decode("latin-1").splitlines()
            self.errors = 0
        except Exception:
            self.errors += 1
            return None
        k = [h.strip() for h in rows[0].split(";")].index("SD_10")
        vals = {}
        for r in rows[1:]:
            p = r.split(";")
            try:
                v = float(p[k])
                if v >= 0:
                    vals[stamp_ts(p[1].strip())] = min(1.0, v * 6.0)
            except (ValueError, IndexError):
                continue
        return vals

    def poll(self):
        if time.strftime("%Y%m%d") != self.listed_day:
            self.stations, self.listed_day = self._station_list(), time.strftime("%Y%m%d")
        text = self.fetch(SOLAR, timeout=60).decode("latin-1")
        stamps = {sid: s for sid, s in re.findall(r'SOLAR_(\d{5})_now\.zip</a>\s+(\S+ \S+)', text) if sid in self.stations}
        todo = [sid for sid, s in stamps.items() if self.seen.get(sid) != s]
        if not todo:
            return 0
        self.errors = 0
        pool = ThreadPoolExecutor(gauges.WORKERS)
        futs = {pool.submit(self._read_one, sid): sid for sid in todo}
        got = {}
        try:
            for f in as_completed(futs, timeout=gauges.READ_DEADLINE_S):
                if f.result() is not None:
                    got[futs[f]] = f.result()
        except TimeoutError:
            pass
        pool.shutdown(wait=False, cancel_futures=True)
        cut = time.time() * 1000 - TRUTH_KEEP_MS
        with self.lock:
            for sid, vals in got.items():
                d = self.values.setdefault(sid, {})
                d.update({t: v for t, v in vals.items() if t >= cut})
                for t in [t for t in d if t < cut]:
                    del d[t]
        self.seen.update({sid: stamps[sid] for sid in got})
        return len(got)

    def truth(self, end_ts):
        """{id: share} of the stations that reported the 10 min ending at end_ts."""
        with self.lock:
            return {sid: v[end_ts] for sid, v in self.values.items() if end_ts in v}

    def newest(self):
        with self.lock:
            ends = [max(v) for v in self.values.values() if v]
        return int(np.median(ends)) if ends else 0

    def loop(self):
        while True:
            started = time.time()
            try:
                n = self.poll()
                if n:
                    self.log(f"[{datetime.now():%H:%M:%S}] sunny: {n} station files in {time.time() - started:.0f}s")
            except Exception as e:
                self.log(f"sunny stations: {e}")
            time.sleep(max(30.0, gauges.LIST_EVERY_S - (time.time() - started)))


GEOSPHERE = "https://dataset.api.hub.geosphere.at/v1/station/current/tawes-v1-10min"
SMN_ITEMS = "https://data.geo.admin.ch/api/stac/v1/collections/ch.meteoschweiz.ogd-smn/items?limit=100"
# Swiss stations are one file each (~395 SwissMetNet items): read every 5 min day and night that was ~46k requests a
# day for values that change every 10 min and are 0 at night. Now (server-v1.79, 20.11.2026) every CH_EVERY_S, only
# while the sun is above CH_SUN_ELEV somewhere in CH_BOX (Switzerland + Austria), and never again on a day for a
# station whose file has no sunshine column. The values only feed the verification (station truth, daytime only).
CH_EVERY_S = 570               # ~10 min (a little less, so that a 300 s polling loop takes every second round)
CH_BOX = (45.8, 49.1, 5.9, 17.2)  # lat min, lat max, lon min, lon max
CH_SUN_ELEV = -2.0             # deg: a small margin before sunrise / after sunset
NETWORK_LIVE_MS = 2 * 3600_000 # EuSunStations.newest: a network whose newest value is this far behind is skipped


class EuSunStations(SunStations):
    """The Europe instance's station truth: the DWD stations plus Austria (GeoSphere TAWES, open data CC BY 4.0: "SO",
    sunshine seconds in the last 10 min) and Switzerland (MeteoSwiss SwissMetNet open data, source MeteoSwiss:
    "sre000z0", sunshine minutes in 10 min). Ids "AT:<id>" / "CH:<abbr>". The timestamps are taken as the END of the
    10 min like DWD's SD_10 (to be checked against the satellite analysis once a few days exist)."""

    def __init__(self, fetch, log):
        super().__init__(fetch, log)
        self.at_ids, self.ch_items, self.extra_day = [], {}, None
        self.ch_at, self.ch_nosun = 0.0, set()  # last Swiss round (time.time()); stations without sunshine today

    @staticmethod
    def _ch_daylight(ts_ms):
        """True while the sun is above CH_SUN_ELEV somewhere in CH_BOX."""
        lat0, lat1, lon0, lon1 = CH_BOX
        la, lo = np.meshgrid(np.linspace(lat0, lat1, 3), np.linspace(lon0, lon1, 5), indexing="ij")
        return float(np.max(sun_elevation(ts_ms, la, lo))) > CH_SUN_ELEV

    def _extra_lists(self):
        d = json.loads(self.fetch(f"{GEOSPHERE}/metadata", timeout=60))
        at = {f"AT:{x['id']}": (float(x["lat"]), float(x["lon"])) for x in d.get("stations", []) if x.get("is_active")}
        ch, url = {}, SMN_ITEMS
        while url:
            j = json.loads(self.fetch(url, timeout=60))
            for f in j.get("features", []):
                lon, lat = f["geometry"]["coordinates"][:2]
                href = next((a["href"] for k, a in f["assets"].items() if k.endswith("_t_now.csv")), None)
                if href:
                    ch[f"CH:{f['id']}"] = (float(lat), float(lon), href)
            url = next((l["href"] for l in j.get("links", []) if l.get("rel") == "next"), None)
        return at, ch

    def _poll_extra(self):
        if time.strftime("%Y%m%d") != self.extra_day:
            at, ch = self._extra_lists()
            self.at_ids, self.ch_items, self.extra_day = [k[3:] for k in at], ch, time.strftime("%Y%m%d")
            self.ch_nosun = set()
            with self.lock:
                self.stations.update(at)
                self.stations.update({k: v[:2] for k, v in ch.items()})
        got = {}
        # Austria: the current 10 min of every station in one request
        d = json.loads(self.fetch(f"{GEOSPHERE}?parameters=SO&station_ids={','.join(self.at_ids)}", timeout=60))
        # stations that are behind make the answer list several times; each data array is aligned with them
        ts = [int(datetime.fromisoformat(x).timestamp() * 1000) for x in d.get("timestamps", [])]
        for f in d.get("features", []):
            vals = {t: min(1.0, v / 600.0) for t, v in zip(ts, f["properties"]["parameters"]["SO"]["data"])
                    if v is not None and v >= 0}
            if vals:
                got[f"AT:{f['properties']['station']}"] = vals
        # Switzerland: one small file per station (today's 10-min values), see CH_EVERY_S
        now = time.time()
        ch_due = now - self.ch_at >= CH_EVERY_S and self._ch_daylight(now * 1000)
        if ch_due:
            self.ch_at = now
        for sid, (_, _, href) in (self.ch_items.items() if ch_due else ()):
            if sid in self.ch_nosun:
                continue
            time.sleep(0.2)
            try:
                rows = self.fetch(href, timeout=30, tries=1).decode("latin-1").splitlines()
            except Exception:
                continue
            head = rows[0].split(";")
            if "sre000z0" not in head:
                if len(head) > 3:  # a real header without sunshine (not an error page)
                    self.ch_nosun.add(sid)
                continue
            k = head.index("sre000z0")
            vals = {}
            for r in rows[-30:]:  # the last ~5 h
                p = r.split(";")
                try:
                    vals[int(datetime.strptime(p[1], "%d.%m.%Y %H:%M").replace(tzinfo=timezone.utc).timestamp() * 1000)] =                         min(1.0, float(p[k]) / 10.0)
                except (ValueError, IndexError):
                    continue
            if vals:
                got[sid] = vals
        cut = time.time() * 1000 - TRUTH_KEEP_MS
        with self.lock:
            for sid, vals in got.items():
                dd = self.values.setdefault(sid, {})
                dd.update({tt: v for tt, v in vals.items() if tt >= cut})
                for tt in [tt for tt in dd if tt < cut]:
                    del dd[tt]
        return len(got)

    def poll(self):
        n = super().poll()
        try:
            n += self._poll_extra()
        except Exception as e:
            self.log(f"sunny stations AT/CH: {e}")
        return n

    @staticmethod
    def network(sid):
        return sid[:2] if sid[:3] in ("AT:", "CH:") else "DE"

    def newest(self):
        """The newest 10-min end that EVERY live network has reached (min over DE / AT / CH of each one's median newest
        end; a network with nothing in NETWORK_LIVE_MS does not hold the others back). Until 27.11.2026 this was the
        median over all stations: Austria's ~265 stations (GeoSphere, ~10 min late) outnumber the ~60 DWD ones (files
        ~20-40 min late) and the Swiss ones (read every ~10 min), so a run was scored before DWD / MeteoSwiss had its
        end - the Europe station rows were Austria alone (26.11.: Austria overcast all day -> MAE 0.002)."""
        with self.lock:
            ends = {}
            for sid, v in self.values.items():
                if v:
                    ends.setdefault(self.network(sid), []).append(max(v))
        if not ends:
            return 0
        top = max(max(e) for e in ends.values())
        live = [int(np.median(e)) for e in ends.values() if top - max(e) <= NETWORK_LIVE_MS]
        return min(live)


class SunVerify:
    """Scores every forecast run against the later SID analysis (grid) and the DWD stations (point).
    Also at the stations: the analysis itself, variant "ana" at lead 0 (how well the satellite image says "sun or not"
    where a gauge measures it - the ceiling for every forecast; rows of their own in score_sun.py).
    The forecasts waiting for their truth are kept on disk (fcverify.Pending) and a run is taken only once, also across
    restarts (last_ref): before 10.11. a restart lost them, and the last hour's runs were made again from the reloaded
    images (the first of them without motion) and replaced the real rows. log_dir given (replays): memory only."""

    def __init__(self, sun, stations, log, log_dir=None, prefix="", stations_only=False, group=None,
                 lag_ms=STATION_LAG_MS):
        """stations_only: a second station truth for the same runs (synop.SynopFeed.sky for all of Europe, 16.11.2026)
        - its own station rows (<prefix>sunstation_*), no grid rows and no timeline (the main verifier writes those).
        group: station id -> group name (e.g. the country); station rows then also hold "by" = {group: [n, sum |error|,
        sum error, hits]} so score_sun.py --by can tell where a variant wins or loses (19.11.2026: against SYNOP cover
        persistence beat every forecast Europe-wide, and the all-stations mean cannot say where).
        lag_ms: the station truth for valid time v is stations.truth(v + lag_ms) (DWD SD_10: 10 min; SYNOP hourly
        sunshine duration, synop.HourlySun: 30 min = the forecast at the middle of the hour the minutes are summed over)."""
        self.sun, self.stations, self.log, self.prefix = sun, stations, log, prefix
        self.lag_ms = lag_ms
        self.group = group
        self.stations_only = stations_only
        self._pix, self._pix_n = None, -1
        self.persist = log_dir is None
        self.log_dir = log_dir or LOG_DIR
        g = sun.grid
        self.shape = (int(round(g.nx / VERIFY_DOWN)), int(round(g.ny / VERIFY_DOWN)))  # cv2 (w, h)
        # (variant, ref, lead) -> g: share on the verification grid (uint8, x 250, 255 = unknown)
        self.pending = Pending(prefix + "sungrid" if self.persist else None)
        # (variant, ref, lead) -> sid, v: station ids and the forecast share there
        self.spending = Pending(prefix + "sunstation" if self.persist else None)
        self.done_ref = None
        self.last_file = os.path.join(self.log_dir, "pending", prefix + "sun_last_ref.txt")
        try:
            with open(self.last_file) as f:
                self.last_ref = int(f.read().strip()) if self.persist else 0
        except (OSError, ValueError):
            self.last_ref = 0

    def _where(self):
        return self.stations.stations if self.stations else {}

    def _pixels(self):
        """Station pixels on the sunny grid: the instance's own stations, or this verifier's other station set."""
        if self.stations is self.sun.stations:
            return self.sun.station_pixels()
        where = self._where()
        if len(where) != self._pix_n:
            pix = {}
            for sid, (lat, lon) in list(where.items()):
                col, row = (int(round(float(v))) for v in self.sun.grid.to_pixels(*merc(lon, lat)))
                if 1 <= col < self.sun.grid.nx - 1 and 1 <= row < self.sun.grid.ny - 1:
                    pix[sid] = (row, col)
            self._pix, self._pix_n = pix, len(where)
        return self._pix

    def _down(self, a):
        ok = np.isfinite(a)
        v = cv2.resize(np.where(ok, a, 0).astype(np.float32), self.shape, interpolation=cv2.INTER_AREA)
        w = cv2.resize(ok.astype(np.float32), self.shape, interpolation=cv2.INTER_AREA)
        return np.where(w > 0.5, v / np.maximum(w, 1e-6), np.nan).astype(np.float32)

    @staticmethod
    def _counts(fc, obs, mask):
        fc, obs = fc & mask, obs & mask
        k = np.ones((2 * TOL_PX + 1,) * 2, np.uint8)
        near_obs = cv2.dilate(obs.astype(np.uint8), k) > 0
        near_fc = cv2.dilate(fc.astype(np.uint8), k) > 0
        return int((fc & near_obs).sum()), int((obs & ~near_fc).sum()), int((fc & ~near_obs).sum())

    @staticmethod
    def _small(x, mask):
        """The structure below ~15 km of a share field: x minus its SMALL_SIG blur inside mask (0 outside / at its edge)."""
        w = cv2.GaussianBlur(mask.astype(np.float32), (0, 0), SMALL_SIG)
        v = cv2.GaussianBlur(np.where(mask, x, 0).astype(np.float32), (0, 0), SMALL_SIG)
        return np.where(mask & (w > 0.5), x - v / np.maximum(w, 1e-6), 0.0)

    @staticmethod
    def _fss(fc, obs, mask):
        """FSS sums per window width (FSS_N): {n: [sum (Pf - Po)^2, sum Pf^2 + Po^2]} of the sunny fractions in mask."""
        m, out = mask.astype(np.float32), {}
        for n in FSS_N:
            w = np.maximum(cv2.blur(m, (n, n)), 1e-6)
            pf = (cv2.blur((fc & mask).astype(np.float32), (n, n)) / w)[mask]
            po = (cv2.blur((obs & mask).astype(np.float32), (n, n)) / w)[mask]
            out[str(n)] = [round(float(((pf - po) ** 2).sum()), 2), round(float((pf * pf + po * po).sum()), 2)]
        return out

    def take(self, ref, variants):
        """Keep the leads of a new run: variants = {name: {valid ts: share grid}}."""
        if ref == self.done_ref or ref <= self.last_ref:
            return
        sts = self._pixels()

        def at_stations(key, g):
            if sts:
                vals = {sid: v for sid, v in self.sun.at_pixels(g, sts).items() if np.isfinite(v)}
                self.spending.put(key, sid=np.array(list(vals), dtype=str), v=np.array(list(vals.values()), np.float32))
        for name, grids in variants.items():
            for lead in LEADS:
                g = grids.get(ref + lead * 60_000)
                if g is None:
                    continue
                if not self.stations_only:
                    d = self._down(g)
                    self.pending.put((name, ref, lead), g=np.where(np.isfinite(d), np.round(d * 250), 255).astype(np.uint8))
                at_stations((name, ref, lead), g)
        a = self.sun.obs_share(ref)
        if a is not None:
            at_stations(("ana", ref, 0), a)
        self.done_ref = ref
        if self.persist:
            self.last_ref = ref
            try:
                with open(self.last_file, "w") as f:
                    f.write(str(ref))
            except OSError:
                pass
        if not self.stations_only:
            self._timeline(ref)
            try:
                self._night(ref)
            except Exception as e:
                self.log(f"sunny night check failed: {e}")
            if METAR_NIGHT:
                try:
                    self._metar_night(ref)
                except Exception as e:
                    self.log(f"sunny METAR night check failed: {e}")

    def _night(self, ref):
        """The night map at sunrise and sunset against the sun share once the sun is up (NIGHT_TRUTH_ELEV), on every
        2nd pixel: one row per kind for the new image ref."""
        sun = self.sun
        with sun.lock:
            times = sorted(t for t in sun.obs if ref - NIGHT_MAX_MS <= t <= ref and t in sun.disp)
            obs = {t: sun.obs[t][::2, ::2] for t in times}
            disp = {t: sun.disp[t][::2, ::2] for t in times}
        if len(times) < 2 or times[-1] != ref:
            return
        lat, lon = sun.grid.lat[::2, ::2], sun.grid.lon[::2, ::2]
        inside = sun.inside()[::2, ::2] > 0.5
        elev = lambda t: sun_elevation(t - sun.shift_ms, lat, lon)
        # the shown share (SunnyDE._display)
        shown = lambda d: np.where(d == 255, np.nan, 1.0 - (d.astype(np.float32) / 254 - 0.05) / 0.8)
        e_now, e_prev = elev(ref), elev(ref - STEP_MS)
        older = {}  # slot -> elevation, computed once for both kinds
        rows = []
        for kind in ("rise", "set"):
            if kind == "rise":  # the sun has just reached NIGHT_TRUTH_ELEV: the last night map before it
                band = inside & (e_now >= NIGHT_TRUTH_ELEV) & (e_prev < NIGHT_TRUTH_ELEV)
            else:               # the sun has just set: the last sun share before it
                band = inside & (e_now < SUN_ELEV) & (e_prev >= SUN_ELEV)
            if band.sum() < 50:
                continue
            other, left = np.full(lat.shape, np.nan, np.float32), band.copy()
            for t in reversed(times[:-1]):
                if not left.any():
                    break
                e = older.get(t)
                if e is None:
                    e = older[t] = elev(t)
                m = left & ((e < SUN_ELEV) if kind == "rise" else (e >= NIGHT_TRUTH_ELEV))
                if m.any():
                    src = shown(disp[t]) if kind == "rise" else obs[t].astype(np.float32)
                    other[m] = src[m]
                    left &= ~m
            pred, truth = ((other, obs[ref].astype(np.float32)) if kind == "rise"
                           else (shown(disp[ref]), other))
            ok = band & np.isfinite(pred) & np.isfinite(truth)
            n = int(ok.sum())
            if n < 50:
                continue
            p, o = pred >= SUNNY, truth >= SUNNY
            row = {"kind": kind, "valid": ref, "v": monitor.TAG, "n": n, "ok": int((ok & (p == o)).sum()),
                   "obs": int((ok & o).sum()), "fcn": int((ok & p).sum()), "by": {}}
            for name, (a, b, c, d) in NIGHT_BOXES.items():
                m = ok & (lat >= a) & (lat <= b) & (lon >= c) & (lon <= d)
                if m.any():
                    row["by"][name] = [int(m.sum()), int((m & (p == o)).sum()), int((m & o).sum()), int((m & p).sum())]
            rows.append(row)
        self._write(self.prefix + "sunnight", rows)

    def _metar_night(self, ref):
        """The night map of the slot METAR_NIGHT_LAG_MS before ref against the METARs of its scan (METAR_NIGHT): one row,
        "by" "<area>|<phase>": [reports, right, low cloud reports, of them shown not sunny]."""
        sun = self.sun
        s = ref - METAR_NIGHT_LAG_MS
        scan = s - sun.shift_ms + 7 * 60_000
        with sun.lock:
            d = sun.disp.get(s)
            got = [v for (_, t), v in sun._metar_sky.items() if abs(t - scan) <= 5 * 60_000]
        if d is None or not got:
            return
        la, lo, sky = (np.array(v) for v in zip(*got))
        g = sun.grid
        cols, rows = g.to_pixels(*merc(lo, la))
        c, r = np.round(cols).astype(int), np.round(rows).astype(int)
        ok = (c >= 0) & (c < g.nx) & (r >= 0) & (r < g.ny)
        la, lo, sky, c, r = la[ok], lo[ok], sky[ok], c[ok], r[ok]
        e = sun_elevation(s - sun.shift_ms, la, lo)
        v = d[r, c]
        use = (e < SUN_ELEV) & (v != 255) & (sun.inside()[r, c] > 0.5)
        if not use.any():
            return
        sunny = (1.0 - (v.astype(np.float32) / 254 - 0.05) / 0.8) >= SUNNY  # the shown share (SunnyDE._display)
        before = np.max([sun_elevation(s - sun.shift_ms - h * 1800_000, la, lo) for h in range(1, 7)], axis=0)
        after = np.max([sun_elevation(s - sun.shift_ms + h * 1800_000, la, lo) for h in range(1, 7)], axis=0)
        phase = np.where(before >= SUN_ELEV, "dusk", np.where(after >= SUN_ELEV, "dawn", "night"))
        right = np.where(sky == 1, ~sunny, sunny)
        by = {}
        for name, box in [("all", None)] + list(NIGHT_BOXES.items()):
            m = use if box is None else use & (la >= box[0]) & (la <= box[1]) & (lo >= box[2]) & (lo <= box[3])
            for ph in ("dusk", "night", "dawn"):
                mm = m & (phase == ph)
                if mm.any():
                    by[f"{name}|{ph}"] = [int(mm.sum()), int(right[mm].sum()), int((mm & (sky == 1)).sum()),
                                          int((mm & (sky == 1) & ~sunny).sum())]
        self._write(self.prefix + "sunmetar", [{"valid": s, "v": monitor.TAG, "by": by}])

    def _timeline(self, ref):
        """The run's map frames (last hour + forecast) as the app draws them, step by step: monitor.timeline."""
        try:
            with self.sun.lock:
                disp = {t: d for t, d in self.sun.disp.items() if t >= ref - 3600_000}
            times = sorted(disp)
            # the displayed sun share (SunnyDE._display), every 2nd cell
            share = lambda d: np.where(d[::2, ::2] == 255, np.nan, 1.0 - (d[::2, ::2].astype(np.float32) / 254 - 0.05) / 0.8)
            g = self.sun.grid
            row = monitor.timeline("sun", self.prefix or "de", ref, [(t - ref) // 60_000 for t in times],
                                   (share(disp[t]) for t in times), self.sun.inside()[::2, ::2] > 0.5,
                                   sum(t <= ref for t in times), log_dir=self.log_dir,
                                   latlon=(g.lat[::2, ::2], g.lon[::2, ::2]))
            self._spike(ref, times, disp, row, share)
        except Exception as e:
            self.log(f"sunny timeline failed: {e}")

    def _spike(self, ref, times, disp, row, share):
        """A block that changes by monitor.SPIKE or more into one frame and out of it again, while the frames before
        and after it differ by at most SPIKE_SKIP of that (monitor.timeline "spk"): a cloud that comes and goes in one
        frame. Logged, and the three frames kept in <log dir>/sunny_odd/ (the server keeps only KEEP_RUNS runs)."""
        at = row.get("blk_at") or []
        for i, cin, cout, skip in row.get("spk") or []:
            if skip > SPIKE_SKIP * min(cin, cout) or i + 1 >= len(times):
                continue
            t = times[i]
            self.log(f"sunny: regional spike in run {ts_stamp(ref)}: frame {ts_stamp(t)} ({(t - ref) // 60_000:+d} min) "
                     f"near {at[i][0]} N {at[i][1]} E, block change {cin} in, {cout} out, {skip} over both")
            try:
                d = os.path.join(self.log_dir, "sunny_odd")
                os.makedirs(d, exist_ok=True)
                np.savez_compressed(os.path.join(d, f"spike_{self.prefix or 'de'}_{ts_stamp(ref)}_{ts_stamp(t)}.npz"),
                                    times=np.array(times[i - 1:i + 2]),
                                    frames=np.stack([share(disp[x]) for x in times[i - 1:i + 2]]).astype(np.float16))
            except Exception as e:
                self.log(f"sunny: spike frames not kept: {e}")

    def _write(self, kind, lines):
        if not lines:
            return
        os.makedirs(self.log_dir, exist_ok=True)
        by_day = {}
        for row in lines:
            by_day.setdefault(datetime.fromtimestamp(row["valid"] / 1000, timezone.utc).strftime("%Y%m%d"), []).append(row)
        for day, rows in by_day.items():
            with open(os.path.join(self.log_dir, f"{kind}_{day}.jsonl"), "a") as f:
                for row in rows:
                    f.write(json.dumps(row) + "\n")

    def step(self, now_ref):
        """Score what can be scored; now_ref = the newest analysis time (the server's clock for this purpose)."""
        sun, lines, slines = self.sun, [], []
        mask_area = self._down(sun.inside()) > 0.5
        for key in self.pending:
            variant, r, lead = key
            valid = r + lead * 60_000
            a = sun.obs_share(valid)
            if a is None:
                if now_ref - r > OBS_KEEP_MS:
                    del self.pending[key]
                continue
            z = self.pending.get(key)
            del self.pending[key]
            if z is None or z["g"].shape != mask_area.shape:
                continue
            a = self._down(a)
            g = np.where(z["g"] == 255, np.nan, z["g"] / 250.0).astype(np.float32)
            e = self._down(sun.elev(valid))
            mask = mask_area & (e >= SCORE_ELEV) & np.isfinite(a) & np.isfinite(g)
            n = int(mask.sum())
            if n < MIN_PX:
                continue
            d = g[mask] - a[mask]
            sf, so = self._small(g, mask), self._small(a, mask)  # small clouds (SMALL_SIG)
            lines.append({"variant": variant, "ref": r, "lead": lead, "valid": valid, "v": monitor.TAG, "n": n,
                          "obs": int((a[mask] >= SUNNY).sum()), "fcn": int((g[mask] >= SUNNY).sum()),
                          "fc": list(self._counts(g >= SUNNY, a >= SUNNY, mask)),
                          "bias": round(float(d.mean()), 4), "mae": round(float(np.abs(d).mean()), 4),
                          "ss": [round(float((sf * sf).sum()), 2), round(float((so * so).sum()), 2),
                                 round(float((sf * so).sum()), 2)],
                          "fss": self._fss(g >= SUNNY, a >= SUNNY, mask)})
        newest = self.stations.newest() if self.stations else 0
        for key in self.spending:
            variant, r, lead = key
            valid = r + lead * 60_000
            end = valid + self.lag_ms
            if newest < end:
                if now_ref - r > STATION_WAIT_MS:
                    del self.spending[key]
                continue
            z = self.spending.get(key)
            del self.spending[key]
            if z is None:
                continue
            fc = dict(zip((str(x) for x in z["sid"]), (float(x) for x in z["v"])))
            truth = self.stations.truth(end)
            where = self._where()
            keys = [s for s in fc if s in truth and s in where and sun_elevation(valid, where[s][0], where[s][1]) >= SCORE_ELEV]
            if len(keys) < 5:
                continue
            f, o = np.array([(fc[s], truth[s]) for s in keys], np.float32).T
            row = {"variant": variant, "ref": r, "lead": lead, "valid": valid, "v": monitor.TAG, "n": len(keys),
                   "mae": round(float(np.abs(f - o).mean()), 4), "bias": round(float((f - o).mean()), 4),
                   "hit": round(float(((f >= SUNNY) == (o >= SUNNY)).mean()), 4),
                   "obs": int((o >= SUNNY).sum()), "fcn": int((f >= SUNNY).sum())}
            # broken cloud at the run's start (the satellite analysis at the station between 0.15 and 0.85 sun share):
            # scored apart, for Schaefchenwolken & co. (15.11.2026; score_sun.py --broken)
            a0 = sun.obs_share(r)
            if a0 is not None:
                ana = sun.at_pixels(a0, self._pixels())
                b = np.array([0.15 <= ana.get(s, np.nan) <= 0.85 for s in keys])
                if b.any():
                    row.update({"nb": int(b.sum()), "mae_b": round(float(np.abs(f - o)[b].mean()), 4),
                                "bias_b": round(float((f - o)[b].mean()), 4),
                                "hit_b": round(float(((f >= SUNNY) == (o >= SUNNY))[b].mean()), 4)})
            if self.group:
                by = {}
                for s, fv, ov in zip(keys, f, o):
                    g = self.group(s)
                    if g is None:
                        continue
                    a = by.setdefault(g, [0, 0.0, 0.0, 0])
                    a[0] += 1; a[1] += abs(float(fv - ov)); a[2] += float(fv - ov); a[3] += int((fv >= SUNNY) == (ov >= SUNNY))
                row["by"] = {g: [a[0], round(a[1], 3), round(a[2], 3), a[3]] for g, a in by.items()}
            slines.append(row)
        self._write(self.prefix + "sungrid", lines)
        self._write(self.prefix + "sunstation", slines)
        return len(lines), len(slines)


class SunnyDE:
    name = "sunny"

    def __init__(self, fetch, log, de, openmeteo_url=None, openmeteo_available=lambda: False, stations=True, log_dir=None,
                 area=None):
        """de: the Germany radar (its shown area is sunny's); area: EUROPE (then de may be None: the whole grid)."""
        self.fetch, self.log, self.de, self.area = fetch, log, de, area
        self.grid = SunGrid(area["bbox"], area["cell"]) if area else SunGrid()
        self.lock = threading.Lock()
        self.obs, self.fc, self.ref = {}, {}, None  # ts -> share grid (float16, NaN = unknown); ref = newest image
        self.disp = {}                              # ts -> cloud value for the map (uint8, 255 = unknown)
        # the map frames of the last KEEP_RUNS runs: a tile URL names its run (key = ref) and is cached as immutable, so
        # it must show that run's frames - drawing the current ones under an older key mixed runs in one timeline
        self.disp_snaps = OrderedDict()             # ref -> {ts: cloud value}
        self.k = {}                                 # ts -> clear-sky index (float16), last K_KEEP_MS only
        self.shift_ms = 0                           # DEV replay: frames relabelled by this, the sun stays at the real time
        self.frozen = False
        self.stations = ((EuSunStations if area else SunStations)(fetch, log)) if stations else None
        self.model = (SunModel(self.grid, openmeteo_url, openmeteo_available, log,
                               **((area or {}).get("model") or {"models": DE_MODELS}))
                      if openmeteo_url else None)
        # Europe: station rows split by network (DE / AT / CH; score_sun.py --prefix eu --by) - 27.11.2026 the analysis
        # read bias -0.12 at the DE/AT/CH stations as soon as DE and CH were in the truth, the Germany instance +0.004
        # at the DWD stations: the all-station mean cannot say where
        self.verify = SunVerify(self, self.stations, log, log_dir, prefix=(area or {}).get("prefix", ""),
                                group=EuSunStations.network if isinstance(self.stations, EuSunStations) else None)
        self._inside = None
        self.cycle_s = None
        self._st_pix = None
        self.skipped, self.skips_in_row = set(), 0  # slots rejected as implausible (JUMP_MAX)
        self._clm_cache = {}                        # image time -> EUMETSAT cloud mask on the grid (clm_cloud, uint8)
        self.extra_verify = []                      # SunVerify(stations_only=True): other station truths (SYNOP)
        self._sid_seen = {}                         # slot -> time.time() its SIDhr file was first listed (_wait_cth)
        self._cth_bad = {}                          # CTH file name -> time.time() it was first seen broken (_cth_pick)
        self.ir_only = set()                        # slots made from the CTH file alone (DWD's SIDhr late, IR_FALLBACK)
        self._ext = None                            # (slot, DNI on the grid) of the newest wide file (EXT_RE)
        self._metar = {}                            # METAR station -> (lat, lon, time ms, fog, sky), Europe only
        self._metar_sky = {}                        # (station, time ms) -> (lat, lon, sky) for METAR_NIGHT, 4 h
        self._k_fog = None                          # (slot, k with the METAR fog cap) of the last ingest, or None
        self._k_low = None                          # (slot, k with low_f_shadow) of the last ingest, or None
        # the low-sun clear beam factor (see LOW_F) served here, and the other one, scored as a shadow
        self.low_f = LOW_F if area else LOW_F_DE
        self.low_f_shadow = 1.0 if self.low_f < 1.0 else 0.3

    # ---------- helpers ----------
    def inside(self):
        """Area the map shows (Germany + border zone, from the rain radar's mask) on the sunny grid; Europe: all of it."""
        if self.de is None:
            if self._inside is None:
                self._inside = np.ones((self.grid.ny, self.grid.nx), np.float32)
            return self._inside
        if self._inside is None or getattr(self, "_inside_from", None) is not self.de.inside:
            self._inside = cv2.resize(self.de.inside, (self.grid.nx, self.grid.ny), interpolation=cv2.INTER_AREA)
            self._inside_from = self.de.inside
        return self._inside

    def elev(self, ts):
        return self.grid.elev(ts - self.shift_ms)

    def station_coords(self):
        return self.stations.stations if self.stations else {}

    def station_pixels(self):
        where = self.station_coords()
        if not where:
            return {}
        if self._st_pix is None or len(self._st_pix) != len(where):
            pix = {}
            for sid, (lat, lon) in where.items():
                col, row = (int(round(float(v))) for v in self.grid.to_pixels(*merc(lon, lat)))
                if 1 <= col < self.grid.nx - 1 and 1 <= row < self.grid.ny - 1:
                    pix[sid] = (row, col)
            self._st_pix = pix
        return self._st_pix

    @staticmethod
    def at_pixels(g, pix):
        """3 x 3 mean (~6 km, like /api/cloud/point) of a grid at station pixels."""
        out = {}
        for sid, (row, col) in pix.items():
            c = g[row - 1:row + 2, col - 1:col + 2].astype(np.float32)
            out[sid] = float(np.nanmean(c)) if np.isfinite(c).any() else float("nan")
        return out

    def obs_share(self, ts):
        with self.lock:
            # a slot from the IR cloud tops alone (IR_FALLBACK) is shown, but never the truth the forecasts are scored on
            g = None if ts in self.ir_only else self.obs.get(ts)
        return None if g is None else g.astype(np.float32)

    # ---------- observation ----------
    def ingest(self, ts, sid_data, cth_data=None, sidin=False):
        """One satellite slot: SIDhr file bytes (+ CTH file bytes) -> k, share and map value at ts.
        sid_data None (IR_FALLBACK, DWD's SIDhr late): the weather model's k in place of the DNI's; sidin: sid_data is
        a 15-min SIDin file (SIDIN_F)."""
        e = self.elev(ts)
        if sid_data is None:
            mk = self._model_k(ts)
            k_dni = mk if mk is not None else np.full(e.shape, np.nan, np.float32)
            k_dni_o = None
        else:
            if not sidin:
                lat, lon, v = read_nc(sid_data, ["DNI"])
                dni = self.grid.regrid(lat, lon, v["DNI"], sigma=(0.8, 0.5))
            else:  # a 15-min SIDin file (the fallback, SIDIN_F): SID, the direct irradiance on the level, as DNI
                lat, lon, v = read_nc(sid_data, ["SID"])
                dni = self.grid.regrid(lat, lon, v["SID"]) / np.sin(np.radians(np.maximum(e, SUN_ELEV))) * SIDIN_F
            del v
            k_dni = np.where(e >= SUN_ELEV, np.clip(dni / clear_dni(e, self.low_f), 0, K_MAX), np.nan).astype(np.float32)
            # the same with the other low-sun factor, for the shadow "lowf03" / "lowf10" (see LOW_F)
            k_dni_o = (np.where(e >= SUN_ELEV, np.clip(dni / clear_dni(e, self.low_f_shadow), 0, K_MAX), np.nan)
                       .astype(np.float32) if self.low_f_shadow != self.low_f else None)
            if self._ext is not None and 0 <= ts - self._ext[0] <= EXT_MAX_MS:  # beyond SIDhr's area (EXT_RE)
                t_x, dni_x = self._ext
                e_x = self.elev(t_x)
                gap = ~np.isfinite(k_dni) & (e >= SUN_ELEV) & (e_x >= SUN_ELEV) & np.isfinite(dni_x)
                for kk, f in ((k_dni, self.low_f), (k_dni_o, self.low_f_shadow)):
                    if kk is not None:
                        kk[gap] = np.clip(dni_x[gap] / clear_dni(e_x[gap], f), 0, K_MAX)
        # SNOW (server-v2.60). DWD's radiation reads fresh snow as cloud: Slovakia 29.11.2026 grey all day under a blue
        # sky (19 stations, hourly hit .00-.58), Serbia 02.12., Austria 03.12. (266 gauges, bias -.21..-.25), fading over
        # 2-3 days. EUMETSAT's cloud mask - several channels, snow and cloud differ in them - was right there (clear at
        # 47 of 47 clear Slovak reports). So by day (sun >= SNOW_ELEV), where the DNI says cloud and the mask is clear in
        # 3 x 3 of its cells, the sky is clear. Cost on snow-free slots (08.-10.12., SYNOP): overcast shown sunny 2.4 ->
        # 2.9 %, clear shown clear .810 -> .833. SUNNY_SNOW=0: off.
        if SUNNY_SNOW and sid_data is not None:
            m = self._clm_near(ts, CLM_GATE_MS)
            if m is not None:
                clear = cv2.dilate(np.where(np.isfinite(m), m, 1.0).astype(np.float32), np.ones((3, 3), np.uint8)) < 0.05
                snow = clear & (e >= SNOW_ELEV) & (k_dni < 0.6)
                if snow.any():
                    k_dni[snow] = 1.0
                    if k_dni_o is not None:
                        k_dni_o[snow] = 1.0
        k_ir, low, fog_cap = None, None, None
        diag = {}  # clear shares of the inputs at a low sun (server-v2.38, see _slot_diag)
        clear = lambda a: round(float(np.nanmean(a[ins] >= 0.5)), 3) if a is not None and np.isfinite(a[ins]).any() else None
        ins = self.inside() > 0.5
        if cth_data is not None:
            lat, lon, c = read_nc(cth_data, ["CTH"])
            k_ir = k_from_cth(self.grid.regrid(lat, lon, c["CTH"]))
            diag["ir"] = clear(k_ir)
            # the file's outermost rows / columns read 0 (= no cloud): along its north edge at 63 N that drew a straight
            # cloud-free line across Norway and Finland (15.11.2026) - a 0.3 deg margin is left to the next source
            m = 0.3
            edge = ((self.grid.lat > lat.max() - m) | (self.grid.lat < lat.min() + m)
                    | (self.grid.lon > lon.max() - m) | (self.grid.lon < lon.min() + m))
            k_ir = np.where(edge, np.nan, k_ir).astype(np.float32)
            clm = self._clm_near(ts, CLM_GATE_MS) if CLM_GATE else None
            if clm is None and CLM_GATE:  # an older mask rather than none (CLM_STALE_MS)
                clm = self._clm_near(ts, CLM_STALE_MS)
            if clm is not None:  # cold clear ground is no cloud: clear where EUMETSAT's mask says clear (CLM_GATE)
                k_ir = np.where(np.isfinite(k_ir) & (clm < 0.5), 1.0, k_ir).astype(np.float32)
                diag["mask"] = clear(k_ir)
                # by day beyond DWD's SID (east of 26 E, north of 59.8 N) the k came from the one-channel IR alone, which
                # reads low stratus as clear: 07.12.2026 the Europe map had dead-straight clear strips at 26.0-27.7 E
                # (Lithuania / Belarus, up to the CTH file's east edge) and 60-62 N (Finland) under overcast stratus,
                # cloud .05 next to .85 on both sides. There (no DNI, sun up) the mask's cloud caps the IR k as the mask
                # fills the area beyond the CTH file (1 - 0.92 * mask), so the seams at 26 E / 59.8 N and at the CTH
                # file's edge disappear.
                nodni = (e >= SUN_ELEV) & ~np.isfinite(k_dni) & np.isfinite(k_ir) & np.isfinite(clm)
                if nodni.any():
                    k_ir = np.where(nodni, np.minimum(k_ir, 1.0 - 0.92 * clm), k_ir).astype(np.float32)
                    diag["nodni"] = clear(k_ir)
                if self.area is not None:  # over the Atlantic the IR fades (13-19 W) into the mask that fills in beyond
                    # the CTH file's west edge (19.7 W): no straight edge there (server-v2.59)
                    west = np.clip((-13.0 - self.grid.lon) / 6.0, 0.0, 1.0)
                    k_ir = np.where(np.isfinite(k_ir), np.fmin(k_ir, 1.0 - 0.92 * west * clm), np.nan).astype(np.float32)
            low = self.model.field(ts, "low") if self.model and LOWCC_W > 0 else None
            diag["model"] = clear(None if low is None else 1.0 - low)
            if low is not None:  # fog / low stratus the IR cannot tell from the ground
                # night and rising sun: replay 08./09.11. vs the DWD stations, morning MAE +60/+90/+120
                # .102/.110/.124 -> .078/.084/.086, midday unchanged, but evening +10 .099 -> .127: no cap in the
                # evening blend (sun 3-8 deg). Below SUN_ELEV at dusk it caps too (v2.37, see CLM_GATE: airports
                # dusk +.007, the live sunset rows of 03.12. far too sunny without it)
                fog_time = (e < SUN_ELEV) | (self.elev(ts + 1_800_000) > e) | (sid_data is None)  # IR alone
                fog_w = fog_time.astype(np.float32)
                if self.area is not None:
                    # where the noon sun stays below DAY_ELEV (December: north of ~59 N) the IR counts all day: the cap
                    # too (faded out up to DAY_ELEV + 2), or it would end at noon along a straight meridian moving west
                    # over Scandinavia. With a high sun and no DNI the IR is all there is: no cap (nodni does it)
                    decl = -23.44 * math.cos(2 * math.pi * (ts / 86_400_000 + 10) / 365.2425)
                    noon = 90.0 - np.abs(self.grid.lat - decl)
                    fog_w = np.maximum(fog_w, np.clip((DAY_ELEV + 2.0 - noon) / 2.0, 0.0, 1.0))
                    fog_w[(e >= DAY_ELEV) & ~np.isfinite(k_dni)] = 0.0
                fog_cap = np.clip(1.0 - LOWCC_W * fog_w * np.nan_to_num(low), 0.0, 1.0)  # no cap outside the model's box
                k_ir = np.minimum(k_ir, fog_cap).astype(np.float32)
                diag["capped"] = clear(k_ir)
        k_ir_o = k_ir  # the low-sun shadow keeps the IR k as it was
        if k_ir is not None and IR_F != 1.0:
            k_ir = (k_ir * IR_F).astype(np.float32)
        if k_ir is None:
            k, k_o = k_dni, k_dni_o
        else:  # DNI by day, IR cloud tops at low sun and night, blended in between; either one fills in for the other
            w = np.clip((e - SUN_ELEV) / (DAY_ELEV - SUN_ELEV), 0.0, 1.0)
            kd = np.where(np.isfinite(k_dni), k_dni, k_ir)
            ki = np.where(np.isfinite(k_ir), k_ir, kd)
            k = (w * kd + (1 - w) * ki).astype(np.float32)
            k_o = None
            if k_dni_o is not None:
                kd_o = np.where(np.isfinite(k_dni_o), k_dni_o, k_ir_o)
                k_o = (w * kd_o + (1 - w) * np.where(np.isfinite(k_ir_o), k_ir_o, kd_o)).astype(np.float32)
        k_fog = None
        cap = self._metar_cap(ts) if k_ir is not None else None
        if cap is not None:  # METAR fog (see METAR_URL): the IR part capped; by day the DNI sees the fog itself
            k_fog = (w * kd + (1 - w) * np.minimum(ki, cap)).astype(np.float32)
            if METAR_FOG_SERVE:
                k, k_fog = k_fog, None
        if (self.area or {}).get("clm") and not np.isfinite(k).all():  # beyond DWD's area: EUMETSAT's cloud mask
            got = self._clm_near(ts, 60 * 60_000)
            if got is not None:
                fill = 1.0 - 0.92 * got
                if fog_cap is not None:  # at night the mask misses stratus too: capped as the IR is (server-v2.59)
                    fill = np.where(e < SUN_ELEV, np.minimum(fill, fog_cap), fill)
                k = np.where(np.isfinite(k), k, fill).astype(np.float32)
                if k_fog is not None:
                    k_fog = np.where(np.isfinite(k_fog), k_fog, fill).astype(np.float32)
                if k_o is not None:
                    k_o = np.where(np.isfinite(k_o), k_o, fill).astype(np.float32)
        self._k_fog = (ts, k_fog) if k_fog is not None else None  # for the shadow "metfog" (add_slot -> forecast)
        self._k_low = (ts, k_o) if k_o is not None else None      # for the low-sun shadow
        share = share_from_k(k, e, self.low_f)
        disp = self._display(k, e)
        if diag:
            diag["shown"] = clear(np.where(disp == 255, np.nan, 1.0 - (disp.astype(np.float32) / 254 - 0.05) / 0.8))
            diag["sid"] = "none" if sid_data is None else ("SIDin" if sidin else "SIDhr")
        self._diag = (ts, diag, sid_data, cth_data, low)
        return k, share, disp

    def _slot_diag(self, ts):
        """Logs the clear shares of a low-sun slot's inputs (IR cloud tops, after the cloud mask, the model's low
        cloud, after its cap, shown) and keeps the inputs of an odd one. server-v2.38: the Germany map showed one or
        two slots almost without clear sky at the same clock times every day (03:10, 07:10, 17:00, 21:10, 23:50Z;
        shown clear .08-.14 -> .00-.04 -> .08-.15), while an offline replay of 04.12. 07:10Z from the very same DWD
        files gave .10 like its neighbours: the input that differs live is not known yet. A slot whose shown clear
        share differs from the previous slot's by more than ODD_DIAG and by more than half saves its inputs (SIDhr /
        CTH bytes, the model's low cloud) to verify_log/sunny_odd/ for an offline replay."""
        got = getattr(self, "_diag", None)
        if not got or got[0] != ts or not got[1]:
            return
        _, diag, sid, cth, low = got
        self._diag = None
        prev, self._diag_prev = getattr(self, "_diag_prev", None), (ts, diag)
        self.log(f"sunny: slot {ts_stamp(ts)} clear shares {diag} (CTH {getattr(self, '_cth_used', None)})")
        a, b = (prev[1].get("shown") if prev and ts - prev[0] <= 2 * STEP_MS else None), diag.get("shown")
        if a is None or b is None or abs(a - b) <= ODD_DIAG or abs(a - b) <= 0.5 * max(a, b):
            return
        try:
            d = os.path.join(LOG_DIR, "sunny_odd")
            os.makedirs(d, exist_ok=True)
            stem = os.path.join(d, f"{(self.area or {}).get('prefix', '') or 'de'}_{ts_stamp(ts)}")
            for name, data in (("sid", sid), ("cth", cth)):
                if data is not None:
                    with open(f"{stem}_{name}.bin", "wb") as f:
                        f.write(data)
            np.savez_compressed(f"{stem}_model.npz", low=low if low is not None else np.zeros(0, np.float32),
                                prev_shown=a, shown=b)
            self.log(f"sunny: slot {ts_stamp(ts)} odd (shown clear {a} -> {b}), inputs kept in {d}")
        except Exception as e:
            self.log(f"sunny: odd slot inputs not kept: {e}")

    def _clm_near(self, ts, max_ms):
        """EUMETSAT's cloud mask on the grid (float32 0..1, NaN = no data) from the image nearest the slot ts's scan
        (slot T ~T+7 min, image C ~C+11 min), at most max_ms away, or None."""
        t = ts - self.shift_ms
        with self.lock:
            near = min(self._clm_cache, key=lambda c: abs(t - c - 4 * 60_000), default=None)
            got = self._clm_cache.get(near) if near is not None and abs(t - near - 4 * 60_000) <= max_ms else None
        return None if got is None else np.where(got == 255, np.nan, got / np.float32(254)).astype(np.float32)

    def _metar_cap(self, ts):
        """Cap for the IR k from the METAR stations that report fog near the slot ts (1 = none, 0 at the station:
        METAR_FOG_R0 / R1), or None when none does."""
        t = ts - self.shift_ms
        with self.lock:
            pts = [(la, lo) for la, lo, tr, fog, _ in self._metar.values() if fog and abs(tr - t) <= METAR_FOG_AGE_MS]
        if not pts:
            return None
        g = self.grid
        cap = np.ones((g.ny, g.nx), np.float32)
        la, lo = np.array(pts, np.float64).T
        cols, rows = g.to_pixels(*merc(lo, la))
        for lat, c, r in zip(la, cols, rows):
            km = g.cell / 1000.0 * math.cos(math.radians(lat))  # Web Mercator cell -> km on the ground
            rad = int(math.ceil(METAR_FOG_R1 / km)) + 1
            r0, r1, c0, c1 = max(int(r) - rad, 0), min(int(r) + rad + 1, g.ny), max(int(c) - rad, 0), min(int(c) + rad + 1, g.nx)
            if r0 >= r1 or c0 >= c1:
                continue
            yy, xx = np.mgrid[r0:r1, c0:c1]
            d = np.hypot(xx - c, yy - r) * km
            cap[r0:r1, c0:c1] = np.minimum(cap[r0:r1, c0:c1], np.clip((d - METAR_FOG_R0) / (METAR_FOG_R1 - METAR_FOG_R0), 0, 1))
        return cap if cap.min() < 1.0 else None

    def metar_loop(self, fog=True):
        """The European METARs every METAR_EVERY_S, in the background (never in the slot loop): the fog cap (fog, Europe)
        and the reports' sky for the night check (METAR_NIGHT)."""
        while True:
            try:
                got = metar_fog(self.fetch(METAR_URL, timeout=60))
                cut = time.time() * 1000 - 3 * 3600_000
                with self.lock:
                    if fog:
                        for sid, rep_ in got.items():
                            if sid not in self._metar or rep_[2] >= self._metar[sid][2]:
                                self._metar[sid] = rep_
                        self._metar = {sid: v for sid, v in self._metar.items() if v[2] >= cut}
                    for sid, (la, lo, t, _, sky) in got.items():
                        if sky is not None:
                            self._metar_sky[(sid, t)] = (la, lo, sky)
                    self._metar_sky = {k: v for k, v in self._metar_sky.items() if k[1] >= cut - 3600_000}
            except Exception as e:
                self.log(f"sunny: METAR failed: {e}")
            time.sleep(METAR_EVERY_S)

    def _display(self, k, e):
        """Cloud value for the map: the sun share k gives with the sun at least DISP_ELEV high (= the share by day, the
        clouds at a low sun and at night: no fading to grey towards sunset, no seam at the terminator); encoded so that
        the app's sunShare() returns that share."""
        return self._display_share(share_from_k(k, np.maximum(e, DISP_ELEV), self.low_f), k)

    @staticmethod
    def _display_share(s, k):
        """Map value of the share s (computed with the sun at least DISP_ELEV high); 255 (no data) where k is NaN."""
        v = np.clip(0.05 + 0.8 * (1.0 - np.nan_to_num(s)), 0, 1) * 254
        return np.where(np.isfinite(k), v, 255).astype(np.uint8)

    def _keep_mix(self, sh, sig, mq, w, e):
        """"keep": (1 - KEEP_A) x the share sh blurred with sig + KEEP_A x sh (the moved, never blurred share), the
        quantile-mapped model k mq on top with weight w (None / 0: none)."""
        kp = np.where(np.isfinite(sh), (1 - KEEP_A) * cv2.GaussianBlur(fill_nan(sh), (0, 0), sig) + KEEP_A * sh, np.nan)
        if mq is not None and w > 0:
            ok = np.isfinite(mq) & np.isfinite(kp)
            kp = np.where(ok, (1 - w) * kp + w * share_from_k(mq, e, self.low_f), kp)
        return kp.astype(np.float32)

    # ---------- forecast ----------
    def _motion(self, k0, k1, dt_min):
        img = lambda k: (np.clip(1.0 - fill_nan(k), 0, 1) * 255).astype(np.uint8)
        s = (self.grid.nx // FLOW_DOWN, self.grid.ny // FLOW_DOWN)
        a = cv2.resize(img(k0), s, interpolation=cv2.INTER_AREA)
        b = cv2.resize(img(k1), s, interpolation=cv2.INTER_AREA)
        flow = cv2.calcOpticalFlowFarneback(a, b, None, 0.5, 4, 15, 4, 7, 1.5, 0)
        flow = cv2.GaussianBlur(flow, (0, 0), FLOW_SIGMA)
        return cv2.resize(flow, (self.grid.nx, self.grid.ny), interpolation=cv2.INTER_LINEAR) * (FLOW_DOWN / dt_min)

    def forecast(self, ref):
        """Forecast shares {valid ts: grid} for the served variant and the shadows, from the k fields up to ref."""
        with self.lock:
            k1 = self.k.get(ref)
            prev = next(((self.k[ref - m * 60_000], m) for m in (30, 20, 40, 10) if ref - m * 60_000 in self.k), None)
            obs = self.obs.get(ref)
        if k1 is None:
            return None
        k1 = k1.astype(np.float32)
        flow = self._motion(prev[0].astype(np.float32), k1, prev[1]) if prev else None
        base = fill_nan(k1)
        known = np.isfinite(k1).astype(np.float32)
        kf = getattr(self, "_kfog_ref", None)
        base_f = fill_nan(kf[1]) if kf is not None and kf[0] == ref else None  # shadow "metfog" (METAR_URL)
        ko = getattr(self, "_klow_ref", None)
        base_o = fill_nan(ko[1]) if ko is not None and ko[0] == ref else None  # low-sun shadow (low_f_shadow)
        lowf = f"lowf{int(round(10 * self.low_f_shadow)):02d}"
        out = {"sat": {}, "satold": {}, "sharp": {}, "kpers": {}, "pers": {}, "model": {}, "nwp": {}, "shblur": {},
               "model90": {}, "satnwp": {}, "satadv": {}, "metfog": {}, lowf: {}, "satkp": {}, "keep": {}, "satblur": {},
               "satmv": {}}
        disp = {}
        qm, skill = self._nwp_qm(ref, k1)  # the model's k -> the satellite's distribution at ref; weight factor
        for lead in FC_LEADS:
            ts = ref + lead * 60_000
            e = self.elev(ts)
            if flow is not None:
                mx, my = self.grid.gx - flow[..., 0] * lead, self.grid.gy - flow[..., 1] * lead
                kk, kn = _move(base, mx, my), _move(known, mx, my)
            else:
                kk, kn = base.copy(), known
            kold = ksharp = None
            if lead in LEADS or SUNNY_KEEP:  # shadow "sharp": moved, never blurred (15.11.2026, user: "Schaefchenwolken can stay all
                # day, but our forecast blurs small clouds away" - does keeping the pattern score better at the stations,
                # above all in broken cloud? score_sun.py sat sharp ... --broken)
                ksharp = np.where(kn > 0.5, kk, np.nan).astype(np.float32)
            if lead in LEADS:  # the old blur, for the shadow "satold"
                kold = np.where(kn > 0.5, cv2.GaussianBlur(kk, (0, 0), BLUR * math.sqrt(lead / 10)), np.nan).astype(np.float32)
            sig = max(0.3, BLUR * math.sqrt(lead / 10) * min(1.0, lead / SHARP_MIN))
            kk = cv2.GaussianBlur(kk, (0, 0), sig)
            kk = np.where(kn > 0.5, kk, np.nan).astype(np.float32)
            kk_mv = kk  # the moved k alone (served until v2.38; with SUNNY_KP the shadow "satmv")
            a = KP_W120 * min(1.0, max(0.0, (lead - KP_START) / (120.0 - KP_START)))
            if SUNNY_KP and a > 0:  # served satkp (SUNNY_KP): part of the k stays where it is
                kk = np.where(kn > 0.5, (1 - a) * kk + a * cv2.GaussianBlur(base, (0, 0), sig), np.nan).astype(np.float32)
            s = share_from_k(kk, e, self.low_f)
            out["sat"][ts] = s
            disp[ts] = self._display(kk, e)
            if SUNNY_NWP and lead in LEADS:
                out["satadv"][ts] = s  # the plain advection, scored while the blend is served
            w = nwp_weight(lead) * skill
            mq = None
            if qm is not None and (lead in LEADS or (SUNNY_NWP and w > 0)):
                mk = self._model_k(ts) if w > 0 else None
                mq = qm(mk) if mk is not None else None
                if w <= 0:
                    out["satnwp"][ts] = s
                elif mq is not None:
                    ok = np.isfinite(mq) & np.isfinite(s)
                    sn = np.where(ok, (1 - w) * s + w * share_from_k(mq, e, self.low_f), s).astype(np.float32)
                    if lead in LEADS:
                        out["satnwp"][ts] = sn
                    if SUNNY_NWP:  # served: the share as blended, the map from the k blended alike
                        out["sat"][ts] = sn
                        disp[ts] = self._display(np.where(ok, (1 - w) * kk + w * mq, kk).astype(np.float32), e)
            if SUNNY_KEEP:  # served "keep" (see SUNNY_KEEP): the share and the map value of every step
                if lead in LEADS:
                    out["satblur"][ts] = out["sat"][ts]  # as served before: blurred k (+ the model blend with SUNNY_NWP)
                bw = mq if SUNNY_NWP and w > 0 else None
                out["sat"][ts] = self._keep_mix(share_from_k(ksharp, e, self.low_f), sig, bw, w, e)
                ed = np.maximum(e, DISP_ELEV)
                disp[ts] = self._display_share(self._keep_mix(share_from_k(ksharp, ed, self.low_f), sig, bw, w, ed), ksharp)
            if lead in LEADS:  # shadows only where they are scored
                # shadow "satkp" (22.11.2026): as served, but the satellite part mixes the moved k with the k that stays
                # where it is (share KP_W120 at +120, from KP_START) - in daytime showers the clouds grow and decay in
                # place instead of moving, and the stationary k beat the moved one at the German stations at +90/+120
                # on 21.11. (MAE .249 vs .257) and 22.11. (.146 vs .154); over the week before the motion won slightly
                # (with SUNNY_KP the served one: kk already holds the mix, and "satmv" is the moved k alone)
                for name, kb, mix in (("satkp", kk_mv, True), ("satmv", kk_mv, False)):
                    if mix and a > 0:
                        ks = cv2.GaussianBlur(base, (0, 0), sig)
                        km = np.where(kn > 0.5, (1 - a) * kb + a * ks, np.nan).astype(np.float32)
                        skp = share_from_k(km, e, self.low_f)
                    else:
                        skp = share_from_k(kb, e, self.low_f)
                    if SUNNY_NWP and w > 0 and mq is not None:  # the served model blend on top, as for "sat"
                        okp = np.isfinite(mq) & np.isfinite(skp)
                        skp = np.where(okp, (1 - w) * skp + w * share_from_k(mq, e, self.low_f), skp).astype(np.float32)
                    out[name][ts] = skp
                if base_f is None and (self.area or {}).get("clm"):  # Europe, no fog reported: the plain advection
                    out["metfog"][ts] = s
                elif base_f is not None:
                    kf_ = _move(base_f, mx, my) if flow is not None else base_f
                    kf_ = np.where(kn > 0.5, cv2.GaussianBlur(kf_, (0, 0), sig), np.nan).astype(np.float32)
                    out["metfog"][ts] = share_from_k(kf_, e, self.low_f)
                if base_o is not None:  # the plain advection with the other low-sun factor (Germany: as served before v1.79)
                    ko_ = _move(base_o, mx, my) if flow is not None else base_o
                    ko_ = np.where(kn > 0.5, cv2.GaussianBlur(ko_, (0, 0), sig), np.nan).astype(np.float32)
                    out[lowf][ts] = share_from_k(ko_, e, self.low_f_shadow)
                out["satold"][ts] = share_from_k(kold, e, self.low_f)
                out["sharp"][ts] = share_from_k(ksharp, e, self.low_f)
                # shadow "shblur" (16.11.2026): the served "sat" blurs k and then turns it into a sun share - the share
                # is not linear in k, so broken fields lose sun with the lead (Germany grid sunny area x0.90 at +120,
                # station bias -0.07). Here the SHARE is blurred instead: the local sun fraction stays as moved.
                sh = out["sharp"][ts]
                out["shblur"][ts] = np.where(np.isfinite(sh), cv2.GaussianBlur(fill_nan(sh), (0, 0), sig), np.nan).astype(np.float32)
                # shadow "keep" (server-v2.22): the blurred share plus KEEP_A of the moved small clouds, the model blend
                # on top as served (w / mq: the served blend's, still from above) - see KEEP_A
                kp = np.where(np.isfinite(sh), (1 - KEEP_A) * out["shblur"][ts] + KEEP_A * sh, np.nan)
                if SUNNY_NWP and w > 0 and mq is not None:
                    okk = np.isfinite(mq) & np.isfinite(kp)
                    kp = np.where(okk, (1 - w) * kp + w * share_from_k(mq, e, self.low_f), kp)
                out["keep"][ts] = kp.astype(np.float32)
                out["kpers"][ts] = share_from_k(k1, e, self.low_f)
                if obs is not None:
                    out["pers"][ts] = obs.astype(np.float32)
                m = self.model.field(ts) if self.model else None
                if m is not None:
                    m = np.where(e >= SUN_ELEV, m, 0.0).astype(np.float32)
                    w = 1.0 if lead <= MODEL_START else 1.0 - min(1.0, (lead - MODEL_START) / (MODEL_END - MODEL_START)) * (1 - MODEL_END_W)
                    out["model"][ts] = np.where(np.isfinite(s), w * s + (1 - w) * m, np.nan).astype(np.float32)
                    out["nwp"][ts] = np.where(np.isfinite(s), m, np.nan).astype(np.float32)
                    # shadow "model90" (16.11.2026): "model" fixed the stations at +120 but was x1.32 too sunny on the
                    # grid - the model only from +90, weight 0.25 at +120
                    w9 = 1.0 - max(0.0, min(1.0, (lead - 90) / 30)) * 0.25
                    out["model90"][ts] = np.where(np.isfinite(s), w9 * s + (1 - w9) * m, np.nan).astype(np.float32)
        return out, disp

    def _model_k(self, ts):
        """The weather model's clear-sky index for the satellite slot ts on the sunny grid (NaN at night), or None."""
        d = self.model.field(ts + NWP_LAG_MS, "dni") if self.model else None
        if d is None:
            return None
        e = self.elev(ts + NWP_LAG_MS)
        return np.where(e >= SUN_ELEV, np.clip(d / clear_dni(e, self.low_f), 0, K_MAX), np.nan).astype(np.float32)

    def _nwp_qm(self, ref, k1):
        """(quantile mapping of the model's k onto the satellite's k at ref over the shown area's daylight pixels, the
        model's weight factor from its error at ref), or (None, 0) without a usable model."""
        if not self.model or self.model.dni is None or not np.isfinite(self.model.dni).any():
            return None, 0.0
        m0 = self._model_k(ref)
        if m0 is None:
            return None, 0.0
        e0 = self.elev(ref)
        msk = np.isfinite(m0) & np.isfinite(k1) & (e0 >= DAY_ELEV) & (self.inside() > 0.5)
        qm = quantile_map(m0[msk], k1[msk])
        if qm is None:
            return None, 0.0
        s0, a0 = share_from_k(qm(m0), e0, self.low_f), share_from_k(k1, e0, self.low_f)
        sel = np.isfinite(s0) & np.isfinite(a0) & (e0 >= SCORE_ELEV) & (self.inside() > 0.5)
        if sel.sum() < 500:
            return None, 0.0
        err = float(np.abs(s0[sel] - a0[sel]).mean())
        return qm, float(np.clip(1.0 - (err - NWP_SKILL_A) / NWP_SKILL_B, 0.0, 1.0))

    # ---------- update ----------
    def _jump(self, ts, share, back=(1, 2)):
        """Mean daytime |share - an earlier image's share| inside the shown area (the first of `back` steps that exists),
        or None without such an image. Negative `back` steps look at later images."""
        with self.lock:
            prev = next((self.obs[ts - b * STEP_MS] for b in back if ts - b * STEP_MS in self.obs), None)
        if prev is None:
            return None
        m = (self.inside() > 0.5) & (self.elev(ts) >= SCORE_ELEV) & np.isfinite(share) & np.isfinite(prev.astype(np.float32))
        return float(np.abs(share[m] - prev.astype(np.float32)[m]).mean()) if m.sum() >= 500 else None

    def _night_jump(self, ts, disp, back=(1, 2)):
        """Mean |displayed share - an earlier image's| where the sun is below SUN_ELEV inside the shown area (the first
        of `back` steps that exists), or None without such an image or with fewer than 2000 such pixels."""
        with self.lock:
            pts = next((ts - b * STEP_MS for b in back if ts - b * STEP_MS in self.obs
                        and ts - b * STEP_MS in self.disp), None)
            prev = None if pts is None else self.disp[pts]
        if prev is None:
            return None
        # only pixels that were below SUN_ELEV in BOTH images: at dusk the pixels that just crossed it change from the
        # DNI / IR blend to the capped IR k by design (06.12.2026 14:10Z / 14:20Z: 0.27 / 0.50, both skipped, a 30-min
        # gap and a 0.33 step at 14:30Z in the Germany timeline; the same on 05.12.)
        m = ((self.inside() > 0.5) & (self.elev(ts) < SUN_ELEV) & (self.elev(pts) < SUN_ELEV)
             & (disp != 255) & (prev != 255))
        if m.sum() < 2000:
            return None
        sh = lambda d: (d[m].astype(np.float32) / 254 - 0.05) / 0.8
        return float(np.abs(sh(disp) - sh(prev)).mean())

    def _spike(self, ts, share):
        """True when the image at ts differs by more than JUMP_MAX from the images before and after it (each one that
        exists, at least one): a bad SIDhr file in the history. 26.11.2026: DWD's 08:30Z file (0.8 MB instead of ~3 MB)
        had DNI > 120 W/m2 on 87 % of its area (24 % ten minutes before and after); add_slot skipped it, but the
        restart at 09:14 forgot that, took it again as a late slot - late slots were never checked - and the timeline
        showed a cloud-free Europe at 08:30 (Munich, Milan, Vienna: no sun, full sun, no sun)."""
        jumps = [j for j in (self._jump(ts, share, back=(1, 2)), self._jump(ts, share, back=(-1, -2))) if j is not None]
        return bool(jumps) and min(jumps) > JUMP_MAX

    def _drop_slot(self, bad, why):
        with self.lock:
            for d in (self.obs, self.k, self.disp):
                d.pop(bad, None)
        for d in (self.verify.pending, self.verify.spending, *(v.spending for v in self.extra_verify)):
            for key in [key for key in d if key[1] == bad]:
                del d[key]
        self.skipped.add(bad)
        self.log(f"sunny: slot {ts_stamp(bad)} dropped ({why})")

    def _drop_spikes(self):
        """Drops the images of the history that are spikes (_spike), e.g. one taken before the check existed."""
        with self.lock:
            ts_all = sorted(self.obs)
        for t in ts_all[1:-1]:
            with self.lock:
                g = self.obs.get(t)
            if g is not None and self._spike(t, g.astype(np.float32)):
                self._drop_slot(t, "its sun share differs from the images before and after it by more than "
                                   f"{JUMP_MAX} on average")

    def add_slot(self, ts, sid_data, cth_data=None, sidin=False):
        """Ingest one slot as the newest image, make the forecast, hand it to the verification. False: slot skipped."""
        k, share, disp = self.ingest(ts, sid_data, cth_data, sidin)
        self._slot_diag(ts)
        self._kfog_ref, self._klow_ref = self._k_fog, self._k_low
        jump = self._jump(ts, share)
        if jump is not None and jump > JUMP_MAX and ts - STEP_MS in self.obs:
            before = self._jump(ts, share, back=(2,))
            if before is not None and before <= JUMP_MAX:  # the previous image was the odd one out: drop it
                self._drop_slot(ts - STEP_MS, f"sun share jumped by {jump:.2f} on average and back")
                jump = None
        if jump is not None and jump > JUMP_MAX and self.skips_in_row < JUMP_ACCEPT:
            self.skipped.add(ts)
            self.skips_in_row += 1
            self.log(f"sunny: slot {ts_stamp(ts)} skipped (sun share jumps by {jump:.2f} on average)")
            return False
        nj = self._night_jump(ts, disp)  # the same for the clouds shown at night (NIGHT_JUMP_MAX)
        if nj is not None and nj > NIGHT_JUMP_MAX and ts - STEP_MS in self.obs:
            before = self._night_jump(ts, disp, back=(2,))
            if before is not None and before <= NIGHT_JUMP_MAX:
                self._drop_slot(ts - STEP_MS, f"night clouds jumped by {nj:.2f} on average and back")
                nj = None
        if nj is not None and nj > NIGHT_JUMP_MAX and self.skips_in_row < JUMP_ACCEPT:
            self.skipped.add(ts)
            self.skips_in_row += 1
            self.log(f"sunny: slot {ts_stamp(ts)} skipped (night clouds jump by {nj:.2f} on average; CTH file "
                     f"{getattr(self, '_cth_used', None)})")
            return False
        self.skips_in_row = 0
        with self.lock:
            self.k[ts] = k.astype(np.float16)
            self.obs[ts] = share.astype(np.float16)
            self.disp[ts] = disp
            for t in [t for t in self.k if t < ts - K_KEEP_MS]:
                del self.k[t]
            for t in [t for t in self.obs if t < ts - OBS_KEEP_MS]:
                del self.obs[t]
                self.disp.pop(t, None)
            newest = ts >= (self.ref or 0)
        if not newest:
            return True
        res = self.forecast(ts)
        if res is None:
            return True
        variants, disp = res
        with self.lock:
            self.fc = {t: g.astype(np.float16) for t, g in variants["sat"].items()}
            for t, d in disp.items():
                if t not in self.obs:
                    self.disp[t] = d
            for t in [t for t in self.disp if t not in self.obs and t not in self.fc]:
                del self.disp[t]
            self.ref = ts
            self.disp_snaps[ts] = dict(self.disp)
            while len(self.disp_snaps) > KEEP_RUNS:
                self.disp_snaps.popitem(last=False)
        self.verify.take(ts, {n: v for n, v in variants.items() if v})
        for ev in self.extra_verify:
            try:
                ev.take(ts, {n: v for n, v in variants.items() if v})
            except Exception as e:
                self.log(f"sunny extra verify ({ev.prefix}) failed: {e}")
        threading.Thread(target=self.save_state, daemon=True).start()
        return True

    # ---------- warm start (14.11.2026: after every restart of the instance the clouds were missing for minutes -
    # the first run needs the last hour of satellite slots again; user: "Wolken erscheinen erst deutlich später") ----
    def _state_path(self):
        d = os.path.join(os.environ.get("VERIFY_LOG_DIR", os.path.dirname(os.path.abspath(__file__))), "state")
        return d, os.path.join(d, f"sunny{(self.area or {}).get('prefix', '') or 'de'}.npz")

    def save_state(self):
        if self.shift_ms or self.frozen or not self.ref or not hasattr(self, "_save_lock"):
            return
        if not self._save_lock.acquire(blocking=False):
            return
        try:
            with self.lock:
                parts = {f"obs_{t}": g for t, g in self.obs.items()}
                parts.update({f"fc_{t}": g for t, g in self.fc.items()})
                parts.update({f"disp_{t}": g for t, g in self.disp.items()})
                parts.update({f"k_{t}": g for t, g in self.k.items()})
                ref = self.ref
            d, path = self._state_path()
            os.makedirs(d, exist_ok=True)
            tmp = path[:-4] + ".tmp.npz"
            np.savez_compressed(tmp, ref=np.array([ref], np.int64), skipped=np.array(sorted(self.skipped), np.int64), **parts)
            os.replace(tmp, path)
        except Exception as e:
            self.log(f"sunny: state not saved: {e}")
        finally:
            self._save_lock.release()

    def load_state(self):
        """Continue with the run from before a restart when it is at most 30 min old. True when taken over."""
        self._save_lock = threading.Lock()
        try:
            z = np.load(self._state_path()[1])
            ref = int(z["ref"][0])
            if time.time() * 1000 - ref > 30 * 60_000:
                return False
            got = {"obs": {}, "fc": {}, "disp": {}, "k": {}}
            for key in z.files:
                kind, _, t = key.partition("_")
                if kind in got:
                    got[kind][int(t)] = z[key]
            if ref not in got["obs"] or not got["fc"] or got["obs"][ref].shape != (self.grid.ny, self.grid.nx):
                return False  # missing, or saved on another grid (the area grew)
            with self.lock:
                self.obs, self.fc, self.disp, self.k, self.ref = got["obs"], got["fc"], got["disp"], got["k"], ref
                self.disp_snaps[ref] = dict(self.disp)
            # the slots skipped as implausible stay skipped (before 26.11.2026 a restart forgot them, see _spike)
            self.skipped |= {int(t) for t in z["skipped"]} if "skipped" in z.files else set()
            self._drop_spikes()
            self.log(f"sunny: continuing with the run of {ts_stamp(ref)} from before the restart "
                     f"({len(got['obs'])} images, {len(got['fc'])} forecast steps)")
            return True
        except FileNotFoundError:
            return False
        except Exception as e:
            self.log(f"sunny: state not read: {e}")
            return False

    def _listing(self, url, pattern):
        text = self.fetch(url, timeout=60).decode("latin-1")
        return {stamp_ts(s): name for name, s in ((m.group(0), m.group(1)) for m in re.finditer(pattern, text))}

    def _load_ext(self, t):
        """The newest wide DNI file (EXT_RE) for slot t, read into self._ext; never an error for the slot."""
        if not SUNNY_EXT or not self.area or float(self.elev(t).max()) < SUN_ELEV:
            return
        try:
            files = self._listing(SID_URL, EXT_RE)
            c = max((x for x in files if 0 <= t - x <= EXT_MAX_MS), default=None)
            if c is None or (self._ext is not None and self._ext[0] == c):
                return
            t0 = time.time()
            lat, lon, v = read_nc(self.fetch(SID_URL + files[c], timeout=180), ["DNI"], box=EXT_BOX)
            first, self._ext = self._ext is None, (c, self.grid.regrid(lat, lon, v["DNI"], sigma=(0.6, 0.4)))
            if first:
                self.log(f"sunny: DNI beyond SIDhr's area from {files[c]} ({time.time() - t0:.1f} s)")
        except Exception as ex:
            self.log(f"sunny: wide DNI file failed: {ex}")

    def _wait_cth(self, t, e):
        """True: leave slot t for a later round because its own CTH file is not out yet. At night the SIDhr file comes
        ~6 min before the CTHin file of the same slot (20.11.2026: SIDhr 18:00 at 18:16:33, CTHin 18:00 at 18:22:16):
        taken at once, the slot was paired with the CTH of 10 min before and the map lagged one IR image all night.
        Waited for only while at least CTH_WAIT_AREA of the shown area is below DAY_ELEV (by day the DNI decides and
        nothing is held up), and at most CTH_WAIT_S after the SIDhr file was first seen (server-v1.79)."""
        if not self._ir_matters(e):
            return False
        return time.time() - self._sid_seen.setdefault(t, time.time()) < CTH_WAIT_S

    def _ir_matters(self, e):
        """At least CTH_WAIT_AREA of the shown area is below DAY_ELEV (the IR cloud tops decide there)."""
        ins = self.inside() > 0.5
        return bool(ins.any()) and float((e[ins] < DAY_ELEV).mean()) >= CTH_WAIT_AREA

    def _cth_pick(self, t, cands, night):
        """The CTH file for slot t from cands [(slot, file name), nearest first] that has its cloud mask
        (CTH_CLEAR_MIN): (bytes, name); "wait" when t's own file is broken, night and seen broken less than CTH_FIX_S
        ago (DWD replaces most within ~5 min); the nearest when all are broken."""
        first = None
        for c, name in cands:
            data = self.fetch(CTH_URL + name, timeout=120)
            first = first or (data, name)
            share = cth_clear_share(data)
            if share is None or share >= CTH_CLEAR_MIN:  # unreadable: ingest says so, as before
                if name in self._cth_bad:
                    self.log(f"sunny: CTH file {name} replaced by DWD, clear share now {share}")
                    del self._cth_bad[name]
                return data, name
            if name not in self._cth_bad:
                self.log(f"sunny: CTH file {name} without its cloud mask or with a broken swath (clear share {share:.3f}), not used")
            seen = self._cth_bad.setdefault(name, time.time())
            if c == t and night and time.time() - seen < CTH_FIX_S:
                return "wait"
        self.log(f"sunny: slot {ts_stamp(t)} only CTH files without the cloud mask near, the nearest used")
        return first

    def update(self):
        if self.frozen:
            return 0
        sids = self._listing(SID_URL, r"SIDhr(\d{12})EUv4\.nc\.bz2")
        if not sids:
            return 0
        newest = max(sids)
        self.skipped = {t for t in self.skipped if t > newest - OBS_KEEP_MS}
        # new slots, plus late ones up to K_KEEP_MS before the newest image (not the whole history after a start)
        # (a slot made from the cloud tops alone, IR_FALLBACK, is taken again once its SIDhr file is there)
        want = [t for t in sorted(sids) if t > newest - OBS_KEEP_MS and (t not in self.obs or t in self.ir_only)
                and t not in self.skipped and t > (self.ref or 0) - K_KEEP_MS]
        if not want:
            return self._ir_fallback(newest) if IR_FALLBACK else 0
        if self.ref is None:  # first start: the last hour (the app's history and the motion), not all 3 h
            want = want[-7:]
        cths = None
        n = 0
        self._sid_seen = {t: s for t, s in self._sid_seen.items() if t > newest - OBS_KEEP_MS}
        self._cth_bad = {n: s for n, s in self._cth_bad.items() if s > time.time() - OBS_KEEP_MS / 1000}
        for t in want:
            e = self.elev(t)
            cth = None
            if float(e.min()) < DAY_ELEV:  # IR needed somewhere (low sun, night)
                try:
                    cths = cths if cths is not None else self._listing(CTH_URL, r"CTHin(\d{12})nEU\.nc\.bz2")
                    if t not in cths and self._wait_cth(t, e):
                        break  # this slot (and the newer ones) in a later round
                    near = sorted((c for c in cths if abs(c - t) <= 10 * 60_000), key=lambda c: abs(c - t))
                    if near:  # the nearest file that has its cloud mask (CTH_CLEAR_MIN)
                        got = self._cth_pick(t, [(c, cths[c]) for c in near], self._ir_matters(e))
                        if got == "wait":
                            break  # this slot (and the newer ones) in a later round, once DWD has replaced the file
                        cth, self._cth_used = got  # named when the slot is skipped (NIGHT_JUMP_MAX)
                except Exception as ex:
                    self.log(f"sunny: CTH failed: {ex}")
            data = self.fetch(SID_URL + sids[t], timeout=120)
            self._load_ext(t)
            if t < (self.ref or 0):  # an older slot that arrived late: history only, no forecast from it
                k, share, disp = self.ingest(t, data, cth)
                self._slot_diag(t)
                nj = [j for j in (self._night_jump(t, disp), self._night_jump(t, disp, back=(-1, -2))) if j is not None]
                if self._spike(t, share) or (nj and min(nj) > NIGHT_JUMP_MAX):
                    self.skipped.add(t)
                    self.log(f"sunny: late slot {ts_stamp(t)} skipped (sun share differs from its neighbours by "
                             f"more than {JUMP_MAX} on average)")
                    continue
                with self.lock:
                    self.obs[t], self.disp[t] = share.astype(np.float16), disp
                    if t >= self.ref - K_KEEP_MS:
                        self.k[t] = k.astype(np.float16)
            else:
                self.add_slot(t, data, cth)
            self.ir_only.discard(t)  # the DNI slot replaces one made from the cloud tops alone
            n += 1
        if IR_FALLBACK:
            n += self._ir_fallback(newest)
        return n

    def _ir_fallback(self, newest_sid):
        """DWD's SIDhr files late (24.11.2026: none after 07:00Z for hours; 01.12.2026 08:50-12:10Z with the 10-min CTH
        too): the slots after the newest SIDhr one are made from the 15-min SIDin file by day (SIDIN_F), else the model,
        and the IR cloud tops (10- or 15-min CTH) at low sun / night, see IR_FALLBACK - so the map, its history and the
        forecast go on instead of freezing or emptying. Returns the number of slots added."""
        now = time.time() * 1000
        if now - newest_sid < IR_FALLBACK_MS + 20 * 60_000:  # a SIDhr file normally comes ~16 min after its slot
            return 0
        # 01.12.2026: the 10-min CTH ("nEU") stopped with SIDhr - the 15-min full-disc files go on (see SIDIN_F)
        cths = self._listing(CTH_URL, r"CTHin(\d{12})nEU\.nc\.bz2")
        cth15 = self._listing(CTH_URL, CTH15_RE)
        sidin = self._listing(SID_URL, SIDIN_RE)
        wide = self._listing(SID_URL, EXT_RE) if SUNNY_EXT else {}  # the 10-min full-disc file: the same DNI as SIDhr's
        have = {t for t in set(cths) | set(cth15) | set(sidin) | set(wide) if t % STEP_MS == 0}  # 15-min files: :00 and :30
        if not have or max(have) - newest_sid < IR_FALLBACK_MS:
            return 0
        want = [t for t in sorted(have) if t > newest_sid and t not in self.obs and t not in self.skipped
                and t > (self.ref or 0) and t > max(have) - OBS_KEEP_MS]
        n, kinds = 0, set()
        for t in want[-7:]:
            src = wide.get(t) or sidin.get(t)
            sid = self.fetch(SID_URL + src, timeout=180) if src and float(np.nanmax(self.elev(t))) >= SUN_ELEV else None
            names = [(t, n) for n in (cths.get(t), cth15.get(t)) if n]  # the 10-min file, else the 15-min one
            cth = self._cth_pick(t, names, False)[0] if names else None  # (CTH_CLEAR_MIN)
            if sid is None and cth is None:  # only a SIDin file, and the sun is down: nothing to make it from
                continue
            self.ir_only.add(t)
            if self.add_slot(t, sid, cth, sidin=sid is not None and t not in wide):
                n += 1
                kinds.add("model / cloud tops" if sid is None else "full-disc DNI" if t in wide else "15-min SID")
            else:
                self.ir_only.discard(t)
        self.ir_only = {t for t in self.ir_only if t > now - OBS_KEEP_MS}
        if n:
            self.log(f"sunny: DWD's SIDhr files late (newest {ts_stamp(newest_sid)}), {n} slot(s) up to "
                     f"{ts_stamp(want[-1])} from {' + '.join(sorted(kinds))} (IR cloud tops at low sun)")
        return n

    def verify_step(self):
        if not self.ref:
            return 0, 0
        g, s = self.verify.step(self.ref)
        for ev in self.extra_verify:
            try:
                s += ev.step(self.ref)[1]
            except Exception as e:
                self.log(f"sunny extra verify ({ev.prefix}) failed: {e}")
        return g, s

    def _wait_ready(self):
        """After a start: wait (READY_WAIT_S at most) for the first cloud mask and the model's low cloud, so the first
        slots are not made without the gate or the fog cap (CLM_STALE_MS)."""
        t0 = time.time()
        if CLM_GATE and ((self.area or {}).get("clm") or self.area is None):
            while not self._clm_cache and time.time() - t0 < READY_WAIT_S[0]:
                time.sleep(5)
        if self.model and LOWCC_W > 0:
            while self.model.low is None and time.time() - t0 < READY_WAIT_S[1]:
                time.sleep(5)
        self.log(f"sunny: ready after {time.time() - t0:.0f}s (mask {'yes' if self._clm_cache else 'no'}, "
                 f"model {'yes' if self.model and self.model.low is not None else 'no'})")

    def clm_loop(self):
        """EUMETSAT's cloud mask (CLM_GATE, and beyond DWD's area), fetched in the background every CLM_EVERY_S - never
        in the slot loop: on 15.11.2026 EUMETView answered HTTP 500 after 20 s, and fetching it per slot (up to four
        tries) held sunny for all of Europe up for 16 minutes per update. The newest image and the one before it
        (clm_latest), each once."""
        while True:
            try:
                last = clm_latest(self.fetch)
                for t in ((last - 900_000, last) if last is not None else ()):
                    with self.lock:
                        have = t in self._clm_cache
                    if have:
                        continue
                    c = clm_cloud(self.fetch, t)
                    if c is None:
                        continue
                    grid = self.grid.regrid(c[0], c[1], c[2], sigma=(0.7, 0.7))
                    u8 = np.where(np.isfinite(grid), np.round(np.clip(grid, 0, 1) * 254), 255).astype(np.uint8)
                    with self.lock:  # by image time, CLM_KEEP_MS (uint8: ~2 MB each instead of ~9)
                        self._clm_cache[t] = u8
                        for old in [o for o in self._clm_cache if o < max(self._clm_cache) - CLM_KEEP_MS]:
                            del self._clm_cache[old]
            except Exception as e:
                self.log(f"sunny: cloud mask failed: {e}")
            time.sleep(CLM_EVERY_S)

    def loop(self):
        self.load_state()
        if (self.area or {}).get("clm"):
            threading.Thread(target=self.clm_loop, daemon=True).start()
            threading.Thread(target=self.metar_loop, daemon=True).start()
        elif self.area is None:  # Germany: the mask for CLM_GATE (v2.37, no fill: DWD covers it all), the METARs for
            threading.Thread(target=self.clm_loop, daemon=True).start()  # the night check only (no fog cap)
            threading.Thread(target=self.metar_loop, kwargs={"fog": False}, daemon=True).start()
        if self.stations:
            threading.Thread(target=self.stations.loop, daemon=True).start()
        if self.model:
            threading.Thread(target=self.model_loop, daemon=True).start()
        self._wait_ready()
        while True:
            started = time.time()
            try:
                n = self.update()
                if n:
                    self.cycle_s = round(time.time() - started, 1)
                    self.log(f"[{datetime.now():%H:%M:%S}] sunny: +{n} images, latest "
                             f"{datetime.fromtimestamp(self.ref / 1000, timezone.utc):%H:%M}Z, {self.cycle_s}s")
            except Exception as e:  # keep serving the last good data
                self.log(f"sunny update failed: {e}")
            try:
                g, s = self.verify_step()
                if g or s:
                    self.log(f"[{datetime.now():%H:%M:%S}] sunny verify: {g} grid, {s} station lines")
            except Exception as e:
                self.log(f"sunny verify failed: {e}")
            time.sleep(POLL_S)

    def model_loop(self):
        while True:
            try:
                n = self.model.refresh(self.inside())
                if n:
                    self.log(f"[{datetime.now():%H:%M:%S}] sunny: model sunshine for {n} points")
            except Exception as e:
                self.log(f"sunny model failed: {e}")
            time.sleep(60)

    # ---------- serving (same API as clouds.CloudNowcast) ----------
    def frames(self):
        with self.lock:
            return ([{"ts": t, "fc": False} for t in sorted(self.obs)] +
                    [{"ts": t, "fc": True} for t in sorted(self.fc) if t not in self.obs]), self.ref

    def health(self):
        frames, ref = self.frames()
        age = round((time.time() * 1000 - ref) / 60_000) if ref else None
        return {"frames": len(frames), "obs": sum(not f["fc"] for f in frames), "ref": ref, "age_min": age,
                "cycle_s": self.cycle_s, "stations": len(self.stations.values) if self.stations else 0,
                "model": bool(self.model and self.model.share is not None), "replay": bool(self.shift_ms),
                "skipped": len(self.skipped), "ir_only": len(self.ir_only)}

    def has_run(self, run):
        with self.lock:
            return run in self.disp_snaps

    def _frame(self, ts, run):
        with self.lock:
            g = self.disp_snaps.get(run, {}).get(ts)
            return g if g is not None else self.disp.get(ts)

    SMOOTH_CELLS = 0.8  # Gaussian sigma in grid cells for the map tiles (_grey_alpha)

    def _grey_alpha(self, g, bbox, w, h, col_row=None):
        minx, miny, maxx, maxy = bbox
        if col_row is None:
            X, Y = np.meshgrid(minx + (np.arange(w) + 0.5) / w * (maxx - minx), maxy - (np.arange(h) + 0.5) / h * (maxy - miny))
            col_row = tuple(v.astype(np.float32) for v in self.grid.to_pixels(X, Y))
        col, row = col_row
        # server-v2.08: smooth upsampling - the grid smoothed by SMOOTH_CELLS, then bicubic. Bilinear made every cloud
        # outline a staircase of grid cells with straight sides and right-angled corners when zoomed in (user,
        # 26.11.2026: "eckige Kanten", 4 km cells at 50 N: ~40 px each at zoom 10). Only the crop the tile needs is
        # smoothed; its margin (> 3 sigma) keeps neighbouring tiles identical along their common edge.
        pad = int(3 * self.SMOOTH_CELLS) + 3
        c0, r0 = max(int(np.floor(col.min())) - pad, 0), max(int(np.floor(row.min())) - pad, 0)
        c1, r1 = min(int(np.ceil(col.max())) + pad + 1, g.shape[1]), min(int(np.ceil(row.max())) + pad + 1, g.shape[0])
        if c0 >= c1 or r0 >= r1:  # the tile lies outside the grid
            z = np.zeros(col.shape, np.uint8)
            return z, z, col_row
        sub = g[r0:r1, c0:c1]
        ok = (sub < 255).astype(np.float32)
        blur = lambda a: cv2.GaussianBlur(a, (0, 0), self.SMOOTH_CELLS, borderType=cv2.BORDER_CONSTANT)
        vs, ks = blur(np.where(sub < 255, sub, 0).astype(np.float32)), blur(ok)
        cc, rr = col - np.float32(c0), row - np.float32(r0)
        v = cv2.remap(vs, cc, rr, cv2.INTER_CUBIC, borderMode=cv2.BORDER_CONSTANT, borderValue=0)
        kn = np.clip(cv2.remap(ks, cc, rr, cv2.INTER_CUBIC, borderMode=cv2.BORDER_CONSTANT, borderValue=0), 0, 1)
        ins = cv2.remap(self.inside(), col, row, cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT, borderValue=0)
        grey = np.clip(v / np.maximum(kn, 1e-3), 0, 255).astype(np.uint8)
        alpha = ((ins > 0.5) & (kn > 0.5)).astype(np.uint8) * 255
        return grey, alpha, col_row

    def image(self, ts, bbox, w, h, run=None, fmt="png"):
        """Cloud value as a grey + alpha PNG or lossless WebP (fmt, tileimg.py; alpha 0 outside the shown area or where
        unknown); None: unknown frame. run: the run a tile key names; its frames while it is kept, else (or for a frame
        it lacks) the current ones."""
        g = self._frame(ts, run)
        if g is None:
            return None
        grey, alpha, _ = self._grey_alpha(g, bbox, w, h)
        return tileimg.encode(Image.fromarray(np.dstack([grey, alpha]), "LA"), fmt, "cloud", 3)

    ATLAS_COLS = 8

    def image_atlas(self, t0, n, bbox, w, h, run=None, fmt="png", margin=0):
        """The frames t0, t0 + 10 min, ... (n of them) of one map tile in ONE grey + alpha PNG, ATLAS_COLS cells of
        w x h per row (a frame the run lacks stays transparent). The app loads one of these per tile position for the
        whole sunny timeline instead of one tile per time step (15.11.2026: ~250 requests, clouds came in late).
        margin (server-v2.02): each cell is the tile plus this many pixels of its neighbours on every side
        (w + 2 margin wide), so the app can smooth and interpolate across tile edges: without them the smoothed
        clouds showed the tile squares (user 25.11.2026: "a big grey area is made of squares with hard edges")."""
        if margin:
            minx, miny, maxx, maxy = bbox
            dx, dy = (maxx - minx) / w * margin, (maxy - miny) / h * margin
            bbox, w, h = (minx - dx, miny - dy, maxx + dx, maxy + dy), w + 2 * margin, h + 2 * margin
        rows = -(-n // self.ATLAS_COLS)  # only as many columns as the frames need (server-v1.69; cell i stays at
        out = np.zeros((rows * h, min(n, self.ATLAS_COLS) * w, 2), np.uint8)  # (i // ATLAS_COLS, i % ATLAS_COLS))
        col_row = None
        for i in range(n):
            g = self._frame(t0 + i * STEP_MS, run)
            if g is None:
                continue
            grey, alpha, col_row = self._grey_alpha(g, bbox, w, h, col_row)
            r, c = divmod(i, self.ATLAS_COLS)
            out[r * h:(r + 1) * h, c * w:(c + 1) * w, 0], out[r * h:(r + 1) * h, c * w:(c + 1) * w, 1] = grey, alpha
        return tileimg.encode(Image.fromarray(out, "LA"), fmt, "cloud", 3)

    def point(self, lat, lon):
        """Series at a place (3 x 3 mean, ~6 km), or [] outside the shown area."""
        col, row = (int(round(float(v))) for v in self.grid.to_pixels(*merc(lon, lat)))
        if not (1 <= col < self.grid.nx - 1 and 1 <= row < self.grid.ny - 1) or self.inside()[row, col] <= 0.5:
            return []
        frames, _ = self.frames()
        out = []
        with self.lock:
            for f in frames:
                g = self.obs.get(f["ts"]) if not f["fc"] else self.fc.get(f["ts"])
                d = self.disp.get(f["ts"])
                if g is None or d is None:
                    continue
                c = d[row - 1:row + 2, col - 1:col + 2]
                c = c[c < 255]
                s = g[row - 1:row + 2, col - 1:col + 2].astype(np.float32)
                if not c.size:
                    continue
                cloud, sun = float(c.mean()) / 254, float(np.nanmean(s)) if np.isfinite(s).any() else 0.0
                # At a low sun the beam is below the 120 W/m2 of "sunshine" whatever the sky: the app said "no sun" over
                # an hour before sunset - in Scandinavia most of the winter day - next to a clear map. There the place
                # gets the share the map shows (server-v2.59; the map's value is made for that, see _display). The
                # forecast and its scores keep the real share.
                e = float(sun_elevation(f["ts"] - self.shift_ms, lat, lon))
                if e < LOW_E0:
                    shown = min(1.0, max(0.0, 1.0 - (cloud - 0.05) / 0.8))
                    w = min(1.0, max(0.0, (LOW_E0 - e) / 2.0))
                    sun = w * shown + (1 - w) * sun
                out.append({"ts": f["ts"], "fc": f["fc"], "cloud": round(cloud, 3), "sun": round(sun, 3)})
        return out

    # ---------- development ----------
    def dev_replay(self, at, folder):
        """DEV only: replay archived files (folder with SIDhr / CTHin files) up to the UTC slot `at` as if it were now:
        frames are relabelled to the current time, the sun geometry stays at the archived time."""
        at_ts = stamp_ts(at)
        now_slot = int(time.time() * 1000) // STEP_MS * STEP_MS - 20 * 60_000
        shift = now_slot - at_ts
        self.frozen = True
        with self.lock:
            self.obs, self.fc, self.disp, self.k, self.ref = {}, {}, {}, {}, None
            self.shift_ms = shift
        n = 0
        for t in range(at_ts - 18 * STEP_MS, at_ts + 1, STEP_MS):
            fp = os.path.join(folder, f"SIDhr{ts_stamp(t)}EUv4.nc.bz2")
            if not os.path.exists(fp):
                continue
            cp = os.path.join(folder, f"CTHin{ts_stamp(t)}nEU.nc.bz2")
            cth = open(cp, "rb").read() if os.path.exists(cp) else None
            self.add_slot(t + shift, open(fp, "rb").read(), cth)
            n += 1
        self.verify.pending.clear()
        self.verify.spending.clear()
        return n

    def dev_reset(self):
        with self.lock:
            self.obs, self.fc, self.disp, self.k, self.ref = {}, {}, {}, {}, None
            self.shift_ms = 0
        self.frozen = False
