#!/usr/bin/env python3
"""
Grade the 2-leg and 3-leg parlays posted on halftime cards against ESPN box scores.

data/parlays_log.csv holds one row per parlay:
  date_et, league, game_id, game, kind, legs, chance, min_payout, status, result, legs_hit, detail
legs is "Player|stat|N; Player|stat|N" where N is the Polymarket 'N+' line and stat is one of
  NBA: pts reb ast 3pm      NFL: pass_yds rush_yds rec_yds rec

  python3 grade_parlays.py add <league> <game_id> "<game>" <kind> <chance> "<legs>"
  python3 grade_parlays.py grade      # grade every open parlay whose game is final, print the record
"""
import csv
import datetime as dt
import json
import sys
import unicodedata
import urllib.request

LOG = "data/parlays_log.csv"
COLS = ["date_et", "league", "game_id", "game", "kind", "legs", "chance", "min_payout",
        "status", "result", "legs_hit", "detail"]
SPORT = {"nba": "basketball/nba", "nfl": "football/nfl"}
NBA_KEY = {"pts": "PTS", "reb": "REB", "ast": "AST", "3pm": "3PT"}
NFL_KEY = {"pass_yds": ("passing", "YDS"), "rush_yds": ("rushing", "YDS"),
           "rec_yds": ("receiving", "YDS"), "rec": ("receiving", "REC"),
           "pass_td": ("passing", "TD"), "rush_td": ("rushing", "TD"), "rec_td": ("receiving", "TD")}


def norm(s):
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    return s.replace(".", "").replace("'", "")


def load():
    try:
        return list(csv.DictReader(open(LOG)))
    except FileNotFoundError:
        return []


def save(rows):
    with open(LOG, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLS)
        w.writeheader()
        w.writerows(rows)


def summary(league, gid):
    url = f"https://site.api.espn.com/apis/site/v2/sports/{SPORT[league]}/summary?event={gid}"
    req = urllib.request.Request(url, headers={"User-Agent": "pick-scanner/1.0"})
    return json.load(urllib.request.urlopen(req, timeout=25))


def stat_value(d, league, player, stat):
    """Final stat for a player, 0 if he played but has no line in that category, None if not found."""
    want = norm(player).split()
    found_player = False
    for team in d["boxscore"].get("players", []):
        for cat in team["statistics"]:
            for a in cat["athletes"]:
                name = norm(a["athlete"]["displayName"])
                if not all(t in name.split() or t in name for t in want):
                    continue
                found_player = True
                labels = cat.get("labels") or []
                vals = dict(zip(labels, a.get("stats") or []))
                if league == "nba":
                    if stat not in NBA_KEY:
                        return None
                    v = vals.get(NBA_KEY[stat])
                    if v is None:
                        continue
                    return float(v.split("-")[0]) if stat == "3pm" else float(v)
                if stat not in NFL_KEY:
                    return None
                c, k = NFL_KEY[stat]
                if cat.get("name") == c and k in vals:
                    return float(vals[k])
    return 0.0 if found_player else None


def add(league, gid, game, kind, chance, legs):
    rows = load()
    chance = float(chance)
    rows.append({"date_et": (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=5)).date().isoformat(),
                 "league": league, "game_id": gid, "game": game, "kind": kind, "legs": legs,
                 "chance": chance, "min_payout": round(1 / chance, 2), "status": "open"})
    save(rows)


def grade():
    rows = load()
    cache = {}
    for r in rows:
        if r["status"] != "open":
            continue
        key = (r["league"], r["game_id"])
        if key not in cache:
            try:
                cache[key] = summary(*key)
            except Exception as e:
                print(f"  {r['game']}: ESPN lookup failed ({e})")
                cache[key] = None
        d = cache[key]
        if not d or d["header"]["competitions"][0]["status"]["type"]["state"] != "post":
            continue
        hit, detail, missing = 0, [], False
        legs = [x.strip() for x in r["legs"].split(";") if x.strip()]
        for leg in legs:
            player, stat, line = [x.strip() for x in leg.split("|")]
            comps = d["header"]["competitions"][0]["competitors"]
            team = next((c for c in comps if norm(player) in (norm(c["team"].get("name", "")), norm(c["team"].get("displayName", "")), norm(c["team"].get("abbreviation", "")))), None)
            if player == "GAME" and stat == "total":
                v = float(sum(int(c.get("score") or 0) for c in comps))
            elif team is not None and stat in ("ml", "spread"):
                other = next(c for c in comps if c is not team)
                margin = float(team.get("score") or 0) - float(other.get("score") or 0)
                # ml: leg wins if margin > 0 (line "1" = win by 1+); spread "-5.5": wins if margin > 5.5
                v = margin if stat == "ml" else margin + float(line)
                line = "1" if stat == "ml" else "0.0001"
            else:
                v = stat_value(d, r["league"], player, stat)
            if v is None:
                missing = True
                detail.append(f"{player} {stat} ?")
                continue
            # "U150" = under 150 (leg wins if the final value is below the number)
            ok = v < float(line[1:]) if line.upper().startswith("U") else v >= float(line)
            hit += ok
            detail.append(f"{player} {stat} {v:g}/{line} {'Y' if ok else 'N'}")
        r["legs_hit"] = f"{hit}/{len(legs)}"
        r["detail"] = "; ".join(detail)
        if missing:
            r["status"] = "check"  # a player name did not match the box score
        else:
            r["status"] = "settled"
            r["result"] = "win" if hit == len(legs) else "loss"
    save(rows)
    report(rows)


def report(rows):
    done = [r for r in rows if r["status"] == "settled"]
    print(f"Parlays graded: {len(done)}  (open {sum(r['status'] == 'open' for r in rows)}, "
          f"need a check {sum(r['status'] == 'check' for r in rows)})")
    for group in sorted({(r["league"], r["kind"]) for r in done}):
        g = [r for r in done if (r["league"], r["kind"]) == group]
        wins = sum(r["result"] == "win" for r in g)
        exp = sum(float(r["chance"]) for r in g)
        legs_hit = sum(int(r["legs_hit"].split("/")[0]) for r in g)
        legs_all = sum(int(r["legs_hit"].split("/")[1]) for r in g)
        print(f"  {group[0].upper()} {group[1]:<14} won {wins}/{len(g)} (my chances said {exp:.1f}); "
              f"legs hit {legs_hit}/{legs_all}")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "add":
        add(*sys.argv[2:8])
    else:
        grade()
