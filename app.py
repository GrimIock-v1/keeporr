import os, sqlite3, secrets, hashlib, hmac, json, time, threading, csv, io, re, base64
from datetime import datetime, timezone
from contextlib import contextmanager, asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit
import requests
from fastapi import FastAPI, Request, HTTPException, Depends
from fastapi.responses import FileResponse, Response, JSONResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, Field

ROOT=Path(__file__).parent
DATA=Path(os.getenv('DATA_DIR','/data')); DATA.mkdir(parents=True,exist_ok=True)
DB=DATA/'keeporr.sqlite3'
DEMO=os.getenv('DEMO_MODE','false').lower()=='true'
ENFORCE=os.getenv('ALLOW_ACCOUNT_SUSPENSION','false').lower()=='true' and not DEMO
PASSWORD=os.getenv('ADMIN_PASSWORD','')
LOCK=threading.RLock()
OPTIONS={'finished_delete': 'Finished, OK to delete','finished_keep':'Finished, keep it','recommend':'Recommend others watch it','watching':"I'm still watching",'planned':'I want to watch it','terrible':"It's terrible, delete it",'uninterested':'Not interested, OK to delete'}
DELETE={'finished_delete','terrible','uninterested'}

def now(): return int(time.time())
def digest(t): return hashlib.sha256(t.encode()).hexdigest()
@contextmanager
def db():
    c=sqlite3.connect(DB,timeout=30); c.row_factory=sqlite3.Row; c.execute('PRAGMA foreign_keys=ON')
    try:
        yield c; c.commit()
    except Exception:
        c.rollback(); raise
    finally: c.close()
def init():
    with db() as c:
        c.executescript('''PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS campaigns(id INTEGER PRIMARY KEY, title TEXT NOT NULL, deadline INTEGER NOT NULL, created INTEGER NOT NULL, enforce INTEGER NOT NULL DEFAULT 0, closed INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS participants(campaign INTEGER NOT NULL REFERENCES campaigns(id), uid TEXT NOT NULL, name TEXT NOT NULL, admin INTEGER NOT NULL, token_hash TEXT UNIQUE NOT NULL, submitted INTEGER, suspended TEXT NOT NULL DEFAULT '', PRIMARY KEY(campaign,uid));
        CREATE TABLE IF NOT EXISTS shows(campaign INTEGER NOT NULL REFERENCES campaigns(id), sid TEXT NOT NULL, title TEXT NOT NULL, year INTEGER, overview TEXT, size INTEGER, poster INTEGER NOT NULL, sonarr_id INTEGER, PRIMARY KEY(campaign,sid));
        CREATE TABLE IF NOT EXISTS ballots(campaign INTEGER NOT NULL, uid TEXT NOT NULL, sid TEXT NOT NULL, watched INTEGER, total INTEGER, started INTEGER, favorite INTEGER, vote TEXT, PRIMARY KEY(campaign,uid,sid), FOREIGN KEY(campaign,uid) REFERENCES participants(campaign,uid), FOREIGN KEY(campaign,sid) REFERENCES shows(campaign,sid));
        CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY, campaign INTEGER, uid TEXT, action TEXT, at INTEGER, detail TEXT);
        ''')
        if 'link_nonce' not in {r['name'] for r in c.execute('PRAGMA table_info(participants)')}:
            c.execute('ALTER TABLE participants ADD COLUMN link_nonce TEXT')
        c.execute('CREATE TABLE IF NOT EXISTS local_settings (name TEXT PRIMARY KEY, value TEXT NOT NULL)')
        c.execute("INSERT OR IGNORE INTO local_settings VALUES ('link_secret',?)",(secrets.token_hex(32),))

def link_token(c,cid,uid,nonce):
    key=bytes.fromhex(c.execute("SELECT value FROM local_settings WHERE name='link_secret'").fetchone()['value'])
    message=json.dumps([cid,uid,nonce],separators=(',',':')).encode()
    return base64.urlsafe_b64encode(hmac.digest(key,message,'sha256')).decode().rstrip('=')

def issue_link(c,cid,uid):
    nonce=secrets.token_hex(32)
    token=link_token(c,cid,uid,nonce)
    c.execute('UPDATE participants SET token_hash=?,link_nonce=? WHERE campaign=? AND uid=?',(digest(token),nonce,cid,uid))
    return token

