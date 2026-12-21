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
MAX_EV_LIVE = float(os.environ.get("PF_MAX_EV_LIVE", "0.15"))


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



# ------------------------------------------------------------------ live
def american(p):
    p = min(max(p, 0.01), 0.99)
    return f"-{round(100 * p / (1 - p))}" if p >= 0.5 else f"+{round(100 * (1 - p) / p)}"


def scoreboard(league, days=(0, -1)):
    """Today's (and yesterday's, ET) ESPN games with live status and first-half scores."""
    out = {}
    today = dt.datetime.now(ET).date()
    for d in days:
        day = (today + dt.timedelta(days=d)).strftime("%Y%m%d")
        try:
            sb = get(f"{ESPN}/{LEAGUES[league]['espn']}/scoreboard", {"dates": day})
        except Exception as e:
            print(f"  ESPN {league} {day} failed: {e}", file=sys.stderr)
            continue
        for ev in sb.get("events", []):
            comp = ev["competitions"][0]
            st = ev["status"]
            c = {x["homeAway"]: x for x in comp["competitors"]}
            ls = {k: [float(q.get("value", 0)) for q in (v.get("linescores") or [])] for k, v in c.items()}
            out[ev["id"]] = {
                "league": league, "espn_id": ev["id"], "start": ev["date"],
                "status": st["type"]["name"], "state": st["type"]["state"], "period": st.get("period", 0),
                "clock": float(st.get("clock") or 0), "quarters": min(len(ls["home"]), len(ls["away"])),
                "home": c["home"]["team"].get("name"), "away": c["away"]["team"].get("name"),
                "home_abbr": c["home"]["team"].get("abbreviation"), "away_abbr": c["away"]["team"].get("abbreviation"),
                "home_team": c["home"]["team"], "away_team": c["away"]["team"],
                "home_full": c["home"]["team"].get("displayName", ""), "away_full": c["away"]["team"].get("displayName", ""),
                "h1_home": sum(ls["home"][:2]) if len(ls["home"]) >= 2 else None,
                "h1_away": sum(ls["away"][:2]) if len(ls["away"]) >= 2 else None,
                "score_home": float(c["home"].get("score") or 0), "score_away": float(c["away"].get("score") or 0)}
    return out


def pregame_line(league, gid):
    """DraftKings pregame (not live) home spread and total from ESPN's core odds feed."""
    try:
        r = get(f"{CORE}/{LEAGUE[league]['core']}/events/{gid}/competitions/{gid}/odds")
    except Exception:
        return None
    items = r.get("items", [])
    pick = next((it for it in items if (it.get("provider") or {}).get("name") == "DraftKings"), None) \
        or next((it for it in items if "live" not in (it.get("provider") or {}).get("name", "").lower()), None)
    if not pick or pick.get("spread") is None or pick.get("overUnder") is None:
        return None
    return {"pre_m": -float(pick["spread"]), "pre_t": float(pick["overUnder"])}


def team_side(name, g):
    n = norm(name)
    if n in (norm(g["home"]), norm(g["home_full"])):
        return "home"
    if n in (norm(g["away"]), norm(g["away_full"])):
        return "away"
    return None


