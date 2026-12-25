#!/usr/bin/env python3
"""
PickFinder-style scanner for Polymarket NFL + NBA game markets.

For every upcoming game it:
  1. Pulls DraftKings moneyline / spread / total (current + opening) from ESPN.
  2. Removes the sportsbook vig to get a fair probability for each side.
  3. Pulls the Polymarket price you would actually pay (best ask, then the
     live order book for candidates) and adds Polymarket's taker fee.
  4. Flags sides where fair probability beats the all-in cost (+EV),
     sizes them with fractional Kelly.
  5. Adds signals: DK line movement since open ("steam") and positions held
     by the most profitable Polymarket sports traders ("sharp money").
  6. Logs every flagged pick and settles old picks against resolved
     Polymarket markets, so real ROI can be tracked.

Standard library only. Usage:
    python3 scanner.py            # scan, log, settle, write data/latest.json
Settings via environment variables (see CONFIG below).
"""
import concurrent.futures as cf
import csv
import datetime as dt
import gzip
import json
import os
import re
import time
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")

CONFIG = {
    # Polymarket sports taker fee per share = FEE_RATE * p * (1 - p).
    # 0.05 is Polymarket's published sports rate; set lower if your fees differ.
    "FEE_RATE": float(os.environ.get("PF_FEE_RATE", "0.05")),
    "MIN_EV": float(os.environ.get("PF_MIN_EV", "0.02")),          # 2% EV after fees
    "BANKROLL": float(os.environ.get("PF_BANKROLL", "1000")),
    "KELLY_FRACTION": float(os.environ.get("PF_KELLY", "0.25")),   # quarter Kelly
    "MAX_STAKE_PCT": float(os.environ.get("PF_MAX_STAKE", "0.03")),  # cap 3% per bet
    "MIN_LIQUIDITY_USD": float(os.environ.get("PF_MIN_LIQ", "300")),  # $ available near the ask
}

LEAGUES = {
    "nba": {"espn": "basketball/nba", "series": 10345, "days": 2},
    "nfl": {"espn": "football/nfl", "series": 12185, "days": 8},
}
GAMES_TAG = 100639  # Polymarket tag for individual games

GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
DATA_API = "https://data-api.polymarket.com/v2"
ESPN = "https://site.api.espn.com/apis/site/v2/sports"

LOG_FIELDS = ["logged_at", "league", "game", "start", "market", "side", "line", "tier",
              "price", "cost", "fair", "ev", "stake", "signals", "n_sources", "condition_id",
              "outcome_index", "token_id", "close_price", "clv", "status", "result", "pnl"]


# ----------------------------------------------------------------- helpers
def get(url, params=None):
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": "pick-scanner/1.0",
                                               "Accept-Encoding": "gzip"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=25) as r:
                body = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
                return json.loads(body)
        except Exception:
            if attempt == 2:
                raise
            time.sleep(1.5 * (attempt + 1))


def norm(name):
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def american_to_prob(odds):
    if odds is None:
        return None
    s = str(odds).strip().upper()
    if s in ("EVEN", "EV", "PK"):
        return 0.5
    try:
        a = float(s)
    except ValueError:
        return None
    if a == 0:
        return None
    return 100 / (a + 100) if a > 0 else -a / (-a + 100)


def devig(p1, p2):
    """Proportional vig removal for a two-way market."""
    if p1 is None or p2 is None or p1 + p2 <= 0:
        return None, None
    s = p1 + p2
    return p1 / s, p2 / s


def fnum(x):
    try:
        return float(str(x).lstrip("ou+"))
    except (TypeError, ValueError):
        return None


