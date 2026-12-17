import os, sqlite3, secrets, hashlib, hmac, json, time, threading, csv, io, re, base64
from datetime import datetime, timezone
from contextlib import contextmanager, asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit
import ipaddress, logging
import requests
from fastapi import FastAPI, Request, HTTPException, Depends
from fastapi.responses import FileResponse, Response, JSONResponse
from pydantic import BaseModel, Field

ROOT=Path(__file__).parent
DATA=Path(os.getenv('DATA_DIR','/data')); DATA.mkdir(parents=True,exist_ok=True)
DB=DATA/'keeporr.sqlite3'
DEMO=os.getenv('DEMO_MODE','false').lower()=='true'
ENFORCE=os.getenv('ALLOW_ACCOUNT_SUSPENSION','false').lower()=='true' and not DEMO
PASSWORD=os.getenv('ADMIN_PASSWORD','')
LOCK=threading.RLock()
SECURITY_LOG=logging.getLogger('uvicorn.error')
MAX_BODY=1024*1024
RATE_LOCK=threading.Lock()
RATE_BUCKETS={}
RATE_WINDOW=-1
POSTER_SLOTS=threading.BoundedSemaphore(8)
SESSION_COOKIE='keeporr_admin'
SESSION_TTL=8*60*60
SESSION_LIMIT=256
SESSION_LOCK=threading.Lock()
SESSIONS={}
OPTIONS={'finished_delete': 'Finished, OK to delete','finished_keep':'Finished, keep it','recommend':'Recommend others watch it','watching':"I'm still watching",'planned':'I want to watch it','terrible':"It's terrible, delete it",'uninterested':'Not interested, OK to delete'}
DELETE={'finished_delete','terrible','uninterested'}

def hostname(value):
    try:
        if not value or any(x in value for x in ('/', '\\', '@', ' ', '\t', ',')): return ''
        u=urlsplit('//'+value)
        _=u.port
        return (u.hostname or '').lower().rstrip('.')
    except ValueError: return ''

def admin_origin_allowed(req):
    # Do not trust forwarded host or client-IP headers as evidence of LAN access.
    if any(h in req.headers for h in ('cf-ray','cf-connecting-ip','cf-access-jwt-assertion')): return False
    host=hostname(req.headers.get('host',''))
    if not host: return False
    try: public=(urlsplit(os.getenv('PUBLIC_BASE_URL','')).hostname or '').lower().rstrip('.')
    except ValueError: return False
    if public and host==public: return False
    configured={hostname(x.strip()) for x in os.getenv('ADMIN_ALLOWED_HOSTS','').split(',') if x.strip()}
    if configured: return host in configured
    if host=='localhost': return True
    try:
        ip=ipaddress.ip_address(host)
        return ip.is_loopback or any(ip.version==net.version and ip in net for net in (
            ipaddress.ip_network('10.0.0.0/8'),ipaddress.ip_network('172.16.0.0/12'),
            ipaddress.ip_network('192.168.0.0/16'),ipaddress.ip_network('fc00::/7')))
    except ValueError: return False

