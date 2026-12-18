#!/usr/bin/env python3
"""
Live tennis trading helper: "buy, then sell when I'm +15%".

For a live match it:
  1. Builds a point-by-point model (best of 3, ad scoring, 7-point tiebreak at 6-6).
  2. Finds the player strength that matches the live market price (market-implied, not an edge).
  3. Gives the sell price you need for +TARGET% after Polymarket's fee and the bid/ask spread,
     and simulates the rest of the match to estimate how often that price is reached
     before the match ends, and what you lose when it isn't.

Usage:
  python3 tennis_trade.py --name "Branchetti" --price 0.43 --sets 1-0 --games 2-5 --points 30-30 --serving me
      --sets/--games/--points are YOUR player first.  --serving me|opp
  options: --target 0.15  --spread 0.02  --tour atp|wta  --sims 20000
"""
import argparse
import functools
import random
import sys

sys.setrecursionlimit(20000)

FEE_RATE = 0.05          # Polymarket sports taker fee per share = FEE_RATE * p * (1 - p)
PTS = {"0": 0, "15": 1, "30": 2, "40": 3, "AD": 4, "A": 4}


def fee(p):
    return FEE_RATE * p * (1 - p)


# ---------------------------------------------------------------- exact model
def make_model(pa, pb):
    """pa: chance A wins a point on A's serve; pb: chance B wins a point on B's serve.
    Returns win(sa, sb, ga, gb, xa, xb, a_serves, tb) = P(A wins match)."""

    @functools.lru_cache(maxsize=None)
    def win(sa, sb, ga, gb, xa, xb, a_serves, tb, tb_first_a):
        if sa == 2:
            return 1.0
        if sb == 2:
            return 0.0
        if tb:
            if (xa >= 7 or xb >= 7) and abs(xa - xb) >= 2:
                return set_done(sa, sb, xa > xb, tb_first_a)
            if xa >= 6 and xb >= 6:   # 6-6 or later: closed form over pairs of points
                q, r = pa * (1 - pb), (1 - pa) * pb
                dw = q / (q + r)
                A = set_done(sa, sb, True, tb_first_a)
                B = set_done(sa, sb, False, tb_first_a)
                D = dw * A + (1 - dw) * B
                half = (pa + 1 - pb) / 2
                return D if xa == xb else (half * A + (1 - half) * D if xa > xb else half * D + (1 - half) * B)
            n = xa + xb
            # tiebreak serve: first point by tb_first_a's player, then alternate every 2
            first_a = tb_first_a
            srv_a = first_a if n == 0 else (first_a if ((n - 1) // 2) % 2 == 1 else not first_a)
            p = pa if srv_a else 1 - pb
            return p * win(sa, sb, ga, gb, xa + 1, xb, a_serves, True, tb_first_a) + \
                (1 - p) * win(sa, sb, ga, gb, xa, xb + 1, a_serves, True, tb_first_a)
        # regular game
        if xa >= 4 and xa - xb >= 2:
            return game_done(sa, sb, ga, gb, True, a_serves)
        if xb >= 4 and xb - xa >= 2:
            return game_done(sa, sb, ga, gb, False, a_serves)
        p = pa if a_serves else 1 - pb
        if xa >= 3 and xb >= 3:   # deuce or advantage: closed form
            dw = p * p / (p * p + (1 - p) * (1 - p))
            A = game_done(sa, sb, ga, gb, True, a_serves)
            B = game_done(sa, sb, ga, gb, False, a_serves)
            D = dw * A + (1 - dw) * B
            return D if xa == xb else (p * A + (1 - p) * D if xa > xb else p * D + (1 - p) * B)
        return p * win(sa, sb, ga, gb, xa + 1, xb, a_serves, False, tb_first_a) + \
            (1 - p) * win(sa, sb, ga, gb, xa, xb + 1, a_serves, False, tb_first_a)

    def game_done(sa, sb, ga, gb, a_won, a_served):
        ga, gb = ga + a_won, gb + (not a_won)
        nxt = not a_served
        if (ga >= 6 or gb >= 6) and abs(ga - gb) >= 2:
            return win(sa + (ga > gb), sb + (gb > ga), 0, 0, 0, 0, nxt, False, nxt)
        if ga == 6 and gb == 6:
            return win(sa, sb, 6, 6, 0, 0, nxt, True, nxt)
        return win(sa, sb, ga, gb, 0, 0, nxt, False, nxt)

    def set_done(sa, sb, a_won, tb_first_a):
        # after a tiebreak, the player who received first in the tiebreak serves next set
        nxt = not tb_first_a
        return win(sa + a_won, sb + (not a_won), 0, 0, 0, 0, nxt, False, nxt)

    return win


def step(state, a_won_point):
    """Advance one point. state = (sa, sb, ga, gb, xa, xb, a_serves, tb, tb_first_a)."""
    sa, sb, ga, gb, xa, xb, a_serves, tb, tf = state
    xa, xb = xa + a_won_point, xb + (not a_won_point)
    if tb:
        if (xa >= 7 or xb >= 7) and abs(xa - xb) >= 2:
            nxt = not tf
            return (sa + (xa > xb), sb + (xb > xa), 0, 0, 0, 0, nxt, False, nxt)
        return (sa, sb, ga, gb, xa, xb, a_serves, True, tf)
    if (xa >= 4 or xb >= 4) and abs(xa - xb) >= 2:
        a_won = xa > xb
        ga, gb = ga + a_won, gb + (not a_won)
        nxt = not a_serves
        if (ga >= 6 or gb >= 6) and abs(ga - gb) >= 2:
            return (sa + (ga > gb), sb + (gb > ga), 0, 0, 0, 0, nxt, False, nxt)
        if ga == 6 and gb == 6:
            return (sa, sb, 6, 6, 0, 0, nxt, True, nxt)
        return (sa, sb, ga, gb, 0, 0, nxt, False, nxt)
    return (sa, sb, ga, gb, xa, xb, a_serves, False, tf)


def tb_server_a(state):
    sa, sb, ga, gb, xa, xb, a_serves, tb, tf = state
    if not tb:
        return a_serves
    n = xa + xb
    return tf if n == 0 else (tf if ((n - 1) // 2) % 2 == 1 else not tf)


def calibrate(state, price, base):
    """Strength d so the model matches the market: A serves base+d, B serves base-d."""
    lo, hi = -0.25, 0.25
    for _ in range(40):
        d = (lo + hi) / 2
        if make_model(base + d, base - d)(*state) < price:
            lo = d
        else:
            hi = d
    return (lo + hi) / 2


def simulate(state, pa, pb, target_bid, sims, rng):
    win = make_model(pa, pb)
    hit = 0
    max_px = []
    for _ in range(sims):
        s, best = state, 0.0
        while True:
            q = win(*s)
            best = max(best, q)
            if q >= target_bid or s[0] == 2 or s[1] == 2:
                break
            p = pa if tb_server_a(s) else 1 - pb
            s = step(s, rng.random() < p)
        hit += q >= target_bid
        max_px.append(best)
    return hit / sims


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--name", default="my player")
    ap.add_argument("--price", type=float, required=True, help="price you buy at (0-1), e.g. 0.43")
    ap.add_argument("--sets", default="0-0")
    ap.add_argument("--games", default="0-0")
    ap.add_argument("--points", default="0-0")
    ap.add_argument("--serving", choices=["me", "opp"], required=True)
    ap.add_argument("--target", type=float, default=0.15)
    ap.add_argument("--spread", type=float, default=0.02, help="bid/ask gap you lose when selling")
    ap.add_argument("--tour", choices=["atp", "wta"], default="atp")
    ap.add_argument("--sims", type=int, default=20000)
    a = ap.parse_args()

    sa, sb = map(int, a.sets.split("-"))
    ga, gb = map(int, a.games.split("-"))
    xa, xb = (PTS.get(x.upper(), int(x) if x.isdigit() else 0) for x in a.points.split("-"))
    tb = ga == 6 and gb == 6
    me = a.serving == "me"
    state = (sa, sb, ga, gb, xa, xb, me, tb, me)

    base = 0.63 if a.tour == "atp" else 0.56
    d = calibrate(state, a.price, base)
    pa, pb = base + d, base - d

    cost = a.price + fee(a.price)
    # need: sell_bid - fee(sell_bid) >= (1+target) * cost ; bid = mid - spread/2 roughly
    need_net = (1 + a.target) * cost
    bid = next((b / 1000 for b in range(1, 1000) if b / 1000 - fee(b / 1000) >= need_net), None)
    print(f"{a.name}: buy at {a.price:.2f} (cost with fee {cost:.3f})")
    if bid is None:
        print(f"  +{a.target:.0%} is IMPOSSIBLE: you would need to sell above $1. Do not trade this for +{a.target:.0%}.")
        return
    mid_needed = bid + a.spread / 2
    print(f"  sell for +{a.target:.0%}: bid {bid:.3f} (the price shown must reach about {mid_needed:.2f})")
    if mid_needed >= 0.995:
        print("  target is basically 'he wins the match': no trading room.")
    rng = random.Random(7)
    p_hit = simulate(state, pa, pb, mid_needed, a.sims, rng)
    gain = a.target
    ev = p_hit * gain - (1 - p_hit) * 1.0
    print(f"  chance the price reaches it before the match ends: {p_hit:.0%}")
    print(f"  if not reached he loses the match: you lose 100% of the stake ({1 - p_hit:.0%} of the time)")
    print(f"  expected result per $10: {ev * 10:+.2f} (fees + spread make a fair-price trade slightly negative)")


if __name__ == "__main__":
    main()