def insert_participant(c,cid,u):
    uid=u['Id']
    c.execute('INSERT INTO participants(campaign,uid,name,admin,token_hash) VALUES(?,?,?,?,?)',(cid,uid,u['Name'],int(bool((u.get('Policy') or {}).get('IsAdministrator'))),digest(secrets.token_urlsafe(32))))
    return issue_link(c,cid,uid)

def audit(c,cid,uid,action,detail=''):
    c.execute('INSERT INTO audit(campaign,uid,action,at,detail) VALUES(?,?,?,?,?)',(cid,uid,action,now(),detail))
def config(name):
    v=os.getenv(name,'').strip()
    if not v: raise HTTPException(503,f'Missing server configuration: {name}')
    return v

def upstream(service,path,params=None,method='GET',payload=None,raw=False):
    base=config(service+'_URL').rstrip('/'); key=config(service+'_API_KEY')
    if urlsplit(base).scheme not in ('http','https'): raise HTTPException(503,'Invalid upstream URL')
    headers={'Authorization':f'MediaBrowser Client="Keeporr", Device="Server", DeviceId="keeporr", Version="1.0.0", Token="{key}"'} if service=='JELLYFIN' else {'X-Api-Key':key}
    try:
        r=requests.request(method,base+path,headers=headers,params=params,json=payload,timeout=(5,45),allow_redirects=False)
        if not 200<=r.status_code<300: raise HTTPException(502,f'{service} returned HTTP {r.status_code} for {path.split("/")[1]}')
        if raw: return r
        return r.json() if r.content else None
    except requests.RequestException: raise HTTPException(502,f'Unable to contact {service}; check network and configuration')
    except ValueError: raise HTTPException(502,f'{service} returned invalid JSON')

def jf(path,**kw): return upstream('JELLYFIN',path,**kw)
def items(uid,kind):
    result=[]; start=0; seen=set()
    while True:
        page=jf('/Items',params={'userId':uid,'recursive':'true','includeItemTypes':kind,'fields':'ProviderIds,Overview','enableUserData':'true','startIndex':start,'limit':250,'enableTotalRecordCount':'true'})
        batch=page['Items']
        for item in batch:
            if item['Id'] in seen: raise HTTPException(502,'Jellyfin returned duplicate items during pagination; retry sync')
            seen.add(item['Id']); result.append(item)
        start+=len(batch)
        if not batch or start>=page.get('TotalRecordCount',start+1) or len(batch)<250: return result

def demo_users():
    return [{'Id':f'demo{i}','Name':n,'Policy':{'IsAdministrator':i==0,'IsDisabled':False}} for i,n in enumerate(['Admin','Alex','Sam'])]
def users(): return demo_users() if DEMO else jf('/Users')
def active_users(): return [u for u in users() if not (u.get('Policy') or {}).get('IsDisabled',False)]

def snapshot(selected):
    # No title guessing: exact, unique external ID matches only.
    if DEMO:
        names=['The Expanse','Breaking Bad','The Wire','Dark','Fringe','Severance','The Walking Dead','Andor']
        library={f's{i}':(f's{i}',n,2010+i,'Example library data for testing the review.',(i+1)*24_000_000_000,0,i+1) for i,n in enumerate(names)}
        ballots=[(u['Id'],sid, (i*13+j*7)%63,62,0,0) for j,u in enumerate(selected) for i,sid in enumerate(library)]
        return library,ballots
    sonarr=[]
    if os.getenv('SONARR_URL') or os.getenv('SONARR_API_KEY'):
        sonarr=upstream('SONARR','/api/'+os.getenv('SONARR_API_VERSION','v3')+'/series')
    index={}
    for s in sonarr:
        for k in ('tvdb','tmdb','imdb'):
            v=s.get(k+'Id')
            if v and v!='0': index.setdefault((k,str(v)),set()).add(s['id'])
    byid={s['id']:s for s in sonarr}; library={}; ballots=[]
    for u in selected:
        uid=u['Id']; series=items(uid,'Series'); episodes=items(uid,'Episode'); counts={}
        for ep in episodes:
            sid=ep.get('SeriesId'); ud=ep.get('UserData') or {}; co=counts.setdefault(sid,[0,0,0]); co[1]+=1; co[0]+=int(bool(ud.get('Played'))); co[2]+=int(bool(ud.get('PlaybackPositionTicks',0)))
        for s in series:
            sid=s['Id']; ids={k.lower():str(v) for k,v in (s.get('ProviderIds') or {}).items() if v}; matches=set().union(*(index.get((k,v),set()) for k,v in ids.items()))
            match=byid[next(iter(matches))] if len(matches)==1 else None
            size=(match.get('statistics') or {}).get('sizeOnDisk') if match else None
            library[sid]=(sid,s.get('Name','Untitled'),s.get('ProductionYear'),s.get('Overview') or '',size,int(bool((s.get('ImageTags') or {}).get('Primary'))),match['id'] if match else None)
            w,t,started=counts.get(sid,(0,0,0)); ud=s.get('UserData') or {}
            ballots.append((uid,sid,w,t,started,int(bool(ud.get('IsFavorite')))))
    # Avoid double counting where duplicate Jellyfin entries match the same Sonarr record.
    counts={}
    for s in library.values():
        if s[6] is not None: counts[s[6]]=counts.get(s[6],0)+1
    for sid,s in list(library.items()):
        if s[6] is not None and counts[s[6]]>1: library[sid]=(*s[:4],None,s[5],None)
    return library,ballots

