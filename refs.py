"""
Reference prices beyond DraftKings:
  * Kalshi (public market data, no key): moneyline, spread and total mid-prices.
  * The Odds API (optional, set PF_ODDS_API_KEY): Pinnacle + other books, vig removed.
Each returns, per ESPN game id, probabilities in one shape:
  {"ml": {"home": p, "away": p},
   "spread": {(team_side, abs_line): p_cover},   # team_side "home"/"away" giving -abs_line
   "total": {line: p_over},
   "asks": {"ml_home": ask, "ml_away": ask}}       # Kalshi only, for cross-exchange arbs
"""
import datetime as dt
import os
import re

from scanner import american_to_prob, devig, get, norm, parse_time

KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
KALSHI_SERIES = {"nba": ("KXNBAGAME", "KXNBASPREAD", "KXNBATOTAL"),
                 "nfl": ("KXNFLGAME", "KXNFLSPREAD", "KXNFLTOTAL")}
ODDS_API = "https://api.the-odds-api.com/v4/sports"
ODDS_SPORT = {"nba": "basketball_nba", "nfl": "americanfootball_nfl"}
ET = dt.timezone(dt.timedelta(hours=-5))
MAX_KALSHI_SPREAD = 0.06   # ignore Kalshi quotes wider than 6 cents
MONTHS = {m: i for i, m in enumerate(["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL",
                                      "AUG", "SEP", "OCT", "NOV", "DEC"], 1)}


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _mid(m):
    bid, ask = _f(m.get("yes_bid_dollars")), _f(m.get("yes_ask_dollars"))
    if bid is None or ask is None or ask <= 0 or bid <= 0 or ask - bid > MAX_KALSHI_SPREAD:
        return None
    return (bid + ask) / 2


def _team_match(kname, team):
    """Kalshi names teams by city, with a letter for shared cities ('Los Angeles C')."""
    kname = kname.strip()
    letter = None
    m = re.match(r"^(.*\S)\s([A-Z])$", kname)
    if m:
        kname, letter = m.group(1), m.group(2)
    loc = team.get("location") or ""
    if loc in ("LA", "L.A."):
        loc = "Los Angeles"
    if norm(kname) != norm(loc):
        return False
    return letter is None or (team.get("name") or " ")[0].upper() == letter


def _ticker_date(event_ticker):
    m = re.search(r"-(\d{2})([A-Z]{3})(\d{2})", event_ticker)
    if not m:
        return None
    return dt.date(2000 + int(m.group(1)), MONTHS.get(m.group(2), 1), int(m.group(3)))


def _kalshi_markets(series, any_status=False):
    out, cursor = [], None
    for _ in range(10):
        params = {"series_ticker": series, "limit": 1000}
        if not any_status:
            params["status"] = "open"
        if cursor:
            params["cursor"] = cursor
        r = get(f"{KALSHI}/markets", params)
        out.extend(r.get("markets", []))
        cursor = r.get("cursor")
        if not cursor:
            break
    return out


KALSHI_ABBR_FIX = {"GS": "GSW", "NY": "NYK", "SA": "SAS", "NO": "NOP", "UTAH": "UTA", "WSH": "WAS",
                   "JAX": "JAC", "LAR": "LA"}


