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