def parse_time(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


def jloads(x):
    return json.loads(x) if isinstance(x, str) else (x or [])


# ------------------------------------------------------------ ESPN (DK lines)
def espn_games(league):
    cfg = LEAGUES[league]
    today = dt.datetime.now(dt.timezone(dt.timedelta(hours=-5))).date()
    games = {}
    for i in range(cfg["days"]):
        day = (today + dt.timedelta(days=i)).strftime("%Y%m%d")
        try:
            sb = get(f"{ESPN}/{cfg['espn']}/scoreboard", {"dates": day})
        except Exception as e:
            print(f"  ESPN {league} {day} failed: {e}")
            continue
        for ev in sb.get("events", []):
            comp = ev["competitions"][0]
            teams = {c["homeAway"]: c["team"] for c in comp["competitors"]}
            g = {
                "league": league,
                "espn_id": ev["id"],
                "start": ev["date"],
                "state": ev["status"]["type"]["state"],
                "home": teams["home"].get("name") or teams["home"]["displayName"],
                "away": teams["away"].get("name") or teams["away"]["displayName"],
                "home_abbr": teams["home"].get("abbreviation"),
                "away_abbr": teams["away"].get("abbreviation"),
                "home_id": teams["home"].get("id"), "away_id": teams["away"].get("id"),
                "home_team": teams["home"], "away_team": teams["away"],
                "home_full": teams["home"].get("displayName", ""), "away_full": teams["away"].get("displayName", ""),
                "neutral": bool(comp.get("neutralSite")),
                "dk": None,
            }
            odds = (comp.get("odds") or [None])[0]
            if odds and odds.get("moneyline"):
                ml, ps, tot = odds.get("moneyline", {}), odds.get("pointSpread", {}), odds.get("total", {})
                pick = lambda d, side, when, key: ((d.get(side) or {}).get(when) or {}).get(key)
                g["dk"] = {
                    "book": odds.get("provider", {}).get("name", "DraftKings"),
                    "ml": {s: {"cur": pick(ml, s, "close", "odds"), "open": pick(ml, s, "open", "odds")}
                           for s in ("home", "away")},
                    "spread": {s: {"line": fnum(pick(ps, s, "close", "line")),
                                   "odds": pick(ps, s, "close", "odds"),
                                   "open_line": fnum(pick(ps, s, "open", "line"))}
                               for s in ("home", "away")},
                    "total": {s: {"line": fnum(pick(tot, s, "close", "line")),
                                  "odds": pick(tot, s, "close", "odds"),
                                  "open_line": fnum(pick(tot, s, "open", "line"))}
                              for s in ("over", "under")},
                }
            games[ev["id"]] = g
    return list(games.values())


# ----------------------------------------------------------- Polymarket data
def poly_events(league):
    out, offset = [], 0
    while offset < 1500:
        page = get(f"{GAMMA}/events", {"series_id": LEAGUES[league]["series"], "tag_id": GAMES_TAG,
                                       "closed": "false", "limit": 100, "offset": offset})
        if not page:
            break
        out.extend(page)
        if len(page) < 100:
            break
        offset += 100
    return out


def side_prices(m):
    """Best ask to BUY each outcome, from Gamma's top of book."""
    bid, ask = m.get("bestBid"), m.get("bestAsk")
    a0 = float(ask) if ask not in (None, "") else None
    a1 = 1 - float(bid) if bid not in (None, "") else None
    return [a0, a1]


def book_ask(token_id, usd_target):
    """Walk the live order book: best ask, $ available within 2c, avg fill for usd_target."""
    try:
        b = get(f"{CLOB}/book", {"token_id": token_id})
    except Exception:
        return None
    asks = sorted(((float(a["price"]), float(a["size"])) for a in b.get("asks", [])))
    if not asks:
        return None
    best = asks[0][0]
    depth = sum(p * s for p, s in asks if p <= best + 0.02)
    spent, shares = 0.0, 0.0
    for p, s in asks:
        take = min(s, (usd_target - spent) / p) if usd_target > spent else 0
        spent += take * p
        shares += take
        if spent >= usd_target - 1e-9:
            break
    avg = spent / shares if shares else best
    return {"best": best, "depth_usd": depth, "avg_fill": avg}


def fee_per_share(p):
    return CONFIG["FEE_RATE"] * p * (1 - p)


# ------------------------------------------------------------- sharp wallets
def sharp_wallets():
    """Top Polymarket sports traders by profit (all-time + last month)."""
    wallets = {}
    for period, pages in (("all", 3), ("month", 1)):
        cursor = None
        for _ in range(pages):
            params = {"category": "sports", "time_period": period, "limit": 100}
            if cursor:
                params["cursor"] = cursor
            try:
                r = get(f"{DATA_API}/leaderboard", params)
            except Exception as e:
                print(f"  leaderboard {period} failed: {e}")
                break
            for row in r.get("data", []):
                if row.get("pnl", 0) <= 0:
                    continue
                w = wallets.setdefault(row["user_id"].lower(), {"name": row.get("user_name"), "pnl": {}})
                w["pnl"][period] = row["pnl"]
                w["rank_" + period] = row["rank"]
            cursor = (r.get("pagination") or {}).get("next_cursor")
            if not cursor:
                break
    return wallets


def sharp_positions(condition_id, prices, sharps):
    """$ value held by sharp wallets on each outcome (among top-100 holders)."""
    try:
        r = get(f"{DATA_API}/holders", {"condition": condition_id, "limit": 100})
    except Exception:
        return None
    res = [{"usd": 0.0, "wallets": 0, "names": []}, {"usd": 0.0, "wallets": 0, "names": []}]
    for tok in r.get("data", []):
        for h in tok.get("holders", []):
            i = h.get("outcome_index")
            w = sharps.get((h.get("proxy_wallet") or "").lower())
            if w is None or i not in (0, 1):
                continue
            px = prices[i] if prices[i] is not None else 0.5
            usd = h.get("amount", 0) * px
            res[i]["usd"] += usd
            res[i]["wallets"] += 1
            name = h.get("name") or h.get("pseudonym") or w["name"]
            res[i]["names"].append({"name": (name or "")[:24], "usd": round(usd),
                                    "rank": w.get("rank_all") or w.get("rank_month")})
    for s in res:
        s["usd"] = round(s["usd"])
        s["names"].sort(key=lambda x: -x["usd"])
        s["names"] = s["names"][:4]
    return res


# ------------------------------------------------------------------ scanning
def match_event(game, events):
    want = {norm(game["home"]), norm(game["away"])}
    gstart = parse_time(game["start"])
    for ev in events:
        ml = next((m for m in ev.get("markets", []) if m.get("sportsMarketType") == "moneyline"), None)
        if not ml:
            continue
        names = {norm(o) for o in jloads(ml.get("outcomes"))}
        if names != want:
            continue
        st = ev.get("startTime") or ml.get("gameStartTime")
        if st:
            try:
                if abs((parse_time(st.replace(" ", "T").replace("+00", "+00:00")
                                   if " " in st else st) - gstart).total_seconds()) > 20 * 3600:
                    continue
            except ValueError:
                pass
        return ev
    return None


def evaluate(fair, price):
    cost = price + fee_per_share(price)
    ev = fair / cost - 1
    kelly = max(0.0, (fair - cost) / (1 - cost)) if cost < 1 else 0
    stake = min(kelly * CONFIG["KELLY_FRACTION"], CONFIG["MAX_STAKE_PCT"]) * CONFIG["BANKROLL"]
    return cost, ev, stake


SOURCE_WEIGHTS = {"draftkings": 1.0, "kalshi": 1.0, "pinnacle": 2.0, "polymarket": 1.0,
                  "hardrockbet": 0.0}  # other books 0.5 each; the venue being priced never counts


def consensus(components):
    """Weighted log-odds average of every reference probability for one side."""
    from model import expit, logit
    num = den = 0.0
    vals = []
    for src, p in components.items():
        if p is None or not 0 < p < 1:
            continue
        w = SOURCE_WEIGHTS.get(src, 0.5)
        if w <= 0:
            continue
        num += w * logit(p)
        den += w
        vals.append(p)
    if not den:
        return None, 0, None
    return expit(num / den), len(vals), (max(vals) - min(vals))


def build_sides(game, ev, kref, books, mdl):
    """Every comparable side, with each reference source's probability.
    Returns tuples: (market, label, line, components, poly market, outcome index, move, model_p, model_key)."""
    from model import model_probs
    dk, sides = game["dk"], []
    markets = ev.get("markets", [])
    home, away = norm(game["home"]), norm(game["away"])
    kref = kref or {}
    books = books or {}
    mp = None
    if mdl:
        m, params, b2b = mdl
        day = parse_time(game["start"]).astimezone(dt.timezone(dt.timedelta(hours=-5))).date()
        pred = m.predict(game["home_id"], game["away_id"], game["neutral"],
                         b2b(game["home_id"], day) if b2b else False, b2b(game["away_id"], day) if b2b else False)
        if pred:
            mp = (pred, params)

    def book_vals(kind, key):
        vals = {bk: (ref.get(kind) or {}).get(key) for bk, ref in books.items() if bk != "draftkings"}
        return {bk: v for bk, v in vals.items() if v is not None}

    # Moneyline
    ml = next((m for m in markets if m.get("sportsMarketType") == "moneyline"), None)
    ph, pa = devig(american_to_prob(dk["ml"]["home"]["cur"]), american_to_prob(dk["ml"]["away"]["cur"]))
    oh, oa = devig(american_to_prob(dk["ml"]["home"]["open"]), american_to_prob(dk["ml"]["away"]["open"]))
    if ml:
        outs = [norm(o) for o in jloads(ml.get("outcomes"))]
        for team, side, dkp, opn, label in ((home, "home", ph, oh, game["home"]), (away, "away", pa, oa, game["away"])):
            if team not in outs:
                continue
            comps = {"draftkings": dkp, "kalshi": (kref.get("ml") or {}).get(side), **book_vals("ml", side)}
            move = (dkp - opn) if (dkp is not None and opn is not None) else None
            model_p = None
            if mp:
                q = model_probs(mp[0], mp[1]["sigma_m"], mp[1]["sigma_t"])["p_home"]
                model_p = q if side == "home" else 1 - q
            sides.append(("Moneyline", label, None, comps, ml, outs.index(team), move, model_p, "w_ml"))

    # Spread: the favourite is listed first on Polymarket with a negative line
    sp = dk["spread"]
    hl, al = sp["home"]["line"], sp["away"]["line"]
    if hl is not None and al is not None and hl != 0:
        fav_side = "home" if hl < 0 else "away"
        fav, fav_line = (game["home"], hl) if fav_side == "home" else (game["away"], al)
        dog = game["away"] if fav_side == "home" else game["home"]
        pf, pd = devig(american_to_prob(sp[fav_side]["odds"]),
                       american_to_prob(sp["away" if fav_side == "home" else "home"]["odds"]))
        m = next((m for m in markets if m.get("sportsMarketType") == "spreads"
                  and m.get("line") is not None and abs(float(m["line"]) - fav_line) < 1e-6
                  and norm(jloads(m.get("outcomes"))[0]) == norm(fav)), None)
        if m:
            key = (fav_side, abs(fav_line))
            kf = (kref.get("spread") or {}).get(key)
            bf = book_vals("spread", key)
            model_f = None
            if mp:
                home_line = fav_line if fav_side == "home" else -fav_line
                q = model_probs(mp[0], mp[1]["sigma_m"], mp[1]["sigma_t"], home_line=home_line)["p_home_cover"]
                model_f = q if fav_side == "home" else 1 - q
            comps_f = {"draftkings": pf, "kalshi": kf, **bf}
            comps_d = {k: (1 - v if v is not None else None) for k, v in comps_f.items()}
            comps_d["draftkings"] = pd
            sides.append(("Spread", fav, fav_line, comps_f, m, 0, None, model_f, "w_spread"))
            sides.append(("Spread", dog, -fav_line, comps_d, m, 1, None,
                          (1 - model_f) if model_f is not None else None, "w_spread"))

    # Total
    tl = dk["total"]["over"]["line"]
    if tl is not None:
        po, pu = devig(american_to_prob(dk["total"]["over"]["odds"]),
                       american_to_prob(dk["total"]["under"]["odds"]))
        m = next((m for m in markets if m.get("sportsMarketType") == "totals"
                  and m.get("line") is not None and abs(float(m["line"]) - tl) < 1e-6), None)
        if m:
            outs = [o.lower() for o in jloads(m.get("outcomes"))]
            if "over" in outs and "under" in outs:
                ko = (kref.get("total") or {}).get(tl)
                bo = book_vals("total", tl)
                model_o = None
                if mp:
                    model_o = model_probs(mp[0], mp[1]["sigma_m"], mp[1]["sigma_t"], total_line=tl)["p_over"]
                comps_o = {"draftkings": po, "kalshi": ko, **bo}
                comps_u = {k: (1 - v if v is not None else None) for k, v in comps_o.items()}
                comps_u["draftkings"] = pu
                sides.append(("Total", "Over", tl, comps_o, m, outs.index("over"), None, model_o, "w_total"))
                sides.append(("Total", "Under", tl, comps_u, m, outs.index("under"), None,
                              (1 - model_o) if model_o is not None else None, "w_total"))
    return sides


def american_to_decimal(a):
    a = float(a)
    return 1 + (a / 100 if a > 0 else 100 / -a)


def poly_mid(m, idx):
    """Polymarket mid-price for an outcome, if the quote is tight enough to trust."""
    try:
        bid, ask = float(m.get("bestBid")), float(m.get("bestAsk"))
    except (TypeError, ValueError):
        return None
    if not 0 < bid < ask < 1 or ask - bid > 0.05:
        return None
    mid = (bid + ask) / 2
    return mid if idx == 0 else 1 - mid


def hardrock_bets(game, ev, kref, books):
    """+EV bets at Hard Rock Bet, priced against every other source (Polymarket included)."""
    hr = (books or {}).get("hardrockbet")
    if not hr:
        return []
    raw, kref = hr.get("raw", {}), kref or {}
    # DraftKings comes from ESPN; an Odds API DK snapshot would override it with a different feed
    others = {bk: ref for bk, ref in books.items() if bk not in ("hardrockbet", "draftkings")}
    markets = ev.get("markets", []) if ev else []
    dk = game.get("dk") or {}
    names = {"home": game["home"], "away": game["away"]}
    out = []

    def add(market, label, line, price, comps):
        fair, n, spread = consensus(comps)
        if fair is None or n < 2 or price is None:
            return
        dec = american_to_decimal(price)
        evv = fair * dec - 1
        kelly = max(0.0, evv / (dec - 1))
        stake = min(kelly * CONFIG["KELLY_FRACTION"], CONFIG["MAX_STAKE_PCT"]) * CONFIG["BANKROLL"]
        signals = []
        if spread is not None and spread <= 0.025:
            signals.append("consensus")
        if spread is not None and spread > 0.05:
            signals.append("sources-split")
        out.append({"league": game["league"], "game": f"{game['away']} @ {game['home']}", "start": game["start"],
                    "market": market, "side": label, "line": line, "odds": int(price) if float(price).is_integer() else price,
                    "decimal": round(dec, 3), "fair": round(fair, 4), "ev": round(evv, 4), "stake": round(stake, 2),
                    "n_sources": n, "disagreement": round(spread, 4) if spread is not None else None,
                    "sources": ", ".join(sorted(k for k, v in comps.items() if v is not None and SOURCE_WEIGHTS.get(k, 0.5) > 0)),
                    "signals": signals})

    # Moneyline
    pm = next((m for m in markets if m.get("sportsMarketType") == "moneyline"), None)
    outs = [norm(o) for o in jloads(pm.get("outcomes"))] if pm else []
    dkml = devig(american_to_prob((dk.get("ml") or {}).get("home", {}).get("cur")),
                 american_to_prob((dk.get("ml") or {}).get("away", {}).get("cur"))) if dk else (None, None)
    pmh = poly_mid(pm, outs.index(norm(game["home"]))) if pm and norm(game["home"]) in outs else None
    for side in ("home", "away"):
        price = raw.get("ml", {}).get(side)
        if price is None:
            continue
        pmp = (pmh if side == "home" else 1 - pmh) if pmh is not None else None
        comps = {"draftkings": dkml[0] if side == "home" else dkml[1], "kalshi": (kref.get("ml") or {}).get(side),
                 "polymarket": pmp}
        for bk, r in others.items():
            if (r.get("ml") or {}).get(side) is not None:
                comps[bk] = r["ml"][side]
        add("Moneyline", names[side], None, price, comps)

    # Spreads at Hard Rock's own line
    for side, val in (raw.get("spread") or {}).items():
        point, price = val
        if point is None or point == 0:
            continue
        other = "away" if side == "home" else "home"
        fav = side if point < 0 else other
        key = (fav, abs(point))
        pf = {}
        dsp = (dk.get("spread") or {}) if dk else {}
        if dsp.get(fav, {}).get("line") == -abs(point):
            pf["draftkings"] = devig(american_to_prob(dsp[fav]["odds"]), american_to_prob(dsp["away" if fav == "home" else "home"]["odds"]))[0]
        pf["kalshi"] = (kref.get("spread") or {}).get(key)
        m = next((m for m in markets if m.get("sportsMarketType") == "spreads" and m.get("line") is not None
                  and abs(float(m["line"]) + abs(point)) < 1e-6 and norm(jloads(m.get("outcomes"))[0]) == norm(names[fav])), None)
        pf["polymarket"] = poly_mid(m, 0) if m else None
        for bk, r in others.items():
            if (r.get("spread") or {}).get(key) is not None:
                pf[bk] = r["spread"][key]
        if float(point).is_integer():  # a push only returns the stake; ladder prices can't see it
            pf.pop("kalshi", None)
            pf.pop("polymarket", None)
        comps = {k: (v if side == fav else (1 - v)) if v is not None else None for k, v in pf.items()}
        add("Spread", names[side], point, price, comps)

    # Totals at Hard Rock's own line
    for side, val in (raw.get("total") or {}).items():
        point, price = val
        if point is None:
            continue
        po = {}
        dt_ = (dk.get("total") or {}) if dk else {}
        if dt_.get("over", {}).get("line") == point:
            po["draftkings"] = devig(american_to_prob(dt_["over"]["odds"]), american_to_prob(dt_["under"]["odds"]))[0]
        po["kalshi"] = (kref.get("total") or {}).get(point)
        m = next((m for m in markets if m.get("sportsMarketType") == "totals" and m.get("line") is not None
                  and abs(float(m["line"]) - point) < 1e-6), None)
        if m:
            o = [x.lower() for x in jloads(m.get("outcomes"))]
            po["polymarket"] = poly_mid(m, o.index("over")) if "over" in o else None
        for bk, r in others.items():
            if (r.get("total") or {}).get(point) is not None:
                po[bk] = r["total"][point]
        if float(point).is_integer():  # same push issue as spreads
            po.pop("kalshi", None)
            po.pop("polymarket", None)
        comps = {k: (v if side == "over" else 1 - v) if v is not None else None for k, v in po.items()}
        add("Total", side.capitalize(), point, price, comps)
    return out


def scan():
    from model import blend, fit_current
    from refs import kalshi_refs, odds_api_refs
    now = dt.datetime.now(dt.timezone.utc)
    print("Loading sharp wallets...")
    sharps = sharp_wallets()
    print(f"  {len(sharps)} profitable sports wallets tracked")

    board, picks, arbs, hr_all = [], [], [], []
    sources_used = set()
    for league in LEAGUES:
        print(f"[{league.upper()}] ESPN + Polymarket + Kalshi...")
        games = espn_games(league)
        events = poly_events(league)
        upcoming = [g for g in games if g["state"] == "pre" and parse_time(g["start"]) >= now]
        krefs = kalshi_refs(league, upcoming)
        brefs, _ = odds_api_refs(league, upcoming)
        print(f"  {len(games)} ESPN games, {len(events)} Polymarket events, "
              f"{len(krefs)} matched on Kalshi, {len(brefs)} with Odds API books")
        try:
            et = dt.timezone(dt.timedelta(hours=-5))
            sched = [(g[k], parse_time(g["start"]).astimezone(et).date()) for g in games for k in ("home_id", "away_id")]
            mdl = fit_current(league, sched)
        except Exception as e:
            print(f"  model fit failed: {e}")
            mdl = None
        for g in upcoming:
            ev = match_event(g, events)
            row = {"league": league, "game": f"{g['away']} @ {g['home']}", "start": g["start"],
                   "home": g["home"], "away": g["away"], "dk": g["dk"], "poly": None,
                   "slug": ev.get("slug") if ev else None, "sides": [], "sharp": {},
                   "kalshi": g["espn_id"] in krefs,
                   "volume": round(float(ev.get("volume") or 0)) if ev else 0}
            if ev and g["dk"]:
                for market, label, line, comps, m, idx, move, model_p, wkey in build_sides(
                        g, ev, krefs.get(g["espn_id"]), brefs.get(g["espn_id"]), mdl):
                    price = side_prices(m)[idx]
                    mkt_p, n_src, disagreement = consensus(comps)
                    if mkt_p is None or price is None or not 0 < price < 1:
                        continue
                    w = mdl[1].get(wkey, 0.0) if mdl else 0.0
                    fair = blend(mkt_p, model_p, w)
                    sources_used |= {k for k, v in comps.items() if v is not None}
                    cost, evv, stake = evaluate(fair, price)
                    row["sides"].append({
                        "market": market, "side": label, "line": line, "fair": round(fair, 4),
                        "market_fair": round(mkt_p, 4), "n_sources": n_src,
                        "disagreement": round(disagreement, 4) if disagreement is not None else None,
                        "dk": round(comps["draftkings"], 4) if comps.get("draftkings") is not None else None,
                        "kalshi": round(comps["kalshi"], 4) if comps.get("kalshi") is not None else None,
                        "pinnacle": round(comps["pinnacle"], 4) if comps.get("pinnacle") is not None else None,
                        "model": round(model_p, 4) if model_p is not None else None, "model_weight": w,
                        "price": price, "cost": round(cost, 4), "ev": round(evv, 4),
                        "stake": round(stake, 2), "move": round(move, 4) if move is not None else None,
                        "condition_id": m["conditionId"], "outcome_index": idx,
                        "token_id": jloads(m.get("clobTokenIds"))[idx],
                        "poly_prices": side_prices(m),
                    })
                # Cross-exchange arbitrage on the moneyline: Polymarket one side + Kalshi the other
                kr = krefs.get(g["espn_id"])
                if kr:
                    mlsides = {s["side"]: s for s in row["sides"] if s["market"] == "Moneyline"}
                    for side, other, kask in ((g["home"], "away", kr["asks"].get("ml_away")),
                                              (g["away"], "home", kr["asks"].get("ml_home"))):
                        s = mlsides.get(side)
                        if not s or not kask:
                            continue
                        kcost = kask + 0.07 * kask * (1 - kask)
                        total = s["cost"] + kcost
                        if total < 0.995:
                            arbs.append({"league": league, "game": row["game"], "start": g["start"],
                                         "poly_side": side, "poly_cost": s["cost"],
                                         "kalshi_side": g[other], "kalshi_cost": round(kcost, 4),
                                         "locked_return": round(1 / total - 1, 4), "slug": row["slug"],
                                         "kalshi_event": kr.get("event")})
            for b in hardrock_bets({**g, "league": league}, ev, krefs.get(g["espn_id"]), brefs.get(g["espn_id"])):
                hr_all.append(b)
            board.append(row)

    hardrock = sorted([b for b in hr_all if b["ev"] >= CONFIG["MIN_EV"] and "sources-split" not in b["signals"]],
                      key=lambda b: -b["ev"])
    for b in hardrock:
        b["tier"] = "A" if b["ev"] >= 0.04 and "consensus" in b["signals"] else ("B" if b["ev"] >= 0.03 else "C")

    # Sharp money on each game's moneyline + every market with a +EV candidate
    jobs = {}
    for row in board:
        for s in row["sides"]:
            if s["market"] == "Moneyline" or s["ev"] > 0:
                jobs.setdefault(s["condition_id"], s["poly_prices"])
    print(f"Checking sharp positions in {len(jobs)} markets...")
    with cf.ThreadPoolExecutor(8) as pool:
        sharp_res = dict(zip(jobs, pool.map(lambda c: sharp_positions(c, jobs[c], sharps), jobs)))

    for row in board:
        for s in row["sides"]:
            sp = sharp_res.get(s["condition_id"])
            if sp:
                mine, other = sp[s["outcome_index"]], sp[1 - s["outcome_index"]]
                s["sharp_usd"], s["sharp_vs"] = mine["usd"], other["usd"]
                s["sharp_names"] = mine["names"]
                if s["market"] == "Moneyline":
                    row["sharp"][s["side"]] = mine

    # Candidates: verify against live order book
    cands = [(row, s) for row in board for s in row["sides"] if s["ev"] >= CONFIG["MIN_EV"] - 0.005]
    print(f"Verifying {len(cands)} candidates against live order books...")
    with cf.ThreadPoolExecutor(8) as pool:
        books = list(pool.map(lambda rs: book_ask(rs[1]["token_id"], max(rs[1]["stake"], 25)), cands))
    for (row, s), bk in zip(cands, books):
        if not bk:
            continue
        price = bk["avg_fill"]
        cost, evv, stake = evaluate(s["fair"], price)
        s.update({"price": round(price, 4), "cost": round(cost, 4), "ev": round(evv, 4),
                  "stake": round(stake, 2), "depth_usd": round(bk["depth_usd"])})
        if evv < CONFIG["MIN_EV"] or bk["depth_usd"] < CONFIG["MIN_LIQUIDITY_USD"]:
            continue
        signals = []
        if s["n_sources"] >= 2 and (s["disagreement"] or 0) <= 0.025:
            signals.append("consensus")
        if s["n_sources"] >= 2 and (s["disagreement"] or 0) > 0.05:
            signals.append("sources-split")
        if s.get("move") is not None and s["move"] >= 0.015:
            signals.append("steam")
        if s.get("sharp_usd", 0) >= 1000 and s["sharp_usd"] > 2 * s.get("sharp_vs", 0):
            signals.append("sharps")
        if s.get("sharp_vs", 0) >= 1000 and s["sharp_vs"] > 2 * s.get("sharp_usd", 0):
            signals.append("sharps-against")
        if s.get("model") is not None and s["model"] >= cost:
            signals.append("model-agrees")
        score = (evv * 100 + 2 * ("consensus" in signals) - 3 * ("sources-split" in signals)
                 + 1.5 * ("steam" in signals) + 2 * ("sharps" in signals) - 3 * ("sharps-against" in signals)
                 + 0.5 * ("model-agrees" in signals))
        bad = "sharps-against" in signals or "sources-split" in signals
        if evv >= 0.04 and "consensus" in signals and not bad:
            tier = "A"
        elif score >= 4 and not bad:
            tier = "B"
        else:
            tier = "C"
        picks.append({**{k: v for k, v in s.items() if k != "poly_prices"},
                      "league": row["league"], "game": row["game"], "start": row["start"],
                      "slug": row["slug"], "signals": signals, "score": round(score, 2), "tier": tier})
    picks.sort(key=lambda p: -p["score"])

    # Sharp-money leans (no price edge needed): sharps heavily one side of a moneyline
    leans = []
    for row in board:
        for s in row["sides"]:
            if s["market"] != "Moneyline":
                continue
            mine, other = s.get("sharp_usd", 0), s.get("sharp_vs", 0)
            if mine >= 5000 and mine >= 3 * max(other, 1):
                leans.append({"league": row["league"], "game": row["game"], "start": row["start"],
                              "side": s["side"], "sharp_usd": mine, "sharp_vs": other,
                              "names": s.get("sharp_names", []), "price": s["price"],
                              "fair": s["fair"], "ev": s["ev"], "slug": row["slug"]})
    leans.sort(key=lambda x: -x["sharp_usd"])

    for row in board:
        for s in row["sides"]:
            s.pop("poly_prices", None)
    return {"generated_at": now.isoformat(timespec="seconds"), "config": CONFIG,
            "board": sorted(board, key=lambda r: r["start"]), "picks": picks, "leans": leans[:15],
            "arbs": sorted(arbs, key=lambda a: -a["locked_return"]),
            "hardrock": hardrock, "hardrock_priced": len(hr_all), "odds_api": bool(os.environ.get("PF_ODDS_API_KEY")),
            "sources_used": sorted(sources_used), "sharp_wallets": len(sharps)}


# ------------------------------------------------------------ log & settle
def load_log(path):
    if not os.path.exists(path):
        return []
    with open(path, newline="") as f:
        return list(csv.DictReader(f))


def save_log(path, rows):
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=LOG_FIELDS)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in LOG_FIELDS})


