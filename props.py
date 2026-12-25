#!/usr/bin/env python3
"""
Halftime player props (NBA): points, rebounds, assists, threes.

At halftime every player's second half is projected from
  - their recent per-game average this season (the prior),
  - what they did in the first half,
  - how lopsided the game is (blowouts cut starters' minutes).
The model is fit on this season's games, using first-half stats rebuilt from ESPN play-by-play,
and tested walk-forward against the naive rule "final = 1H stat + half the season average".

Live, it prices Kalshi's player-prop ladders (e.g. "Nikola Jokic: 25+ points") and gives fair odds
for the usual x.5 lines, so Hard Rock prices can be compared by hand.

Commands
    python3 props.py collect      # fetch/cached box scores + 1H stats for this season
    python3 props.py fit          # fit + walk-forward backtest, saves data/props_params.json
    python3 props.py live <espn_game_id> [...]   # price props for games at halftime (JSON)
"""
import concurrent.futures as cf
import datetime as dt
import json
import math
import os
import re
import sys

import numpy as np

from model import LEAGUE, fetch_results, game_day
from scanner import DATA, ESPN, get, norm

CACHE = os.path.join(DATA, "cache", "box_nba.json")
PARAMS = os.path.join(DATA, "props_params.json")
STATS = ("pts", "reb", "ast", "fg3")
STAT_NAME = {"pts": "points", "reb": "rebounds", "ast": "assists", "fg3": "threes"}
KALSHI_PROPS = {"pts": "KXNBAPTS", "reb": "KXNBAREB", "ast": "KXNBAAST", "fg3": "KXNBA3PT"}
PRIOR_GAMES = 15  # recent games averaged for the prior
BLOWOUT_LEAD = 18  # halftime lead that triggers the bench-risk warning
MIN_PRIOR_GAMES = 4
# books only post props for players who average at least this much
MIN_AVG = {"pts": 10, "reb": 4, "ast": 3, "fg3": 1.5}


# ------------------------------------------------------------- data
def _num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def parse_box(summary):
    """Players' full-game stats from an ESPN summary: {athlete_id: {...}}."""
    out = {}
    for t in (summary.get("boxscore") or {}).get("players", []):
        team = t["team"]["abbreviation"]
        st = t["statistics"][0]
        lab = st["labels"]
        for a in st.get("athletes", []):
            if not a.get("stats"):
                continue
            s = dict(zip(lab, a["stats"]))
            mins = _num(s.get("MIN"))
            if not mins:
                continue
            out[a["athlete"]["id"]] = {
                "name": a["athlete"]["displayName"], "team": team, "starter": bool(a.get("starter")),
                "min": mins, "pts": _num(s.get("PTS")) or 0, "reb": _num(s.get("REB")) or 0,
                "ast": _num(s.get("AST")) or 0, "fg3": _num((s.get("3PT") or "0-0").split("-")[0]) or 0,
                "pf": _num(s.get("PF")) or 0, "active": a.get("active", True) is not False}
    return out


def first_half_from_plays(plays):
    """1H points/rebounds/assists/threes/fouls per athlete, and the halftime score, from play-by-play."""
    h = {}
    hs = as_ = None
    for p in plays:
        if (p.get("period") or {}).get("number", 9) > 2:
            break
        hs, as_ = p.get("homeScore", hs), p.get("awayScore", as_)
        parts = [x["athlete"]["id"] for x in p.get("participants", []) if x.get("athlete")]
        if not parts:
            continue
        typ = (p.get("type") or {}).get("text", "")
        d = h.setdefault(parts[0], {"pts": 0, "reb": 0, "ast": 0, "fg3": 0, "pf": 0})
        if p.get("scoringPlay"):
            v = p.get("scoreValue") or 0
            d["pts"] += v
            if v == 3:
                d["fg3"] += 1
            if len(parts) > 1 and "Free Throw" not in typ:
                h.setdefault(parts[1], {"pts": 0, "reb": 0, "ast": 0, "fg3": 0, "pf": 0})["ast"] += 1
        elif "Rebound" in typ:
            d["reb"] += 1
        elif "Foul" in typ and "Turnover" not in typ and "Technical" not in typ:
            d["pf"] += 1
    return h, hs, as_