def evaluate_team(g, p, kref_full, kref_2h, poly_ev):
    """Price live team markets at halftime. Returns (picks, sheet)."""
    pre = pregame_line(g["league"], g["espn_id"])
    if not pre or g["h1_home"] is None:
        return [], None
    m1, t1 = g["h1_home"] - g["h1_away"], g["h1_home"] + g["h1_away"]
    mu_m, mu_t = predict_2h(p, pre["pre_m"], pre["pre_t"], m1, t1)
    sm, st = p["s_m"], p["s_t"]

    def q_margin(side, line, half):  # P(side's margin + line > 0)
        mean = (mu_m if half else m1 + mu_m) * (1 if side == "home" else -1)
        return phi((mean + line) / sm)

    def q_over(line, half):
        return phi(((mu_t if half else t1 + mu_t) - line) / st)

    names = {"home": g["home"], "away": g["away"]}
    picks = []
    kinds = {"moneyline": (False, "ml"), "spreads": (False, "spread"), "totals": (False, "total"),
             "second_half_moneyline": (True, "ml"), "second_half_spreads": (True, "spread"),
             "second_half_totals": (True, "total")}
    for m in (poly_ev or {}).get("markets", []):
        smt = m.get("sportsMarketType")
        if smt not in kinds or m.get("closed") or not m.get("acceptingOrders", True):
            continue
        half, kind = kinds[smt]
        kref = (kref_2h if half else kref_full) or {}
        outs, toks = jloads(m.get("outcomes")), jloads(m.get("clobTokenIds"))
        if len(outs) != 2 or len(toks) != 2:
            continue
        line = float(m["line"]) if m.get("line") is not None else None
        for idx in (0, 1):
            if kind == "ml":
                side = team_side(outs[idx], g)
                if not side:
                    continue
                q, k = q_margin(side, 0, half), (kref.get("ml") or {}).get(side)
                label, ln = names[side], None
            elif kind == "spread":
                s0 = team_side(outs[0], g)
                if not s0 or line is None:
                    continue
                side = s0 if idx == 0 else ("away" if s0 == "home" else "home")
                ln = line if idx == 0 else -line
                q = q_margin(side, ln, half)
                fav = s0 if line < 0 else ("away" if s0 == "home" else "home")
                kf = (kref.get("spread") or {}).get((fav, abs(line)))
                k = None if kf is None else (kf if side == fav else 1 - kf)
                label = names[side]
            else:
                o = outs[idx].lower()
                if o not in ("over", "under") or line is None:
                    continue
                qo = q_over(line, half)
                ko = (kref.get("total") or {}).get(line)
                q = qo if o == "over" else 1 - qo
                k = None if ko is None else (ko if o == "over" else 1 - ko)
                label, ln = o.capitalize(), line
            ba = book_ask(toks[idx], 50)
            if not ba or ba["best"] >= 0.97 or ba["best"] <= 0.03:
                continue
            fair = blend(k, q, MODEL_WEIGHT_LIVE) if k is not None else q
            price = ba["avg_fill"]
            cost = price + fee_per_share(price)
            ev = fair / cost - 1
            if ev < MIN_EV_LIVE:
                continue
            k_ev = (k / cost - 1) if k is not None else None
            tier = "A" if ev >= 0.05 and k_ev is not None and k_ev > 0 else "B"
            if ev > MAX_EV_LIVE:  # live edges this big are almost always stale prices or bad data
                tier = "C"
            if k is None or k_ev is None or k_ev <= 0:
                # Model-only edges went 0-6 on the first night and the totals model has no backtested
                # skill: alert only when the Kalshi market also says the price is too low.
                tier = "C"
            # Dec 21 review of settled halftime picks: EV above 10% went 2-13 (stale prices),
            # prices under 0.15 went 0-15, and NFL live picks went 1-9. Those stay logged as C.
            if ev >= 0.10 or price < 0.15 or price > 0.85 or g["league"] == "nfl":
                tier = "C"
            kelly = max(0.0, (fair - cost) / (1 - cost))
            stake = round(min(kelly * CONFIG["KELLY_FRACTION"], CONFIG["MAX_STAKE_PCT"]) * CONFIG["BANKROLL"], 2)
            picks.append({"league": g["league"], "game": f"{g['away']} @ {g['home']}", "start": g["start"],
                          "market": ("2H " if half else "Live ") + {"ml": "Moneyline", "spread": "Spread", "total": "Total"}[kind],
                          "side": label, "line": ln, "price": round(price, 4), "cost": round(cost, 4),
                          "fair": round(fair, 4), "model": round(q, 4), "kalshi": round(k, 4) if k is not None else None,
                          "ev": round(ev, 4), "stake": stake, "tier": tier, "depth": round(ba["depth_usd"]),
                          "signals": ["halftime", "model+kalshi" if k is not None else "model-only"],
                          "condition_id": m.get("conditionId"), "outcome_index": idx, "token_id": toks[idx],
                          "venue": "Polymarket"})
    # Fair odds sheet, to compare against Hard Rock's halftime lines
    fav = "home" if mu_m >= 0 else "away"
    fav_m = abs(mu_m)
    sheet = {"score": f"{g['away_abbr']} {g['h1_away']:.0f} - {g['home_abbr']} {g['h1_home']:.0f}",
             "pregame": f"{g['home_abbr']} {-pre['pre_m']:+g}, total {pre['pre_t']:g}",
             "proj_2h": f"{g[fav + '_abbr']} by {fav_m:.1f}, {mu_t:.1f} pts",
             "proj_final": f"{g['home_abbr']} {g['h1_home'] + (mu_t + mu_m) / 2:.0f} - {g['away_abbr']} {g['h1_away'] + (mu_t - mu_m) / 2:.0f}",
             "2H_ml": {g["home_abbr"]: american(q_margin("home", 0, True)), g["away_abbr"]: american(q_margin("away", 0, True))},
             "full_ml": {g["home_abbr"]: american(q_margin("home", 0, False)), g["away_abbr"]: american(q_margin("away", 0, False))},
             "2H_spread": {f"{g[fav + '_abbr']} {-L:+g}": american(q_margin(fav, -L, True))
                           for L in (math.floor(fav_m) - 0.5, math.floor(fav_m) + 0.5, math.floor(fav_m) + 1.5) if L > 0},
             "2H_total": {f"o{T:g}": american(q_over(T, True))
                          for T in (math.floor(mu_t) - 2.5, math.floor(mu_t) + 0.5, math.floor(mu_t) + 3.5)},
             "kalshi_2h": bool(kref_2h), "polymarket": bool(poly_ev)}
    best = {}
    for x in sorted(picks, key=lambda x: (x["tier"] == "C", -x["ev"])):  # one line per market and side
        best.setdefault((x["market"], x["side"]), x)
    return sorted(best.values(), key=lambda x: (x["tier"], -x["ev"])), sheet


