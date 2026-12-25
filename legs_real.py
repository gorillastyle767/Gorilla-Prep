# Realistic legs: stat line + season avg + chance at book-like lines (fair odds -250..+150 only)
import json,sys,math
sys.path.insert(0,'/home/user/gorilla-prep')
import props as P
gid=sys.argv[1]
params=json.load(open(P.PARAMS));cache=json.load(open(P.CACHE));hist=P.player_history(cache)
st=P.game_state(gid);blow=abs(st['h1_home']-st['h1_away'])
def am(q): return f"{-round(100*q/(1-q))}" if q>=0.5 else f"+{round(100*(1-q)/q)}"
print(f"{st['away']} {st['h1_away']} - {st['home']} {st['h1_home']}  lead {blow}{'  BLOWOUT RISK' if blow>=18 else ''}")
print("player | role | MIN PF | now pts/reb/ast | season avg (min/g) | proj   Bench-OK = bench player averaging 22+ min/game")
rows=[]
for aid,d in st['players'].items():
  pr=P.prior(hist.get(aid,[]),st["date"][:10] or "2099-01-01")
  if not pr or pr['min']<15 or not d.get('active',True): continue
  e={"blow":blow,"pf1":d["pf"],**{f"p_{k}":pr[k] for k in P.STATS},**{f"x_{k}":d[k] for k in P.STATS}}
  proj={k:d[k]+P.mu_2h(params[k],e,k) for k in P.STATS}
  role='Starter' if d.get('starter') else ('Bench-OK' if pr['min']>=22 else 'Bench')
  print(f"{d['name']} ({d['team']}) | {role} | {d['min']:.0f} {d['pf']:.0f} | {d['pts']:.0f}/{d['reb']:.0f}/{d['ast']:.0f} | {pr['pts']:.1f}/{pr['reb']:.1f}/{pr['ast']:.1f} ({pr['min']:.0f}m) | {proj['pts']:.1f}/{proj['reb']:.1f}/{proj['ast']:.1f}")
  for k in P.STATS:
    base=math.floor(proj[k])+0.5;best=None
    for line in (base-2,base-1,base):
      if line<=d[k]: continue
      q=P.prob_over(params[k],e,k,line)
      if 0.40<=q<=0.72 and (best is None or abs(q-0.62)<abs(best[0]-0.62)): best=(q,line)
    if best:
      q,line=best;sl=line-1
      sq=1.0 if sl<=d[k] else P.prob_over(params[k],e,k,sl)
      rows.append((0 if role=='Bench' else 1,round(q,3),d['name'],k,int(line+0.5),am(q),int(sl+0.5),round(sq,3),'already hit' if sl<=d[k] else am(min(sq,0.999)),int(d[k]),role,pr.get(k)))
LBL={'pts':'points','reb':'rebounds','ast':'assists','fg3':'threes','stl':'steals','blk':'blocks'}
print("\nLEGS: NORMAL line vs SAFE line (one step easier). 'N+' = N or more (Polymarket style)")
print("player | role | stat | now | season avg | NORMAL: line chance fair | SAFE: line chance fair   (starters and Bench-OK first; plain Bench = low minutes, avoid)")
for _,q,n,k,L,a,SL,sq,sa,now,role,avg in sorted(rows,reverse=True)[:24]:
  av='-' if avg is None else f"{avg:.1f}"
  print(f"{n} | {role} | {LBL.get(k,k)} | {now} | {av} | {L}+ {q:.0%} {a} | {SL}+ {sq:.0%} {sa}")
