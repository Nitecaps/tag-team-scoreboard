#!/usr/bin/env python3
"""Hosted live scoreboard for Extreme Tag Team Chop #2. Python 3 only."""
import os
import json
import math
import threading
import urllib.request
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from decimal import Decimal
from urllib.parse import urlsplit

LEAGUE = '1436828988612816896'
BASE = 'https://api.sleeper.app/v1'
# Roster IDs matched against the December 21 league export.
PAIRS = [('Lame Duck',2,3),('The Yeet Fleet',1,5),('CeeDeeCapitators',4,6),
         ('Srirachas Biddy',13,14),("AfaIn4k’s Revenge",10,9),('Matt + AZ',12,11),('Cut or Be Cut',8,7)]
DEMO_POINTS = {1:129.18,2:156.84,3:166.84,4:126.50,5:143.54,6:164.24,7:0,8:0,9:97.80,10:150.46,11:125.80,12:145.94,13:194.46,14:120.44}
REFRESH = 30

def get(path):
    req = urllib.request.Request(path if path.startswith('https://') else BASE+path, headers={'User-Agent':'TagTeamScoreboard/1.0','Accept':'application/json'})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.load(r)

def calculate(week, rosters, matchups, stamp, settings=None, scoring=None):
    rs = {r['roster_id']:r for r in rosters}
    ms = {m['roster_id']:m for m in matchups}
    active, eliminated = [], []
    for name,a,b in PAIRS:
        if a not in rs or b not in rs:
            raise ValueError('Missing roster for '+name)
        ea,eb = [(rs[i].get('settings') or {}).get('eliminated') or 0 for i in (a,b)]
        # A single marked roster is not enough to infer a tag-team chop.
        if bool(ea) != bool(eb):
            raise ValueError('Only one member marked eliminated for '+name+'; verify league status.')
        if ea and eb and max(int(ea),int(eb)) < week:
            eliminated.append({'name':name,'week':max(int(ea),int(eb))}); continue
        vals=[]
        for i in (a,b):
            m=ms.get(i)
            if m is None: raise ValueError('Missing weekly score for '+name)
            v=m.get('custom_points') if m.get('custom_points') is not None else m.get('points')
            if v is None or not math.isfinite(float(v)): raise ValueError('Unavailable score for '+name)
            vals.append(Decimal(str(v)))
        budget=(settings or {}).get('waiver_budget')
        used=[(rs[i].get('settings') or {}).get('waiver_budget_used') for i in (a,b)]
        faab=2*budget-sum(used) if isinstance(budget,(int,float)) and all(isinstance(u,(int,float)) for u in used) else None
        active.append({'name':name,'faab':faab,'total':float(sum(vals).quantize(Decimal('0.01'))),
                       'chopped_this_week':bool(ea and eb and max(int(ea),int(eb))==week)})
    active.sort(key=lambda x:(-x['total'],x['name']))
    return {'week':week,'teams':active,'eliminated':eliminated,'updated':stamp,'scoring':scoring or {}}

def demo_data():
    return calculate(15,[{'roster_id':i,'settings':{'eliminated':14 if i in (7,8) else 0}} for i in DEMO_POINTS],
                     [{'roster_id':i,'points':v,'custom_points':None} for i,v in DEMO_POINTS.items()], '2026-12-21T22:54:43+00:00')

# Weekly projections are pregame estimates; live remaining points are prorated
# by regulation clock. No proprietary Sleeper live projection is claimed.
def team_code(t):
    t=str(t or '').upper()
    return {'LA':'LAR','WSH':'WAS','WFT':'WAS','JAC':'JAX','OAK':'LV','SD':'LAC'}.get(t,t)

