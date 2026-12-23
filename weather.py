"""
Daily-high temperature model for Polymarket weather markets ("Highest temperature in Miami on ...").

Method (rebuilt after the Dec 21 miss, see README "Weather"):
  1. Anchor on the NWS grid forecast high (human forecasters + bias-corrected blend), not raw
     model 2 m temperatures.
  2. Add this station's recent NWS miss (actual - NWS), shrunk toward 0 while the sample is small.
  3. Nowcast: shift by part of how far the latest observation runs above/below the NWS hourly curve.
  4. Floor: the settled high cannot end below the highest ROUTINE METAR already reported today.
     Settlement (Polymarket rules, Dec 2026): highest hourly-temperature remark (T-group, tenths of
     a degree C) of any routine METAR on the local date; SPECI, 5-minute data and the NWS daily
     climate report do NOT count. That value often runs 1-2 F below the official daily high.
  5. Uncertainty: wide in the morning (2.0 F), narrowing through the afternoon; wider again when the
     sky is clearer or cloudier than forecast.
  6. Blend with the market price (50/50 by default): a liquid market is information, and a 20+ point
     disagreement is treated as "I am probably missing something", not as a huge edge.

Usage:
  python3 weather.py forecast KMIA                      # probabilities for today's high
  python3 weather.py forecast KMIA --prices "78-:2,79-80:2,81-82:45,83-84:48,85-86:4,87+:2" --log
  python3 weather.py grade                              # fill in actual highs, print the track record
Prices are market "Yes" prices in cents. Bucket names: "81-82", "78-" (or below), "87+" (or above).
"""
import argparse
import csv
import datetime as dt
import json
import math
import os
import sys
import urllib.request
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
LOG = os.path.join(HERE, "data", "weather_log.csv")
ACTUALS = os.path.join(HERE, "data", "weather_actuals.csv")
API = "https://api.weather.gov"

STATIONS = {"KMIA": {"lat": 25.79, "lon": -80.32, "tz": "America/New_York", "city": "Miami"}}

MKT_WEIGHT = float(os.environ.get("PF_WX_MKT_WEIGHT", "0.5"))  # weight on market price in the blend
MIN_EDGE = float(os.environ.get("PF_WX_MIN_EDGE", "0.06"))     # blended prob - price needed to bet
KELLY = float(os.environ.get("PF_KELLY", "0.25"))
MAX_STAKE = float(os.environ.get("PF_WX_MAX_STAKE", "0.02"))   # per bucket, fraction of bankroll
BIAS_SHRINK = 5        # bias = sum(errors) / (n + BIAS_SHRINK)
RED_FLAG = 0.20        # |model - market| above this: halve stake, say so
MAX_MARKET = float(os.environ.get("PF_WX_MAX_MARKET", "0.03"))  # all buckets of one market together

SKY_COVER = [("overcast", 95), ("mostly cloudy", 70), ("partly cloudy", 45), ("partly sunny", 55),
             ("cloudy", 95), ("mostly clear", 20), ("mostly sunny", 20), ("a few clouds", 20),
             ("clear", 0), ("sunny", 0), ("fair", 5)]


# ---------- data ----------
def get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "gorilla-prep-weather/1.0",
                                               "Accept": "application/geo+json"})
    with urllib.request.urlopen(req, timeout=25) as r:
        return json.load(r)


def settlement_reports(station, day, tz):
    """Routine METARs for the local date: [(local dt, F from T-group or body, raw)].
    Source: Iowa State's METAR archive (report_type=3 = routine only), mirroring aviationweather.gov,
    which is the markets' resolution source."""
    import re
    d2 = day + dt.timedelta(days=1)
    url = ("https://mesonet.agron.iastate.edu/cgi-bin/request/asos.py?station=" + station[1:] +
           f"&data=metar&year1={day.year}&month1={day.month}&day1={day.day}"
           f"&year2={d2.year}&month2={d2.month}&day2={d2.day}&tz={tz}&format=onlycomma&report_type=3")
    req = urllib.request.Request(url, headers={"User-Agent": "gorilla-prep-weather/1.0"})
    text = urllib.request.urlopen(req, timeout=25).read().decode()
    out = []
    for r in csv.DictReader(text.splitlines()):
        m = r.get("metar") or ""
        if not r.get("valid", "").startswith(str(day)) or m.startswith("SPECI"):
            continue
        t = re.search(r" T([01])(\d{3})[01]\d{3}", m)
        if t:
            c = (-1 if t.group(1) == "1" else 1) * int(t.group(2)) / 10
        else:
            b = re.search(r" (M?\d{2})/(M?\d{2})? ", m)
            if not b:
                continue
            c = int(b.group(1).replace("M", "-"))
        ts = dt.datetime.fromisoformat(r["valid"]).replace(tzinfo=ZoneInfo(tz))
        out.append((ts, c_to_f(c), m))
    return out


