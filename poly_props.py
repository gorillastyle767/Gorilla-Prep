"""Halftime props vs Polymarket's live lines: my chance, the price, the edge, and parlays built only from value legs.

usage: python3 poly_props.py <espn_game_id> [--min-edge 5] [--json]
Price used = what you pay now (best ask for Yes, 1 - best bid for No), not the mid.
"""
import itertools, json, math, re, sys, unicodedata
import props as P
from scanner import poly_events, get, ESPN

STAT = {"Points": "pts", "Rebounds": "reb", "Assists": "ast", "3-Pointers Made": "fg3"}
LBL = {"pts": "points", "reb": "rebounds", "ast": "assists", "fg3": "threes"}
BANDS = [("safe_2leg", 2, .75, .86), ("main_3leg", 3, .58, .72), ("payout_3leg", 3, .40, .56),
         ("safe_4leg", 4, .48, .62), ("payout_4leg", 4, .33, .42)]


def nm(s):
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"\b(jr|sr|ii|iii|iv)\b\.?", "", s)
    return re.sub(r"[^a-z]", "", s)


def f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def status(gid):
    s = get(f"{ESPN}/basketball/nba/summary", {"event": gid})
    return s["header"]["competitions"][0]["status"]


def find_event(gid):
    s = get(f"{ESPN}/basketball/nba/summary", {"event": gid})
    comp = s["header"]["competitions"][0]
    names = [c["team"].get("shortDisplayName") or c["team"].get("name") for c in comp["competitors"]]
    for e in poly_events("nba"):
        if all(n in e["title"] for n in names) and "Exact Margin" not in e["title"]:
            return e
    return None


MODEL_W = 0.5  # weight on my model vs the Polymarket mid (see Dec 28 review)


def legs(gid, min_edge=0.05):
    params = json.load(open(P.PARAMS))
    hist = P.player_history(json.load(open(P.CACHE)))
    st = P.game_state(gid)
    blow = abs((st["h1_home"] or 0) - (st["h1_away"] or 0))
    ev = find_event(gid)
    if not ev:
        return st, blow, []
    byname = {nm(d["name"]): (aid, d) for aid, d in st["players"].items()}
    out = []
    for m in ev["markets"]:
        mm = re.match(r"(.+?): (Points|Rebounds|Assists|3-Pointers Made) O/U ([\d.]+)$", m.get("question", ""))
        if not mm or m.get("closed") or not m.get("active", True):
            continue
        hit = byname.get(nm(mm.group(1)))
        if not hit:
            continue
        aid, d = hit
        k, line = STAT[mm.group(2)], float(mm.group(3))
        pr = P.prior(hist.get(aid, []), st["date"][:10] or "2099-01-01")
        if not pr or d.get("min", 0) <= 0:
            continue
        role = "Starter" if d.get("starter") else ("Bench-OK" if pr["min"] >= 22 else "Bench")
        if role == "Bench" or d[k] > line:  # skip low-minute bench players and lines already decided
            continue
        e = {"blow": blow, "pf1": d["pf"], **{f"p_{s}": pr[s] for s in P.STATS}, **{f"x_{s}": d[s] for s in P.STATS}}
        q_raw = P.prob_over(params[k], e, k, line)
        bid, ask = f(m.get("bestBid")), f(m.get("bestAsk"))
        # Dec 28 review: on 153 settled value legs the model said 70%, legs hit 61%, price 63%.
        # The market was better calibrated, so shrink the model halfway toward the market mid.
        mid = (bid + ask) / 2 if bid is not None and ask is not None else None
        q = q_raw if mid is None else MODEL_W * q_raw + (1 - MODEL_W) * mid
        N = int(line + 0.5)
        base = {"player": d["name"], "team": d["team"], "role": role, "min_avg": round(pr["min"]), "stat": k,
                "now": int(d[k]), "season_avg": round(pr[k], 1), "spread": None if bid is None or ask is None else round(ask - bid, 2)}
        if ask is not None and ask < 0.97:
            out.append({**base, "bet": f"{N}+ {LBL[k]}", "side": "yes", "line": N, "needs": N - int(d[k]),
                        "price": round(ask, 3), "chance": round(q, 3), "edge": round(q - ask, 3)})
        if bid is not None and bid > 0.03:
            out.append({**base, "bet": f"NO {N}+ {LBL[k]}", "side": "no", "line": N, "needs": f"can afford {N - 1 - int(d[k])} more (dies at {N})",
                        "price": round(1 - bid, 3), "chance": round(1 - q, 3), "edge": round((1 - q) - (1 - bid), 3)})
    value = [x for x in out if x["edge"] >= min_edge and 0.45 <= x["price"] <= 0.85 and (x["spread"] or 0) <= 0.25]
    value.sort(key=lambda x: -x["edge"])
    return st, blow, value


