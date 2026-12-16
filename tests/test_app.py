import os, tempfile
from datetime import datetime, timedelta, timezone
os.environ['DATA_DIR']=tempfile.mkdtemp()
os.environ['DEMO_MODE']='true'
os.environ['ADMIN_ALLOWED_HOSTS']='testserver'
os.environ.pop('PUBLIC_BASE_URL',None)
os.environ['ADMIN_PASSWORD']='test-long-admin-password'
from fastapi.testclient import TestClient
import app
AUTH=('admin',os.environ['ADMIN_PASSWORD']); H={'X-Keeporr':'1'}
def test_campaign_flow():
    with TestClient(app.app) as c:
        assert c.get('/admin').status_code==401
        assert c.get('/admin',auth=AUTH).status_code==200
        users=c.get('/api/admin/users',auth=AUTH).json()['users']
        payload={'title':'Test cleanup','deadline':(datetime.now(timezone.utc)+timedelta(days=1)).isoformat(),'user_ids':[u['id'] for u in users]}
        assert c.post('/api/admin/campaign',auth=AUTH,json=payload).status_code==403
        r=c.post('/api/admin/campaign',auth=AUTH,headers=H,json=payload); assert r.status_code==200,r.text
        links=r.json()['links']; assert len(links)==3
        assert c.post('/api/admin/campaign',auth=AUTH,headers=H,json=payload).status_code==409
        assert c.get('/api/vote').status_code==401
        first={'Authorization':'Bearer '+links[0]['token'],**H}
        s=c.get('/api/vote',headers=first).json()['shows']; assert len(s)==8
        assert c.post('/api/vote/submit',headers=first,json={}).status_code==409
        assert c.post('/api/vote',headers=first,json={'sid':'invalid','vote':'watching'}).status_code==404
        assert c.post('/api/vote/bulk',headers=first,json={'sids':[next(x['sid'] for x in s if x['watched'])]}).status_code==409
        assert c.post('/api/vote/bulk',headers=first,json={'sids':[next(x['sid'] for x in s if not x['watched'])]}).status_code==200
        for i,link in enumerate(links):
            headers={'Authorization':'Bearer '+link['token'],**H}
            for x in s:
                v='watching' if i==0 and x['sid']=='s0' else 'finished_delete'
                assert c.post('/api/vote',headers=headers,json={'sid':x['sid'],'vote':v}).status_code==200
            d=c.get('/api/admin/dashboard',auth=AUTH).json()
            if i<2: assert any(x['decision']=='Pending' for x in d['shows'])
            assert c.post('/api/vote/submit',headers=headers,json={}).status_code==200
            assert c.post('/api/vote',headers=headers,json={'sid':'s0','vote':'terrible'}).status_code==409
        d=c.get('/api/admin/dashboard',auth=AUTH).json(); assert sum(x['decision']=='Candidate' for x in d['shows'])==7; assert next(x for x in d['shows'] if x['sid']=='s0')['decision']=='Keep'
        assert c.get('/api/admin/export',auth=AUTH).status_code==200
        r=c.post('/api/admin/link',auth=AUTH,headers=H,json={'uid':links[0]['id']}); assert r.status_code==200
        assert c.get('/api/vote',headers=first).status_code==401
        assert c.get('/api/vote',headers={'Authorization':'Bearer '+r.json()['token']}).json()['submitted']
        assert c.post('/api/admin/enforce',auth=AUTH,headers=H,json={'enabled':True}).status_code==409
        assert c.post('/api/admin/close',auth=AUTH,headers=H,json={}).status_code==200

def test_add_participant_and_recover_links():
    with TestClient(app.app) as c:
        users=c.get('/api/admin/users',auth=AUTH).json()['users']
        payload={'title':'Late participant','deadline':(datetime.now(timezone.utc)+timedelta(days=1)).isoformat(),'user_ids':[users[0]['id']]}
        r=c.post('/api/admin/campaign',auth=AUTH,headers=H,json=payload); assert r.status_code==200,r.text
        first=r.json()['links'][0]; h={'Authorization':'Bearer '+first['token'],**H}
        assert c.get('/api/admin/links').status_code==401
        assert c.get('/api/admin/links',auth=AUTH).json()['links']==[first]
        assert c.post('/api/vote',headers=h,json={'sid':'s0','vote':'watching'}).status_code==200
        assert c.post('/api/admin/participants',auth=AUTH,json={'uid':users[1]['id']}).status_code==403
        r=c.post('/api/admin/participants',auth=AUTH,headers=H,json={'uid':users[1]['id']}); assert r.status_code==200,r.text
        second=r.json()['link']; assert r.json()['assigned']==8
        assert c.post('/api/admin/participants',auth=AUTH,headers=H,json={'uid':users[1]['id']}).status_code==409
        assert next(s for s in c.get('/api/vote',headers=h).json()['shows'] if s['sid']=='s0')['vote']=='watching'
        assert len(c.get('/api/vote',headers={'Authorization':'Bearer '+second['token']}).json()['shows'])==8
        assert {x['token'] for x in c.get('/api/admin/links',auth=AUTH).json()['links']}=={first['token'],second['token']}
        with app.db() as db:
            db.execute('UPDATE participants SET link_nonce=NULL WHERE uid=? AND campaign=(SELECT id FROM campaigns WHERE closed=0)',(first['id'],))
        assert next(x for x in c.get('/api/admin/links',auth=AUTH).json()['links'] if x['id']==first['id'])['token'] is None
        assert c.get('/api/vote',headers=h).status_code==200
        r=c.post('/api/admin/link',auth=AUTH,headers=H,json={'uid':first['id']}); assert r.status_code==200
        assert c.get('/api/vote',headers=h).status_code==401
        assert next(x for x in c.get('/api/admin/links',auth=AUTH).json()['links'] if x['id']==first['id'])['token']==r.json()['token']
        assert c.get('/assets/icon.svg').status_code==200
        assert c.get('/assets/icon.png').status_code==200
        assert c.post('/api/admin/close',auth=AUTH,headers=H,json={}).status_code==200