def log_live(picks, now):
    """Polymarket halftime picks go into the main pick log (auto-settled there; no CLV for live bets)."""
    path = os.path.join(DATA, "picks_log.csv")
    rows = load_log(path)
    seen = {(r["condition_id"], str(r["outcome_index"])) for r in rows}
    for p in picks:
        key = (p["condition_id"], str(p["outcome_index"]))
        if not p.get("condition_id") or key in seen:
            continue
        rows.append({"logged_at": now, "league": p["league"], "game": p["game"], "start": p["start"],
                     "market": p["market"], "side": p["side"], "line": p["line"] if p["line"] is not None else "",
                     "tier": p["tier"], "price": p["price"], "cost": p["cost"], "fair": p["fair"], "ev": p["ev"],
                     "stake": p["stake"], "signals": "|".join(p["signals"]), "condition_id": p["condition_id"],
                     "outcome_index": p["outcome_index"], "token_id": p["token_id"], "status": "open"})
        seen.add(key)
    save_log(path, rows)


SHORT = {"points": "pts", "rebounds": "reb", "assists": "ast", "threes": "3s"}


def alert_text(r):
    """Short phone-notification text for one halftime game."""
    sh = r.get("sheet") or {}
    parts = [f"HT {sh.get('score', r['game'])}", f"2H proj {sh.get('proj_2h', '?')}"]
    for p in [x for x in r["picks"] if x["tier"] in ("A", "B")][:2]:
        parts.append(f"{p['tier']}: {p['market']} {p['side']}{'' if p['line'] is None else ' %+g' % p['line'] if p['market'].endswith('Spread') else '' if p['line'] is None else ' %g' % p['line']} @{p['price']:.2f} EV {p['ev']:+.0%}")
    pr = r.get("props") or {}
    def kalshi_agrees(pk):  # Kalshi's own mid must also beat the price
        m = pk.get("kalshi_mid")
        if m is None:
            return False
        return (m if pk["bet"].startswith("Yes") else 1 - m) > pk["price"]
    for pk in [x for x in (pr.get("picks") or []) if kalshi_agrees(x)][:1]:
        parts.append(f"Kalshi {pk['player']} {pk['bet']} @{pk['price']:.2f} EV {pk['ev']:+.0%}")
    for l in (pr.get("safe_legs") or [])[:2]:
        parts.append(f"{[w for w in l['player'].split() if w.rstrip('.') not in ('Jr', 'Sr', 'II', 'III', 'IV')][-1]} o{l['line']:g} {SHORT.get(l['stat'], l['stat'])} {l['p_over']:.0%}")
    if pr.get("combo") and pr["combo"].get("p_all"):
        parts.append(f"3-leg {pr['combo']['p_all']:.0%}")
    return " · ".join(parts)[:240]