def parlays(value):
    pool = value[:22]
    res = {}
    for kind, n, lo, hi in BANDS:
        best = None
        for combo in itertools.combinations(pool, n):
            if len({c["player"] for c in combo}) < n:
                continue
            ch = math.prod(c["chance"] for c in combo)
            if not lo <= ch <= hi:
                continue
            pr = math.prod(c["price"] for c in combo)
            score = ch / pr  # expected return per $1 at the leg prices
            if best is None or score > best[0]:
                best = (score, combo, ch, pr)
        if best:
            _, combo, ch, pr = best
            res[kind] = {"legs": list(combo), "chance": round(ch, 3), "market": round(pr, 3),
                         "est_payout": round(1 / pr, 2), "min_payout": round(1 / ch, 2)}
    return res


if __name__ == "__main__":
    gid = sys.argv[1]
    me = float(sys.argv[sys.argv.index("--min-edge") + 1]) / 100 if "--min-edge" in sys.argv else 0.05
    stt = status(gid)
    if stt["type"].get("name") != "STATUS_HALFTIME" and "--force" not in sys.argv:
        # the model treats current stats as the 1st half and projects only a 2nd half: wrong at any other time
        print(f"Not halftime ({stt['type'].get('detail')}). The chances assume a full 2nd half left; "
              "run at halftime (or add --force to see them anyway, they will be wrong).")
        sys.exit(2)
    st, blow, value = legs(gid, me)
    pl = parlays(value)
    if "--log" in sys.argv:
        import learn
        learn.log(gid, f"{st['away']} @ {st['home']}", value)
    if "--json" in sys.argv:
        print(json.dumps({"game": f"{st['away']} @ {st['home']}", "score": [st["h1_away"], st["h1_home"]],
                          "lead": blow, "legs": value, "parlays": pl}, indent=1))
        sys.exit()
    print(f"{st['away']} {st['h1_away']} - {st['home']} {st['h1_home']}  lead {blow}{'  BLOWOUT RISK' if blow >= 15 else ''}")
    print(f"\nVALUE LEGS (my chance >= price + {me*100:.0f}; price = cost now)")
    print("player | role (avg min) | bet | now | needs | season avg | price | mine | edge | buy/sell gap")
    for x in value:
        print(f"{x['player']} ({x['team']}) | {x['role']} ({x['min_avg']}m) | {x['bet']} | {x['now']} | {x['needs']} | "
              f"{x['season_avg']} | {x['price']:.0%} | {x['chance']:.0%} | +{x['edge']*100:.0f} | {x['spread']}")
    print("\nPARLAYS (value legs only; est payout = 1 / product of leg prices, the app's combo price can differ)")
    for kind, p in pl.items():
        print(f"\n{kind}: chance {p['chance']:.0%} -> take only if payout >= {p['min_payout']}x  (est payout ~{p['est_payout']}x)")
        for x in p["legs"]:
            print(f"   {x['player']} | {x['role']} ({x['min_avg']}m) | {x['bet']} | now {x['now']} | avg {x['season_avg']} | price {x['price']:.0%} | mine {x['chance']:.0%}")
    if not value:
        print("No value legs: no bet.")
