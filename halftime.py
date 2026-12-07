#!/usr/bin/env python3
"""
Halftime model and live halftime scanner (NBA + NFL).

Model (fit by least squares on two seasons of real games):
    2H home margin = a * pregame_expected_margin + b * 1H_margin + c       (+ noise sd s_m)
    2H total       = d * pregame_total + e * (1H_total - pregame_total/2) + f (+ noise sd s_t)
pregame_expected_margin = -(DraftKings closing home spread).
From these, any market can be priced at halftime:
    2H winner / 2H spread / 2H total, and full-game moneyline / spread / total
    (full game = 1H score already in + predicted 2H).

Commands
    python3 halftime.py fit        # fit on last season, test on this season, save params
    python3 halftime.py plan       # print today's expected halftime windows (US Eastern)
    python3 halftime.py watch [--minutes 25] [--games id,id]
                                   # poll ESPN; when a game hits halftime, price live markets,
                                   # log picks, print JSON and exit
"""
import datetime as dt
import json
import math
import os
import sys
import time

import numpy as np

from model import CORE, LEAGUE, blend, fetch_closing_odds, fetch_results, game_day, logit, expit, phi
from scanner import (CLOB, CONFIG, DATA, ESPN, GAMMA, LEAGUES, american_to_prob, book_ask, devig, fee_per_share,
                     get, jloads, load_log, norm, parse_time, save_log)

PARAMS = os.path.join(DATA, "halftime_params.json")
DONE = os.path.join(DATA, "halftime_done.json")
HT_DASH = os.path.join(DATA, "dash", "halftime.json")
ET = dt.timezone(dt.timedelta(hours=-5))
# minutes from scheduled start until halftime usually begins
HALFTIME_AFTER = {"nba": 68, "nfl": 92}
KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
KALSHI_2H = {"nba": ("KXNBA2HWINNER", "KXNBA2HSPREAD", "KXNBA2HTOTAL", "KXNBAGAME", "KXNBASPREAD", "KXNBATOTAL"),
             "nfl": ("KXNFL2HWINNER", "KXNFL2HSPREAD", "KXNFL2HTOTAL", "KXNFLGAME", "KXNFLSPREAD", "KXNFLTOTAL")}
MIN_EV_LIVE = float(os.environ.get("PF_MIN_EV_LIVE", "0.03"))
MODEL_WEIGHT_LIVE = float(os.environ.get("PF_HT_MODEL_WEIGHT", "0.5"))


def logloss(p, y):
    p = min(max(p, 1e-4), 1 - 1e-4)
    return -(y * math.log(p) + (1 - y) * math.log(1 - p))


# ------------------------------------------------------------------ fitting
def dataset(league):
    games = fetch_results(league)
    odds = fetch_closing_odds(league, games)
    rows = []
    for g in games:
        o = odds.get(g["id"]) or {}
        if g.get("hh1") is None or o.get("spread_home") is None or o.get("total") is None:
            continue
        m1 = g["hh1"] - g["ah1"]
        t1 = g["hh1"] + g["ah1"]
        rows.append({"id": g["id"], "day": game_day(g), "pre_m": -float(o["spread_home"]), "pre_t": float(o["total"]),
                     "m1": m1, "t1": t1, "m2": (g["hs"] - g["hh1"]) - (g["as"] - g["ah1"]),
                     "t2": (g["hs"] + g["as"]) - t1, "final_m": g["hs"] - g["as"], "final_t": g["hs"] + g["as"],
                     "ml_home": o.get("ml_home"), "ml_away": o.get("ml_away")})
    return rows


def fit_rows(rows):
    Xm = np.array([[r["pre_m"], r["m1"], 1.0] for r in rows])
    ym = np.array([r["m2"] for r in rows])
    bm, *_ = np.linalg.lstsq(Xm, ym, rcond=None)
    sm = float(np.std(ym - Xm @ bm))
    Xt = np.array([[r["pre_t"], r["t1"] - r["pre_t"] / 2, 1.0] for r in rows])
    yt = np.array([r["t2"] for r in rows])
    bt, *_ = np.linalg.lstsq(Xt, yt, rcond=None)
    st = float(np.std(yt - Xt @ bt))
    return {"a": float(bm[0]), "b": float(bm[1]), "c": float(bm[2]), "s_m": sm,
            "d": float(bt[0]), "e": float(bt[1]), "f": float(bt[2]), "s_t": st}


def predict_2h(p, pre_m, pre_t, m1, t1):
    return (p["a"] * pre_m + p["b"] * m1 + p["c"], p["d"] * pre_t + p["e"] * (t1 - pre_t / 2) + p["f"])