def settle_round(f):
    """Polymarket rounding: nearest whole F, exact halves up."""
    return math.floor(f + 0.5)


def c_to_f(c):
    return c * 9 / 5 + 32


def observations(station, day, tz):
    """All readings (hourly METAR and 5-minute) for a local calendar day: [(local dt, F, sky)]."""
    start = dt.datetime.combine(day, dt.time(0), ZoneInfo(tz)).astimezone(dt.timezone.utc)
    end = start + dt.timedelta(days=1)
    js = get(f"{API}/stations/{station}/observations?start={start:%Y-%m-%dT%H:%M:%SZ}"
             f"&end={end:%Y-%m-%dT%H:%M:%SZ}")
    out = []
    for f in js.get("features", []):
        p = f["properties"]
        t = (p.get("temperature") or {}).get("value")
        if t is None:
            continue
        ts = dt.datetime.fromisoformat(p["timestamp"]).astimezone(ZoneInfo(tz))
        out.append((ts, c_to_f(t), (p.get("textDescription") or "").lower()))
    return sorted(out)


def nws_forecast(lat, lon, tz):
    """NWS grid max for each local day, hourly temps and hourly sky cover (local hour -> value)."""
    pt = get(f"{API}/points/{lat},{lon}")["properties"]
    grid = get(pt["forecastGridData"])["properties"]
    hourly = get(pt["forecastHourly"])["properties"]["periods"]
    maxt = {}
    for v in grid["maxTemperature"]["values"]:
        d = dt.datetime.fromisoformat(v["validTime"].split("/")[0]).astimezone(ZoneInfo(tz)).date()
        maxt[d] = c_to_f(v["value"])
    temps = {dt.datetime.fromisoformat(p["startTime"]).replace(minute=0): p["temperature"]
             for p in hourly}
    sky = {}
    for v in grid["skyCover"]["values"]:
        t0, dur = v["validTime"].split("/")
        t0 = dt.datetime.fromisoformat(t0).astimezone(ZoneInfo(tz))
        hours = int(dur[dur.index("T") + 1:-1]) if "T" in dur and dur.endswith("H") else 1
        for h in range(hours):
            sky[t0 + dt.timedelta(hours=h)] = v["value"]
    return maxt, temps, sky, pt["gridId"]


def sky_pct(text):
    for key, pct in SKY_COVER:
        if key in text:
            return pct
    return None


# ---------- math ----------
def ncdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def parse_bucket(name):
    """'81-82' -> (81, 82); '78-' / '78 or below' -> (-inf, 78); '87+' -> (87, inf)."""
    s = name.strip().lower().replace("°f", "").replace(" to ", "-").replace("or higher", "+")
    s = s.replace("or below", "-").replace("or above", "+").replace(" ", "")
    if s.endswith("+"):
        return float(s[:-1]), math.inf
    if s.endswith("-"):
        return -math.inf, float(s[:-1])
    lo, hi = s.split("-")
    return float(lo), float(hi)


