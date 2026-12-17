'use strict';
const app=document.querySelector('#app'), err=document.querySelector('#error');
let token=location.hash.slice(1)||sessionStorage.getItem('keeporr-token')||'';
if(location.hash){sessionStorage.setItem('keeporr-token',token);history.replaceState(null,'',location.pathname);}
let data, busy=false, missingOnly=false, observer, progress, count, filterButton, listHeading, notice, empty, bulkHost;
const cards=new Map(), pending=new Set(), objectUrls=new Set(), submitButtons=[];
const shortLabels={finished_delete:'Finished: delete',finished_keep:'Finished: keep',recommend:'Recommend to others',watching:'Still watching',planned:'Want to watch',terrible:'Terrible: delete',uninterested:'Not interested: delete'};
const glyph={finished_delete:'✓',finished_keep:'♥',recommend:'★',watching:'▶',planned:'＋',terrible:'×',uninterested:'−'};
function el(tag,text,cls){const n=document.createElement(tag);if(text!==undefined)n.textContent=text;if(cls)n.className=cls;return n;}
function add(parent,...nodes){parent.append(...nodes);return parent;}
function btn(text,fn,cls=''){const b=el('button',text,cls);b.type='button';b.addEventListener('click',fn);return b;}
function error(e){err.hidden=false;err.className='error';err.textContent=e.message||String(e);}
async function api(path,body){const r=await fetch(path,{method:body===undefined?'GET':'POST',headers:{Authorization:'Bearer '+token,'Content-Type':'application/json','X-Keeporr':'1'},...(body===undefined?{}:{body:JSON.stringify(body)})});const j=await r.json();if(!r.ok)throw Error(typeof j.detail==='string'?j.detail:'Request failed');return j;}
function bytes(n){return n==null?'':n>=1e12?(n/1e12).toFixed(2)+' TB':(n/1e9).toFixed(1)+' GB';}
function eligible(s){return !s.vote&&s.total>0&&!s.watched&&!s.started&&!s.favorite;}
function unanswered(){return data.shows.filter(s=>!s.vote);}
function resetPosters(){observer?.disconnect();for(const url of objectUrls)URL.revokeObjectURL(url);objectUrls.clear();}
async function loadPoster(node,sid){
  try{
    const r=await fetch('/api/poster/'+encodeURIComponent(sid),{headers:{Authorization:'Bearer '+token}});
    if(!r.ok)return;
    const blob=await r.blob();if(!node.isConnected)return;
    const url=URL.createObjectURL(blob);objectUrls.add(url);
    const image=el('img');image.alt='';image.className='poster';image.src=url;node.replaceWith(image);
  }catch{}
}
function poster(s){
  const node=el('div','TV series','poster');
  if(s.poster){
    node.dataset.sid=s.sid;
    if(observer)observer.observe(node);else loadPoster(node,s.sid);
  }
  return node;
}
function syncControls(){
  const locked=busy||pending.size>0;
  submitButtons.forEach(b=>b.disabled=locked);
  if(filterButton)filterButton.disabled=busy;
  if(bulkHost){const b=bulkHost.querySelector('button');if(b)b.disabled=locked;}
}
function updateCard(s){
  const c=cards.get(s.sid);if(!c)return;
  c.node.classList.toggle('answered',!!s.vote);
  c.node.hidden=missingOnly&&!!s.vote;
  c.status.textContent=s.vote?'Saved: '+(shortLabels[s.vote]||data.options[s.vote]):'Needs an answer';
  c.edit.hidden=!s.vote;c.edit.disabled=busy||pending.has(s.sid);
  c.edit.textContent=c.node.classList.contains('editing')?'Done':'Change';
  c.edit.setAttribute('aria-expanded',String(c.node.classList.contains('editing')));
  c.status.className='answer-status '+(s.vote?'is-answered':'is-missing');
  for(const [k,b] of c.buttons){b.classList.toggle('chosen',s.vote===k);b.setAttribute('aria-pressed',String(s.vote===k));b.disabled=busy||pending.has(s.sid);}
}
function refreshSummary(){
  const left=unanswered().length, reviewed=data.shows.length-left;
  count.textContent=reviewed+' / '+data.shows.length+' reviewed';
  progress.value=reviewed;
  listHeading.textContent=missingOnly?'Unanswered series ('+left+')':'All series ('+data.shows.length+')';
  filterButton.textContent=missingOnly?'Show all':'Unanswered ('+left+')';
  filterButton.setAttribute('aria-pressed',String(missingOnly));
  empty.hidden=!missingOnly||left>0;
  if(missingOnly){notice.hidden=false;notice.textContent=left?'Please answer the '+left+' remaining series before submitting.':'All series answered. Your review is ready to submit.';}
  else{notice.hidden=true;}
  syncControls();
}
function setFilter(value,scroll=false){
  missingOnly=value;for(const s of data.shows)updateCard(s);refreshSummary();
  if(scroll){listHeading.scrollIntoView({block:'start',behavior:'auto'});listHeading.focus({preventScroll:true});}
}
async function cast(s,key){
  if(busy||pending.has(s.sid)||s.vote===key)return;
  err.hidden=true;const c=cards.get(s.sid);
  c.message.textContent='Saving…';pending.add(s.sid);updateCard(s);syncControls();
  try{
    await api('/api/vote',{sid:s.sid,vote:key});s.vote=key;c.message.textContent='';
    const hadFocus=c.node.contains(document.activeElement);
    c.node.classList.remove('editing');
    // If the focused button disappears in the unanswered view, move focus
    // to the next visible card (or the completion message).
    const moveFocus=missingOnly&&c.node.contains(document.activeElement);
    updateCard(s);refreshBulk();refreshSummary();
    if(moveFocus){
      const next=data.shows.find(x=>!x.vote);
      if(next)cards.get(next.sid).heading.focus({preventScroll:true});
      else empty.focus({preventScroll:true});
    }else if(hadFocus&&window.matchMedia('(max-width: 600px)').matches){
      // The chosen button is now collapsed on a phone.
      c.heading.focus({preventScroll:true});
    }
  }catch(e){c.message.textContent='Could not save: '+(e.message||String(e));}
  finally{pending.delete(s.sid);updateCard(s);syncControls();}
}
function makeCard(s){
  const node=el('article',undefined,'panel series-card'),info=el('div',undefined,'grow'),heading=el('h2',s.title+(s.year?' ('+s.year+')':'')),status=el('span'),message=el('small','','save-status');
  heading.tabIndex=-1;message.setAttribute('role','status');
  const watched=s.total?s.watched+' / '+s.total+' episodes watched'+(s.started?' · In progress':''):'No episode count available';
  const edit=btn('Change',()=>{node.classList.toggle('editing');updateCard(s);if(node.classList.contains('editing')){const chosen=node.querySelector('.vote-option.chosen');if(chosen)chosen.focus({preventScroll:true});}},'edit-vote');
  edit.setAttribute('aria-label','Change vote for '+s.title);
  add(info,heading,el('p',watched,'muted'),el('small',[bytes(s.size),s.favorite?'In your favourites':''].filter(Boolean).join(' · ')),add(el('div',undefined,'row card-status'),status,message,edit));
  add(node,add(el('div',undefined,'show'),poster(s),info));
  if(s.overview){const d=el('details',undefined,'series-description');add(d,el('summary','About this series'),el('p',s.overview));add(node,d);}
  const opts=el('div',undefined,'vote-grid'),buttons=new Map();
  for(const [k,label] of Object.entries(data.options)){
    const b=btn('',()=>cast(s,k),'vote-option');
    b.setAttribute('aria-label',label);
    add(b,el('span',glyph[k]||'','glyph'),el('span',label,'full-label'),el('span',shortLabels[k]||label,'compact-label'));buttons.set(k,b);add(opts,b);
  }
  add(node,opts);cards.set(s.sid,{node,heading,status,message,buttons,edit});updateCard(s);return node;
}
function refreshBulk(){
  if(!bulkHost)return;
  const old=bulkHost.querySelector('details'),open=!!old?.open;
  const selected=new Set(Array.from(bulkHost.querySelectorAll('input[data-sid]:checked'),b=>b.value));
  bulkHost.replaceChildren();
  const available=data.shows.filter(eligible);bulkHost.hidden=!available.length;if(!available.length)return;
  const d=el('details');d.open=open;
  add(d,el('summary','Quick vote: '+available.length+' unwatched series'));
  // Avoid creating hundreds of checkboxes unless the bulk panel is opened.
  if(!open){d.addEventListener('toggle',()=>{if(d.open&&d.isConnected)refreshBulk();});add(bulkHost,d);return;}
  add(d,el('p','Select shows you genuinely have no interest in. Favourites and shows you have started are excluded.','muted'));
  const all=el('input');all.type='checkbox';
  add(d,add(el('label',undefined,'row list-item'),all,el('strong','Select all listed shows')));
  const boxes=available.map(s=>{const b=el('input');b.type='checkbox';b.value=s.sid;b.dataset.sid=s.sid;b.checked=selected.has(s.sid);add(d,add(el('label',undefined,'row list-item'),b,el('span',s.title)));return b;});
  function selection(){all.checked=boxes.every(b=>b.checked);all.indeterminate=!all.checked&&boxes.some(b=>b.checked);}
  all.onchange=()=>{boxes.forEach(b=>b.checked=all.checked);selection();};boxes.forEach(b=>b.onchange=selection);selection();
  add(d,btn('Mark selected as not interested',async()=>{
    if(busy||pending.size)return;
    const ids=boxes.filter(b=>b.checked).map(b=>b.value);
    if(!ids.length){error(Error('Select at least one show'));err.scrollIntoView({block:'center'});return;}
    if(!await confirmAction('Mark '+ids.length+' shows as OK to delete?','Mark selected','Confirm bulk vote'))return;
     if(busy||pending.size)return;
    busy=true;err.hidden=true;for(const s of data.shows)updateCard(s);syncControls();
    try{await api('/api/vote/bulk',{sids:ids});const set=new Set(ids);for(const s of data.shows)if(set.has(s.sid))s.vote='uninterested';}
    catch(e){error(e);err.scrollIntoView({block:'center'});}
    finally{busy=false;for(const s of data.shows)updateCard(s);refreshBulk();refreshSummary();}
  },'primary'));
  add(bulkHost,d);
}
async function submitReview(){
  if(busy||pending.size)return;
  if(unanswered().length){setFilter(true,true);return;}
  if(!await confirmAction('Your answers will be locked after submission. Ready to finish?','Submit review','Submit your review'))return;
  if(busy||pending.size)return;
  if(unanswered().length){setFilter(true,true);return;}
  busy=true;err.hidden=true;for(const s of data.shows)updateCard(s);syncControls();
  try{
    const result=await api('/api/vote/submit',{});data=await api('/api/vote');
    if(result.access_pending)data.suspended=data.suspended||'pending';
    render();window.scrollTo(0,0);
  }catch(e){
    error(e);
    try{data=await api('/api/vote');missingOnly=unanswered().length>0;render();if(missingOnly)setFilter(true,true);else err.scrollIntoView({block:'center'});}
    catch{err.scrollIntoView({block:'center'});}
  }finally{busy=false;for(const s of data.shows)updateCard(s);syncControls();}
}
async function load(){
  try{data=await api('/api/vote');err.hidden=true;render();}
  catch(e){app.replaceChildren(el('h1','Your library review'),el('p','Open the personal link sent to you by the server administrator.'));error(e);}
}
function render(){
  resetPosters();cards.clear();submitButtons.length=0;filterButton=null;bulkHost=null;app.replaceChildren();if(!data)return;
  document.body.classList.toggle('review-active',!data.submitted&&!data.closed);
  add(app,el('h1',data.title),el('p','Hi '+data.name+'! Free Jellyfin comes with one small favour: help us decide what stays and what goes.'),el('p','Please finish by '+new Date(data.deadline*1000).toLocaleString()+'. Access may be paused until you submit.','muted'));
  if(data.submitted||data.closed){
    const p=el('section',undefined,'panel');add(p,el('h2',data.submitted?'You’re all done!':'This review is closed'),el('p',data.submitted?'Thanks for helping keep Jellyfin running. Happy watching!':'Contact the server administrator if you need assistance.'));
    if(data.suspended)add(p,el('p','Account restoration is pending. Contact the administrator if access does not return.','notice'),btn('Check access status',load));
    add(app,p);return;
  }
  observer=null;
  if('IntersectionObserver' in window)observer=new IntersectionObserver(entries=>{for(const e of entries)if(e.isIntersecting){observer.unobserve(e.target);loadPoster(e.target,e.target.dataset.sid);}},{rootMargin:'300px'});
  const toolbar=el('section',undefined,'review-toolbar panel');count=el('strong');count.setAttribute('role','status');progress=el('progress');progress.max=Math.max(1,data.shows.length);progress.setAttribute('aria-label','Review progress');
  filterButton=btn('Show unanswered',()=>setFilter(!missingOnly,true));const topSubmit=btn('Submit review',submitReview,'primary toolbar-submit');submitButtons.push(topSubmit);
  add(toolbar,add(el('div',undefined,'row between'),count,el('small','Autosaved','autosave-label')),progress,add(el('div',undefined,'row between'),filterButton,topSubmit));
  add(app,toolbar);bulkHost=el('section',undefined,'panel bulk-panel');add(app,bulkHost);refreshBulk();
  listHeading=el('h2','','list-heading');listHeading.tabIndex=-1;notice=el('p','','notice missing-notice');notice.setAttribute('role','status');add(app,listHeading,notice);
  const list=el('div',undefined,'series-list');for(const s of data.shows)add(list,makeCard(s));add(app,list);
  empty=el('p','All done! Submit your review when ready.','panel');empty.tabIndex=-1;add(app,empty);
  const final=el('section',undefined,'panel submit-panel'),bottom=btn('Submit review',submitReview,'primary');submitButtons.push(bottom);
  add(final,el('h2','Finished reviewing?'),el('p','All series need an answer. If anything is missing, Submit review will show you the remaining series.','muted'),bottom);
  add(app,final);setFilter(missingOnly);
}
window.addEventListener('pagehide',e=>{if(!e.persisted)resetPosters();});
load();