def collect():
    """Box score + 1H stats for every finished NBA game this season (cached by game id)."""
    cache = json.load(open(CACHE)) if os.path.exists(CACHE) else {}
    start = dt.date.fromisoformat(LEAGUE["nba"]["cur_start"])
    games = [g for g in fetch_results("nba") if game_day(g) >= start and g["id"] not in cache]
    print(f"fetching {len(games)} NBA box scores...")

    def run(g):
        try:
            s = get(f"{ESPN}/basketball/nba/summary", {"event": g["id"]})
        except Exception as e:
            return g, None
        box = parse_box(s)
        h1, hs, as_ = first_half_from_plays(s.get("plays", []))
        comp = s["header"]["competitions"][0]
        home = next(c for c in comp["competitors"] if c["homeAway"] == "home")["team"]["abbreviation"]
        if not box or hs is None:
            return g, None
        for aid, d in box.items():
            d["h1"] = h1.get(aid, {"pts": 0, "reb": 0, "ast": 0, "fg3": 0, "pf": 0})
        return g, {"day": game_day(g).isoformat(), "home": home, "h1_home": hs, "h1_away": as_, "players": box}

    with cf.ThreadPoolExecutor(8) as pool:
        for g, rec in pool.map(run, games):
            if rec:
                cache[g["id"]] = rec
    json.dump(cache, open(CACHE, "w"), separators=(",", ":"))
    print(f"{len(cache)} games cached")
    return cache


# ------------------------------------------------------------- model
LADDER = {"pts": [10, 15, 20, 25, 30, 35, 40], "reb": [4, 6, 8, 10, 12, 14], "ast": [2, 4, 6, 8, 10, 12],
          "fg3": [1, 2, 3, 4, 5]}


def player_history(cache):
    """{athlete_id: [(day, game_id, stats), ...]} sorted by day."""
    hist = {}
    for gid, g in cache.items():
        for aid, d in g["players"].items():
            hist.setdefault(aid, []).append((g["day"], gid, d))
    for v in hist.values():
        v.sort(key=lambda x: (x[0], x[1]))
    return hist


def prior(hist_rows, before_day):
    """Average of the player's last PRIOR_GAMES games before a day, or None."""
    rows = [d for day, _, d in hist_rows if day < before_day][-PRIOR_GAMES:]
    if len(rows) < MIN_PRIOR_GAMES:
        return None
    out = {k: sum(r[k] for r in rows) / len(rows) for k in STATS + ("min",)}
    out["n"] = len(rows)
    return out


def examples(cache):
    hist = player_history(cache)
    ex = []
    for gid, g in cache.items():
        blow = abs(g["h1_home"] - g["h1_away"])
        for aid, d in g["players"].items():
            pr = prior(hist[aid], g["day"])
            if not pr or pr["min"] < 15:
                continue
            ex.append({"day": g["day"], "gid": gid, "aid": aid, "name": d["name"], "blow": blow,
                       "starter": d["starter"], "pf1": d["h1"]["pf"],
                       **{f"p_{k}": pr[k] for k in STATS}, **{f"x_{k}": d["h1"][k] for k in STATS},
                       **{f"y_{k}": d[k] for k in STATS}})
    return ex


def features(e, k):
    P, x = e[f"p_{k}"], e[f"x_{k}"]
    b = min(e["blow"], 30) / 10
    foul = 1.0 if e["pf1"] >= 3 else 0.0  # 3 fouls at the half already costs 2H minutes (checked Dec 25)
    return [P, P * b, x - P / 2, P * foul]


def fit_stat(rows, k):
    X = np.array([features(e, k) for e in rows])
    y = np.array([e[f"y_{k}"] - e[f"x_{k}"] for e in rows])
    w, *_ = np.linalg.lstsq(X, y, rcond=None)
    mu = np.clip(X @ w, 0.05, None)
    disp = float(np.mean((y - mu) ** 2 / mu))
    return {"w": [float(v) for v in w], "disp": max(disp, 1.0)}


def mu_2h(p, e, k):
    return max(0.05, float(np.dot(p["w"], features(e, k))))


def p_at_least(n, mu, disp):
    """P(X >= n) for a count with mean mu and variance disp*mu (negative binomial, Poisson if disp<=1)."""
    if n <= 0:
        return 1.0
    if disp <= 1.0001:
        logp = lambda j: -mu + j * math.log(mu) - math.lgamma(j + 1)
    else:
        r = mu / (disp - 1)
        q = r / (r + mu)
        logp = lambda j: (math.lgamma(j + r) - math.lgamma(j + 1) - math.lgamma(r)
                          + r * math.log(q) + j * math.log(1 - q))
    return max(0.0, min(1.0, 1 - sum(math.exp(logp(j)) for j in range(int(math.ceil(n))))))