basic=HTTPBasic(auto_error=False)
def admin(credentials:HTTPBasicCredentials=Depends(basic)):
    if len(PASSWORD)<16 or PASSWORD=='replace-with-a-long-random-password': raise HTTPException(503,'Set ADMIN_PASSWORD to at least 16 characters and restart')
    if not credentials or not (hmac.compare_digest(credentials.username.encode(),b'admin') and hmac.compare_digest(credentials.password.encode(),PASSWORD.encode())):
        raise HTTPException(401,'Admin authentication required',headers={'WWW-Authenticate':'Basic realm="Keeporr"'})
def mutation(req:Request):
    # Custom header prevents cross-site HTML form submissions; CORS is not enabled.
    if req.headers.get('x-keeporr')!='1': raise HTTPException(403,'Missing request header')
def voter(req:Request):
    auth=req.headers.get('authorization',''); token=auth[7:] if auth.startswith('Bearer ') else ''
    if len(token)>128 or not token: raise HTTPException(401,'Open your personalized review link')
    with db() as c:
        p=c.execute('SELECT p.*, c.title,c.deadline,c.closed FROM participants p JOIN campaigns c ON c.id=p.campaign WHERE token_hash=?',(digest(token),)).fetchone()
        if not p: raise HTTPException(401,'Invalid or replaced review link')
        return dict(p)

def policy_write(uid,disable):
    u=jf('/Users/'+uid); policy=u.get('Policy')
    if not isinstance(policy,dict) or 'IsDisabled' not in policy: raise HTTPException(502,'User policy unavailable')
    if policy.get('IsAdministrator'): raise HTTPException(409,'Administrator accounts are exempt')
    if bool(policy['IsDisabled'])==disable: return False
    jf('/Users/'+uid+'/Policy',method='POST',payload={**policy,'IsDisabled':disable})
    return True

def restore(cid,uid):
    # Caller holds LOCK. Pending writes are never automatically restored.
    with db() as c:
        p=c.execute('SELECT suspended FROM participants WHERE campaign=? AND uid=?',(cid,uid)).fetchone()
    if not p or p['suspended']!='owned': return
    if not ENFORCE: raise HTTPException(409,'Restoration requires ALLOW_ACCOUNT_SUSPENSION=true; use Jellyfin admin if necessary')
    policy_write(uid,False)
    with db() as c:
        c.execute("UPDATE participants SET suspended='' WHERE campaign=? AND uid=?",(cid,uid)); audit(c,cid,uid,'restored')

