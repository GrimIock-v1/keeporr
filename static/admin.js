'use strict';
const app=document.querySelector('#app'),err=document.querySelector('#error'),links=document.querySelector('#links');let data, busy=false, filter='All',search='';
function el(tag,text,cls){const n=document.createElement(tag);if(text!==undefined)n.textContent=text;if(cls)n.className=cls;return n;}function add(p,...n){p.append(...n);return p;}function btn(text,fn,cls=''){const b=el('button',text,cls);b.type='button';b.onclick=fn;return b;}function panel(...n){return add(el('section',undefined,'panel'),...n);}function error(e){err.hidden=false;err.className='error';err.textContent=e.message||String(e);}function fmt(n){return n==null?'Unknown':n>=1e12?(n/1e12).toFixed(2)+' TB':(n/1e9).toFixed(1)+' GB';}function date(n){return new Date(n*1000).toLocaleString();}
async function api(path,body){const r=await fetch('/api/admin/'+path,{method:body===undefined?'GET':'POST',headers:{'Content-Type':'application/json','X-Keeporr':'1'},...(body===undefined?{}:{body:JSON.stringify(body)})});const j=await r.json();if(!r.ok){if(r.status===401&&path!=='login')showLogin();throw Error(typeof j.detail==='string'?j.detail:'Request failed');}return j;}
async function action(fn){if(busy)return;busy=true;err.hidden=true;document.querySelectorAll('button').forEach(b=>b.disabled=true);try{await fn();}catch(e){error(e);}finally{busy=false;document.querySelectorAll('button').forEach(b=>b.disabled=false);}}
// Clipboard API is restricted on plain HTTP LAN addresses. Try the legacy
// selection-based copy path, and offer explicit manual instructions if blocked.
async function copyLink(input,button,status){
  status.textContent='';button.textContent='Copy';
  const value=input.value;
  if(window.isSecureContext&&navigator.clipboard?.writeText){
    try{await navigator.clipboard.writeText(value);button.textContent='Copied';status.textContent='Link copied.';return;}catch{}
  }
  input.focus();input.select();input.setSelectionRange(0,value.length);
  let copied=false;
  try{copied=typeof document.execCommand==='function'&&document.execCommand('copy');}catch{}
  if(copied){button.textContent='Copied';status.textContent='Link copied.';}
  else{button.textContent='Copy';status.textContent='Link selected. Press Ctrl+C or Cmd+C, or use Copy from the selection menu.';}
}
function showLinks(items){
  links.hidden=false;
  links.replaceChildren(el('h2','Personal voting links'),el('p','Copy each link and send it privately to the named user. These are bearer credentials. Reissuing a link invalidates the previous one.','muted'));
  for(const x of items){
    if(!x.token){
      add(links,add(el('div',undefined,'list-item'),el('strong',x.name),el('p',x.revoked?'Link revoked. Issue a new link to restore voting access.':'Older link: the original cannot be retrieved, but remains valid until replaced.','muted'),btn('Replace link',()=>action(async()=>{
        if(!await confirmAction('Replace this user’s previous link? Saved votes remain.'))return;
        await api('link',{uid:x.id});await openAllLinks();
      }))));
      continue;
    }
    const url=(data.public_base_url||location.origin)+'/vote#'+x.token;
    const input=el('input');input.readOnly=true;input.value=url;input.className='grow link-input';input.setAttribute('aria-label','Personal voting link for '+x.name);
    const status=el('p','','small muted copy-status');status.setAttribute('role','status');
    const b=btn('Copy',()=>copyLink(input,b,status),'copy-button');
    input.addEventListener('click',()=>input.select());
    add(links,add(el('div',undefined,'list-item'),el('strong',x.name),add(el('div',undefined,'row link-row'),input,b),status,btn('Revoke link',()=>action(async()=>{if(!await confirmAction('Revoke this voting link immediately? Saved votes will remain. You can issue a new link later.','Revoke link','Revoke voting link?'))return;await api('revoke',{uid:x.id});await openAllLinks();}),'danger')));
  }
  add(links,btn('Hide links',()=>{links.replaceChildren();links.hidden=true;}));
}
async function openAllLinks(scroll=true){
  const r=await api('links');showLinks(r.links);
  if(scroll)links.scrollIntoView({block:'start'});
}
async function load(){
  data=await api('dashboard');render();
  if(!data.campaign||data.campaign.closed){links.replaceChildren();links.hidden=true;await setup();}
  else if(!links.hidden)await openAllLinks(false);
}
async function participantPicker(host){
  if(host.querySelector('.participant-picker'))return;
  const r=await api('users');
  const existing=new Set([...data.participants,...(data.removed_participants||[])].map(p=>p.uid));
  const available=r.users.filter(u=>!existing.has(u.id));
  const box=el('div',undefined,'participant-picker');
  if(!available.length){add(box,el('p','No additional users available. Restore previously removed users from the participation panel.','muted'));add(host,box);return;}
  const select=el('select');select.setAttribute('aria-label','Jellyfin user to add');
  for(const u of available){const o=el('option',u.name+(u.admin?' · Admin':''));o.value=u.id;add(select,o);}
  const status=el('p','','muted');status.setAttribute('role','status');
  add(box,el('p','Add an existing Jellyfin user to this review. Their visible series within the original campaign snapshot will be assigned; existing votes are unchanged.','muted'),
    add(el('div',undefined,'row'),select,btn('Add selected user',()=>action(async()=>{
      if(!await confirmAction('Add this user to the current campaign?'))return;
      status.textContent='Reading watch history…';
      try{const result=await api('participants',{uid:select.value});await load();await openAllLinks();if(result.outside_snapshot)add(links,el('p',result.outside_snapshot+' series outside the original snapshot were not added.','notice'));}
      finally{status.textContent='';}
    }),'primary'),btn('Cancel',()=>box.remove())),status);
  add(host,box);
}
async function setup(){const u=await api('users');const p=panel(el('h2','Start a library review'),el('p','Choose who must participate. A read-only snapshot of their visible TV series and episode progress will be created.','muted'));const title=el('input');title.value='The Great Jellyfin Cleanup';title.maxLength=100;const deadline=el('input');deadline.type='datetime-local';const tomorrow=new Date(Date.now()+7*86400000);deadline.value=new Date(tomorrow.getTime()-tomorrow.getTimezoneOffset()*60000).toISOString().slice(0,16);add(p,add(el('div',undefined,'fields'),add(el('label','Campaign name'),el('br'),title),add(el('label','Deadline (your browser time zone)'),el('br'),deadline)));const boxes=u.users.map(x=>{const c=el('input');c.type='checkbox';c.checked=true;c.value=x.id;add(p,add(el('label',undefined,'row list-item'),c,el('span',x.name+(x.admin?' · Administrator (never suspended)':''))));return c;});const status=el('p','','muted');add(p,btn('Create campaign',()=>action(async()=>{const user_ids=boxes.filter(b=>b.checked).map(b=>b.value);if(!user_ids.length||!deadline.value)throw Error('Select participants and a deadline');if(user_ids.length<boxes.length&&!await confirmAction('Excluded users will not vote. Their preferences will not be included. Continue?'))return;status.textContent='Reading library and watch history. Large libraries may take several minutes; leave this page open.';try{const r=await api('campaign',{title:title.value,deadline:new Date(deadline.value).toISOString(),user_ids});await load();showLinks(r.links);links.scrollIntoView({block:'start'});}finally{status.textContent='';}}),'primary'),status);add(app,p);}
function render(){app.replaceChildren();if(data.demo)add(app,el('p','DEMO MODE · Example library and users; no server writes.','notice'));const c=data.campaign;if(!c){add(app,el('h1','Library management'));return;}add(app,el('h1',c.title),el('p',`${c.closed?'Closed':'Open'} · Deadline ${date(c.deadline)}`,'muted'));const ss=data.shows,ps=data.participants;const total=ss.reduce((n,s)=>n+(s.size||0),0), ready=ss.filter(s=>s.decision==='Candidate'), savings=ready.reduce((n,s)=>n+(s.size||0),0);const stats=el('div',undefined,'stats');for(const [name,value] of [['Submitted',`${ps.filter(p=>p.submitted).length} / ${ps.length}`],['Matched storage',fmt(total)],['Candidate storage',fmt(savings)],['Deletion candidates',String(ready.length)]])add(stats,panel(el('small',name),el('div',value,'metric')));add(app,stats,el('p',`${ss.filter(s=>s.size==null).length} series have unknown storage. Candidates reflect this snapshot and selected voters only, not a guarantee of safe deletion or freed disk space. Verify current playback and any excluded users before removing files.`,'notice'));
const users=panel(el('h2','Participation'));
if(!c.closed){
  const controls=el('div',undefined,'participant-controls');
  add(controls,add(el('div',undefined,'row'),btn('Add participant',()=>action(()=>participantPicker(controls)),'primary'),btn('Show all voting links',()=>action(()=>openAllLinks()))));
  add(users,controls);
}
for(const p of ps){const bar=el('progress');bar.max=Math.max(1,p.total);bar.value=p.voted;const l=el('div',undefined,'list-item');add(l,add(el('div',undefined,'row between'),el('strong',p.name+(p.admin?' · Admin':'')),el('span',p.submitted?'Submitted':`${p.voted} / ${p.total}`,'badge '+(p.submitted?'good':'warn'))),bar);if(p.suspended)add(l,el('p',p.suspended==='pending'?'Suspension status uncertain: verify in Jellyfin manually.':'Suspension recorded by Keeporr.','notice'),btn('Reconcile manually',()=>action(async()=>{if(await confirmAction('Have you verified and re-enabled this account in Jellyfin?')){await api('reconcile',{uid:p.uid});await load();}})));if(!c.closed)add(l,btn('Create / replace personal link',()=>action(async()=>{if(!await confirmAction('Replace this user’s previous link? Saved votes remain.'))return;const r=await api('link',{uid:p.uid});await openAllLinks();})));if(!c.closed&&ps.length>1)add(l,btn('Remove participant',()=>action(async()=>{
  if(!await confirmAction('Remove '+p.name+' from this campaign? Their voting link will stop working, their votes will be excluded from results, and deletion recommendations may change. Their Jellyfin account and saved votes will not be deleted.','Remove participant','Remove participant?'))return;
  await api('participants/remove',{uid:p.uid});await load();
}),'danger'));add(users,l);}
if(!c.closed&&ps.length===1)add(users,el('p','Keep at least one participant, or close the campaign.','muted'));
const removed=data.removed_participants||[];
if(removed.length){
  const archive=el('details');add(archive,el('summary','Removed participants ('+removed.length+')'),el('p','Excluded from progress, recommendations and exports. Review their preferences separately before deleting media. Restoring a participant restores their original votes and submission status, and issues a new link.','notice'));
  for(const p of removed){
    const l=el('div',undefined,'list-item');add(l,el('strong',p.name),el('p',p.voted+' / '+p.total+' saved votes'+(p.submitted?' · Previously submitted':''),'muted'));
    if(!c.closed)add(l,btn('Restore participant',()=>action(async()=>{
      if(!await confirmAction('Restore '+p.name+' and their saved votes to the campaign? Their old link remains invalid.','Restore participant','Restore participant?'))return;
      await api('participants/restore',{uid:p.uid});await load();await openAllLinks();
    })));
    add(archive,l);
  }
  add(users,archive);
}
add(app,users);
const tablePanel=panel(el('h2','Series decisions'));const select=el('select');for(const f of ['All','Candidate','Keep','Pending','Review']){const o=el('option',f);o.value=f;select.append(o);}select.value=filter;const input=el('input');input.placeholder='Search series';input.value=search;const target=el('div',undefined,'table-wrap');function draw(){target.replaceChildren();const table=el('table'),head=el('tr');for(const name of ['Series','Storage','Delete','Keep','Pending','Decision'])add(head,el('th',name));add(table,add(el('thead'),head));const body=el('tbody');for(const s of ss.filter(s=>(filter==='All'||s.decision===filter)&&s.title.toLowerCase().includes(search.toLowerCase()))){const info=el('td');add(info,el('strong',s.title+(s.year?' ('+s.year+')':'')));const d=el('details');add(d,el('summary','Individual votes'));for(const v of s.votes)add(d,el('div',`${v.name}: ${v.vote?v.vote.replaceAll('_',' '):'No vote'}${!v.submitted?' (draft)':''} · ${v.watched}/${v.total} episodes`,'small'));add(info,d);add(body,add(el('tr'),info,el('td',fmt(s.size)),el('td',s.delete),el('td',s.keep),el('td',s.pending),add(el('td'),el('span',s.decision,'badge '+(s.decision==='Candidate'?'good':s.decision==='Pending'?'warn':'')))));}add(table,body);add(target,table);}select.onchange=()=>{filter=select.value;draw();};input.oninput=()=>{search=input.value;draw();};const exportLink=el('a','Export CSV','button');exportLink.href='/api/admin/export';add(tablePanel,add(el('div',undefined,'row'),select,input,exportLink),target);draw();add(app,tablePanel);
const settings=panel(el('h2','Access enforcement'),el('p',data.enforcement_available?'Suspension is available. It runs after the deadline, checks account policy, and never suspends administrators.':'Suspension disabled in server configuration. You can run the review without changing accounts.','muted'));if(!c.closed&&data.enforcement_available)add(settings,btn(c.enforce?'Turn off enforcement and restore accounts':'Enable automatic suspension',()=>action(async()=>{if(!await confirmAction(c.enforce?'Turn off enforcement and attempt to restore all accounts suspended by this campaign?':'This will disable incomplete non-admin Jellyfin accounts after the deadline. Test on a disposable account first. Enable?'))return;await api('enforce',{enabled:!c.enforce});await load();}),c.enforce?'':'danger'));if(!c.closed)add(settings,btn('Close campaign',()=>action(async()=>{if(!await confirmAction('Close voting, invalidate every voting link and attempt to restore accounts suspended by this campaign?','Close campaign','Close this review?'))return;await api('close',{});await load();}),'danger'));add(app,settings);const logs=panel(el('h2','Recent audit events'));for(const l of data.audit)add(logs,el('p',`${date(l.at)} · ${l.action}${l.uid?' · '+l.uid:''}${l.detail?' · '+l.detail:''}`,'small muted'));add(app,logs);}
const refresh=document.querySelector('#refresh'),logout=document.querySelector('#logout');
function showLogin(){
  data=null;links.replaceChildren();links.hidden=true;refresh.hidden=true;logout.hidden=true;err.hidden=true;
  const form=el('form',undefined,'login-form panel');form.method='post';form.action='/api/admin/login';
  const username=el('input');username.name='username';username.autocomplete='username';username.value='admin';username.required=true;username.maxLength=128;
  const password=el('input');password.name='password';password.type='password';password.autocomplete='current-password';password.required=true;password.maxLength=4096;
  const submit=el('button','Sign in','primary');submit.type='submit';
  add(form,el('h1','Sign in to Keeporr'),el('p','Manage your library reviews. Admin access is restricted to your local network.','muted'),add(el('label','Username'),username),add(el('label','Password'),password),submit);
  form.onsubmit=e=>{e.preventDefault();action(async()=>{
    const credentials={username:username.value,password:password.value};password.value='';
    await api('login',credentials);await enterDashboard();
  });};
  app.replaceChildren(form);password.focus();
}
async function enterDashboard(){refresh.hidden=false;logout.hidden=false;app.replaceChildren(el('p','Loading campaign…','muted'));await load();}
refresh.onclick=()=>action(load);
logout.onclick=()=>action(async()=>{await api('logout',{});showLogin();});
(async()=>{try{const session=await api('session');if(session.authenticated)await enterDashboard();else showLogin();}catch(e){showLogin();error(e);}})();