def log_and_settle(result):
    path = os.path.join(DATA, "picks_log.csv")
    rows = load_log(path)
    seen = {(r["condition_id"], r["outcome_index"]) for r in rows}
    for p in result["picks"]:
        key = (p["condition_id"], str(p["outcome_index"]))
        if key in seen:
            for r in rows:  # backfill fields older log rows lack
                if (r["condition_id"], r["outcome_index"]) == key and not r.get("token_id"):
                    r.update(token_id=p.get("token_id", ""), tier=p.get("tier", ""), n_sources=p.get("n_sources", ""))
            continue
        rows.append({"logged_at": result["generated_at"], "league": p["league"], "game": p["game"],
                     "start": p["start"], "market": p["market"], "side": p["side"],
                     "line": p["line"] if p["line"] is not None else "", "price": p["price"],
                     "cost": p["cost"], "fair": p["fair"], "ev": p["ev"], "stake": p["stake"],
                     "signals": "|".join(p["signals"]), "condition_id": p["condition_id"],
                     "outcome_index": p["outcome_index"], "token_id": p.get("token_id", ""),
                     "tier": p.get("tier", ""), "n_sources": p.get("n_sources", ""), "status": "open"})
        seen.add(key)

    # Closing line value: Polymarket's last price before the game started vs what we paid
    now = dt.datetime.now(dt.timezone.utc)
    need = [r for r in rows if not r.get("close_price") and r.get("token_id")
            and parse_time(r["start"]) <= now - dt.timedelta(minutes=5)
            and "halftime" not in (r.get("signals") or "")]  # live bets have no pregame close

    def closing(r):
        start = int(parse_time(r["start"]).timestamp())
        # The CLOB /prices-history endpoint was retired (HTTP 410); the Data API v2
        # returns the last price at or before `as_of`.
        try:
            h = get(f"{DATA_API}/prices-history", {"token_id": r["token_id"], "as_of": start}).get("data") or []
        except Exception:
            return None
        h = [x for x in h if start - 24 * 3600 <= x["timestamp"] <= start]
        return h[-1]["price"] if h else None

    with cf.ThreadPoolExecutor(8) as pool:
        for r, cp in zip(need, pool.map(closing, need)):
            if cp is not None:
                r["close_price"] = round(cp, 4)
                r["clv"] = round(cp - float(r["price"]), 4)

    open_rows = [r for r in rows if r["status"] == "open"]
    for i in range(0, len(open_rows), 20):
        chunk = open_rows[i:i + 20]
        q = "&".join("condition_ids=" + r["condition_id"] for r in chunk)
        try:
            mk = get(f"{GAMMA}/markets?{q}&closed=true")
        except Exception as e:
            print(f"  settle lookup failed: {e}")
            continue
        by_id = {m["conditionId"]: m for m in mk}
        for r in chunk:
            m = by_id.get(r["condition_id"])
            if not m or not m.get("closed"):
                continue
            px = [float(x) for x in jloads(m.get("outcomePrices"))]
            won = px[int(r["outcome_index"])]
            stake, cost = float(r["stake"] or 0), float(r["cost"])
            if won >= 0.99:
                r.update(status="settled", result="win", pnl=round(stake * (1 / cost - 1), 2))
            elif won <= 0.01:
                r.update(status="settled", result="loss", pnl=round(-stake, 2))
            elif abs(won - 0.5) < 0.02:
                r.update(status="settled", result="push", pnl=0)
    save_log(path, rows)

    all_settled = [r for r in rows if r["status"] == "settled"]
    # The record counts only recommended picks (tiers A/B). Tier C rows stay in the
    # log (flagged as probably stale, never recommended) and are tallied separately.
    settled = [r for r in all_settled if r.get("tier") != "C"]
    tier_c = [r for r in all_settled if r.get("tier") == "C"]
    staked = sum(float(r["stake"] or 0) for r in settled)
    pnl = sum(float(r["pnl"] or 0) for r in settled)
    wins = sum(r["result"] == "win" for r in settled)
    # CLV counts recommended picks only (tiers A/B), like the record above
    clvs = [float(r["clv"]) for r in rows if r.get("clv") not in (None, "") and r.get("tier") != "C"]
    result["record"] = {
        "logged": len(rows), "open": len(rows) - len(all_settled), "settled": len(settled),
        "wins": wins, "losses": sum(r["result"] == "loss" for r in settled),
        "staked": round(staked, 2), "pnl": round(pnl, 2),
        "roi": round(pnl / staked, 4) if staked else None,
        "avg_ev": round(sum(float(r["ev"]) for r in settled) / len(settled), 4) if settled else None,
        "clv_n": len(clvs), "avg_clv": round(sum(clvs) / len(clvs), 4) if clvs else None,
        "beat_close": round(sum(c > 0 for c in clvs) / len(clvs), 4) if clvs else None,
        "recent": sorted(settled, key=lambda r: r["start"], reverse=True)[:15],
        "tier_c": {"settled": len(tier_c), "wins": sum(r["result"] == "win" for r in tier_c),
                   "pnl": round(sum(float(r["pnl"] or 0) for r in tier_c), 2)},
    }