def rate_allowed(key,limit,increment=True):
    # Fixed windows, bounded memory, monotonic clock. One worker per container.
    global RATE_WINDOW
    with RATE_LOCK:
        window=int(time.monotonic()//60)
        if window!=RATE_WINDOW: RATE_BUCKETS.clear(); RATE_WINDOW=window
        count=RATE_BUCKETS.get(key,0)
        if count>=limit: return False
        if increment:
            if key not in RATE_BUCKETS and len(RATE_BUCKETS)>=4096: return False
            RATE_BUCKETS[key]=count+1
        return True

def security_event(kind,peer):
    # Only a validated socket peer, never URLs, credentials or request bodies.
    try: peer=str(ipaddress.ip_address(peer))
    except ValueError: peer='unknown'
    SECURITY_LOG.warning('Keeporr security: %s peer=%s',kind,peer)

class PublicGuard:
    def __init__(self,app): self.app=app
    async def __call__(self,scope,receive,send):
        if scope['type']!='http': return await self.app(scope,receive,send)
        req=Request(scope,receive=receive)
        path=scope['path']; method=scope['method']
        peer=(scope.get('client') or ('unknown',0))[0]
        is_admin=path=='/admin' or path.startswith('/admin/') or path=='/api/admin' or path.startswith('/api/admin/')
        public_api=path.startswith('/api/') and not is_admin
        async def reject(status,detail):
            await JSONResponse({'detail':detail},status_code=status,headers={'Retry-After':'60'} if status==429 else None)(scope,receive,send)
        if is_admin:
            if not admin_origin_allowed(req):
                security_event('admin_origin_blocked',peer)
                return await reject(403,'Admin access is restricted to the local network')
            if not rate_allowed(('admin-failed-global',),60,False) or not rate_allowed(('admin-failed',peer),10,False):
                return await reject(429,'Too many failed login attempts. Try again shortly.')
        if public_api:
            # The tunnel can share a socket peer across users. Never trust a supplied CF IP.
            if not rate_allowed(('public-global',),2400) or not rate_allowed(('public-peer',peer),1800):
                return await reject(429,'Too many requests. Try again shortly.')
            auth=req.headers.get('authorization','')
            if len(auth)>160: return await reject(401,'Invalid review link')
            if auth.startswith('Bearer '):
                bucket='poster' if path.startswith('/api/poster/') else 'vote'
                if not rate_allowed((bucket,digest(auth)),240):
                    return await reject(429,'Too many requests. Try again shortly.')
        if method in ('POST','PUT','PATCH','DELETE'):
            lengths=req.headers.getlist('content-length')
            if lengths:
                try:
                    if len(lengths)!=1 or int(lengths[0])<0: raise ValueError()
                    if int(lengths[0])>MAX_BODY: return await reject(413,'Request too large')
                except ValueError: return await reject(400,'Invalid content length')
            buf=bytearray()
            while True:
                msg=await receive()
                if msg['type']=='http.disconnect': return
                if msg['type']!='http.request': continue
                body=msg.get('body',b'')
                if len(buf)+len(body)>MAX_BODY: return await reject(413,'Request too large')
                buf.extend(body)
                if not msg.get('more_body'): break
            sent=False
            original_receive=receive
            async def replay():
                nonlocal sent
                if not sent:
                    sent=True
                    return {'type':'http.request','body':bytes(buf),'more_body':False}
                return await original_receive()
            receive=replay
        async def inspect_response(msg):
            if msg['type']=='http.response.start' and msg['status']==401:
                if is_admin:
                    rate_allowed(('admin-failed',peer),10)
                    rate_allowed(('admin-failed-global',),60)
                    security_event('admin_auth_failed',peer)
                # Do not log every bad public token, avoiding a log-flood attack.
            await send(msg)
        await self.app(scope,receive,inspect_response)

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
        if 'link_revoked' not in {r['name'] for r in c.execute('PRAGMA table_info(participants)')}:
            c.execute('ALTER TABLE participants ADD COLUMN link_revoked INTEGER NOT NULL DEFAULT 0')
        if 'removed' not in {r['name'] for r in c.execute('PRAGMA table_info(participants)')}:
            c.execute('ALTER TABLE participants ADD COLUMN removed INTEGER NOT NULL DEFAULT 0')
        c.execute('CREATE TABLE IF NOT EXISTS local_settings (name TEXT PRIMARY KEY, value TEXT NOT NULL)')
        c.execute("INSERT OR IGNORE INTO local_settings VALUES ('link_secret',?)",(secrets.token_hex(32),))

def link_token(c,cid,uid,nonce):
    key=bytes.fromhex(c.execute("SELECT value FROM local_settings WHERE name='link_secret'").fetchone()['value'])
    message=json.dumps([cid,uid,nonce],separators=(',',':')).encode()
    return base64.urlsafe_b64encode(hmac.digest(key,message,'sha256')).decode().rstrip('=')

def issue_link(c,cid,uid):
    nonce=secrets.token_hex(32)
    token=link_token(c,cid,uid,nonce)
    c.execute('UPDATE participants SET token_hash=?,link_nonce=?,link_revoked=0 WHERE campaign=? AND uid=?',(digest(token),nonce,cid,uid))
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
        r=requests.request(method,base+path,headers=headers,params=params,json=payload,timeout=(5,45),allow_redirects=False,stream=raw)
        if not 200<=r.status_code<300:
            r.close(); raise HTTPException(502,f'{service} returned HTTP {r.status_code} for {path.split("/")[1]}')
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

def admin_config(req):
    if not admin_origin_allowed(req): raise HTTPException(403,'Admin access is restricted to the local network')
    if len(PASSWORD)<16 or PASSWORD=='replace-with-a-long-random-password': raise HTTPException(503,'Set ADMIN_PASSWORD to at least 16 characters and restart')

def session_key(req):
    token=req.cookies.get(SESSION_COOKIE,'')
    return digest(token) if re.fullmatch(r'[A-Za-z0-9_-]{43}',token) else None

def session_valid(req):
    key=session_key(req)
    with SESSION_LOCK:
        expiry=SESSIONS.get(key,0)
        if expiry<=time.monotonic():
            SESSIONS.pop(key,None)
            return False
        return True

def admin(req:Request):
    admin_config(req)
    if not session_valid(req): raise HTTPException(401,'Sign in to Keeporr')

def new_session(req):
    token=secrets.token_urlsafe(32)
    with SESSION_LOCK:
        cutoff=time.monotonic()
        for key,expiry in list(SESSIONS.items()):
            if expiry<=cutoff: SESSIONS.pop(key,None)
        SESSIONS.pop(session_key(req),None)
        if len(SESSIONS)>=SESSION_LIMIT: raise HTTPException(503,'Too many active sessions. Try again later.')
        SESSIONS[digest(token)]=cutoff+SESSION_TTL
    return token

def mutation(req:Request):
    # Custom header prevents cross-site HTML form submissions; CORS is not enabled.
    if req.headers.get('x-keeporr')!='1': raise HTTPException(403,'Missing request header')
def voter(req:Request):
    auth=req.headers.get('authorization',''); token=auth[7:] if auth.startswith('Bearer ') else ''
    if len(token)>128 or not token: raise HTTPException(401,'Open your personalized review link')
    with db() as c:
        p=c.execute('SELECT p.*, c.title,c.deadline,c.closed FROM participants p JOIN campaigns c ON c.id=p.campaign WHERE token_hash=?',(digest(token),)).fetchone()
        if not p or p['closed'] or p['link_revoked'] or p['removed']: raise HTTPException(401,'Invalid, revoked or closed review link')
        return dict(p)

def current_ballot(c,p):
    state=c.execute('SELECT p.submitted,p.token_hash,p.link_revoked,p.removed,c.closed FROM participants p JOIN campaigns c ON c.id=p.campaign WHERE p.campaign=? AND p.uid=?',(p['campaign'],p['uid'])).fetchone()
    if not state or state['closed'] or state['link_revoked'] or state['removed'] or not hmac.compare_digest(state['token_hash'],p['token_hash']): raise HTTPException(401,'Invalid, revoked or closed review link')
    return state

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
            pending=c.execute("SELECT p.* FROM participants p JOIN campaigns c ON c.id=p.campaign WHERE p.suspended='owned' AND (p.submitted IS NOT NULL OR c.closed=1 OR c.enforce=0 OR p.removed=1)").fetchall()
            due=c.execute("SELECT p.* FROM participants p JOIN campaigns c ON c.id=p.campaign WHERE c.enforce=1 AND c.closed=0 AND c.deadline<=? AND p.submitted IS NULL AND p.admin=0 AND p.suspended='' AND p.link_revoked=0 AND p.removed=0",(now(),)).fetchall()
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
app.add_middleware(PublicGuard)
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
@app.get('/admin')
def admin_page(req:Request):
    admin_config(req)
    return FileResponse(ROOT/'static'/'admin.html')

class LoginInput(BaseModel):
    username:str=Field(max_length=128)
    password:str=Field(max_length=4096)

@app.get('/api/admin/session')
def admin_session(req:Request):
    admin_config(req)
    return {'authenticated':session_valid(req)}

@app.post('/api/admin/login',dependencies=[Depends(mutation)])
def admin_login(body:LoginInput,req:Request):
    admin_config(req)
    user_ok=hmac.compare_digest(body.username.encode(),b'admin')
    pass_ok=hmac.compare_digest(body.password.encode(),PASSWORD.encode())
    if not (user_ok and pass_ok): raise HTTPException(401,'Incorrect username or password')
    token=new_session(req)
    res=JSONResponse({'authenticated':True})
    res.set_cookie(SESSION_COOKIE,token,max_age=SESSION_TTL,httponly=True,samesite='strict',secure=req.url.scheme=='https',path='/api/admin')
    return res

@app.post('/api/admin/logout',dependencies=[Depends(mutation)])
def admin_logout(req:Request):
    admin_config(req)
    with SESSION_LOCK: SESSIONS.pop(session_key(req),None)
    res=JSONResponse({'authenticated':False})
    res.delete_cookie(SESSION_COOKIE,path='/api/admin',httponly=True,samesite='strict',secure=req.url.scheme=='https')
    return res
@app.get('/assets/{name}')
def asset(name:str):
    if name not in {'style.css','admin.js','vote.js','dialog.js','icon.svg','icon.png'}: raise HTTPException(404)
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
        cid=campaign['id']; participants=[dict(r) for r in c.execute('''SELECT p.uid,p.name,p.admin,p.submitted,p.suspended,COUNT(b.sid) total,COUNT(b.vote) voted FROM participants p LEFT JOIN ballots b ON p.campaign=b.campaign AND p.uid=b.uid WHERE p.campaign=? AND p.removed=0 GROUP BY p.uid ORDER BY p.name''',(cid,))]
        removed=[dict(r) for r in c.execute('''SELECT p.uid,p.name,p.admin,p.submitted,p.suspended,COUNT(b.sid) total,COUNT(b.vote) voted FROM participants p LEFT JOIN ballots b ON p.campaign=b.campaign AND p.uid=b.uid WHERE p.campaign=? AND p.removed=1 GROUP BY p.uid ORDER BY p.name''',(cid,))]
        shows=[dict(r) for r in c.execute('SELECT sid,title,year,size,sonarr_id FROM shows WHERE campaign=? ORDER BY size IS NULL,size DESC,title',(cid,))]
        allvotes=c.execute('SELECT b.sid,b.uid,b.vote,b.watched,b.total,b.started,p.name,p.submitted FROM ballots b JOIN participants p ON p.campaign=b.campaign AND p.uid=b.uid WHERE b.campaign=? AND p.removed=0',(cid,)).fetchall()
        auditlog=[dict(r) for r in c.execute('SELECT action,uid,at,detail FROM audit WHERE campaign=? ORDER BY id DESC LIMIT 30',(cid,))]
    byshow={}
    for v in allvotes: byshow.setdefault(v['sid'],[]).append(dict(v))
    for s in shows:
        vs=byshow.get(s['sid'],[]); s['votes']=vs; s['delete']=sum(v['vote'] in DELETE for v in vs); s['keep']=sum(v['vote'] is not None and v['vote'] not in DELETE for v in vs); s['pending']=sum(v['vote'] is None or v['submitted'] is None for v in vs)
        s['decision']='Keep' if s['keep'] else 'Pending' if s['pending'] or not vs else 'Candidate' if s['delete']==len(vs) else 'Review'
    return {'campaign':dict(campaign),'participants':participants,'removed_participants':removed,'shows':shows,'audit':auditlog,'enforcement_available':ENFORCE,'demo':DEMO,'public_base_url':os.getenv('PUBLIC_BASE_URL','').rstrip('/')}
class LinkInput(BaseModel): uid:str

@app.get('/api/admin/links',dependencies=[Depends(admin)])
def list_links():
    with db() as c:
        camp=c.execute('SELECT id FROM campaigns WHERE closed=0').fetchone()
        if not camp: raise HTTPException(409,'No open campaign')
        links=[]
        for row in c.execute('SELECT uid,name,token_hash,link_nonce,link_revoked FROM participants WHERE campaign=? AND removed=0 ORDER BY name',(camp['id'],)):
            token=link_token(c,camp['id'],row['uid'],row['link_nonce']) if row['link_nonce'] else None
            if token and not hmac.compare_digest(digest(token),row['token_hash']): token=None
            entry={'id':row['uid'],'name':row['name'],'token':token}
            if row['link_revoked']: entry['revoked']=True
            links.append(entry)
    return {'links':links}

@app.post('/api/admin/participants',dependencies=[Depends(admin),Depends(mutation)])
def add_participant(body:LinkInput):
    with LOCK:
        with db() as c:
            camp=c.execute('SELECT * FROM campaigns WHERE closed=0').fetchone()
            if not camp: raise HTTPException(409,'No open campaign')
            cid=camp['id']
            if ENFORCE and camp['enforce'] and camp['deadline']<=now(): raise HTTPException(409,'Turn off access enforcement before adding a participant after the deadline')
            previous=c.execute('SELECT removed FROM participants WHERE campaign=? AND uid=?',(cid,body.uid)).fetchone()
            if previous: raise HTTPException(409,'Restore this removed participant instead' if previous['removed'] else 'User already participates')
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

@app.post('/api/admin/participants/remove',dependencies=[Depends(admin),Depends(mutation)])
def remove_participant(body:LinkInput):
    with LOCK, db() as c:
        camp=c.execute('SELECT id FROM campaigns WHERE closed=0').fetchone()
        if not camp: raise HTTPException(409,'No open campaign')
        cid=camp['id']
        p=c.execute('SELECT removed,suspended FROM participants WHERE campaign=? AND uid=?',(cid,body.uid)).fetchone()
        if not p or p['removed']: raise HTTPException(404,'Active participant not found')
        if p['suspended']: raise HTTPException(409,'Restore and reconcile this Jellyfin account before removing the participant')
        if c.execute('SELECT COUNT(*) FROM participants WHERE campaign=? AND removed=0',(cid,)).fetchone()[0]<=1:
            raise HTTPException(409,'Keep at least one participant, or close the campaign')
        c.execute('UPDATE participants SET removed=1,link_revoked=1,link_nonce=NULL,token_hash=? WHERE campaign=? AND uid=?',(digest(secrets.token_urlsafe(32)),cid,body.uid))
        audit(c,cid,body.uid,'participant_removed','Votes archived and excluded from results')
    return {'ok':True}

@app.post('/api/admin/participants/restore',dependencies=[Depends(admin),Depends(mutation)])
def restore_participant(body:LinkInput):
    with LOCK:
        with db() as c:
            camp=c.execute('SELECT * FROM campaigns WHERE closed=0').fetchone()
            if not camp: raise HTTPException(409,'No open campaign')
            cid=camp['id']
            p=c.execute('SELECT * FROM participants WHERE campaign=? AND uid=? AND removed=1',(cid,body.uid)).fetchone()
            if not p: raise HTTPException(404,'Removed participant not found')
            if p['suspended']: raise HTTPException(409,'Resolve the Jellyfin account suspension before restoring')
            if ENFORCE and camp['enforce'] and camp['deadline']<=now(): raise HTTPException(409,'Turn off access enforcement before restoring a participant after the deadline')
        user=next((u for u in active_users() if u['Id']==body.uid),None)
        if user is None: raise HTTPException(404,'Active Jellyfin user not found')
        with db() as c:
            c.execute('UPDATE participants SET removed=0,name=?,admin=? WHERE campaign=? AND uid=?',(user['Name'],int(bool((user.get('Policy') or {}).get('IsAdministrator'))),cid,body.uid))
            token=issue_link(c,cid,body.uid)
            audit(c,cid,body.uid,'participant_restored','Original votes restored; new voting link issued')
        return {'link':{'id':body.uid,'name':user['Name'],'token':token}}

@app.post('/api/admin/link',dependencies=[Depends(admin),Depends(mutation)])
def rotate_link(body:LinkInput):
    with LOCK, db() as c:
        camp=c.execute('SELECT id FROM campaigns WHERE closed=0').fetchone()
        if not camp: raise HTTPException(409,'No open campaign')
        if not c.execute('SELECT 1 FROM participants WHERE campaign=? AND uid=? AND removed=0',(camp['id'],body.uid)).fetchone(): raise HTTPException(404,'User not in campaign')
        token=issue_link(c,camp['id'],body.uid)
        audit(c,camp['id'],body.uid,'link_replaced')
    return {'token':token}
@app.post('/api/admin/revoke',dependencies=[Depends(admin),Depends(mutation)])
def revoke_link(body:LinkInput):
    with LOCK, db() as c:
        camp=c.execute('SELECT id,enforce FROM campaigns WHERE closed=0').fetchone()
        if not camp: raise HTTPException(409,'No open campaign')
        p=c.execute('SELECT submitted,suspended,admin FROM participants WHERE campaign=? AND uid=? AND removed=0',(camp['id'],body.uid)).fetchone()
        if not p: raise HTTPException(404,'User not in campaign')
        if p['suspended'] or (ENFORCE and camp['enforce'] and not p['admin'] and not p['submitted']):
            raise HTTPException(409,'Turn off enforcement and restore the account before revoking this link')
        c.execute('UPDATE participants SET token_hash=?,link_nonce=NULL,link_revoked=1 WHERE campaign=? AND uid=?',(digest(secrets.token_urlsafe(32)),camp['id'],body.uid))
        audit(c,camp['id'],body.uid,'link_revoked')
    return {'ok':True}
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
        current_ballot(c,p)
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
        state=current_ballot(c,p); editable(state)
        if not c.execute('UPDATE ballots SET vote=? WHERE campaign=? AND uid=? AND sid=?',(body.vote,p['campaign'],p['uid'],body.sid)).rowcount: raise HTTPException(404,'Series not assigned to you')
    return {'ok':True}
@app.post('/api/vote/bulk',dependencies=[Depends(mutation)])
def bulk(body:BulkInput,p=Depends(voter)):
    with LOCK, db() as c:
        state=current_ballot(c,p); editable(state)
        for sid in set(body.sids):
            if not c.execute("UPDATE ballots SET vote='uninterested' WHERE campaign=? AND uid=? AND sid=? AND vote IS NULL AND total>0 AND watched=0 AND started=0 AND favorite=0",(p['campaign'],p['uid'],sid)).rowcount: raise HTTPException(409,'Bulk vote only applies to unreviewed, unwatched, non-favorite series')
    return {'ok':True}
@app.post('/api/vote/submit',dependencies=[Depends(mutation)])
def submit(p=Depends(voter)):
    with LOCK:
        with db() as c:
            state=current_ballot(c,p)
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
        current_ballot(c,p)
        if not c.execute('SELECT 1 FROM ballots WHERE campaign=? AND uid=? AND sid=?',(p['campaign'],p['uid'],sid)).fetchone(): raise HTTPException(404)
    if DEMO: raise HTTPException(404)
    if not POSTER_SLOTS.acquire(blocking=False): raise HTTPException(429,'Poster server busy',headers={'Retry-After':'2'})
    try:
        with jf('/Items/'+sid+'/Images/Primary',params={'maxWidth':360,'quality':85},raw=True) as r:
            mime=r.headers.get('Content-Type','').split(';')[0]
            if mime not in ('image/jpeg','image/png','image/webp','image/gif'): raise HTTPException(502,'Unexpected poster response')
            result=bytearray()
            for chunk in r.iter_content(65536):
                if len(result)+len(chunk)>5_000_000: raise HTTPException(502,'Poster exceeds size limit')
                result.extend(chunk)
            return Response(bytes(result),media_type=mime)
    except requests.RequestException: raise HTTPException(502,'Unable to retrieve poster')
    finally: POSTER_SLOTS.release()