def enforce_due():
    if not ENFORCE: return
    with LOCK:
        with db() as c:
            pending=c.execute("SELECT p.* FROM participants p JOIN campaigns c ON c.id=p.campaign WHERE p.suspended='owned' AND (p.submitted IS NOT NULL OR c.closed=1 OR c.enforce=0)").fetchall()
            due=c.execute("SELECT p.* FROM participants p JOIN campaigns c ON c.id=p.campaign WHERE c.enforce=1 AND c.closed=0 AND c.deadline<=? AND p.submitted IS NULL AND p.admin=0 AND p.suspended=''",(now(),)).fetchall()
        for p in pending:
            try: restore(p['campaign'],p['uid'])
            except Exception: pass # dashboard continues to show owned until retry succeeds
        for p in due:
            cid,uid=p['campaign'],p['uid']
            try:
                u=jf('/Users/'+uid); policy=u.get('Policy') or {}
                if policy.get('IsAdministrator') or policy.get('IsDisabled') is not False: continue
                with db() as c:
                    c.execute("UPDATE participants SET suspended='pending' WHERE campaign=? AND uid=?",(cid,uid)); audit(c,cid,uid,'suspension_attempt')
                changed=policy_write(uid,True)
                with db() as c:
                    c.execute('UPDATE participants SET suspended=? WHERE campaign=? AND uid=?',('owned' if changed else '',cid,uid)); audit(c,cid,uid,'suspended' if changed else 'not_suspended')
            except Exception:
                # On ambiguous write, preserve pending for manual reconciliation, no retry.
                continue

def worker(stop):
    while not stop.is_set():
        try: enforce_due()
        except Exception: pass
        stop.wait(60)
@asynccontextmanager
async def lifespan(app):
    init(); stop=threading.Event(); thread=threading.Thread(target=worker,args=(stop,),daemon=True); thread.start()
    yield
    stop.set()
app=FastAPI(title='Keeporr',docs_url=None,redoc_url=None,openapi_url=None,lifespan=lifespan)
@app.middleware('http')
async def headers(req,call_next):
    res=await call_next(req)
    res.headers.update({'Cache-Control':'no-store','Referrer-Policy':'no-referrer','X-Content-Type-Options':'nosniff','X-Frame-Options':'DENY','Content-Security-Policy':"default-src 'self'; img-src 'self' blob:; style-src 'self'; script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"})
    return res
@app.get('/health')
def health(): return {'ok':True}
@app.get('/')
def home(): return FileResponse(ROOT/'static'/'vote.html')
@app.get('/vote')
def vote_page(): return FileResponse(ROOT/'static'/'vote.html')
@app.get('/admin',dependencies=[Depends(admin)])
def admin_page(): return FileResponse(ROOT/'static'/'admin.html')
@app.get('/assets/{name}')
def asset(name:str):
    if name not in {'style.css','admin.js','vote.js','icon.svg','icon.png'}: raise HTTPException(404)
    return FileResponse(ROOT/'static'/name)
@app.get('/api/admin/users',dependencies=[Depends(admin)])
def get_users():
    return {'users':[{'id':u['Id'],'name':u['Name'],'admin':bool((u.get('Policy') or {}).get('IsAdministrator'))} for u in active_users()],'demo':DEMO,'enforcement_available':ENFORCE}
class CampaignInput(BaseModel):
    title:str=Field(min_length=1,max_length=100)
    deadline:datetime
    user_ids:list[str]=Field(min_length=1,max_length=500)
@app.post('/api/admin/campaign',dependencies=[Depends(admin),Depends(mutation)])
def create_campaign(body:CampaignInput):
    if body.deadline.tzinfo is None or body.deadline.timestamp()<=now(): raise HTTPException(400,'Deadline must be a future time with timezone')
    with LOCK:
        with db() as c:
            if c.execute("SELECT 1 FROM campaigns WHERE closed=0").fetchone() or c.execute("SELECT 1 FROM participants WHERE suspended!=''").fetchone(): raise HTTPException(409,'Close the previous campaign and resolve suspended accounts first')
        all_users=active_users(); selected=[u for u in all_users if u['Id'] in body.user_ids]
        if len(selected)!=len(set(body.user_ids)): raise HTTPException(400,'Selected users are no longer available')
        library,ballots=snapshot(selected)
        if not library: raise HTTPException(400,'No visible TV series found')
        links=[]
        with db() as c:
            cid=c.execute('INSERT INTO campaigns(title,deadline,created) VALUES(?,?,?)',(body.title,int(body.deadline.timestamp()),now())).lastrowid
            for u in selected:
                uid=u['Id']; token=insert_participant(c,cid,u)
                links.append({'id':uid,'name':u['Name'],'token':token})
            c.executemany('INSERT INTO shows VALUES(?,?,?,?,?,?,?,?)',[(cid,*s) for s in library.values()])
            c.executemany('INSERT INTO ballots(campaign,uid,sid,watched,total,started,favorite) VALUES(?,?,?,?,?,?,?)',[(cid,*b) for b in ballots])
            audit(c,cid,None,'created',f'{len(selected)} of {len(all_users)} active users; {len(library)} series')
        return {'id':cid,'links':links,'excluded':len(all_users)-len(selected)}

