"""Quality checks for hourly gauge rows (server-v2.29).

Stuck gauges: since 27.11.2026 the METAR station K2W6 (Maryland) reported 1.00 / 1.80 / 2.40 inches (25.4 / 45.7 /
61.0 mm) at the same minutes of EVERY hour, day and night (~71 rows a day). As truth it made the USA hourly gauge
mean ~0.95 mm per hour instead of ~0.06 and every forecast's amount ratio x0.03-0.06 (score_competitors, 02.12.).
Real rain never repeats the same value >= 0.1 inch at the same minute of the hour for hours: a station with at least
STUCK_REPEATS such repeats in the rows looked at (a day file, or the last hours kept by the writer) is dropped.
"""
STUCK_MIN_MM = 2.54   # 0.1 inch: smaller values (0.01 / 0.02 inch) do repeat in steady drizzle
STUCK_REPEATS = 6


def stuck_gauges(rows):
    """rows: (station, end time ms, mm). The stations whose value >= STUCK_MIN_MM equals their own value exactly one
    hour earlier at least STUCK_REPEATS times."""
    by = {}
    for sid, t, mm in rows:
        by.setdefault(sid, {})[int(t)] = mm
    out = set()
    for sid, v in by.items():
        n = sum(1 for t, mm in v.items() if mm is not None and mm >= STUCK_MIN_MM and v.get(t - 3600_000) == mm)
        if n >= STUCK_REPEATS:
            out.add(sid)
    return out
