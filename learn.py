"""Learning loop for halftime props: log every value leg I show, grade it at the final, and measure
whether my chances beat Polymarket's prices.

  python3 learn.py log <gid>     (called by poly_props.py --log; records every value leg with price + my chance)
  python3 learn.py grade         (settles legs of finished games from ESPN final box scores)
  python3 learn.py report        (hit rate vs my chance vs price, by stat / side / edge size)
"""
import csv, datetime as dt, json, os, sys
from grade_parlays import summary, stat_value

LOG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "props_legs_log.csv")
COLS = ["logged_utc", "gid", "game", "player", "role", "stat", "side", "line", "now", "price", "chance", "edge",
        "status", "final", "won"]
KEY = {"pts": "pts", "reb": "reb", "ast": "ast", "fg3": "3pm"}


def load():
    return list(csv.DictReader(open(LOG))) if os.path.exists(LOG) else []


def save(rows):
    with open(LOG, "w", newline="") as f:
        w = csv.DictWriter(f, COLS)
        w.writeheader()
        w.writerows(rows)


def log(gid, game, legs):
    rows = load()
    seen = {(r["gid"], r["player"], r["stat"], r["side"], r["line"]) for r in rows}
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    for x in legs:
        k = (str(gid), x["player"], x["stat"], x["side"], str(x["line"]))
        if k in seen:
            continue
        rows.append({"logged_utc": now, "gid": gid, "game": game, "player": x["player"], "role": x["role"],
                     "stat": x["stat"], "side": x["side"], "line": x["line"], "now": x["now"], "price": x["price"],
                     "chance": x["chance"], "edge": x["edge"], "status": "open", "final": "", "won": ""})
    save(rows)


def grade():
    rows, cache, n = load(), {}, 0
    for r in rows:
        if r["status"] != "open":
            continue
        if r["gid"] not in cache:
            try:
                d = summary("nba", r["gid"])
                cache[r["gid"]] = d if d["header"]["competitions"][0]["status"]["type"].get("completed") else None
            except Exception:
                cache[r["gid"]] = None
        d = cache[r["gid"]]
        if not d:
            continue
        v = stat_value(d, "nba", r["player"], KEY[r["stat"]])
        if v is None:
            continue
        over = v >= float(r["line"])
        r.update(status="settled", final=int(v), won=int(over if r["side"] == "yes" else not over))
        n += 1
    save(rows)
    print(f"graded {n} legs")


def report():
    s = [r for r in load() if r["status"] == "settled"]
    if not s:
        print("No settled legs yet.")
        return
    def line(name, g):
        if not g:
            return
        n = len(g); w = sum(int(r["won"]) for r in g)
        ch = sum(float(r["chance"]) for r in g) / n; pr = sum(float(r["price"]) for r in g) / n
        roi = sum((1 / float(r["price"]) - 1) if int(r["won"]) else -1 for r in g) / n
        print(f"{name:<22} n={n:<4} hit {w/n:.0%}  my chance {ch:.0%}  price {pr:.0%}  ROI/leg {roi:+.0%}")
    line("ALL value legs", s)
    for k in ("pts", "reb", "ast", "fg3"):
        line(f"  stat {k}", [r for r in s if r["stat"] == k])
    for k in ("yes", "no"):
        line(f"  side {k}", [r for r in s if r["side"] == k])
    for lo, hi in ((0.05, 0.10), (0.10, 0.20), (0.20, 1)):
        line(f"  edge {int(lo*100)}-{int(hi*100)}", [r for r in s if lo <= float(r["edge"]) < hi])


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "report"
    {"grade": grade, "report": report}.get(cmd, report)()
