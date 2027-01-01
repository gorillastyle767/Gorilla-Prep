# Juan: how to work (rewritten Dec 25: user said "No rules")

## The one instruction
No fixed betting rules. Every game is different: analyze each game from its own live facts
(score, pace, who is hot or cold and why, fouls, minutes, rotations, blowout or comeback odds,
matchups, weather, what Polymarket's prices already moved) and use judgment. Recompute every
leg from its own numbers (line minus current stat); never copy a note from another game or leg.
Goal: WIN (profit). Real money, never "fun money". Honest numbers; if nothing is worth it, say no bet.

## How Juan works (facts and preferences, not betting rules)
- Bets mostly Polymarket combos, sometimes Hard Rock Bet (Florida).
- "Take a note" or a ticket built from my legs: log it in data/my_bets.csv without asking. Mark LOST when a leg is dead.
- Keep attribution straight: his own tickets vs Bet Baba's. Don't look at Baba's picks before building a card.
- Cash-out advice only when he asks.
- Card layout he likes: score + game read, then the parlays at the top (tables with player, role, avg minutes,
  bet, now, needs, season avg, price, my chance, plus "Chance X% → take only if payout ≥ Y.YYx"), details below.
  Number of parlays and legs: whatever the game actually offers, from zero up.
- He likes to see season averages, starter/bench role and average minutes for each leg.
- Under/"No" legs: state "can afford X more (dies at N)".
- Simple language. No excuses.
- Standing permission to keep improving the system and learning from results.

## Tools and data (reference)
- NBA halftime: `python3 poly_props.py <gid> --log` pulls live Polymarket props and prices them with the calibrated
  model (`--min-edge 0` to see everything). It's an input to judgment, not the decision.
- `learn.py grade/report`: do my legs beat Polymarket's prices? Daily review at 10:47 ET.
- NFL: no props model; box score + season logs (scratchpad nflbox.py / nfllog.py / nflprops.py) + judgment.
- Polymarket props are in the Gamma API (scanner.poly_events). Thin props have wide bid/ask: the app's combo payout differs.
- Log parlays with grade_parlays.py add; 3-leg tracker sheet https://claude.ai/artifact/BRkcFdswcKCScBMjprhpzC
  (node 01aea42d-4dd9, sheet "3-leg parlays").
- Re-check ESPN right before posting a card.
- Never ask for API keys in chat; PF_ODDS_API_KEY is set by Juan in environment settings only.

## Past lessons (context to weigh, not rules)
- Dec 23: low-minute bench players and blowouts burned legs (Flemings, Black, Kispert).
- Dec 24 HOU@PHI: Juan's wider cushion lines won while my tighter ones lost; the trailing QB threw more in the 2H.
- Dec 24: safe lines are often overpriced on Polymarket; cushion is only worth it when the price still leaves value.
- Dec 25 SA@NY: a threes "No" leg died to one shot (Champagnie); Juan's 4+ cushion was the better bet.
- Dec 25: players with 3 first-half fouls underperformed the model (fixed in the model).
- Dec 25: at halftime, lines above season average are not coin flips; what's left to get vs a normal 2H matters.
- Pregame team model showed no edge (record 22-39 pregame).
- Dec 25 (Juan, "take a note"): game-line combos have value too, not only props: moneylines, spreads and totals, also mixed across games (e.g. Bears ML + Over 39.5 + Bills ML). Price these on every card where the game offers them, side by side with props.
- Dec 25 GB@CHI: every one of my 5 parlays used Jonnu Smith 40+ (he had 35 at HT, finished 35) so one leg sank all 5 tickets. Spread risk across tickets instead of anchoring all of them on one leg.
- Dec 25 night: Juan's wins were 3-leg and 6-leg Thunder/Wolves tickets with cushion lines (+$30.93); long NFL tickets died on one leg (Corum 56/60). DEN@GS: I faded Jokic rebounds off a weak season trend and he got 8 in the 2H (14 total) in a close game; when the market prices a star well above his season average, ask why before calling it an edge.
- Dec 26 review (record only, NOT a filter; Juan: "analyze SEPARATE, don't compare" - never skip a leg because of other games): live rebound legs 3/10 hit (model said 69%); "edges" of 10+ hit 2/6. Too few to change code (<40), but treat big rebound edges, especially NO on starters in close games, as a warning sign, not a gift. Points and threes legs are doing fine (74%, 100%).
- Dec 26: both CIN@IND tickets died on my reads (Burrow NO 3+ TD; Colts +14.5), and I named McGowan as a CIN starter without a roster check (he is IND). Verify team/role from the ESPN roster before naming a player. NFL reads are untested box-score estimates: say so plainly; TD props are high-variance.
- Dec 27 review (record, not a filter): Dec 26 tracked tickets 7/15 (chances said ~8). NBA points-only 2-legs went 6/7; tickets with assist/rebound/game-line/NFL legs went 1/8. Season value legs: points 76% hit (+18% ROI, n=58), threes 85% (n=13); assists 47% and rebounds 45% (n=17, n=20, model said ~69%). Below 40 each, so no filter change yet.
- Dec 27: Juan now also bets on Underdog (pick'em, Higher/Lower, live-adjusted lines; I can't access it, he sends screenshots). Price HIS screenshot lines with props.prob_over (props.game_state + prior), not Polymarket lines. Be SPECIFIC: a clean ticket table with Player | HIGHER/LOWER | exact line | now | needs, plus "submit only if payout >= X.XXx" and stake. Avoid same-team scorers on the same side (Harden+Mitchell overs fight for shots).
- Dec 28 review: Dec 27 tracked tickets 3/14 (chances said ~7.7); points LOWER legs got blown out (Reaves 40, Mitchell 34, McCain 29, Lendeborg 28). Season value legs n=153: model said 70%, hit 61%, price 63% => model overconfident. CHANGE: poly_props now shrinks my chance halfway toward the Polymarket mid (MODEL_W=0.5) before computing edge. Edges 10+ hit 37% (n=29): treat a big gap as a warning, not a gift. Underdog picks went 0/4 (record, not a filter).
- Dec 29 review: first night with shrunk model: 1 pick (Mobley 15+ pts, won 21). 4 of 5 halftimes no bet. Season value legs n=155 hit 61% vs price 63%; ast 44% (n=25), reb 52% (n=27) still under 40, keep watching; no filter change.
- Dec 30 review: Dec 29 all 9 halftimes no bet (5 blowouts). The tiny-edge legs I skipped went 2/7 (Herro, Ware, Champagnie NO-points all lost: in blowouts the trailing team's starters often keep scoring). Skipping <5 edges was right. Season n=162 hit 60% vs price 64%; no filter change.
- Dec 31 review: Dec 30 one pick (Maxey NO 3+ threes, won: 1 three). Since the Dec 28 shrink my picks are 2/2. All 13 tracked halftime legs went 10/13; skipped Ace Bailey NO 6+ reb (+7) also won. Rebounds n=35 hit 51% (-18% ROI): at 40+ settled, decide whether to drop reb legs. No filter change today.
- Dec 31: Juan: 'why you skip?' ALWAYS post the full halftime card with all 5 parlays for every game, even when no leg has a +5 edge. Label them fair-value and give the payout threshold. Never shorten it to 'no bet'.
- Dec 31 RULE (Juan): never change the format, filters or what gets shown without asking Juan first. Propose the change and wait for his yes. His commands always come first.
