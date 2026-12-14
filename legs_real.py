# Realistic legs: stat line + season avg + chance at book-like lines (fair odds -250..+150 only)
import json,sys,math
sys.path.insert(0,'/home/user/gorilla-prep')
import props as P
gid=sys.argv[1]
params=json.load(open(P.PARAMS));cache=json.load(open(P.CACHE));hist=P.player_history(cache)
st=P.game_state(gid);blow=abs(st['h1_home']-st['h1_away'])
def am(q): return f"{-round(100*q/(1-q))}" if q>=0.5 else f"+{round(100*(1-q)/q)}"
print(f"{st['away']} {st['h1_away']} - {st['home']} {st['h1_home']}  lead {blow}{'  BLOWOUT RISK' if blow>=18 else ''}")
print("player | MIN PF | now pts/reb/ast | season avg | proj")
rows=[]
for aid,d in st['players'].items():
  pr=P.prior(hist.get(aid,[]),'2026-12-12')
  if not pr or pr['min']<15 or not d.get('active',True): continue
  e={"blow":blow,"pf1":d["pf"],**{f"p_{k}":pr[k] for k in P.STATS},**{f"x_{k}":d[k] for k in P.STATS}}
  proj={k:d[k]+P.mu_2h(params[k],e,k) for k in P.STATS}
  print(f"{d['name']} ({d['team']}) | {d['min']:.0f} {d['pf']:.0f} | {d['pts']:.0f}/{d['reb']:.0f}/{d['ast']:.0f} | {pr['pts']:.1f}/{pr['reb']:.1f}/{pr['ast']:.1f} | {proj['pts']:.1f}/{proj['reb']:.1f}/{proj['ast']:.1f}")
  for k in P.STATS:
    base=math.floor(proj[k])+0.5
    for line in (base-2,base-1,base):
      if line<=d[k]: continue
      q=P.prob_over(params[k],e,k,line)
      if 0.40<=q<=0.72: rows.append((round(q,3),d['name'],k,line,am(q)))
print("\nBOOK-LIKE LINES (chance, fair odds)")
for r in sorted(rows,reverse=True)[:25]: print(r)