def bucket_probs(mean, sd, floor, buckets):
    """P(rounded high in each bucket); high ~ Normal(mean, sd) truncated below at floor."""
    lo_cdf = ncdf((floor - mean) / sd) if floor is not None else 0.0
    mass = max(1 - lo_cdf, 1e-9)
    out = {}
    for b in buckets:
        lo, hi = parse_bucket(b)
        a = max(lo - 0.5, floor if floor is not None else -math.inf)
        z = hi + 0.5
        if z <= a:
            out[b] = 0.0
            continue
        pa = 0.0 if a == -math.inf else ncdf((a - mean) / sd)
        pz = 1.0 if z == math.inf else ncdf((z - mean) / sd)
        out[b] = max(pz - pa, 0.0) / mass
    s = sum(out.values()) or 1
    return {b: p / s for b, p in out.items()}


def base_sd(hour):
    if hour < 9:
        return 2.0   # NWS same-day high RMSE is ~2F
    if hour < 11:
        return 2.0
    if hour < 13:
        return 1.5
    if hour < 15:
        return 1.0
    return 0.7


def nowcast_weight(hour):
    return 0.4 if hour < 10 else 0.6 if hour < 12 else 0.8


def station_bias(station, before):
    """Shrunk mean of (actual - NWS morning forecast) from weather_actuals.csv."""
    errs = []
    if os.path.exists(ACTUALS):
        for r in csv.DictReader(open(ACTUALS)):
            if r["station"] == station and r["date"] < str(before) and r["actual"] and r["nws_max"]:
                errs.append(float(r["actual"]) - float(r["nws_max"]))
    errs = errs[-14:]
    bias = sum(errs) / (len(errs) + BIAS_SHRINK) if errs else 0.0
    rmse = math.sqrt(sum(e * e for e in errs) / len(errs)) if errs else None
    return bias, rmse, len(errs)


def kelly_stake(p, price):
    if price <= 0 or price >= 1 or p <= price:
        return 0.0
    return min(KELLY * (p - price) / (1 - price), MAX_STAKE)


