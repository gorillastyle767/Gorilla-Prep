#!/usr/bin/env python3
"""
Team-strength model for NBA and NFL, plus an honest rolling backtest.

Model
  * Margin: weighted ridge regression  margin = HCA + r_home - r_away (+ NBA back-to-back terms).
  * Total:  points_for = mu + home + off_team - def_opponent, same weighting.
  * Recent games count more (exponential decay); last season acts as a prior.
  * Probabilities from a normal approximation:
        P(home wins)   = Phi(margin / sigma_m)
        P(home covers) = Phi((margin + home_line) / sigma_m)
        P(over)        = Phi((total - line) / sigma_t)

Backtest
  For every game day this season, refit using ONLY games played before that day,
  predict, and compare with DraftKings' closing no-vig line and the real result.
  The blend weight between market and model is chosen by log loss, so the scanner
  only trusts the model as much as it has actually earned.

Usage:
    python3 model.py backtest      # refits, writes data/model_params.json + data/backtest.json
    python3 model.py ratings nba   # prints current ratings
"""
import concurrent.futures as cf
import datetime as dt
import json
import math
import os
import sys

import numpy as np

from scanner import american_to_prob, devig, get, parse_time

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
CACHE = os.path.join(DATA, "cache")
PARAMS_PATH = os.path.join(DATA, "model_params.json")
ESPN = "https://site.api.espn.com/apis/site/v2/sports"
CORE = "https://sports.core.api.espn.com/v2/sports"

LEAGUE = {
    "nba": {"path": "basketball/nba", "core": "basketball/leagues/nba",
            "prev": ("2025-10-20", "2026-06-25"), "cur_start": "2026-10-15",
            "sigma_m": 12.5, "sigma_t": 18.5, "b2b": True,
            "grid_halflife": [30, 60, 120], "grid_lam": [2.0, 8.0], "warmup_days": 14},
    "nfl": {"path": "football/nfl", "core": "football/leagues/nfl",
            "prev_year": 2025, "cur_year": 2026,
            "sigma_m": 13.5, "sigma_t": 13.0, "b2b": False,
            "grid_halflife": [60, 120, 240], "grid_lam": [2.0, 8.0], "warmup_days": 28},
}
DEFAULT_PARAMS = {lg: {"halflife": c["grid_halflife"][1], "lam": c["grid_lam"][0],
                       "sigma_m": c["sigma_m"], "sigma_t": c["sigma_t"],
                       "w_ml": 0.0, "w_spread": 0.0, "w_total": 0.0} for lg, c in LEAGUE.items()}
ET = dt.timezone(dt.timedelta(hours=-5))