def test_public_security(monkeypatch):
    monkeypatch.setenv('PUBLIC_BASE_URL','https://vote.example.test')
    app.RATE_BUCKETS.clear()
    with TestClient(app.app) as c:
        for path in ('/admin','/api/admin/dashboard','/api/admin/links'):
            assert c.get(path,auth=AUTH,headers={'Host':'vote.example.test'}).status_code==403
            assert c.get(path,auth=AUTH,headers={'CF-Ray':'test'}).status_code==403
            assert c.get(path,auth=AUTH,headers={'Host':'public.example.test','X-Forwarded-Host':'testserver'}).status_code==403
        assert c.get('/vote',headers={'Host':'vote.example.test'}).status_code==200
        assert c.get('/admin',auth=AUTH).status_code==200
        assert c.post('/api/vote',content=b'x'*(app.MAX_BODY+1)).status_code==413
        assert c.post('/api/vote',content=iter([b'x'*600000,b'y'*600000])).status_code==413
        users=c.get('/api/admin/users',auth=AUTH).json()['users']
        payload={'title':'Security','deadline':(datetime.now(timezone.utc)+timedelta(days=1)).isoformat(),'user_ids':[users[0]['id']]}
        r=c.post('/api/admin/campaign',auth=AUTH,headers=H,json=payload); assert r.status_code==200,r.text
        link=r.json()['links'][0]; h={'Authorization':'Bearer '+link['token'],**H}
        assert c.get('/api/vote',headers={**h,'Host':'vote.example.test'}).status_code==200
        assert c.post('/api/vote',headers=h,json={'sid':'s0','vote':'watching'}).status_code==200
        assert c.post('/api/admin/revoke',auth=AUTH,headers=H,json={'uid':link['id']}).status_code==200
        assert c.get('/api/vote',headers=h).status_code==401
        assert c.get('/api/admin/links',auth=AUTH).json()['links'][0]['revoked']
        r=c.post('/api/admin/link',auth=AUTH,headers=H,json={'uid':link['id']}); assert r.status_code==200
        new={'Authorization':'Bearer '+r.json()['token'],**H}
        assert next(s for s in c.get('/api/vote',headers=new).json()['shows'] if s['sid']=='s0')['vote']=='watching'
        assert c.post('/api/admin/close',auth=AUTH,headers=H,json={}).status_code==200
        assert c.get('/api/vote',headers=new).status_code==401
        assert c.get('/api/poster/s0',headers=new).status_code==401
        app.RATE_BUCKETS.clear()
        for _ in range(10): assert c.get('/admin',auth=('admin','wrong')).status_code==401
        assert c.get('/admin',auth=AUTH).status_code==429
    app.RATE_BUCKETS.clear()

def test_policy_mock(monkeypatch):
    calls=[]
    def fake(path,**kw):
        calls.append((path,kw));return {'Policy':{'IsAdministrator':False,'IsDisabled':False,'EnableMediaPlayback':True}}
    monkeypatch.setattr(app,'jf',fake)
    assert app.policy_write('testuser',True)
    assert calls[1][1]['payload']=={'IsAdministrator':False,'IsDisabled':True,'EnableMediaPlayback':True}
    monkeypatch.setattr(app,'jf',lambda *a,**kw:{'Policy':{'IsAdministrator':True,'IsDisabled':False}})
    import pytest
    with pytest.raises(app.HTTPException): app.policy_write('admin',True)

def test_match_and_scope(monkeypatch):
    monkeypatch.setattr(app,'DEMO',False)
    monkeypatch.setenv('SONARR_URL','http://mock')
    monkeypatch.setattr(app,'upstream',lambda *a,**kw:[{'id':1,'tvdbId':123,'statistics':{'sizeOnDisk':42}}])
    def mock_items(uid,kind):
        if kind=='Series': return [{'Id':'a','Name':'Show','ProviderIds':{'Tvdb':'123'}}] if uid=='u1' else [{'Id':'b','Name':'Show','ProviderIds':{'Tvdb':'999'}}]
        return [{'Id':'ep','SeriesId':'a','UserData':{'Played':True}}] if uid=='u1' else []
    monkeypatch.setattr(app,'items',mock_items)
    lib,ballots=app.snapshot([{'Id':'u1'},{'Id':'u2'}]); assert lib['a'][4]==42; assert lib['b'][4] is None; assert ballots==[('u1','a',1,1,0,0),('u2','b',0,0,0,0)]