# ---------- commands ----------
def forecast(station, prices=None, now=None, log=False):
    st = STATIONS[station]
    tz = ZoneInfo(st["tz"])
    now = now or dt.datetime.now(tz)
    day = now.date()
    obs = observations(station, day, st["tz"])
    maxt, temps, sky, office = nws_forecast(st["lat"], st["lon"], st["tz"])
    nws_max = maxt.get(day)
    if nws_max is None:
        sys.exit("NWS grid has no max temperature for today (after ~7 PM it moves to tomorrow).")

    notes = []
    try:
        reps = settlement_reports(station, day, st["tz"])
    except Exception as e:   # archive down or rate-limited: fall back to the NWS feed's :53 reports
        notes.append(f"METAR archive unavailable ({e.__class__.__name__}); using NWS :53 reports")
        reps = [(ts, t, "") for ts, t, _ in obs if 50 <= ts.minute <= 59]
    floor = max((t for _, t, _ in reps), default=None)
    if reps:
        ts, t, raw = reps[-1]
        notes.append(f"latest routine METAR {ts:%H:%M}: {t:.1f}F | {raw[:90]}")
    latest = obs[-1] if obs else None
    hour = now.hour + now.minute / 60

    bias, rmse, n = station_bias(station, day)
    mean = nws_max + bias
    notes.append(f"NWS grid high {nws_max:.0f}F; station bias {bias:+.1f}F (n={n})")

    sd = base_sd(hour)
    if rmse and hour < 11:
        sd = max(sd, 0.8 * rmse)

    if latest:
        ts, t_now, sky_now = latest
        f_now = temps.get((ts + dt.timedelta(minutes=30)).replace(minute=0, second=0, microsecond=0))
        if f_now is not None and 7 <= ts.hour <= 16:
            dev = t_now - f_now
            w = nowcast_weight(ts.hour)
            mean += w * dev
            notes.append(f"latest {t_now:.1f}F at {ts:%H:%M} vs NWS hourly {f_now}F: "
                         f"{dev:+.1f}F x {w} applied")
        f_sky = sky.get((ts + dt.timedelta(minutes=30)).replace(minute=0, second=0, microsecond=0))
        o_sky = sky_pct(sky_now)
        if f_sky is not None and o_sky is not None and abs(o_sky - f_sky) >= 30 and ts.hour < 14:
            sd += 0.5
            notes.append(f"SKY MISMATCH: observed '{sky_now}' (~{o_sky}%) vs forecast {f_sky}% "
                         f"-> {'upside' if o_sky < f_sky else 'downside'} risk, sd widened")
    if floor is not None:
        notes.append(f"settlement max so far {floor:.1f}F -> {settle_round(floor)}F (floor)")

    buckets = list(prices) if prices else default_buckets(mean)
    model = bucket_probs(mean, sd, floor, buckets)
    rows = []
    for b in buckets:
        pm = model[b]
        price = prices[b] / 100 if prices else None
        row = {"bucket": b, "model": pm, "price": price}
        if price is not None:
            p = (1 - MKT_WEIGHT) * pm + MKT_WEIGHT * price
            row["blend"] = p
            flag = abs(pm - price) > RED_FLAG
            yes = kelly_stake(p, price) if p - price >= MIN_EDGE else 0.0
            no = kelly_stake(1 - p, 1 - price) if price - p >= MIN_EDGE else 0.0
            lo, hi = parse_bucket(b)
            if lo - 0.5 <= mean < hi + 0.5:
                no = 0.0   # never bet against the bucket our own mean sits in
            if flag:
                yes, no = yes / 2, no / 2
            row["bet"] = (f"YES {yes:.1%}" if yes else f"NO {no:.1%}" if no else "no bet") + \
                         (" (red flag: big disagreement, stake halved)" if flag and (yes or no) else "")
        rows.append(row)

    if prices:   # scale every stake down so the whole market stays under MAX_MARKET
        stakes = [float(r["bet"].split()[1].rstrip("%")) / 100 for r in rows if r["bet"] != "no bet"]
        total = sum(stakes)
        if total > MAX_MARKET:
            k = MAX_MARKET / total
            for r in rows:
                if r["bet"] != "no bet":
                    side, pct, *rest = r["bet"].split(" ", 2)
                    r["bet"] = " ".join([side, f"{float(pct.rstrip('%')) * k:.1f}%"] + rest)
            notes.append(f"stakes scaled x{k:.2f} to keep the market under {MAX_MARKET:.0%}")

    print(f"{st['city']} ({station}) high for {day}  as of {now:%H:%M}  [NWS office {office}]")
    for n_ in notes:
        print("  -", n_)
    print(f"  => mean {mean:.1f}F, sd {sd:.1f}F\n")
    hdr = f"{'bucket':>8} {'model':>6}" + (f" {'market':>6} {'blend':>6}  bet (bankroll %)" if prices else "")
    print(hdr)
    for r in rows:
        line = f"{r['bucket']:>8} {r['model']:6.0%}"
        if prices:
            line += f" {r['price']:6.0%} {r['blend']:6.0%}  {r['bet']}"
        print(line)

    if log:
        new = not os.path.exists(LOG)
        with open(LOG, "a", newline="") as f:
            w = csv.writer(f)
            if new:
                w.writerow(["run_at", "station", "date", "nws_max", "bias", "mean", "sd", "floor",
                            "model_probs", "prices"])
            w.writerow([now.isoformat(timespec="minutes"), station, day, f"{nws_max:.1f}",
                        f"{bias:.2f}", f"{mean:.2f}", f"{sd:.2f}",
                        "" if floor is None else f"{floor:.1f}",
                        json.dumps({b: round(model[b], 3) for b in buckets}),
                        json.dumps(prices or {})])
        upsert_actual(station, day, nws_max=nws_max, only_if_empty=True)
    return mean, sd, model


def default_buckets(mean):
    c = int(round(mean)) - (int(round(mean)) % 2)
    return [f"{c - 4}-"] + [f"{a}-{a + 1}" for a in range(c - 3, c + 5, 2)] + [f"{c + 5}+"]


def read_actuals():
    return list(csv.DictReader(open(ACTUALS))) if os.path.exists(ACTUALS) else []