def prob_over(p, e, k, line):
    """P(final stat > line) for an x.5 line (or >= line for an integer 'N+' ladder rung)."""
    need = math.floor(line) + 1 - e[f"x_{k}"] if line != int(line) else line - e[f"x_{k}"]
    raw = p_at_least(need, mu_2h(p, e, k), p["disp"])
    return calibrate(raw, p.get("cal")) if need > 0 else raw


def _pav(xs, ys):
    """Pool-adjacent-violators: monotone (isotonic) fit of ys on sorted xs. Returns knots [(x, y)]."""
    blocks = []  # [sum_y, n, sum_x]
    for x, y in sorted(zip(xs, ys)):
        blocks.append([y, 1, x])
        while len(blocks) > 1 and blocks[-2][0] / blocks[-2][1] > blocks[-1][0] / blocks[-1][1]:
            a = blocks.pop()
            blocks[-1] = [blocks[-1][0] + a[0], blocks[-1][1] + a[1], blocks[-1][2] + a[2]]
    return [(b[2] / b[1], b[0] / b[1]) for b in blocks]


def fit_calibration(preds, ys, min_block=150):
    """Isotonic map from model chance to observed hit rate, merged into blocks of at least min_block tests."""
    # equal-count blocks first, so the map is not driven by a handful of tests
    pairs = sorted(zip(preds, ys))
    out, chunk = [], []
    for x, y in pairs:
        chunk.append((x, y))
        if len(chunk) >= min_block:
            out.append((sum(a for a, _ in chunk) / len(chunk), sum(b for _, b in chunk) / len(chunk)))
            chunk = []
    if chunk and out:
        n0 = min_block
        lx, ly = out.pop()
        allc = n0 + len(chunk)
        out.append(((lx * n0 + sum(a for a, _ in chunk)) / allc, (ly * n0 + sum(b for _, b in chunk)) / allc))
    elif chunk:
        out.append((sum(a for a, _ in chunk) / len(chunk), sum(b for _, b in chunk) / len(chunk)))
    # make it monotone
    mono = _pav([x for x, _ in out], [y for _, y in out])
    return [[round(x, 4), round(min(max(y, 0.001), 0.999), 4)] for x, y in mono]


def calibrate(p_model, cal):
    """Apply an isotonic calibration map (linear between knots, flat beyond the ends)."""
    if not cal:
        return p_model
    if p_model <= cal[0][0]:
        return cal[0][1] if p_model >= 0.4 else p_model
    for (x0, y0), (x1, y1) in zip(cal, cal[1:]):
        if p_model <= x1:
            return y0 + (y1 - y0) * (p_model - x0) / (x1 - x0) if x1 > x0 else y1
    return cal[-1][1]


def naive(p_fit):
    return {"w": [0.5, 0.0, 0.0, 0.0], "disp": p_fit["disp"]}