def naive_params(p):
    """Rule of thumb many bettors use: 2H = half the pregame line, no first-half adjustment."""
    return {**p, "a": 0.5, "b": 0.0, "c": 0.0, "d": 0.5, "e": 0.0, "f": 0.0}


def evaluate(p, rows):
    out = {}
    tests = {
        "2H winner": lambda r, mu_m, mu_t: (phi(mu_m / p["s_m"]), r["m2"] > 0, r["m2"] != 0),
        "2H total vs half the pregame total": lambda r, mu_m, mu_t: (
            phi((mu_t - r["pre_t"] / 2) / p["s_t"]), r["t2"] > r["pre_t"] / 2, r["t2"] != r["pre_t"] / 2),
        "Full-game winner from halftime": lambda r, mu_m, mu_t: (
            phi((r["m1"] + mu_m) / p["s_m"]), r["final_m"] > 0, r["final_m"] != 0),
        "Full-game total vs pregame total": lambda r, mu_m, mu_t: (
            phi((r["t1"] + mu_t - r["pre_t"]) / p["s_t"]), r["final_t"] > r["pre_t"], r["final_t"] != r["pre_t"]),
    }
    for name, fn in tests.items():
        ps, ys = [], []
        for r in rows:
            mu_m, mu_t = predict_2h(p, r["pre_m"], r["pre_t"], r["m1"], r["t1"])
            q, y, valid = fn(r, mu_m, mu_t)
            if valid:
                ps.append(q); ys.append(1 if y else 0)
        bins = []
        for lo in (0, .2, .4, .6, .8):
            sel = [(a, b) for a, b in zip(ps, ys) if lo <= a < lo + .2 or (lo == .8 and a >= 1)]
            if sel:
                bins.append({"bin": f"{int(lo*100)}-{int(lo*100)+20}%", "n": len(sel),
                             "predicted": round(float(np.mean([a for a, _ in sel])), 3),
                             "actual": round(float(np.mean([b for _, b in sel])), 3)})
        out[name] = {"n": len(ps), "logloss": round(float(np.mean([logloss(a, b) for a, b in zip(ps, ys)])), 4),
                     "brier": round(float(np.mean([(a - b) ** 2 for a, b in zip(ps, ys)])), 4), "calibration": bins}
    return out


def fit():
    params, report = {}, []
    for lg in LEAGUE:
        rows = dataset(lg)
        cur_start = dt.date.fromisoformat(LEAGUE[lg]["cur_start"]) if lg == "nba" else dt.date(LEAGUE[lg]["cur_year"], 8, 1)
        train = [r for r in rows if r["day"] < cur_start]
        test = [r for r in rows if r["day"] >= cur_start]
        p_train = fit_rows(train)
        ev_model = evaluate(p_train, test)
        ev_naive = evaluate({**naive_params(p_train), "s_m": p_train["s_m"], "s_t": p_train["s_t"]}, test)
        print(f"[{lg.upper()}] trained on {len(train)} games (last season), tested on {len(test)} (this season)")
        print(f"  2H margin = {p_train['a']:.3f}*pregame_margin + {p_train['b']:+.3f}*1H_margin {p_train['c']:+.2f}   sd {p_train['s_m']:.2f}")
        print(f"  2H total  = {p_train['d']:.3f}*pregame_total + {p_train['e']:+.3f}*(1H_total - pregame/2) {p_train['f']:+.2f}   sd {p_train['s_t']:.2f}")
        for k in ev_model:
            print(f"  {k:<36} n={ev_model[k]['n']:<4} logloss model={ev_model[k]['logloss']:.4f}  naive={ev_naive[k]['logloss']:.4f}")
        params[lg] = fit_rows(rows)  # final params use both seasons
        params[lg]["n"] = len(rows)
        for k in ev_model:
            report.append({"league": lg.upper(), "test": k, "games": ev_model[k]["n"],
                           "logloss_model": ev_model[k]["logloss"], "logloss_naive": ev_naive[k]["logloss"],
                           "brier_model": ev_model[k]["brier"], "calibration": ev_model[k]["calibration"]})
    params["updated"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    json.dump(params, open(PARAMS, "w"), indent=1)
    json.dump({"rows": report, "meta": [{"label": "Generated", "value": params["updated"]},
                                        {"label": "Method", "value": "Fit on 2025-26 season, tested on 2026-27 games so far"}]},
              open(os.path.join(DATA, "dash", "halftime_backtest.json"), "w"))
    print(f"Saved {PARAMS}")


if __name__ == "__main__" and len(sys.argv) > 1 and sys.argv[1] == "fit":
    fit()