def game_states(board, week, season):
    if int((board.get('week') or {}).get('number',-1))!=week:
        raise ValueError('NFL game feed returned the wrong week')
    if int((board.get('season') or {}).get('year',-1))!=int(season):
        raise ValueError('NFL game feed returned the wrong season')
    states={}
    for event in board.get('events',[]):
        for game in event.get('competitions',[]):
            st=game.get('status') or event.get('status') or {}
            typ=st.get('type') or {}; state=typ.get('state')
            if typ.get('completed') is True: frac=0.; state='post'
            elif state=='pre' and not any(w in str(typ.get('name','')).lower() for w in ('cancel','postpon','suspend')): frac=1.
            elif state=='in':
                period=int(st.get('period') or 0); clock=st.get('clock')
                if clock is None or period<1: continue
                frac=max(0.,min(1.,((4-period)*900+float(clock))/3600)) if period<=4 else 0.05*max(0.,min(1.,float(clock)/600))
            else: continue
            for c in game.get('competitors',[]):
                t=team_code((c.get('team') or {}).get('abbreviation'))
                if t: states[t]=(state,frac)
    if not states: raise ValueError('No usable NFL game statuses')
    return states

def projected_points(row, scoring, player):
    stats=dict(row.get('stats') or {})
    # ADP-only records are not a projection.
    if not any(k in stats for k in ('pts_ppr','pts_std','pts_half_ppr','pass_yd','rush_yd','rec_yd','rec','pass_td','rush_td','rec_td')): return None
    pos=str(player.get('position') or '').lower()
    for suffix,field in [('rec','rec'),('fd','rec_fd')]:
        if pos in ('qb','te','rb','wr'):
            k='bonus_'+suffix+'_'+pos
            if k not in stats and field in stats: stats[k]=stats[field]
    return sum(float(weight)*float(stats.get(k) or 0) for k,weight in scoring.items() if weight and isinstance(stats.get(k,0),(int,float,type(None))))

def add_projections(d, matchups, scoring, projections, states, players):
    lookup={str(r['player_id']):r for r in projections if r.get('player_id') is not None}
    ms={m['roster_id']:m for m in matchups}; pairs={n:(a,b) for n,a,b in PAIRS}
    for t in d['teams']:
        rem=0.; unfinished=0; missing=[]; unknown_games=0
        for rid in pairs[t['name']]:
            m=ms[rid]
            for pid in m.get('starters') or []:
                pid=str(pid)
                if pid=='0': continue
                r=lookup.get(pid,{})
                player={**(players.get(pid) or {}),**(r.get('player') or {})}
                team=team_code(r.get('team') or player.get('team'))
                g=states.get(team)
                if g and g[0]=='post': continue
                label=player.get('full_name') or ' '.join(str(player.get(k) or '') for k in ('first_name','last_name')).strip() or 'Player '+pid
                if player.get('injury_status') in ('Out','IR','PUP','Suspended','Sus','NA') and (not g or g[0]=='pre'): continue
                if not g:
                    missing.append(label+' (game status unavailable)');unknown_games+=1;continue
                unfinished+=1
                est=projected_points(r,scoring,player)
                if est is None: missing.append(label+' (weekly projection unavailable)');continue
                rem+=est*g[1]
        t['remaining']=round(rem,2) if not missing else None
        t['projected']=round(t['total']+rem,2) if not missing else None
        t['unfinished']=unfinished if not unknown_games else None
        t['missing']=missing
    d['pregame']=bool(states) and all(g[0]=='pre' for g in states.values()) and all(t['total']==0 for t in d['teams'])
    if any(t['projected'] is None for t in d['teams']):
        d['projection_note']='Some player projections or game statuses are unavailable; projected cut line withheld. Missing players are listed below.'
    else: d['projection_note']='Estimated final totals: actual points + league-scored weekly projections prorated by game clock. Not official Sleeper live projections.'
    return d

