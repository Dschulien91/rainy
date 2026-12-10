"""Quality checks for hourly gauge rows (server-v2.29).

Stuck gauges: since 27.11.2026 the METAR station K2W6 (Maryland) reported 1.00 / 1.80 / 2.40 inches (25.4 / 45.7 /
61.0 mm) at the same minutes of EVERY hour, day and night (~71 rows a day). As truth it made the USA hourly gauge
mean ~0.95 mm per hour instead of ~0.06 and every forecast's amount ratio x0.03-0.06 (score_competitors, 02.12.).
Real rain never repeats the same value >= 0.1 inch at the same minute of the hour for hours: a station with at least
STUCK_REPEATS such repeats in the rows looked at (a day file, or the last hours kept by the writer) is dropped.

Partial hours (server-v2.35): ~1080 of the ~2900 US stations (AWOS) send a routine METAR every 20 minutes (:15 / :35 /
:55). Their P group is the precipitation since the last HOURLY report - it grows within the hour (rising in 8734 of
9085 wet hours 20.11.-03.12.) - and many send it at :55 only (no P group at :15 / :35 = read as 0 mm). Kept as hourly
truth those rows were 20- and 40-minute sums or false "dry" hours. The hourly report goes out from :45 to :00
(99.7 % of the reports of the stations with one report an hour): metar_hourly keeps those rows only.
"""
HOURLY_FROM_MIN = 45  # a METAR row counts as an hourly amount when sent at minute HOURLY_FROM_MIN..59 or 0
STUCK_MIN_MM = 2.54   # 0.1 inch: smaller values (0.01 / 0.02 inch) do repeat in steady drizzle
STUCK_REPEATS = 6
STUCK_BIG_MM, STUCK_BIG_REPEATS = 10.0, 2   # the same >= 10 mm three hours in a row is never rain (server-v2.53: after a
#                                             restart K2W6 wrote 6-7 rows of 61 mm before the rule above saw it, 07./08.12.)


def stuck_gauges(rows):
    """rows: (station, end time ms, mm). The stations whose value >= STUCK_MIN_MM equals their own value exactly one
    hour earlier at least STUCK_REPEATS times."""
    by = {}
    for sid, t, mm in rows:
        by.setdefault(sid, {})[int(t)] = mm
    out = set()
    for sid, v in by.items():
        n = sum(1 for t, mm in v.items() if mm is not None and mm >= STUCK_MIN_MM and v.get(t - 3600_000) == mm)
        big = sum(1 for t, mm in v.items() if mm is not None and mm >= STUCK_BIG_MM and v.get(t - 3600_000) == mm)
        if n >= STUCK_REPEATS or big >= STUCK_BIG_REPEATS:
            out.add(sid)
    return out


def metar_hourly(t):
    """True when a METAR row with end time t (ms) is an hourly report (see HOURLY_FROM_MIN); Canada's SWOB rows
    (ids "CA-...") end at :00 and always pass."""
    m = (int(t) // 60_000) % 60
    return m >= HOURLY_FROM_MIN or m == 0