@app.get('/api/admin/dashboard',dependencies=[Depends(admin)])
def dashboard():
    with db() as c:
        campaign=c.execute('SELECT * FROM campaigns ORDER BY id DESC LIMIT 1').fetchone()
        if not campaign: return {'campaign':None,'enforcement_available':ENFORCE,'demo':DEMO,'public_base_url':os.getenv('PUBLIC_BASE_URL','').rstrip('/')}
        cid=campaign['id']; participants=[dict(r) for r in c.execute('''SELECT p.uid,p.name,p.admin,p.submitted,p.suspended,COUNT(b.sid) total,COUNT(b.vote) voted FROM participants p LEFT JOIN ballots b ON p.campaign=b.campaign AND p.uid=b.uid WHERE p.campaign=? GROUP BY p.uid ORDER BY p.name''',(cid,))]
        shows=[dict(r) for r in c.execute('SELECT sid,title,year,size,sonarr_id FROM shows WHERE campaign=? ORDER BY size IS NULL,size DESC,title',(cid,))]
        allvotes=c.execute('SELECT b.sid,b.uid,b.vote,b.watched,b.total,b.started,p.name,p.submitted FROM ballots b JOIN participants p ON p.campaign=b.campaign AND p.uid=b.uid WHERE b.campaign=?',(cid,)).fetchall()
        auditlog=[dict(r) for r in c.execute('SELECT action,uid,at,detail FROM audit WHERE campaign=? ORDER BY id DESC LIMIT 30',(cid,))]
    byshow={}
    for v in allvotes: byshow.setdefault(v['sid'],[]).append(dict(v))
    for s in shows:
        vs=byshow.get(s['sid'],[]); s['votes']=vs; s['delete']=sum(v['vote'] in DELETE for v in vs); s['keep']=sum(v['vote'] is not None and v['vote'] not in DELETE for v in vs); s['pending']=sum(v['vote'] is None or v['submitted'] is None for v in vs)
        s['decision']='Keep' if s['keep'] else 'Pending' if s['pending'] or not vs else 'Candidate' if s['delete']==len(vs) else 'Review'
    return {'campaign':dict(campaign),'participants':participants,'shows':shows,'audit':auditlog,'enforcement_available':ENFORCE,'demo':DEMO,'public_base_url':os.getenv('PUBLIC_BASE_URL','').rstrip('/')}
class LinkInput(BaseModel): uid:str

@app.get('/api/admin/links',dependencies=[Depends(admin)])
def list_links():
    with db() as c:
        camp=c.execute('SELECT id FROM campaigns WHERE closed=0').fetchone()
        if not camp: raise HTTPException(409,'No open campaign')
        links=[]
        for row in c.execute('SELECT uid,name,token_hash,link_nonce FROM participants WHERE campaign=? ORDER BY name',(camp['id'],)):
            token=link_token(c,camp['id'],row['uid'],row['link_nonce']) if row['link_nonce'] else None
            if token and not hmac.compare_digest(digest(token),row['token_hash']): token=None
            links.append({'id':row['uid'],'name':row['name'],'token':token})
    return {'links':links}

@app.post('/api/admin/participants',dependencies=[Depends(admin),Depends(mutation)])
def add_participant(body:LinkInput):
    with LOCK:
        with db() as c:
            camp=c.execute('SELECT * FROM campaigns WHERE closed=0').fetchone()
            if not camp: raise HTTPException(409,'No open campaign')
            cid=camp['id']
            if ENFORCE and camp['enforce'] and camp['deadline']<=now(): raise HTTPException(409,'Turn off access enforcement before adding a participant after the deadline')
            if c.execute('SELECT 1 FROM participants WHERE campaign=? AND uid=?',(cid,body.uid)).fetchone(): raise HTTPException(409,'User already participates')
            existing={r['sid'] for r in c.execute('SELECT sid FROM shows WHERE campaign=?',(cid,))}
        user=next((u for u in active_users() if u['Id']==body.uid),None)
        if user is None: raise HTTPException(404,'Active Jellyfin user not found')
        lib,ballots=snapshot([user])
        scoped=[b for b in ballots if b[1] in existing]
        if not scoped: raise HTTPException(400,'This user has no visible series in the campaign snapshot')
        with db() as c:
            token=insert_participant(c,cid,user)
            c.executemany('INSERT INTO ballots(campaign,uid,sid,watched,total,started,favorite) VALUES(?,?,?,?,?,?,?)',[(cid,*b) for b in scoped])
            audit(c,cid,body.uid,'participant_added',f'{len(scoped)} assigned series; {len(set(lib)-existing)} outside original snapshot')
        return {'link':{'id':body.uid,'name':user['Name'],'token':token},'assigned':len(scoped),'outside_snapshot':len(set(lib)-existing)}