def _ref_without_winner(g, key, kinds):
    """Match an event that has spread/total markets but no winner pair to an ESPN game."""
    if not kinds.get("spread") and not kinds.get("total"):
        return None
    ref = {"ml": {}, "spread": {}, "total": {}, "asks": {}, "event": "KX" + key}
    for m in kinds.get("spread", []):
        sub = m.get("yes_sub_title", "") or ""
        line = re.search(r"over ([\d.]+) points", sub)
        p = _mid(m)
        if not line or p is None:
            continue
        name = re.sub(r" wins.*", "", sub)
        for side in ("home", "away"):
            if _team_match(name, g[side + "_team"]):
                ref["spread"][(side, float(line.group(1)))] = p
    if kinds.get("spread") and not ref["spread"]:
        return None
    if not kinds.get("spread"):  # totals only: match team abbreviations in the ticker
        tail = key.split("-", 1)[0][7:].upper()
        ab = [KALSHI_ABBR_FIX.get((g.get(s + "_abbr") or "").upper(), (g.get(s + "_abbr") or "").upper())
              for s in ("away", "home")]
        raw = [(g.get(s + "_abbr") or "").upper() for s in ("away", "home")]
        if not ab[0] or not any(tail == x + y for x, y in ((ab[0], ab[1]), (raw[0], raw[1]))):
            return None
    for m in kinds.get("total", []):
        line = re.search(r"[Oo]ver ([\d.]+)", m.get("yes_sub_title", "") or "")
        p = _mid(m)
        if line and p is not None:
            ref["total"][float(line.group(1))] = p
    return ref if (ref["spread"] or ref["total"]) else None


def kalshi_refs(league, games, series=None, any_status=False):
    """games: ESPN game dicts with home_team/away_team {location,name}. Returns {espn_id: refs}.
    series: (winner, spread, total) Kalshi series tickers; defaults to the full-game ones."""
    ml_s, sp_s, tot_s = series or KALSHI_SERIES[league]
    try:
        mls, sps, tots = (_kalshi_markets(s, any_status) for s in (ml_s, sp_s, tot_s))
    except Exception as e:
        print(f"  Kalshi {league} failed: {e}")
        return {}
    by_event = {}
    for kind, lst in (("ml", mls), ("spread", sps), ("total", tots)):
        for m in lst:
            by_event.setdefault(m["event_ticker"].split("-", 1)[1], {}).setdefault(kind, []).append(m)

    out = {}
    for g in games:
        day = parse_time(g["start"]).astimezone(ET).date()
        for key, kinds in by_event.items():
            mls_ev = kinds.get("ml", [])
            if _ticker_date("-" + key) != day:
                continue
            if len(mls_ev) != 2:  # no winner market (e.g. 2H winner not listed)
                ref = _ref_without_winner(g, key, kinds)
                if ref:
                    out[g["espn_id"]] = ref
                    break
                continue
            side_of = {}
            for m in mls_ev:
                if _team_match(m.get("yes_sub_title", ""), g["home_team"]):
                    side_of["home"] = m
                elif _team_match(m.get("yes_sub_title", ""), g["away_team"]):
                    side_of["away"] = m
            if len(side_of) != 2:
                continue
            ref = {"ml": {}, "spread": {}, "total": {}, "asks": {}, "event": "KX" + key}
            mh, ma = _mid(side_of["home"]), _mid(side_of["away"])
            if mh is not None and ma is not None:
                ph, pa = devig(mh, ma)
                ref["ml"] = {"home": ph, "away": pa}
            ref["asks"] = {"ml_home": _f(side_of["home"].get("yes_ask_dollars")),
                           "ml_away": _f(side_of["away"].get("yes_ask_dollars"))}
            abbr = {s: m["ticker"].rsplit("-", 1)[1] for s, m in side_of.items()}
            for m in kinds.get("spread", []):
                t = m["ticker"].rsplit("-", 1)[1]
                line = re.search(r"over ([\d.]+) points", m.get("yes_sub_title", "") or m.get("title", ""))
                p = _mid(m)
                if not line or p is None:
                    continue
                for side, ab in abbr.items():
                    if t.startswith(ab) and t[len(ab):].isdigit():
                        ref["spread"][(side, float(line.group(1)))] = p
            for m in kinds.get("total", []):
                line = re.search(r"[Oo]ver ([\d.]+)", m.get("yes_sub_title", "") or "")
                p = _mid(m)
                if line and p is not None:
                    ref["total"][float(line.group(1))] = p
            out[g["espn_id"]] = ref
            break
    return out