# ------------------------------------------------------- dashboard export
def fmt_line(market, line):
    if line is None or line == "":
        return ""
    line = float(line)
    return f"{line:+g}" if market == "Spread" else f"{line:g}"


def export_dashboard(result):
    """Write {rows, meta} JSON files for the dashboard's datasets into data/dash/."""
    out = os.path.join(DATA, "dash")
    os.makedirs(out, exist_ok=True)
    with open(os.path.abspath(__file__)) as f:
        code = f.read()
    gen = result["generated_at"]
    cfg = result["config"]
    base_meta = [{"label": "Generated", "value": gen},
                 {"label": "Sources", "value": "ESPN (DraftKings lines), Polymarket Gamma/CLOB/Data APIs"}]

    picks = [{
        "tier": p["tier"], "league": p["league"].upper(), "game": p["game"], "start": p["start"],
        "bet": f"{p['market']} {p['side']} {fmt_line(p['market'], p['line'])}".strip(),
        "market": p["market"], "price": p["price"], "cost": p["cost"], "fair": p["fair"],
        "ev": p["ev"], "stake": p["stake"], "depth_usd": p.get("depth_usd"),
        "sharp_for": p.get("sharp_usd", 0), "sharp_against": p.get("sharp_vs", 0),
        "dk": p.get("dk"), "kalshi": p.get("kalshi"), "pinnacle": p.get("pinnacle"),
        "model": p.get("model"), "n_sources": p.get("n_sources"),
        "signals": ", ".join(p["signals"]),
        "link": f"https://polymarket.com/event/{p['slug']}" if p.get("slug") else "",
    } for p in result["picks"]]

    leans = [{
        "league": l["league"].upper(), "game": l["game"], "start": l["start"], "side": l["side"],
        "sharp_for": l["sharp_usd"], "sharp_against": l["sharp_vs"], "price": l["price"],
        "fair": l["fair"], "ev": l["ev"],
        "top_wallets": ", ".join(f"{n['name']} (${n['usd']:,})" for n in l["names"][:3]),
        "link": f"https://polymarket.com/event/{l['slug']}" if l.get("slug") else "",
    } for l in result["leans"]]

    board = []
    for r in result["board"]:
        ml = {s["side"]: s for s in r["sides"] if s["market"] == "Moneyline"}
        a, h = ml.get(r["away"]), ml.get(r["home"])
        dk = r.get("dk") or {}
        sp = (dk.get("spread") or {}).get("home", {}).get("line")
        tot = (dk.get("total") or {}).get("over", {}).get("line")
        best = max((s["ev"] for s in r["sides"]), default=None)
        board.append({
            "league": r["league"].upper(), "game": r["game"], "start": r["start"],
            "away": r["away"], "home": r["home"],
            "away_price": a["price"] if a else None, "away_fair": a["fair"] if a else None,
            "home_price": h["price"] if h else None, "home_fair": h["fair"] if h else None,
            "home_edge_pp": round((h["fair"] - h["price"]) * 100, 1) if h else None,
            "home_dk": h.get("dk") if h else None, "home_kalshi": h.get("kalshi") if h else None,
            "home_model": h.get("model") if h else None,
            "home_move_pp": round(h["move"] * 100, 1) if h and h.get("move") is not None else None,
            "dk_spread_home": sp, "dk_total": tot,
            "sharp_away": a.get("sharp_usd") if a else None, "sharp_home": h.get("sharp_usd") if h else None,
            "best_ev": best, "volume": r.get("volume"),
            "status": "compared" if r["sides"] else ("no DK line yet" if not (dk and h) else "no matching market"),
        })

    rec = result["record"]
    log = load_log(os.path.join(DATA, "picks_log.csv"))
    results = [{
        "logged_at": r["logged_at"], "league": r["league"].upper(), "game": r["game"], "start": r["start"],
        "bet": f"{r['market']} {r['side']} {fmt_line(r['market'], r['line'])}".strip(),
        "market": r["market"], "side": r["side"], "line": r["line"],
        "price": float(r["price"]), "cost": float(r["cost"]), "fair": float(r["fair"]),
        "ev": float(r["ev"]), "stake": float(r["stake"] or 0), "signals": r["signals"],
        "tier": r.get("tier") or "",
        "close_price": float(r["close_price"]) if r.get("close_price") not in (None, "") else None,
        "clv": float(r["clv"]) if r.get("clv") not in (None, "") else None,
        "token_id": r.get("token_id") or "",
        "condition_id": r["condition_id"], "outcome_index": int(r["outcome_index"]),
        "status": r["status"], "result": r.get("result") or "",
        "pnl": float(r["pnl"]) if r.get("pnl") not in (None, "") else None,
    } for r in log]
    summary = [{
        "picks_logged": rec["logged"], "open": rec["open"], "settled": rec["settled"],
        "wins": rec["wins"], "losses": rec["losses"], "staked": rec["staked"], "pnl": rec["pnl"],
        "roi": rec["roi"], "avg_ev": rec["avg_ev"],
        "plus_ev_now": len(picks), "sharp_leans_now": len(leans), "games_on_board": len(board),
        "games_compared": sum(b["status"] == "compared" for b in board),
        "best_ev_now": max((p["ev"] for p in picks), default=None),
        "sharp_wallets": result["sharp_wallets"],
        "arbs_now": len(result.get("arbs", [])),
        "hardrock_now": len(result.get("hardrock", [])), "hardrock_priced": result.get("hardrock_priced", 0),
        "hardrock_feed": ("on" if result.get("hardrock_priced") else "nodata") if result.get("odds_api") else "off",
        "clv_n": rec.get("clv_n"), "avg_clv": rec.get("avg_clv"), "beat_close": rec.get("beat_close"),
        "sources": ", ".join(result.get("sources_used", [])),
        "fee_rate": cfg["FEE_RATE"], "min_ev": cfg["MIN_EV"], "bankroll": cfg["BANKROLL"],
        "kelly_fraction": cfg["KELLY_FRACTION"],
        "generated_at": gen,
    }]

    arbs = [{**a, "league": a["league"].upper(),
             "link": f"https://polymarket.com/event/{a['slug']}" if a.get("slug") else ""}
            for a in result.get("arbs", [])]
    backtest = []
    bt_path = os.path.join(DATA, "backtest.json")
    if os.path.exists(bt_path):
        bt = json.load(open(bt_path))
        for rep in bt.get("reports", []):
            for m in rep["markets"]:
                backtest.append({"league": rep["league"].upper(), "market": m["market"], "games": m["n"],
                                 "logloss_market": m["logloss_market"], "logloss_model": m["logloss_model"],
                                 "logloss_blend": m["logloss_blend"], "model_weight": m["w_model"],
                                 "accuracy_market": m["accuracy_market"], "accuracy_model": m["accuracy_model"],
                                 "brier_market": m["brier_market"], "tested_through": bt["generated_at"]})
    hardrock = [{"tier": b["tier"], "league": b["league"].upper(), "game": b["game"], "start": b["start"],
                 "bet": f"{b['market']} {b['side']} {fmt_line(b['market'], b['line'])}".strip(),
                 "odds": f"{b['odds']:+d}" if isinstance(b["odds"], int) else str(b["odds"]),
                 "decimal": b["decimal"], "fair": b["fair"], "ev": b["ev"], "stake": b["stake"],
                 "sources": b["sources"], "signals": ", ".join(b["signals"])}
                for b in result.get("hardrock", [])]
    files = {"picks": picks, "leans": leans, "board": board, "results": results, "summary": summary,
             "arbs": arbs, "backtest": backtest, "hardrock": hardrock}
    for name, rows in files.items():
        meta = list(base_meta)
        if name == "summary":
            meta.append({"label": "scanner.py", "value": code, "type": "code", "lang": "python"})
            for extra in ("refs.py", "model.py"):
                with open(os.path.join(HERE, extra)) as f:
                    meta.append({"label": extra, "value": f.read(), "type": "code", "lang": "python"})
        else:
            meta.append({"label": "Made by", "value": "scanner.py (code shown on the Scan summary source)"})
        with open(os.path.join(out, f"{name}.json"), "w") as f:
            json.dump({"rows": rows, "meta": meta}, f)
    print(f"Dashboard files written to {out}")


