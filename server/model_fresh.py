"""Does the weather model behind the app's 24 h / 3-day / 7-day strips still get new runs?

30.11.2026: Open-Meteo stopped its regridded ICON data sets and kept the native ones; our Open-Meteo image (03.11.)
still preferred the old sets wherever they had a value. The strips in southern and eastern Europe showed the run of
30.11. 12Z until 05.12., in North America until 08.12. Every request was answered, so no probe noticed.

So this looks at the ANSWER, not at names or run times: twice an hour the temperatures the app would show at fixed
places (the app's own model choice, model_check.om_model) are compared with the answer before at the same valid hours.
A new run changes nearly all of them (1 - 50 % stay the same, 28.11. - 10.12.); SAME or more the same = no new run.
changed() gives the time of the last new run per key; it goes into the health rows as a source (rainy_server.
source_ages), so the operator's push (opswatch.py) and the daily report (daily_report.py) watch it like any other.
The state survives restarts (verify_log/models/fresh.json) - with several deploys a day the age would never grow.
"""
import json
import math
import os
import threading
import time

EVERY_S = 1800
SAME = 0.8        # share of equal temperatures at the same valid hours = still the same run
MIN_HOURS = 6     # fewer hours to compare (after a long outage): start over
# key: (name, model, places, hours ahead that are compared, minutes without a new run until it is an alarm)
WATCH = {
    "model:de": ("Wettermodell Deutschland", "icon_seamless", ((52.5, 13.4), (50.9, 7.0), (48.1, 11.6)), (2, 24), 10 * 60),
    "model:de3": ("Wettermodell Deutschland Tag 3", "icon_seamless", ((52.5, 13.4), (50.9, 7.0), (48.1, 11.6)), (54, 76), 18 * 60),
    "model:eu": ("Wettermodell Europa", "icon_seamless", ((40.4, -3.7), (38.0, 23.7), (44.4, 26.1)), (2, 48), 16 * 60),
    "model:na": ("Wettermodell Nordamerika", "icon_seamless", ((41.9, -87.6), (43.7, -79.4), (32.8, -96.8)), (2, 48), 18 * 60),
    "model:nordic": ("Wettermodell Skandinavien", "metno_nordic", ((59.9, 10.8), (60.2, 24.9)), (2, 36), 10 * 60),
    "model:uk": ("Wettermodell Großbritannien", "ukmo_uk_deterministic_2km", ((52.5, -1.9), (53.3, -6.3)), (2, 36), 16 * 60),
    "model:it": ("Wettermodell Italien", "italia_meteo_arpae_icon_2i", ((41.9, 12.5), (38.1, 13.4)), (2, 36), 28 * 60),  # 2 runs a day
}
NAME = {k: v[0] for k, v in WATCH.items()}
MAX_MIN = {k: v[4] for k, v in WATCH.items()}


class ModelFresh:
    def __init__(self, fetch, log, om_url, path):
        self.fetch, self.log, self.om, self.path = fetch, log, om_url.rstrip("/"), path
        self.state = {}   # key -> one {"at": ms of the last new run, "v": {valid time s: temperature}} per place
        try:
            with open(path) as f:
                got = json.load(f)
            # a place added or removed in WATCH starts over
            self.state = {k: s for k, s in got.items() if k in WATCH and len(s) == len(WATCH[k][2])}
        except (OSError, ValueError, AttributeError, TypeError):
            pass

    def note(self, key, place, values, now_ms):
        """values: {valid time (s, as text): temperature} of one place, only the hours that have one."""
        s = self.state.setdefault(key, [{} for _ in WATCH[key][2]])[place]
        if len(values) < MIN_HOURS:   # the model answers without values: no new run either - the age goes on
            if s:
                return
            values = {}
        old = s.get("v") or {}
        both = [t for t in values if t in old]
        if len(both) < MIN_HOURS or sum(abs(values[t] - old[t]) < 0.05 for t in both) / len(both) < SAME:
            s["at"] = now_ms
        s["v"] = values

    def poll(self, now=None):
        """Ask once for every model (one request each) and compare."""
        now = now or time.time()
        for model in sorted({v[1] for v in WATCH.values()}):
            keys = [k for k, v in WATCH.items() if v[1] == model]
            where = sorted({p for k in keys for p in WATCH[k][2]})
            q = (f"{self.om}/v1/forecast?latitude={','.join(f'{p[0]:.2f}' for p in where)}"
                 f"&longitude={','.join(f'{p[1]:.2f}' for p in where)}&hourly=temperature_2m"
                 f"&forecast_hours={max(WATCH[k][3][1] for k in keys) + 1}&timeformat=unixtime&timezone=GMT&models={model}")
            try:
                d = json.loads(self.fetch(q, timeout=60))
                d = d if isinstance(d, list) else [d]
                if len(d) != len(where):
                    raise ValueError(f"{len(d)} answers for {len(where)} places")
            except Exception as e:  # not answering is om_probe_loop's business
                self.log(f"model freshness: {model}: {str(e)[:80]}")
                continue
            for k in keys:
                lo, hi = WATCH[k][3]
                for i, p in enumerate(WATCH[k][2]):
                    h = d[where.index(p)].get("hourly") or {}
                    self.note(k, i, {str(t): v for t, v in zip(h.get("time", []), h.get("temperature_2m", []))
                                     if v is not None and math.isfinite(v) and lo * 3600 <= t - now < hi * 3600}, int(now * 1000))
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            with open(self.path + ".tmp", "w") as f:
                json.dump(self.state, f)
            os.replace(self.path + ".tmp", self.path)
        except OSError as e:
            self.log(f"model freshness not saved: {e}")

    def changed(self):
        """{key: time (ms) of the last new run}, the oldest of its places."""
        return {k: min(x["at"] for x in s) for k, s in list(self.state.items()) if s and all("at" in x for x in s)}

    def loop(self):
        while True:
            try:
                self.poll()
            except Exception as e:
                self.log(f"model freshness failed: {e}")
            time.sleep(EVERY_S)

    def start(self):
        threading.Thread(target=self.loop, daemon=True).start()
        return self