def evaluate_halftime(games):
    """Full halftime evaluation for a list of scoreboard games (all at halftime)."""
    params = json.load(open(PARAMS))
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    results = []
    by_lg = {}
    for g in games:
        by_lg.setdefault(g["league"], []).append(g)
    for lg, gs in by_lg.items():
        from refs import kalshi_refs
        kf = kalshi_refs(lg, gs)
        k2 = kalshi_refs(lg, gs, series=KALSHI_2H[lg][:3])
        try:
            from scanner import poly_events, match_event
            evs = poly_events(lg)
        except Exception:
            evs = []
        kprops = None
        for g in gs:
            ev = match_event(g, evs) if evs else None
            picks, sheet = evaluate_team(g, params[lg], kf.get(g["espn_id"]), k2.get(g["espn_id"]), ev)
            r = {"league": lg.upper(), "game": f"{g['away']} @ {g['home']}", "espn_id": g["espn_id"],
                 "at": now, "picks": picks, "sheet": sheet, "props": None}
            if lg == "nba":
                try:
                    import props
                    if kprops is None:
                        kprops = props.kalshi_props()
                    pr = props.live([g["espn_id"]], kprops=kprops)[0]
                    pr.pop("all_legs", None)
                    r["props"] = pr
                except Exception as e:
                    r["props_error"] = str(e)
            r["alert"] = alert_text(r)
            results.append(r)
            log_live(picks, now)
    # dashboard history
    hist = json.load(open(HT_DASH)).get("rows", []) if os.path.exists(HT_DASH) else []
    for r in results:
        sh = r["sheet"] or {}
        pr = r.get("props") or {}
        hist.insert(0, {"at": r["at"], "league": r["league"], "game": r["game"], "score": sh.get("score"),
                        "proj_2h": sh.get("proj_2h"), "proj_final": sh.get("proj_final"),
                        "best_bet": (f"{r['picks'][0]['market']} {r['picks'][0]['side']} @ {r['picks'][0]['price']:.2f} "
                                     f"(EV {r['picks'][0]['ev']:+.1%}, tier {r['picks'][0]['tier']})") if r["picks"] else "none",
                        "prop_legs": "; ".join(f"{l['player']} o{l['line']:g} {l['stat']} {l['p_over']:.0%} ({l['fair_over']})"
                                               for l in (pr.get("safe_legs") or [])[:4]),
                        "combo": pr.get("combo", {}).get("p_all") if pr else None, "alert": r["alert"]})
    json.dump({"rows": hist[:200], "meta": [{"label": "Updated", "value": now}]}, open(HT_DASH, "w"))
    return results