def fit():
    from halftime import logloss
    cache = json.load(open(CACHE))
    ex = examples(cache)
    days = sorted({e["day"] for e in ex})
    cut = days[int(len(days) * 0.6)]
    train = [e for e in ex if e["day"] < cut]
    test = [e for e in ex if e["day"] >= cut]
    params, report = {}, []
    print(f"{len(ex)} player-games; train before {cut}: {len(train)}, test: {len(test)}")
    for k in STATS:
        pk = fit_stat(train, k)
        nv = {"w": [0.5, 0.0, 0.0, 0.0], "disp": fit_stat(train, k)["disp"]}
        # naive dispersion fitted for its own mean, to be fair
        y = np.array([e[f"y_{k}"] - e[f"x_{k}"] for e in train])
        mu = np.array([max(0.05, e[f"p_{k}"] / 2) for e in train])
        nv["disp"] = max(1.0, float(np.mean((y - mu) ** 2 / mu)))
        res = {"model": [], "naive": [], "y": []}
        for e in test:
            for line in LADDER[k]:
                if e[f"x_{k}"] >= line or line > 2 * e[f"p_{k}"] + 6:
                    continue
                res["model"].append(prob_over(pk, e, k, line))
                res["naive"].append(prob_over(nv, e, k, line))
                res["y"].append(1 if e[f"y_{k}"] >= line else 0)
        ll = {m: float(np.mean([logloss(a, b) for a, b in zip(res[m], res["y"])])) for m in ("model", "naive")}
        cal = []
        for lo in (0.5, 0.6, 0.7, 0.8, 0.9):
            sel = [(a, b) for a, b in zip(res["model"], res["y"]) if lo <= a < lo + 0.1 or (lo == 0.9 and a >= 1)]
            if sel:
                cal.append({"bin": f"{int(lo*100)}-{int(lo*100)+10}%", "n": len(sel),
                            "predicted": round(float(np.mean([a for a, _ in sel])), 3),
                            "actual": round(float(np.mean([b for _, b in sel])), 3)})
        print(f"  {STAT_NAME[k]:<9} n={len(res['y']):<5} logloss model={ll['model']:.4f} naive={ll['naive']:.4f}"
              f"  w={[round(v, 3) for v in pk['w']]} disp={pk['disp']:.2f}")
        for c in cal:
            print(f"      {c['bin']:>8}: n={c['n']:<4} predicted {c['predicted']:.3f}  actual {c['actual']:.3f}")
        params[k] = fit_stat(ex, k)
        sel = [(a, b) for a, b in zip(res["model"], res["y"]) if a >= 0.35]
        params[k]["cal"] = fit_calibration([a for a, _ in sel], [b for _, b in sel])
        print(f"      calibration map: {params[k]['cal']}")
        report.append({"stat": STAT_NAME[k], "tests": len(res["y"]), "logloss_model": round(ll["model"], 4),
                       "logloss_naive": round(ll["naive"], 4), "calibration": cal})
    params["updated"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    params["games"] = len(cache)
    json.dump(params, open(PARAMS, "w"), indent=1)
    json.dump({"rows": report, "meta": [{"label": "Generated", "value": params["updated"]},
                                        {"label": "Method", "value": f"Fit before {cut}, tested on later games"}]},
              open(os.path.join(DATA, "dash", "props_backtest.json"), "w"))
    print(f"Saved {PARAMS}")


# ------------------------------------------------------------- live
KALSHI = "https://api.elections.kalshi.com/trade-api/v2"


def american(p):
    p = min(max(p, 0.01), 0.99)
    return f"-{round(100 * p / (1 - p))}" if p >= 0.5 else f"+{round(100 * (1 - p) / p)}"


def kalshi_props():
    """Open Kalshi NBA player-prop rungs: {(norm name, stat): [{n, bid, ask, ticker}]}."""
    from refs import _f, _kalshi_markets
    out = {}
    for k, series in KALSHI_PROPS.items():
        try:
            ms = _kalshi_markets(series)
        except Exception as e:
            print(f"  Kalshi {series} failed: {e}", file=sys.stderr)
            continue
        for m in ms:
            t = re.match(r"(.+?): (\d+)\+ ", m.get("title", "") + " ")
            if not t:
                continue
            out.setdefault((norm(t.group(1)), k), []).append(
                {"n": int(t.group(2)), "bid": _f(m.get("yes_bid_dollars")), "ask": _f(m.get("yes_ask_dollars")),
                 "ticker": m["ticker"], "event": m.get("event_ticker", "")})
    return out


def game_state(gid, replay=False):
    """Halftime state for one game: players with 1H stats. replay=True rebuilds the 1H from play-by-play."""
    s = get(f"{ESPN}/basketball/nba/summary", {"event": gid})
    comp = s["header"]["competitions"][0]
    teams = {c["homeAway"]: c["team"]["abbreviation"] for c in comp["competitors"]}
    box = parse_box(s)
    if replay:
        h1, hs, as_ = first_half_from_plays(s.get("plays", []))
        for aid, d in box.items():
            d.update(h1.get(aid, {"pts": 0, "reb": 0, "ast": 0, "fg3": 0, "pf": 0}))
    else:
        scores = {c["homeAway"]: _num(c.get("score")) for c in comp["competitors"]}
        hs, as_ = scores["home"], scores["away"]
    return {"id": gid, "home": teams["home"], "away": teams["away"], "h1_home": hs, "h1_away": as_,
            "players": box, "date": comp.get("date", "")}


def live(game_ids, replay=False, kprops=None):
    params = json.load(open(PARAMS))
    cache = json.load(open(CACHE))
    hist = player_history(cache)
    kprops = kalshi_props() if kprops is None else kprops
    from halftime import MIN_EV_LIVE, MODEL_WEIGHT_LIVE
    from model import blend
    today = dt.datetime.now(dt.timezone(dt.timedelta(hours=-5))).date().isoformat()
    out = []
    for gid in game_ids:
        st = game_state(gid, replay)
        day = (cache.get(gid) or {}).get("day", today)
        blow = abs((st["h1_home"] or 0) - (st["h1_away"] or 0))
        game = f"{st['away']} @ {st['home']}"
        # Team leading by BLOWOUT_LEAD+ at the half: its regulars often sit the 4th
        # quarter, so their counting stats can stall short of the line.
        leader = None
        if blow >= BLOWOUT_LEAD:
            leader = st["home"] if (st["h1_home"] or 0) > (st["h1_away"] or 0) else st["away"]
        legs, picks = [], []
        for aid, d in st["players"].items():
            pr = prior(hist.get(aid, []), day)
            if not pr or pr["min"] < 15:
                continue
            if not replay and not d.get("active", True):
                continue  # ruled out / not returning (e.g. minutes restriction)
            low_min = d["min"] < 0.6 * pr["min"] / 2
            e = {"blow": blow, "pf1": d["pf"], **{f"p_{k}": pr[k] for k in STATS}, **{f"x_{k}": d[k] for k in STATS}}
            for k in STATS:
                pk = params[k]
                mu = mu_2h(pk, e, k)
                proj = d[k] + mu
                warn = "4+ fouls" if d["pf"] >= 4 else ("low 1H minutes" if low_min else "")
                # Fair odds for the x.5 lines a sportsbook would offer near the projection
                if pr[k] < MIN_AVG[k]:
                    continue
                for line in sorted({math.floor(proj) - 2.5, math.floor(proj) - 0.5, math.floor(proj) + 1.5}):
                    if line <= d[k] or line < 0.6 * pr[k]:
                        continue
                    q = prob_over(pk, e, k, line)
                    w = warn or ("blowout: may sit 4th Q" if d["team"] == leader and line - d[k] >= 1.5 else "")
                    legs.append({"game": game, "player": d["name"], "team": d["team"], "stat": STAT_NAME[k],
                                 "line": line, "now": d[k], "proj": round(proj, 1), "p_over": round(q, 3),
                                 "fair_over": american(q), "fair_under": american(1 - q), "warn": w})
                # Kalshi ladder value
                for r in ([] if warn else kprops.get((norm(d["name"]), k), [])):
                    if r["n"] <= d[k] or r["ask"] is None:
                        continue
                    q = prob_over(pk, e, k, r["n"])
                    mid = (r["bid"] + r["ask"]) / 2 if r["bid"] else None
                    fair = blend(mid, q, MODEL_WEIGHT_LIVE) if mid and r["ask"] - (r["bid"] or 0) <= 0.08 else q
                    for side, f, price in (("Yes", fair, r["ask"]),
                                           ("No", 1 - fair, (1 - r["bid"]) if r["bid"] else None)):
                        if not price or price >= 0.99:
                            continue
                        cost = price + 0.07 * price * (1 - price)
                        ev = f / cost - 1
                        if ev >= MIN_EV_LIVE:
                            picks.append({"game": game, "player": d["name"], "stat": STAT_NAME[k],
                                          "bet": f"{side} {r['n']}+ {STAT_NAME[k]}", "now": d[k],
                                          "proj": round(proj, 1), "price": price, "model": round(q, 3),
                                          "kalshi_mid": round(mid, 3) if mid else None, "fair": round(f, 3),
                                          "ev": round(ev, 4), "ticker": r["ticker"], "warn": warn,
                                          "signals": ["model+kalshi"] if mid else ["model-only"]})
        # Parlay-friendly legs: likely but not locked, one per player, best first
        good = sorted((l for l in legs if 0.72 <= l["p_over"] <= 0.93 and not l["warn"]),
                      key=lambda l: -l["p_over"])
        seen, top = set(), []
        for l in good:
            if l["player"] not in seen:
                seen.add(l["player"]); top.append(l)
        combo = top[:3]
        out.append({"game": game, "espn_id": gid, "score": f"{st['away']} {st['h1_away']:.0f} - {st['home']} {st['h1_home']:.0f}",
                    "picks": sorted(picks, key=lambda p: -p["ev"]), "safe_legs": top[:8],
                    "combo": {"legs": combo, "p_all": round(float(np.prod([l["p_over"] for l in combo])), 3)
                              if combo else None,
                              "note": "same-game legs are correlated; treat the combined chance as rough"},
                    "all_legs": legs})
    return out


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "collect":
        collect()
    elif cmd == "fit":
        fit()
    elif cmd in ("live", "replay"):
        res = live(sys.argv[2:], replay=cmd == "replay", kprops={} if cmd == "replay" else None)
        for g in res:
            g.pop("all_legs")
        print(json.dumps(res, indent=1))