def phi(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def logit(p):
    p = min(max(p, 1e-4), 1 - 1e-4)
    return math.log(p / (1 - p))


def expit(x):
    return 1 / (1 + math.exp(-x))


def blend(p_market, p_model, w):
    """Blend two probabilities in log-odds space; w = weight on the model."""
    if p_model is None or w <= 0:
        return p_market
    if p_market is None:
        return p_model
    return expit((1 - w) * logit(p_market) + w * logit(p_model))


# ---------------------------------------------------------------- data
def _cache(name):
    os.makedirs(CACHE, exist_ok=True)
    return os.path.join(CACHE, name)


def _parse_events(sb):
    out = []
    for ev in sb.get("events", []):
        comp = ev["competitions"][0]
        if ev["status"]["type"]["state"] != "post":
            continue
        t = {c["homeAway"]: c for c in comp["competitors"]}
        try:
            hs, as_ = float(t["home"]["score"]), float(t["away"]["score"])
        except (KeyError, TypeError, ValueError):
            continue
        def h1(c):
            ls = [x.get("value") for x in c.get("linescores", [])]
            try:
                return float(ls[0]) + float(ls[1])
            except (IndexError, TypeError, ValueError):
                return None
        out.append({"id": ev["id"], "start": ev["date"], "hh1": h1(t["home"]), "ah1": h1(t["away"]),
                    "home": t["home"]["team"]["id"], "away": t["away"]["team"]["id"],
                    "home_abbr": t["home"]["team"].get("abbreviation"),
                    "away_abbr": t["away"]["team"].get("abbreviation"),
                    "hs": hs, "as": as_, "neutral": bool(comp.get("neutralSite")),
                    "season_type": (ev.get("season") or {}).get("type")})
    return out


def fetch_results(league):
    """All completed games: last season + this season. Finished days/weeks are cached."""
    cfg = LEAGUE[league]
    path = _cache(f"results_{league}.json")
    cache = json.load(open(path)) if os.path.exists(path) else {}
    today = dt.datetime.now(ET).date()
    jobs = []
    if league == "nba":
        spans = [cfg["prev"], (cfg["cur_start"], today.isoformat())]
        for a, b in spans:
            d, end = dt.date.fromisoformat(a), min(dt.date.fromisoformat(b), today)
            while d <= end:
                key = d.strftime("%Y%m%d")
                if key not in cache or d >= today - dt.timedelta(days=1):
                    jobs.append((key, f"{ESPN}/{cfg['path']}/scoreboard", {"dates": key}))
                d += dt.timedelta(days=1)
    else:
        for year in (cfg["prev_year"], cfg["cur_year"]):
            for stype, weeks in ((2, range(1, 19)), (3, range(1, 6))):
                for w in weeks:
                    key = f"{year}-{stype}-{w}"
                    if key not in cache or year == cfg["cur_year"]:
                        jobs.append((key, f"{ESPN}/{cfg['path']}/scoreboard",
                                     {"seasontype": stype, "week": w, "dates": year}))

    def run(job):
        key, url, params = job
        try:
            return key, _parse_events(get(url, params))
        except Exception as e:
            print(f"  results {key} failed: {e}")
            return key, None

    with cf.ThreadPoolExecutor(8) as pool:
        for key, games in pool.map(run, jobs):
            if games is not None:
                cache[key] = games
    json.dump(cache, open(path, "w"))
    seen, games = set(), []
    for lst in cache.values():
        for g in lst:
            if g["id"] not in seen:
                seen.add(g["id"])
                games.append(g)
    games.sort(key=lambda g: g["start"])
    return games


def fetch_closing_odds(league, games):
    """DraftKings closing lines for finished games (ESPN core API), cached by game id."""
    cfg = LEAGUE[league]
    path = _cache(f"odds_{league}.json")
    cache = json.load(open(path)) if os.path.exists(path) else {}
    todo = [g["id"] for g in games if g["id"] not in cache]

    def run(gid):
        try:
            r = get(f"{CORE}/{cfg['core']}/events/{gid}/competitions/{gid}/odds")
        except Exception:
            return gid, None
        for it in r.get("items", []):
            h, a = it.get("homeTeamOdds") or {}, it.get("awayTeamOdds") or {}
            sp = it.get("spread")
            return gid, {"ml_home": h.get("moneyLine"), "ml_away": a.get("moneyLine"),
                         "spread_home": sp, "spread_home_odds": h.get("spreadOdds"),
                         "spread_away_odds": a.get("spreadOdds"), "total": it.get("overUnder"),
                         "over_odds": it.get("overOdds"), "under_odds": it.get("underOdds")}
        return gid, {}

    if todo:
        print(f"  fetching closing odds for {len(todo)} {league} games...")
    with cf.ThreadPoolExecutor(8) as pool:
        for gid, o in pool.map(run, todo):
            if o is not None:
                cache[gid] = o
    json.dump(cache, open(path, "w"))
    return cache


# ---------------------------------------------------------------- model
def game_day(g):
    return parse_time(g["start"]).astimezone(ET).date()


def rest_flags(games, extra=()):
    """(team_id, date) -> played the day before?  extra: scheduled (team, date) pairs."""
    played = {(g["home"], game_day(g)) for g in games} | {(g["away"], game_day(g)) for g in games}
    played |= set(extra)
    return lambda team, day: (team, day - dt.timedelta(days=1)) in played


def effective_age(game_date, asof, league):
    """Age in days, with the off-season squeezed to 30 days."""
    cfg = LEAGUE[league]
    age = (asof - game_date).days
    if league == "nba":
        prev_end = dt.date.fromisoformat(cfg["prev"][1])
        cur_start = dt.date.fromisoformat(cfg["cur_start"])
    else:
        prev_end = dt.date(cfg["prev_year"] + 1, 2, 15)
        cur_start = dt.date(cfg["cur_year"], 9, 1)
    if game_date <= prev_end and asof >= cur_start:
        age -= (cur_start - prev_end).days - 30
    return max(age, 0)


class Model:
    def __init__(self, league, games, asof, halflife, lam, b2b_fn=None):
        self.league = league
        cfg = LEAGUE[league]
        teams = sorted({g["home"] for g in games} | {g["away"] for g in games})
        self.idx = {t: i for i, t in enumerate(teams)}
        n = len(teams)
        use_b2b = cfg["b2b"] and b2b_fn is not None
        k = 1 + n + (2 if use_b2b else 0)
        if not games:
            raise ValueError("no games to fit")
        Xm, ym, wm = [], [], []
        Xt, yt, wt = [], [], []
        for g in games:
            day = game_day(g)
            w = 0.5 ** (effective_age(day, asof, league) / halflife)
            h, a = self.idx[g["home"]], self.idx[g["away"]]
            row = np.zeros(k)
            row[0] = 0.0 if g["neutral"] else 1.0
            row[1 + h] += 1
            row[1 + a] -= 1
            if use_b2b:
                row[1 + n] = 1.0 if b2b_fn(g["home"], day) else 0.0
                row[2 + n] = 1.0 if b2b_fn(g["away"], day) else 0.0
            Xm.append(row); ym.append(g["hs"] - g["as"]); wm.append(w)
            # points model: [mu, home, off(n), def(n)]
            for team, opp, pts, home in ((h, a, g["hs"], 1), (a, h, g["as"], 0)):
                r = np.zeros(2 + 2 * n)
                r[0] = 1.0
                r[1] = home if not g["neutral"] else 0.0
                r[2 + team] = 1.0
                r[2 + n + opp] = -1.0
                Xt.append(r); yt.append(pts); wt.append(w)
        self.n, self.use_b2b = n, use_b2b
        self.beta_m = self._ridge(np.array(Xm), np.array(ym), np.array(wm), lam, free=1)
        self.beta_t = self._ridge(np.array(Xt), np.array(yt), np.array(wt), lam, free=2)
        if use_b2b:  # ridge penalty also touched b2b terms; that's fine (shrinks noise)
            pass

    @staticmethod
    def _ridge(X, y, w, lam, free):
        W = w[:, None]
        A = X.T @ (W * X)
        pen = np.full(X.shape[1], lam)
        pen[:free] = 1e-6
        A += np.diag(pen)
        return np.linalg.solve(A, X.T @ (w * y))

    def known(self, team):
        return team in self.idx

    def predict(self, home, away, neutral=False, b2b_home=False, b2b_away=False):
        if home not in self.idx or away not in self.idx:
            return None
        n, h, a = self.n, self.idx[home], self.idx[away]
        bm = self.beta_m
        margin = (0 if neutral else bm[0]) + bm[1 + h] - bm[1 + a]
        if self.use_b2b:
            margin += bm[1 + n] * b2b_home + bm[2 + n] * b2b_away
        bt = self.beta_t
        home_pts = bt[0] + (0 if neutral else bt[1]) + bt[2 + h] - bt[2 + n + a]
        away_pts = bt[0] + bt[2 + a] - bt[2 + n + h]
        return {"margin": float(margin), "total": float(home_pts + away_pts)}

    def ratings(self):
        inv = {i: t for t, i in self.idx.items()}
        return {inv[i]: float(self.beta_m[1 + i]) for i in range(self.n)}, float(self.beta_m[0])


def model_probs(pred, sigma_m, sigma_t, home_line=None, total_line=None):
    out = {"p_home": phi(pred["margin"] / sigma_m)}
    if home_line is not None:
        out["p_home_cover"] = phi((pred["margin"] + home_line) / sigma_m)
    if total_line is not None:
        out["p_over"] = phi((pred["total"] - total_line) / sigma_t)
    return out


# ------------------------------------------------------------- backtest
def logloss(p, y):
    p = min(max(p, 1e-4), 1 - 1e-4)
    return -(y * math.log(p) + (1 - y) * math.log(1 - p))


def backtest_league(league):
    cfg = LEAGUE[league]
    print(f"[{league.upper()}] loading results...")
    games = fetch_results(league)
    cur_start = dt.date.fromisoformat(cfg["cur_start"]) if league == "nba" else dt.date(cfg["cur_year"], 9, 1)
    cur = [g for g in games if game_day(g) >= cur_start]
    print(f"  {len(games)} games total, {len(cur)} this season")
    odds = fetch_closing_odds(league, cur)
    b2b = rest_flags(games) if cfg["b2b"] else None
    first_day = game_day(cur[0]) + dt.timedelta(days=cfg["warmup_days"]) if cur else None
    test_days = sorted({game_day(g) for g in cur if first_day and game_day(g) >= first_day})
    if league == "nfl":  # refit weekly: group days into 7-day blocks
        blocks = {}
        for d in test_days:
            blocks.setdefault(d - dt.timedelta(days=(d.weekday() - 3) % 7), []).append(d)
    else:
        blocks = {d: [d] for d in test_days}

    def run(halflife, lam):
        rows = []
        for start, days in sorted(blocks.items()):
            train = [g for g in games if game_day(g) < start]
            m = Model(league, train, start, halflife, lam, b2b)
            for g in cur:
                day = game_day(g)
                if day not in days:
                    continue
                o = odds.get(g["id"]) or {}
                p = m.predict(g["home"], g["away"], g["neutral"],
                              b2b(g["home"], day) if b2b else False, b2b(g["away"], day) if b2b else False)
                if not p:
                    continue
                margin, total = g["hs"] - g["as"], g["hs"] + g["as"]
                r = {"id": g["id"], "day": day.isoformat(), "pred_margin": p["margin"],
                     "pred_total": p["total"], "margin": margin, "total": total}
                mh, ma = devig(american_to_prob(o.get("ml_home")), american_to_prob(o.get("ml_away")))
                if mh is not None and margin != 0:
                    r["ml"] = {"mkt": mh, "y": 1 if margin > 0 else 0}
                sl = o.get("spread_home")
                if sl is not None:
                    ch, ca = devig(american_to_prob(o.get("spread_home_odds")), american_to_prob(o.get("spread_away_odds")))
                    if ch is not None and margin + sl != 0:
                        r["spread"] = {"mkt": ch, "line": sl, "y": 1 if margin + sl > 0 else 0}
                tl = o.get("total")
                if tl is not None:
                    po, pu = devig(american_to_prob(o.get("over_odds")), american_to_prob(o.get("under_odds")))
                    if po is not None and total != tl:
                        r["total_mkt"] = {"mkt": po, "line": tl, "y": 1 if total > tl else 0}
                rows.append(r)
        return rows

    best = None
    for hl in cfg["grid_halflife"]:
        for lam in cfg["grid_lam"]:
            rows = run(hl, lam)
            res = [r["margin"] - r["pred_margin"] for r in rows]
            if not res:
                continue
            sm = float(np.std(res))
            ll = np.mean([logloss(phi(r["pred_margin"] / sm), r["ml"]["y"]) for r in rows if "ml" in r] or [9])
            print(f"  halflife={hl:>3} lam={lam:<4} games={len(rows)} margin RMSE={sm:.2f} ML logloss={ll:.4f}")
            if best is None or ll < best[0]:
                best = (ll, hl, lam, rows, sm)
    if best is None:
        print("  not enough games to backtest; using defaults")
        return DEFAULT_PARAMS[league], None
    _, hl, lam, rows, sigma_m = best
    sigma_t = float(np.std([r["total"] - r["pred_total"] for r in rows]))

    def model_p(r, kind):
        if kind == "ml":
            return phi(r["pred_margin"] / sigma_m)
        if kind == "spread":
            return phi((r["pred_margin"] + r["spread"]["line"]) / sigma_m)
        return phi((r["pred_total"] - r["total_mkt"]["line"]) / sigma_t)

    params = {"halflife": hl, "lam": lam, "sigma_m": round(sigma_m, 3), "sigma_t": round(sigma_t, 3)}
    report = {"league": league, "games": len(rows), "halflife": hl, "lam": lam,
              "sigma_m": round(sigma_m, 2), "sigma_t": round(sigma_t, 2), "markets": []}
    for kind, key, label in (("ml", "ml", "Moneyline"), ("spread", "spread", "Spread"),
                             ("total", "total_mkt", "Total")):
        sub = [r for r in rows if key in r]
        if len(sub) < 30:
            params[f"w_{kind}"] = 0.0
            continue
        scores = {}
        for w in [i / 20 for i in range(0, 13)]:
            scores[w] = float(np.mean([logloss(blend(r[key]["mkt"], model_p(r, kind), w), r[key]["y"]) for r in sub]))
        w_best = min(scores, key=scores.get)
        # require a real improvement, else trust the market only
        if scores[0.0] - scores[w_best] < 0.0005:
            w_best = 0.0
        params[f"w_{kind}"] = w_best
        mk = [r[key]["mkt"] for r in sub]
        md = [model_p(r, kind) for r in sub]
        y = [r[key]["y"] for r in sub]
        bl = [blend(a, b, w_best) for a, b in zip(mk, md)]
        # calibration of the final blend, 5 bins
        bins = []
        for lo in [0, .2, .4, .6, .8]:
            sel = [(p, t) for p, t in zip(bl, y) if lo <= p < lo + .2 or (lo == .8 and p == 1)]
            if sel:
                bins.append({"bin": f"{int(lo*100)}–{int(lo*100)+20}%", "n": len(sel),
                             "predicted": round(float(np.mean([p for p, _ in sel])), 4),
                             "actual": round(float(np.mean([t for _, t in sel])), 4)})
        report["markets"].append({
            "market": label, "n": len(sub), "w_model": w_best,
            "logloss_market": round(scores[0.0], 4), "logloss_model": round(float(np.mean([logloss(p, t) for p, t in zip(md, y)])), 4),
            "logloss_blend": round(scores[w_best], 4),
            "brier_market": round(float(np.mean([(p - t) ** 2 for p, t in zip(mk, y)])), 4),
            "brier_blend": round(float(np.mean([(p - t) ** 2 for p, t in zip(bl, y)])), 4),
            "accuracy_market": round(float(np.mean([(p > .5) == t for p, t in zip(mk, y)])), 4),
            "accuracy_model": round(float(np.mean([(p > .5) == t for p, t in zip(md, y)])), 4),
            "calibration": bins,
            "weights_curve": [{"w": w, "logloss": round(s, 5)} for w, s in scores.items()],
        })
        print(f"  {label:<9} n={len(sub)} logloss market={scores[0.0]:.4f} model={report['markets'][-1]['logloss_model']:.4f} "
              f"best blend w={w_best} -> {scores[w_best]:.4f}")
    return params, report


def load_params():
    if os.path.exists(PARAMS_PATH):
        p = json.load(open(PARAMS_PATH))
        return {lg: {**DEFAULT_PARAMS[lg], **p.get(lg, {})} for lg in LEAGUE}
    return DEFAULT_PARAMS


def fit_current(league, scheduled=()):
    """Fit today's model for the scanner. scheduled: (team_id, date) of upcoming games."""
    params = load_params()[league]
    games = fetch_results(league)
    b2b = rest_flags(games, scheduled) if LEAGUE[league]["b2b"] else None
    today = dt.datetime.now(ET).date()
    m = Model(league, games, today, params["halflife"], params["lam"], b2b)
    return m, params, b2b


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "backtest"
    if cmd == "backtest":
        all_params, reports = {}, []
        for lg in LEAGUE:
            p, rep = backtest_league(lg)
            all_params[lg] = p
            if rep:
                reports.append(rep)
        all_params["updated"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
        json.dump(all_params, open(PARAMS_PATH, "w"), indent=1)
        json.dump({"generated_at": all_params["updated"], "reports": reports},
                  open(os.path.join(DATA, "backtest.json"), "w"), indent=1)
        print(f"Saved {PARAMS_PATH}")
    elif cmd == "ratings":
        lg = sys.argv[2] if len(sys.argv) > 2 else "nba"
        m, params, _ = fit_current(lg)
        games = fetch_results(lg)
        names = {}
        for g in games:
            names[g["home"]] = g["home_abbr"]; names[g["away"]] = g["away_abbr"]
        r, hca = m.ratings()
        print(f"{lg.upper()} home advantage {hca:+.2f} pts; params {params}")
        for t, v in sorted(r.items(), key=lambda x: -x[1]):
            print(f"  {names.get(t, t):<5} {v:+6.2f}")


if __name__ == "__main__":
    main()