def odds_api_refs(league, games):
    """Optional: Pinnacle and other books via The Odds API. Needs PF_ODDS_API_KEY."""
    key = os.environ.get("PF_ODDS_API_KEY")
    if not key:
        return {}, None
    # Save credits: by default only call The Odds API on scans in these US Eastern hours
    hours = os.environ.get("PF_ODDS_HOURS", "11,12,13,17,18,19")
    if hours != "all" and dt.datetime.now(ET).hour not in {int(h) for h in hours.split(",") if h.strip()}:
        return {}, None
    books = os.environ.get("PF_ODDS_BOOKS", "pinnacle,fanduel,betmgm,caesars,hardrockbet,hardrockbet_fl")
    try:
        r = get(f"{ODDS_API}/{ODDS_SPORT[league]}/odds",
                {"apiKey": key, "bookmakers": books, "markets": "h2h,spreads,totals", "oddsFormat": "american"})
    except Exception as e:
        print(f"  Odds API {league} failed: {e}")
        return {}, None
    out = {}
    for ev in r:
        g = next((g for g in games if norm(g["home_full"]) == norm(ev["home_team"])
                  and norm(g["away_full"]) == norm(ev["away_team"])
                  and abs((parse_time(g["start"]) - parse_time(ev["commence_time"])).total_seconds()) < 12 * 3600), None)
        if not g:
            continue
        per_book = {}
        for bk in ev.get("bookmakers", []):
            ref = {"ml": {}, "spread": {}, "total": {}, "raw": {"ml": {}, "spread": {}, "total": {}}}
            for mk in bk.get("markets", []):
                oc = mk.get("outcomes", [])
                if len(oc) != 2:
                    continue
                kind = {"h2h": "ml", "spreads": "spread", "totals": "total"}.get(mk["key"])
                if kind:  # raw prices, for betting at this book; keep only a clean pair of sides
                    raw = {}
                    for o in oc:
                        if kind == "total":
                            side = o["name"].lower()
                        elif norm(o["name"]) == norm(ev["home_team"]):
                            side = "home"
                        elif norm(o["name"]) == norm(ev["away_team"]):
                            side = "away"
                        else:
                            side = None
                        if side:
                            raw[side] = o["price"] if kind == "ml" else (o.get("point"), o["price"])
                    if set(raw) in ({"home", "away"}, {"over", "under"}):
                        ref["raw"][kind] = raw
                if mk["key"] == "h2h":
                    d = {("home" if norm(o["name"]) == norm(ev["home_team"]) else "away"): american_to_prob(o["price"]) for o in oc}
                    if len(d) == 2:
                        ph, pa = devig(d["home"], d["away"])
                        ref["ml"] = {"home": ph, "away": pa}
                elif mk["key"] == "spreads":
                    d = {("home" if norm(o["name"]) == norm(ev["home_team"]) else "away"): (o.get("point"), american_to_prob(o["price"])) for o in oc}
                    if len(d) == 2 and d["home"][0] is not None and d["home"][0] != 0:
                        ph, pa = devig(d["home"][1], d["away"][1])
                        fav = "home" if d["home"][0] < 0 else "away"
                        ref["spread"][(fav, abs(d["home"][0]))] = ph if fav == "home" else pa
                elif mk["key"] == "totals":
                    d = {o["name"].lower(): (o.get("point"), american_to_prob(o["price"])) for o in oc}
                    if "over" in d and "under" in d:
                        po, _ = devig(d["over"][1], d["under"][1])
                        ref["total"][d["over"][0]] = po
            per_book[bk["key"]] = ref
        # Prefer Hard Rock's Florida feed; it is only filled when it differs from the base feed
        # (merge per market: a market missing from the FL feed keeps the base feed's line)
        if "hardrockbet_fl" in per_book:
            fl, base = per_book.pop("hardrockbet_fl"), per_book.get("hardrockbet") or \
                {"ml": {}, "spread": {}, "total": {}, "raw": {"ml": {}, "spread": {}, "total": {}}}
            for k in ("ml", "spread", "total"):
                if fl[k]:
                    base[k] = fl[k]
                if fl["raw"][k]:
                    base["raw"][k] = fl["raw"][k]
            per_book["hardrockbet"] = base
        out[g["espn_id"]] = per_book
    return out, None