def watch(minutes=25, only=None, poll=40):
    """Poll ESPN until a target game reaches halftime; evaluate, print JSON, exit."""
    done = set(json.load(open(DONE))) if os.path.exists(DONE) else set()
    deadline = time.time() + minutes * 60
    leagues = {"nba", "nfl"}
    while True:
        games = {}
        for lg in leagues:
            games.update(scoreboard(lg))
        targets = {gid: g for gid, g in games.items() if (not only or gid in only) and gid not in done}
        # Halftime only when the 2nd quarter is really over: ESPN can briefly report a
        # halftime/end-of-period status at the Q1 break or early in Q2.
        ht = [g for g in targets.values() if g["state"] == "in" and (
              (g["status"] == "STATUS_HALFTIME" and g["period"] in (2, 3))
              or (g["status"] == "STATUS_END_PERIOD" and g["period"] == 2 and g["clock"] == 0))]
        for g in targets.values():
            print(f"  {time.strftime('%H:%M:%S')} {g['espn_id']} {g['status']} p{g['period']} "
                  f"clock {g['clock']} q{g['quarters']}", file=sys.stderr)
        pending = [gid for gid, g in targets.items()
                   if g["state"] == "pre" or (g["state"] == "in" and g["period"] <= 2 and g not in ht)]
        if ht:
            res = evaluate_halftime(ht)
            done.update(g["espn_id"] for g in ht)
            json.dump(sorted(done), open(DONE, "w"))
            pending = [x for x in pending if x not in done]
            print(json.dumps({"halftime": res, "still_waiting": pending}, indent=1, default=str))
            return res
        if not pending or time.time() > deadline:
            print(json.dumps({"halftime": [], "still_waiting": pending,
                              "reason": "timeout" if pending else "no target games left before halftime"}))
            return []
        time.sleep(poll)


def plan(record=True):
    """Expected halftime windows for today's games not yet checked; groups games within 20 minutes."""
    sched_path = os.path.join(DATA, "halftime_scheduled.json")
    sched = json.load(open(sched_path)) if os.path.exists(sched_path) else {}
    done = set(json.load(open(DONE))) if os.path.exists(DONE) else set()
    now = dt.datetime.now(dt.timezone.utc)
    items = []
    for lg in ("nba", "nfl"):
        for gid, g in scoreboard(lg, days=(0,)).items():
            if gid in done or gid in sched or g["state"] == "post" or (g["state"] == "in" and g["period"] > 2):
                continue
            ht = parse_time(g["start"]) + dt.timedelta(minutes=HALFTIME_AFTER[lg])
            if ht < now - dt.timedelta(minutes=10):
                ht = now + dt.timedelta(minutes=2)
            items.append((ht, gid, f"{g['away_abbr']}@{g['home_abbr']}"))
    items.sort()
    clusters = []
    for ht, gid, name in items:
        if clusters and (ht - clusters[-1]["first"]).total_seconds() <= 20 * 60:
            c = clusters[-1]
            c["games"].append(gid); c["names"].append(name); c["last"] = ht
        else:
            clusters.append({"first": ht, "last": ht, "games": [gid], "names": [name]})
    out = []
    for c in clusters:
        wake = max(c["first"] - dt.timedelta(minutes=10), now + dt.timedelta(minutes=1))
        minutes = int((c["last"] - wake).total_seconds() / 60) + 30
        out.append({"wake_at_utc": wake.strftime("%Y-%m-%dT%H:%M:00Z"),
                    "wake_at_et": wake.astimezone(ET).strftime("%-I:%M %p ET"),
                    "minutes": minutes, "games": c["games"], "names": c["names"],
                    "command": f"python3 halftime.py watch --minutes {minutes} --games {','.join(c['games'])}"})
        if record:
            for gid in c["games"]:
                sched[gid] = out[-1]["wake_at_utc"]
    if record:
        json.dump(sched, open(sched_path, "w"), indent=1)
    print(json.dumps(out, indent=1))
    return out

if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    args = sys.argv[2:]
    if cmd == "fit":
        fit()
    elif cmd == "plan":
        plan(record="--dry" not in args)
    elif cmd == "watch":
        mins = float(args[args.index("--minutes") + 1]) if "--minutes" in args else 25
        only = set(args[args.index("--games") + 1].split(",")) if "--games" in args else None
        watch(mins, only)
    elif cmd == "eval":  # force-evaluate given game ids now (testing / manual)
        gs = {}
        for lg in ("nba", "nfl"):
            gs.update(scoreboard(lg))
        res = evaluate_halftime([gs[x] for x in args if x in gs])
        print(json.dumps(res, indent=1, default=str))
    else:
        print(__doc__)
