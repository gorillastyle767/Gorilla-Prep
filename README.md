# Gorilla-Prep

Bet predictions: NFL & NBA edges on Polymarket and Hard Rock Bet (PickFinder scanner).

Finds Polymarket game bets (moneyline, spread, total) priced below a consensus fair
probability, and tracks every flagged pick's result and closing line value.

Dashboard: https://claude.ai/artifact/G8sVPmzZF3qfM2VtVu1ZsJ

## Pieces
| File | What it does |
|---|---|
| `scanner.py` | Main scan: ESPN/DraftKings lines, Polymarket prices + fees, sharp wallets, picks, log, settlement, CLV, dashboard export |
| `refs.py` | Extra reference prices: Kalshi (free) and The Odds API (optional, `PF_ODDS_API_KEY`): Pinnacle, DraftKings, FanDuel and **Hard Rock Bet** (Florida feed preferred) |
| `tests/test_hardrock.py` | Offline check of the Hard Rock path (synthetic Odds API fixture, live everything else) |
| `model.py` | Team-rating model + walk-forward backtest that sets how much the model is trusted |
| `run.sh` | One cycle: backtest if older than 6 days, then scan |
| `data/picks_log.csv` | Every flagged pick, settled automatically: **keep this file, it is the track record** |
| `data/dash/*.json` | Files the dashboard reads (`{rows, meta}`) |

## Settings (environment variables)
`PF_BANKROLL` (1000), `PF_KELLY` (0.25), `PF_MAX_STAKE` (0.03), `PF_MIN_EV` (0.02),
`PF_FEE_RATE` (0.05, Polymarket sports taker fee rate), `PF_MIN_LIQ` (300),
`PF_ODDS_API_KEY` (optional: adds Pinnacle, FanDuel and Hard Rock Bet), `PF_ODDS_BOOKS`,
`PF_ODDS_HOURS` (Eastern hours when the Odds API is called; default 11-13 and 17-19, i.e. the
12:23pm and 6:23pm scans, about 360 credits/month; `all` for every scan).

## Network hosts needed
gamma-api.polymarket.com, clob.polymarket.com, data-api.polymarket.com,
site.api.espn.com, sports.core.api.espn.com, api.elections.kalshi.com,
api.the-odds-api.com (optional).

## Refreshing the dashboard after a scan
Upload each `data/dash/<name>.json` as an asset of the dashboard artifact, then update
`datasets/<name>` with the new `source.url` and `updated: {at, by}`
(names: picks, leans, board, results, summary, arbs, backtest).

## Hard Rock Bet
Hard Rock odds come only from The Odds API (`hardrockbet`, `hardrockbet_fl` in region us2).
Each Hard Rock line is priced against DraftKings, Kalshi, Polymarket mid-price, Pinnacle and
FanDuel (Hard Rock itself never counts). Alt lines are priced from Kalshi/Polymarket ladders.
Cost: each scan uses about 6 Odds API credits (3 markets x 2 leagues); the free tier (500/month)
covers ~2 scans a day, the 20K plan covers hourly scans.

## Honest notes
- Backtest (Dec 2026): the team-rating model is worse than DraftKings' closing line in
  every market, so its blend weight is 0. Fair odds come from markets; the edge, if any,
  is Polymarket lagging or mispricing versus that consensus.
- Judge the system by CLV first (beat the close on >55% of picks, positive average), then ROI
  after a few hundred picks. Not betting advice.