def upsert_actual(station, day, nws_max=None, actual=None, only_if_empty=False):
    rows = read_actuals()
    key = (station, str(day))
    row = next((r for r in rows if (r["station"], r["date"]) == key), None)
    if row is None:
        row = {"station": station, "date": str(day), "nws_max": "", "actual": "", "note": ""}
        rows.append(row)
    if nws_max is not None and not (only_if_empty and row["nws_max"]):
        row["nws_max"] = f"{nws_max:.1f}"
    if actual is not None:
        row["actual"] = f"{actual:.1f}"
    rows.sort(key=lambda r: (r["station"], r["date"]))
    with open(ACTUALS, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["station", "date", "nws_max", "actual", "note"])
        w.writeheader()
        w.writerows(rows)


def grade():
    """Fill in actual highs for past days, then print NWS vs our forecast vs actual."""
    for r in read_actuals():
        if not r["actual"]:
            st = STATIONS[r["station"]]
            day = dt.date.fromisoformat(r["date"])
            if day < dt.datetime.now(ZoneInfo(st["tz"])).date():
                reps = settlement_reports(r["station"], day, st["tz"])
                if reps:
                    upsert_actual(r["station"], day, actual=max(t for _, t, _ in reps))
    ours = {}
    if os.path.exists(LOG):
        for r in csv.DictReader(open(LOG)):
            ours.setdefault((r["station"], r["date"]), r)   # first forecast of the day
    print(f"{'station':7} {'date':10} {'NWS':>5} {'ours':>5} {'actual':>6} {'NWS err':>7} {'our err':>7}")
    for r in read_actuals():
        o = ours.get((r["station"], r["date"]))
        a = float(r["actual"]) if r["actual"] else None
        nws = float(r["nws_max"]) if r["nws_max"] else None
        m = float(o["mean"]) if o else None
        fmt = lambda v: f"{v:5.1f}" if v is not None else "    -"
        err = lambda f: f"{a - f:+7.1f}" if a is not None and f is not None else "      -"
        print(f"{r['station']:7} {r['date']:10} {fmt(nws)} {fmt(m)} {fmt(a):>6} {err(nws)} {err(m)}")
    b, rmse, n = station_bias("KMIA", dt.date.max)
    print(f"\nKMIA shrunk bias {b:+.2f}F over {n} days" + (f", RMSE {rmse:.1f}F" if rmse else ""))


def market_prices(city, day):
    """Live Polymarket bands for 'Highest temperature in <city> on <date>':
    {band: (yes_ask, no_ask)} in cents, from the order book's best bid/ask."""
    slug = f"highest-temperature-in-{city.lower()}-on-{day:%B}-{day.day}-{day.year}".lower()
    ev = get(f"https://gamma-api.polymarket.com/events?slug={slug}")
    if not ev:
        sys.exit(f"no Polymarket event {slug}")
    out = {}
    for m in ev[0]["markets"]:
        ask, bid = m.get("bestAsk"), m.get("bestBid")
        yes = float(ask) * 100 if ask else None
        no = (1 - float(bid)) * 100 if bid else 100.0
        out[m["groupItemTitle"]] = (yes, no)
    return slug, out


def parse_prices(s):
    out = {}
    for part in s.split(","):
        k, v = part.rsplit(":", 1)
        out[k.strip()] = float(v)
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("forecast")
    f.add_argument("station", choices=sorted(STATIONS))
    f.add_argument("--prices", help='market Yes prices in cents, e.g. "81-82:45,83-84:48,87+:2"')
    f.add_argument("--live", action="store_true", help="fetch bands and prices from Polymarket")
    f.add_argument("--log", action="store_true", help="append to data/weather_log.csv")
    sub.add_parser("grade")
    a = ap.parse_args()
    if a.cmd == "forecast":
        prices = parse_prices(a.prices) if a.prices else None
        if a.live:
            st = STATIONS[a.station]
            slug, book = market_prices(st["city"], dt.datetime.now(ZoneInfo(st["tz"])).date())
            print(f"Polymarket {slug}\n" + "  ".join(f"{b}: YES {y if y is None else round(y, 1)}c / "
                  f"NO {round(n, 1)}c" for b, (y, n) in book.items()) + "\n")
            prices = {b: y for b, (y, n) in book.items() if y is not None}
        forecast(a.station, prices, log=a.log)
    else:
        grade()


if __name__ == "__main__":
    main()