@app.post('/api/admin/link',dependencies=[Depends(admin),Depends(mutation)])
def rotate_link(body:LinkInput):
    with LOCK, db() as c:
        camp=c.execute('SELECT id FROM campaigns WHERE closed=0').fetchone()
        if not camp: raise HTTPException(409,'No open campaign')
        if not c.execute('SELECT 1 FROM participants WHERE campaign=? AND uid=?',(camp['id'],body.uid)).fetchone(): raise HTTPException(404,'User not in campaign')
        token=issue_link(c,camp['id'],body.uid)
        audit(c,camp['id'],body.uid,'link_replaced')
    return {'token':token}
class EnforcementInput(BaseModel): enabled:bool
@app.post('/api/admin/enforce',dependencies=[Depends(admin),Depends(mutation)])
def set_enforce(body:EnforcementInput):
    if body.enabled and not ENFORCE: raise HTTPException(409,'Suspension disabled by server configuration')
    with LOCK, db() as c:
        camp=c.execute('SELECT id FROM campaigns WHERE closed=0').fetchone()
        if not camp: raise HTTPException(409,'No open campaign')
        c.execute('UPDATE campaigns SET enforce=? WHERE id=?',(int(body.enabled),camp['id'])); audit(c,camp['id'],None,'enforcement_on' if body.enabled else 'enforcement_off')
    enforce_due(); return {'ok':True}
@app.post('/api/admin/close',dependencies=[Depends(admin),Depends(mutation)])
def close_campaign():
    with LOCK, db() as c:
        camp=c.execute('SELECT id FROM campaigns WHERE closed=0').fetchone()
        if not camp: raise HTTPException(409,'No open campaign')
        c.execute('UPDATE campaigns SET closed=1,enforce=0 WHERE id=?',(camp['id'],)); audit(c,camp['id'],None,'closed')
    enforce_due(); return {'ok':True}
@app.post('/api/admin/reconcile',dependencies=[Depends(admin),Depends(mutation)])
def reconcile(body:LinkInput):
    # Only after the admin independently checks and restores the account in Jellyfin.
    with LOCK, db() as c:
        p=c.execute("SELECT campaign FROM participants WHERE uid=? AND suspended!='' ORDER BY campaign DESC LIMIT 1",(body.uid,)).fetchone()
        if not p: raise HTTPException(404,'No suspension record')
        if not DEMO:
            policy=jf('/Users/'+body.uid).get('Policy') or {}
            if policy.get('IsDisabled') is not False: raise HTTPException(409,'First re-enable this user manually in Jellyfin')
        c.execute("UPDATE participants SET suspended='' WHERE campaign=? AND uid=?",(p['campaign'],body.uid)); audit(c,p['campaign'],body.uid,'manual_reconciliation')
    return {'ok':True}
@app.get('/api/admin/export',dependencies=[Depends(admin)])
def export():
    d=dashboard(); out=io.StringIO(); w=csv.writer(out); w.writerow(['Series','Year','Bytes (Sonarr)','Decision','User','Vote','Submitted'])
    def safe(v):
        if isinstance(v,str) and v.lstrip().startswith(('=','+','-','@','\t','\r')): return "'"+v
        return v
    for s in d.get('shows',[]):
        for v in s['votes']: w.writerow([safe(s['title']),s['year'],s['size'],s['decision'],safe(v['name']),OPTIONS.get(v['vote'],'No vote'),bool(v['submitted'])])
    return Response(out.getvalue(),media_type='text/csv',headers={'Content-Disposition':'attachment; filename="keeporr-votes.csv"'})
