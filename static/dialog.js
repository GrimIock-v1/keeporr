'use strict';
// Shared, accessible in-page confirmation. Cancel and Escape never perform the action.
let currentDialog=null;
function confirmAction(message,acceptLabel='Continue',heading='Confirm action'){
  if(currentDialog)return Promise.resolve(false);
  return new Promise(resolve=>{
    const d=document.createElement('dialog');d.className='confirm-dialog';d.setAttribute('aria-labelledby','confirm-heading');d.setAttribute('aria-describedby','confirm-message');
    const title=document.createElement('h2');title.id='confirm-heading';title.textContent=heading;
    const body=document.createElement('p');body.id='confirm-message';body.textContent=message;
    const row=document.createElement('div');row.className='row dialog-actions';
    const cancel=document.createElement('button');cancel.type='button';cancel.textContent='Cancel';cancel.autofocus=true;
    const accept=document.createElement('button');accept.type='button';accept.className='primary';accept.textContent=acceptLabel;
    row.append(cancel,accept);d.append(title,body,row);document.body.append(d);currentDialog=d;
    cancel.onclick=()=>d.close('cancel');accept.onclick=()=>d.close('accept');
    d.addEventListener('cancel',e=>{e.preventDefault();d.close('cancel');});
    d.addEventListener('close',()=>{const ok=d.returnValue==='accept';d.remove();currentDialog=null;resolve(ok);},{once:true});
    try{d.showModal();cancel.focus();}catch{d.remove();currentDialog=null;resolve(false);}
  });
}
