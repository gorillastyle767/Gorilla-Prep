"""
Offline check of the Hard Rock Bet path. The Odds API response below is a SYNTHETIC
fixture in the API's format (made-up prices), used only to exercise parsing and pricing;
ESPN, Polymarket and Kalshi data are fetched live.
Run: PF_ODDS_API_KEY=test python3 tests/test_hardrock.py
"""
import datetime as dt
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("PF_ODDS_API_KEY", "test")

import refs  # noqa: E402
import scanner  # noqa: E402


def main():
    now = dt.datetime.now(dt.timezone.utc)
    games = [g for g in scanner.espn_games("nba") if g["state"] == "pre" and g["dk"]
             and scanner.parse_time(g["start"]) > now]
    assert games, "no upcoming NBA game with DK lines to test against"
    g = games[0]
    dk = g["dk"]
    hl = dk["spread"]["home"]["line"]
    tl = dk["total"]["over"]["line"]
    fixture = [{
        "home_team": g["home_full"], "away_team": g["away_full"], "commence_time": g["start"],
        "bookmakers": [
            {"key": "hardrockbet_fl", "markets": [
                # deliberately generous home moneyline so one +EV bet must appear
                {"key": "h2h", "outcomes": [{"name": g["home_full"], "price": 250}, {"name": g["away_full"], "price": -400}]},
                {"key": "spreads", "outcomes": [{"name": g["home_full"], "price": -110, "point": hl},
                                                {"name": g["away_full"], "price": -110, "point": -hl}]},
                {"key": "totals", "outcomes": [{"name": "Over", "price": -110, "point": tl},
                                               {"name": "Under", "price": -110, "point": tl}]},
            ]},
        ],
    }]
    real_get = refs.get
    refs.get = lambda url, params=None: fixture if "the-odds-api" in url else real_get(url, params)
    brefs, _ = refs.odds_api_refs("nba", [g])
    refs.get = real_get
    assert g["espn_id"] in brefs and "hardrockbet" in brefs[g["espn_id"]], "Florida feed not mapped to hardrockbet"
    raw = brefs[g["espn_id"]]["hardrockbet"]["raw"]
    assert raw["ml"]["home"] == 250 and raw["spread"]["home"] == (hl, -110) and raw["total"]["over"] == (tl, -110)

    events = scanner.poly_events("nba")
    ev = scanner.match_event(g, events)
    krefs = refs.kalshi_refs("nba", [g])
    bets = scanner.hardrock_bets({**g, "league": "nba"}, ev, krefs.get(g["espn_id"]), brefs[g["espn_id"]])
    print(f"Game: {g['away']} @ {g['home']}  (Polymarket event: {bool(ev)}, Kalshi: {g['espn_id'] in krefs})")
    for b in bets:
        print(f"  {b['market']:<9} {b['side']:<14} {str(b['line'] or ''):>6} {b['odds']:>5}  fair {b['fair']:.3f} "
              f"EV {b['ev']*100:+.1f}%  sources [{b['sources']}]")
    assert len(bets) == 6, f"expected 6 priced sides, got {len(bets)}"
    home_ml = next(b for b in bets if b["market"] == "Moneyline" and b["side"] == g["home"])
    assert "hardrockbet" not in home_ml["sources"], "the venue must not price itself"
    fair = home_ml["fair"]
    assert abs(home_ml["ev"] - (fair * 3.5 - 1)) < 1e-3
    print("OK: Hard Rock parsing, Florida-feed preference and EV maths check out.")


if __name__ == "__main__":
    main()