@app.get('/api/vote')
def get_ballot(p=Depends(voter)):
    with db() as c:
        shows=[dict(r) for r in c.execute('''SELECT s.sid,s.title,s.year,s.overview,s.poster,s.size,b.watched,b.total,b.started,b.favorite,b.vote FROM ballots b JOIN shows s ON s.campaign=b.campaign AND s.sid=b.sid WHERE b.campaign=? AND b.uid=? ORDER BY s.size IS NULL,s.size DESC,s.title''',(p['campaign'],p['uid']))]
    return {'title':p['title'],'name':p['name'],'deadline':p['deadline'],'closed':bool(p['closed']),'submitted':p['submitted'],'suspended':p['suspended'],'shows':shows,'options':OPTIONS}
class VoteInput(BaseModel): sid:str; vote:str
class BulkInput(BaseModel): sids:list[str]=Field(min_length=1,max_length=10000)
def editable(p):
    if p['closed'] or p['submitted']: raise HTTPException(409,'This review is already submitted or closed')
@app.post('/api/vote',dependencies=[Depends(mutation)])
def cast(body:VoteInput,p=Depends(voter)):
    if body.vote not in OPTIONS: raise HTTPException(400,'Unknown vote')
    with LOCK, db() as c:
        state=c.execute('SELECT p.submitted,c.closed FROM participants p JOIN campaigns c ON c.id=p.campaign WHERE p.campaign=? AND p.uid=?',(p['campaign'],p['uid'])).fetchone(); editable(state)
        if not c.execute('UPDATE ballots SET vote=? WHERE campaign=? AND uid=? AND sid=?',(body.vote,p['campaign'],p['uid'],body.sid)).rowcount: raise HTTPException(404,'Series not assigned to you')
    return {'ok':True}
@app.post('/api/vote/bulk',dependencies=[Depends(mutation)])
def bulk(body:BulkInput,p=Depends(voter)):
    with LOCK, db() as c:
        state=c.execute('SELECT p.submitted,c.closed FROM participants p JOIN campaigns c ON c.id=p.campaign WHERE p.campaign=? AND p.uid=?',(p['campaign'],p['uid'])).fetchone(); editable(state)
        for sid in set(body.sids):
            if not c.execute("UPDATE ballots SET vote='uninterested' WHERE campaign=? AND uid=? AND sid=? AND vote IS NULL AND total>0 AND watched=0 AND started=0 AND favorite=0",(p['campaign'],p['uid'],sid)).rowcount: raise HTTPException(409,'Bulk vote only applies to unreviewed, unwatched, non-favorite series')
    return {'ok':True}
@app.post('/api/vote/submit',dependencies=[Depends(mutation)])
def submit(p=Depends(voter)):
    with LOCK:
        with db() as c:
            state=c.execute('SELECT p.submitted,c.closed FROM participants p JOIN campaigns c ON c.id=p.campaign WHERE p.campaign=? AND p.uid=?',(p['campaign'],p['uid'])).fetchone()
            if not state['submitted']:
                editable(state)
                if c.execute('SELECT 1 FROM ballots WHERE campaign=? AND uid=? AND vote IS NULL',(p['campaign'],p['uid'])).fetchone(): raise HTTPException(409,'Please review every series first')
                c.execute('UPDATE participants SET submitted=? WHERE campaign=? AND uid=?',(now(),p['campaign'],p['uid'])); audit(c,p['campaign'],p['uid'],'submitted')
        try: restore(p['campaign'],p['uid'])
        except Exception: pass
        with db() as c: status=c.execute('SELECT suspended FROM participants WHERE campaign=? AND uid=?',(p['campaign'],p['uid'])).fetchone()['suspended']
    return {'ok':True,'access_pending':bool(status)}
@app.get('/api/poster/{sid}')
def poster(sid:str,p=Depends(voter)):
    if not re.fullmatch('[A-Za-z0-9-]{1,80}',sid): raise HTTPException(404)
    with db() as c:
        if not c.execute('SELECT 1 FROM ballots WHERE campaign=? AND uid=? AND sid=?',(p['campaign'],p['uid'],sid)).fetchone(): raise HTTPException(404)
    if DEMO: raise HTTPException(404)
    r=jf('/Items/'+sid+'/Images/Primary',params={'maxWidth':360,'quality':85},raw=True)
    mime=r.headers.get('Content-Type','').split(';')[0]
    if mime not in ('image/jpeg','image/png','image/webp','image/gif') or len(r.content)>5_000_000: raise HTTPException(502,'Unexpected poster response')
    return Response(r.content,media_type=mime)
