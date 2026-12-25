- When the user sends a ticket and says "take a note", just log it in data/my_bets.csv and confirm. Do NOT give cash-out advice unless the user asks about cashing out. (Dec 20)
- Halftime cards: put '🎯 PARLAYS' at the TOP, right under the score: 🟢 SAFE 2-LEG, ⭐ MAIN 3-LEG, 💰 BIGGER-PAYOUT 3-LEG. Each block is a table (# | Player | Bet | Now | Needs | Chance) plus one bold line 'Chance X% -> take only if payout >= Y.YYx'. Different players in each parlay. Everything else goes below. (Dec 20)
- User bets real money for profit, NOT for fun. Never say 'fun money'. Recommend only what the data supports; say 'no bet' otherwise. Pregame bets paused (no CLV edge). Goal: prove a real edge, then build an app. (Dec 21)

## 4-leg parlays (Dec 21)
- User wants the 4-legs as real blocks, same as the 2/3-leg ones: a table (# | Player | Bet | Now | Needs | Chance)
  plus the bold "Chance X% → take only if payout ≥ Y.YYx" line. Two blocks: 🟢 SAFE 4-LEG (~50-60%) and
  💰 BIGGER 4-LEG (~35-40%). Log both with grade_parlays.py add (kinds safe_4leg / payout_4leg).
- Screenshot prop comparisons: always include each player's season average per game for that stat (user asked Dec 23).
- Halftime parlays: starters, plus bench players who average 22+ min/game AND are playing in the 2H (shown as Bench-OK with avg minutes). Low-minute bench players: avoid. ESPN "COACH'S DECISION" reason shows on everyone, it does not mean benched.
- Every halftime card and prop comparison: show for each leg the player's season avg per game for that stat AND role (Starter/Bench). Parlays use starters plus Bench-OK (22+ min/g) players (Dec 23).
- Value over safety (Dec 23): legs needing only 1-2 more are priced 90%+ or not offered on Polymarket. Build parlays from lines Polymarket actually offers; each leg needs my chance >= price + 5 pts. When the user sends prop screenshots, the parlays come FROM those lines (no separate card), with the real combined payout.
- Re-pull the ESPN box score right before posting a card; if any number changed, rebuild.
- Flag blowout risk (15+ lead): leading team's starters may sit the 4th (Flemings Dec 23).
- 3-leg tracker sheet: https://claude.ai/artifact/BRkcFdswcKCScBMjprhpzC (sheet "3-leg parlays", node 01aea42d-4dd9). Add each new main/payout 3-leg row and mark Win/Loss after grading.
- Player stats cache (data/ props cache) last updated Dec 6: say so when using season averages until refreshed.
- When user sends a ticket built from my legs, log it in my_bets.csv without asking; mark LOST as soon as a leg is dead.
- Polymarket player props ARE in the Gamma API (game event markets, e.g. "C.J. Stroud: Passing Yards O/U 199.5"; NBA too). At halftime, pull them with scanner.poly_events(league) and build parlays from the offered lines (edge >= 5) even without screenshots. Prices on thin props are noisy (out-of-order ladders): use bid/ask via CLOB when possible, flag any line with a weird price, and say the combo payout may differ in the app.
- Dec 24 lesson (HOU@PHI): user widened my HT legs (Stroud No 150 -> No 175, Under 34.5 -> Under 38.5, McKee No 125) and won; my tighter legs (McKee No 100, Bigsby 70+) lost. Trailing team's QB throws more in the 2H than his 1H pace. For UNDER/No legs, offer a cushion version (one ladder step safer) next to the value version, BUT check Polymarket's live price first: the cushion leg must still have edge (my chance >= price + 5) and must not be so safe it adds almost no payout (skip legs priced ~85%+ unless my chance is ~95%). Show price, my chance and edge for both versions.
- Safe lines on Polymarket are usually overpriced (user, Dec 24). Sweet spot: legs priced ~55-80% where my chance is 5+ points higher. A cushion leg is offered only when it passes that check; otherwise show only the value leg and say the safer line is too expensive.