def restore_log():
    """Fresh container: rebuild picks_log.csv from a downloaded results.json if present."""
    path = os.path.join(DATA, "picks_log.csv")
    src = os.path.join(DATA, "results_prev.json")
    if os.path.exists(path) or not os.path.exists(src):
        return
    with open(src) as f:
        rows = json.load(f).get("rows", [])
    save_log(path, [{**r, "league": r["league"].lower(),
                     "pnl": "" if r.get("pnl") is None else r["pnl"]} for r in rows])
    print(f"Restored {len(rows)} logged picks from results_prev.json")


def main():
    os.makedirs(DATA, exist_ok=True)
    result = scan()
    restore_log()
    log_and_settle(result)
    export_dashboard(result)
    with open(os.path.join(DATA, "latest.json"), "w") as f:
        json.dump(result, f, indent=1)
    print(f"\n{len(result['picks'])} +EV picks, {len(result['leans'])} sharp-money leans, "
          f"{len(result['board'])} games on the board.")
    for p in result["picks"][:15]:
        line = "" if p["line"] is None else f" {p['line']:+g}" if p["market"] == "Spread" else f" {p['line']:g}"
        print(f"  [{p['tier']}] {p['league'].upper()} {p['game']}: {p['market']} {p['side']}{line} "
              f"@ {p['price']:.3f} (fair {p['fair']:.3f}) EV {p['ev']*100:+.1f}% "
              f"stake ${p['stake']:.0f} {' '.join(p['signals'])}")
    rec = result["record"]
    print(f"Record: {rec['settled']} settled, {rec['wins']}-{rec['losses']}, P&L ${rec['pnl']}, ROI {rec['roi']}"
          f" (tier C, not counted: {rec['tier_c']['wins']}-{rec['tier_c']['settled'] - rec['tier_c']['wins']}, ${rec['tier_c']['pnl']})")


if __name__ == "__main__":
    main()