def fetch_projection_data(season,week,server):
    now=time.monotonic(); key=(season,week)
    def projections():
        cache=server.projection_cache
        if cache and cache[0]==key and now-cache[1]<300: return cache[2]
        url=f'https://api.sleeper.app/projections/nfl/{season}/{week}?season_type=regular&position%5B%5D=QB&position%5B%5D=RB&position%5B%5D=WR&position%5B%5D=TE'
        rows=get(url)
        if not isinstance(rows,list) or not rows: raise ValueError('Weekly projections feed unavailable')
        server.projection_cache=(key,now,rows);return rows
    def players():
        if server.player_cache and now-server.player_cache[0]<3600: return server.player_cache[1]
        data=get('/players/nfl')
        if not isinstance(data,dict): raise ValueError('Player metadata unavailable')
        server.player_cache=(now,data);return data
    def games():
        board=get(f'https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard?dates={season}&seasontype=2&week={week}&limit=100')
        return game_states(board,week,season)
    with ThreadPoolExecutor(max_workers=3) as pool:
        a,b,c=pool.submit(projections),pool.submit(games),pool.submit(players)
        return a.result(),b.result(),c.result()

HTML = '''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>Tag Team Chop | Live Scoreboard</title><style>
*{box-sizing:border-box}body{margin:0;background:#10151d;color:#f3f5f7;font:16px -apple-system,BlinkMacSystemFont,Arial,sans-serif}main{max-width:1080px;margin:auto;padding:34px 20px}header{border-bottom:1px solid #303b4a;padding-bottom:20px}h1{font-size:clamp(28px,5vw,48px);margin:8px 0;letter-spacing:-1.8px}p{color:#a9b6c5;line-height:1.5}.eyebrow{font-size:12px;font-weight:800;letter-spacing:2px;color:#9db9d6}.toolbar{display:flex;gap:12px;align-items:center;justify-content:space-between;flex-wrap:wrap;margin:16px 0}button{border:1px solid #54677d;border-radius:8px;background:#253243;color:white;padding:10px 14px;font:inherit;cursor:pointer}button:disabled{opacity:.5}.metrics{display:grid;grid-template-columns:repeat(3,1fr);gap:10px;margin:18px 0}.metric{background:#1b2633;border:1px solid #303e4e;border-radius:12px;padding:15px}.metric b{font-size:clamp(22px,4vw,35px);display:block;margin-top:6px;font-variant-numeric:tabular-nums}.metric small{color:#acb8c7}table{width:100%;border-collapse:separate;border-spacing:0 8px;table-layout:fixed}th{text-align:left;color:#9eacbd;font-size:12px;letter-spacing:1px;padding:0 12px}td{background:#1b2633;padding:16px 12px;vertical-align:middle}td:first-child{border-radius:9px 0 0 9px;width:56px;color:#a8b5c5}td.num{text-align:right;font-size:clamp(15px,2.6vw,25px);font-weight:800;font-variant-numeric:tabular-nums}.riskproj{color:#ffaeae!important}td:last-child{border-radius:0 9px 9px 0}.ours td{background:#163d33}.risk td{background:#41282c}.ours.risk td{background:#41282c}.tag{display:block;font-size:11px;letter-spacing:1px;margin-top:5px;color:#bdc9d6}.ours .tag{color:#9ce4c5}.risk .tag{color:#ffb5b5}.name{font-weight:750;font-size:clamp(15px,3vw,21px)}#status{font-size:13px;color:#a9b6c5}#status.error{color:#ffc27d}.eliminated{color:#a9b6c5;font-size:14px;border-top:1px solid #303b4a;margin-top:18px;padding-top:12px}.note{font-size:12px} @media(max-width:480px){main{padding:20px 12px}.metric{padding:10px}.metric small{font-size:11px}td{padding:12px 8px}}
.tablewrap{overflow-x:auto}table{min-width:680px}td.num{font-size:clamp(14px,2.2vw,23px)}.subhead{font-size:13px;color:#9db9d6;letter-spacing:1px;font-weight:800;margin:20px 0 8px}.rules{display:flex;flex-wrap:wrap;gap:8px}.rule{background:#1b2633;border:1px solid #303e4e;border-radius:7px;padding:7px 10px;font-size:13px}.missing{color:#ffc27d;font-size:13px;line-height:1.5}.muted{color:#a9b6c5;font-size:12px} @media(max-width:480px){.metrics{grid-template-columns:repeat(2,1fr)}}
</style></head><body><main><header><div class="eyebrow">EXTREME TAG TEAM CHOP #2</div><h1>Live Scores &amp; Projections</h1><p>Two rosters. One score. Survive the cut.</p></header><div class="toolbar"><div id="status" role="status">Connecting to Sleeper…</div><button id="refresh">Refresh now</button></div><div class="metrics"><div class="metric"><small>WEEK</small><b id="week">—</b></div><div class="metric"><small>LAME DUCK</small><b id="ours">—</b></div><div class="metric"><small>ABOVE LOWEST RIVAL</small><b id="cushion">—</b></div><div class="metric"><small>PROJECTED FINAL</small><b id="projected">—</b></div><div class="metric"><small>PROJECTED CUSHION</small><b id="pcushion">—</b></div></div><div id="rankingMode" class="subhead"></div><div class="tablewrap"><table><thead><tr><th style="width:56px">RANK</th><th>TAG TEAM</th><th style="text-align:right;width:15%">LIVE</th><th style="text-align:right;width:17%">PROJECTED</th><th style="text-align:right;width:14%">PTS LEFT*</th><th style="text-align:right;width:12%">PLAYERS LEFT</th><th style="text-align:right;width:12%">FAAB</th></tr></thead><tbody id="rows"></tbody></table></div><div class="subhead">CURRENT LEAGUE SCORING</div><div id="rules" class="rules"></div><p class="note">Rules are pulled from Sleeper at each update. Projections use available raw stat estimates; bonuses without corresponding projected stats may be omitted.</p><div id="missing" class="missing"></div><div id="eliminated" class="eliminated"></div><p id="projectionNote" class="note"></p><p class="note">*Estimated remaining fantasy points, not a count of players. Scores are the sum of both members’ Sleeper weekly scores, using commissioner overrides when present. The lowest combined score is a provisional cut line, not an official elimination. Before kickoff rankings use available projections. No live cut line is shown when all scores are tied. The projected cut line requires complete projections. League tiebreakers and the number of teams chopped are not assumed. Refreshes every 30 seconds while open. Sleeper updates may lag.</p></main><script>
const $=id=>document.getElementById(id);let busy=false;const fmt=n=>Number.isFinite(n)?n.toFixed(2):'—';const signed=n=>Number.isFinite(n)?(n>=0?'+':'')+fmt(n):'—';
function draw(d){
 $('week').textContent=d.week;const a=d.teams, us=a.find(x=>x.name==='Lame Duck'), rivals=a.filter(x=>x.name!=='Lame Duck');
 const complete=a.length>0&&a.every(x=>Number.isFinite(x.projected));const plow=complete?Math.min(...a.map(x=>x.projected)):null;
 const low=a.length?Math.min(...a.map(x=>x.total)):null;const tied=a.every(x=>x.total===low);
 const pre=d.pregame===true;const projectedMode=pre||(d.pregame==null&&a.every(x=>x.total===0));
 $('rankingMode').textContent=projectedMode?'PREGAME · RANKED BY AVAILABLE PROJECTIONS':'LIVE · RANKED BY ACTUAL SCORE';
 $('ours').textContent=us?fmt(us.total):'OUT';$('cushion').textContent=us&&rivals.length?signed(us.total-Math.min(...rivals.map(x=>x.total))):'—';
 $('projected').textContent=us?fmt(us.projected):'—';$('pcushion').textContent=complete&&us&&rivals.length?signed(us.projected-Math.min(...rivals.map(x=>x.projected))):'—';
 $('projectionNote').textContent=d.projection_note||'Projection data unavailable.';
 const rows=[...a].sort((x,y)=>projectedMode?((Number.isFinite(y.projected)?y.projected:-Infinity)-(Number.isFinite(x.projected)?x.projected:-Infinity)||x.name.localeCompare(y.name)):(y.total-x.total||x.name.localeCompare(y.name)));
 $('rows').replaceChildren();let rank=0,last=null;
 rows.forEach((x,i)=>{const v=projectedMode?x.projected:x.total;if(v!==last)rank=i+1;last=v;const tr=document.createElement('tr');
 const liveRisk=!projectedMode&&!tied&&a.length>1&&x.total===low;const projectedRisk=complete&&a.length>1&&x.projected===plow&&!a.every(t=>t.projected===plow);
 if(x.name==='Lame Duck')tr.classList.add('ours');if(liveRisk||x.chopped_this_week||(projectedMode&&projectedRisk))tr.classList.add('risk');
 const c1=document.createElement('td'),c2=document.createElement('td');c1.textContent=Number.isFinite(v)?rank:'—';
 const name=document.createElement('div');name.className='name';name.textContent=x.name;c2.append(name);let tags=[];if(x.name==='Lame Duck')tags.push('YOUR TEAM');if(x.chopped_this_week)tags.push('MARKED ELIMINATED');else if(liveRisk)tags.push('CUT LINE');if(tags.length){const t=document.createElement('span');t.className='tag';t.textContent=tags.join(' · ');c2.append(t)}
 const make=(value)=>{const c=document.createElement('td');c.className='num';c.textContent=value;return c};
 const c3=make(fmt(x.total)),c4=make(fmt(x.projected)),c5=make(fmt(x.remaining)),c6=make(Number.isFinite(x.unfinished)?x.unfinished:'—'),c7=make(Number.isFinite(x.faab)?'$'+x.faab.toLocaleString():'—');
 if(projectedRisk){c4.classList.add('riskproj');const lab=document.createElement('span');lab.className='tag';lab.textContent='PROJECTED CUT';c4.append(lab)}tr.append(c1,c2,c3,c4,c5,c6,c7);$('rows').append(tr)});
 const rules=d.scoring||{};const labels={pass_yd:'Passing yard',pass_td:'Passing TD',pass_int:'Interception thrown',pass_cmp:'Completion',pass_inc:'Incompletion',pass_att:'Pass attempt',pass_fd:'Passing first down',rush_yd:'Rushing yard',rush_td:'Rushing TD',rush_fd:'Rushing first down',rec:'Reception',rec_yd:'Receiving yard',rec_td:'Receiving TD',rec_fd:'Receiving first down',bonus_rec_qb:'QB reception bonus',bonus_rec_te:'TE reception bonus',bonus_rec_rb:'RB reception bonus',bonus_rec_wr:'WR reception bonus',bonus_fd_qb:'QB first-down bonus',bonus_fd_te:'TE first-down bonus',bonus_fd_rb:'RB first-down bonus',bonus_fd_wr:'WR first-down bonus'};
 $('rules').replaceChildren();Object.entries(rules).filter(([k,v])=>v!==0&&Number.isFinite(v)&&(/^(pass|rush|rec|bonus_)/.test(k)||k==='fum_lost')).sort(([a],[b])=>(a.startsWith('bonus_')?-1:0)-(b.startsWith('bonus_')?-1:0)||a.localeCompare(b)).forEach(([k,v])=>{const el=document.createElement('span');el.className='rule';el.textContent=(labels[k]||k.replaceAll('_',' '))+': '+(v>0?'+':'')+v;$('rules').append(el)});if(!$('rules').children.length)$('rules').textContent='Scoring settings unavailable.';
 $('missing').replaceChildren();a.filter(x=>Array.isArray(x.missing)&&x.missing.length).forEach(x=>{const p=document.createElement('div');p.textContent=x.name+': '+x.missing.join('; ');$('missing').append(p)});
 $('eliminated').textContent=d.eliminated.length?'Previously eliminated: '+d.eliminated.map(x=>x.name+' (W'+x.week+')').join(' · '):'No prior eliminations recorded.';let s=d.demo?'DEMO · December 21 export, not live':d.error?'STALE · '+d.error:'LIVE API · Last checked '+new Date(d.updated).toLocaleTimeString();if(d.error&&!d.demo)s+=' · Showing '+new Date(d.updated).toLocaleString();$('status').textContent=s;$('status').className=d.error||d.demo?'error':'';
}
async function refresh(){if(busy)return;busy=true;$('refresh').disabled=true;try{const r=await fetch('/scores',{cache:'no-store'}),d=await r.json();if(!r.ok)throw Error(d.error||'Unable to fetch scores');draw(d)}catch(e){$('status').textContent='Update failed — existing scores may be stale. '+e.message;$('status').className='error'}finally{busy=false;$('refresh').disabled=false}}$('refresh').onclick=refresh;refresh();setInterval(refresh,30000);
</script></body></html>'''

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        path=urlsplit(self.path).path.rstrip('/') or '/'
        if path in ('/','/health'):
            self.respond(200,'text/html; charset=utf-8',HTML.encode())
        elif path=='/scores':
            try:
                with self.server.lock:
                    if self.server.demo:
                        d=demo_data(); d['demo']=True; d['projection_note']='Historical score-only demo; no historical projection feed supplied.'
                    else:
                        try:
                            # Share a short-lived cache across viewers so each browser does not
                            # trigger its own requests to upstream scoring feeds.
                            if self.server.last is not None and time.monotonic()-self.server.last_fetch<25:
                                self.respond(200,'application/json',json.dumps(self.server.last).encode()); return
                            l=get('/league/'+LEAGUE)
                            settings=l.get('settings') or {}
                            league_week=int(settings.get('leg') or 1)
                            try:
                                nfl=get('/state/nfl')
                                nfl_week=int(nfl.get('week') or league_week) if str(nfl.get('season'))==str(l.get('season')) and nfl.get('season_type')=='regular' else league_week
                            except Exception:
                                nfl_week=league_week
                            week=int(os.environ.get('SCOREBOARD_WEEK') or max(league_week,nfl_week))
                            if not 1<=week<=18: raise ValueError('Week must be between 1 and 18')
                            rs=get('/league/'+LEAGUE+'/rosters')
                            ms=get('/league/'+LEAGUE+'/matchups/'+str(week))
                            d=calculate(week,rs,ms,datetime.now(timezone.utc).isoformat(),settings,l.get('scoring_settings'))
                            try:
                                season=l['season']
                                projections,states,players=fetch_projection_data(season,week,self.server)
                                add_projections(d,ms,l['scoring_settings'],projections,states,players)
                            except Exception as pe:
                                d['projection_note']='Projection feed unavailable: '+str(pe)+'. Live scores still update.'
                            self.server.last=d
                            self.server.last_fetch=time.monotonic()
                        except Exception as e:
                            if self.server.last is None: raise
                            d=dict(self.server.last,error=str(e))
                self.respond(200,'application/json',json.dumps(d).encode())
            except Exception as e:
                self.respond(503,'application/json',json.dumps({'error':str(e)}).encode())
        else: self.respond(404,'text/plain',b'Not found')
    def respond(self,status,content_type,body):
        self.send_response(status); self.send_header('Content-Type',content_type);self.send_header('Cache-Control','no-store');self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
    def log_message(self,*args): pass

def main():
    server=ThreadingHTTPServer(('0.0.0.0',int(os.environ.get('PORT','10000'))),Handler)
    server.demo=False
    server.last=None
    server.last_fetch=0
    server.projection_cache=None
    server.player_cache=None
    server.lock=threading.Lock()
    print(f'Tag Team Scoreboard listening on port {server.server_port}',flush=True)
    try:
        server.serve_forever()
    finally:
        server.server_close()

if __name__=='__main__':
    main()
