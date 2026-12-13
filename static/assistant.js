/* Ask Claude — the AI assistant drawer of the dashboard (server side: app/assistant.py).
   Uses the dashboard's own helpers ($, esc, api, ME, toast). Reads only; the server decides who may use it. */
(function(){
'use strict';
const CSS=`
#top-ask{gap:6px}
.ak-scrim{position:fixed;inset:0;background:rgba(0,0,0,.35);z-index:44;opacity:0;pointer-events:none;transition:opacity .2s}
.ak-scrim.on{opacity:1;pointer-events:auto}
.ak{position:fixed;top:0;right:0;bottom:0;width:min(460px,100%);background:var(--bg);color:var(--fg);border-left:1px solid var(--border);z-index:45;display:flex;flex-direction:column;transform:translateX(100%);visibility:hidden;transition:transform .25s,visibility .25s}
.ak.on{transform:none;visibility:visible;box-shadow:var(--shadow-lg)}
@media (max-width:640px){.ak{width:100%;border-left:0}}
.ak-h{display:flex;align-items:flex-start;gap:8px;padding:14px 16px;border-bottom:1px solid var(--border)}
.ak-h .tt{flex:1;min-width:0}.ak-h h3{margin:0;font-size:15px;font-weight:600}.ak-h p{margin:2px 0 0;font-size:12px;color:var(--mfg)}
.ak-body{flex:1;overflow:auto;padding:14px 16px;display:flex;flex-direction:column;gap:14px}
.ak-f{border-top:1px solid var(--border);padding:10px 12px 12px;background:var(--card);display:flex;flex-direction:column;gap:8px}
.ak-chip{display:inline-flex;align-items:center;gap:6px;font-size:12px;padding:2px 4px 2px 10px;border-radius:99px;background:var(--brand-soft);color:var(--brand);align-self:flex-start}
.ak-chip button{border:0;background:transparent;color:inherit;cursor:pointer;font-size:14px;line-height:1;padding:0 4px;border-radius:99px}
.ak-in{display:flex;gap:8px;align-items:flex-end}
.ak-in textarea{flex:1;resize:none;min-height:40px;max-height:160px;padding:9px 11px;border:1px solid var(--border);border-radius:9px;background:var(--bg);color:var(--fg);font:inherit;line-height:1.4}
.ak-meta{display:flex;justify-content:space-between;font-size:11px;color:var(--mfg)}
.ak-sug{display:flex;flex-direction:column;gap:8px}
.ak-sug button{text-align:left;border:1px solid var(--border);background:var(--card);color:var(--fg);border-radius:9px;padding:9px 12px;cursor:pointer;font:inherit;font-size:13px}
.ak-sug button:hover{background:var(--accent)}
.ak-u{align-self:flex-end;max-width:85%;background:var(--muted);border-radius:12px 12px 2px 12px;padding:8px 12px;white-space:pre-wrap;word-break:break-word}
.ak-a{display:flex;flex-direction:column;gap:8px;max-width:100%}
.ak-md{line-height:1.55;word-break:break-word}.ak-md p{margin:0 0 8px}.ak-md p:last-child{margin-bottom:0}
.ak-md ul,.ak-md ol{margin:0 0 8px;padding-left:20px}.ak-md li{margin:2px 0}.ak-md h4{margin:8px 0 4px;font-size:14px}
.ak-md code{background:var(--muted);padding:1px 5px;border-radius:5px;font-size:12.5px}
.ak-tw{overflow:auto;border:1px solid var(--border);border-radius:9px}
.ak-tw table{border-collapse:collapse;width:100%;font-size:12.5px}.ak-tw th,.ak-tw td{padding:6px 9px;border-bottom:1px solid var(--border);text-align:left;vertical-align:top}
.ak-tw th{background:var(--muted);font-weight:600;white-space:nowrap}.ak-tw tr:last-child td{border-bottom:0}
.ak-tt{font-size:12px;font-weight:600;padding:6px 9px;border-bottom:1px solid var(--border)}
.ak-src{display:flex;flex-wrap:wrap;gap:6px;align-items:center;font-size:11.5px;color:var(--mfg)}
.ak-src span.c{border:1px solid var(--border);border-radius:99px;padding:1px 8px;background:var(--card)}
.ak-src span.c.x{color:var(--warn);border-color:var(--warn)}
.ak-act{display:flex;gap:4px;flex-wrap:wrap}
.ak-act button{border:1px solid transparent;background:transparent;color:var(--mfg);border-radius:7px;padding:2px 7px;cursor:pointer;font-size:12px}
.ak-act button:hover{background:var(--accent);color:var(--fg)}.ak-act button.on{border-color:var(--border);color:var(--fg);background:var(--muted)}
.ak-st{font-size:12.5px;color:var(--mfg);display:flex;align-items:center;gap:8px}
.ak-dot{width:6px;height:6px;border-radius:50%;background:var(--brand);animation:akp 1s infinite alternate}
@keyframes akp{from{opacity:.25}to{opacity:1}}
.ak-err{border:1px solid var(--bad);background:var(--bad-soft);color:var(--bad);border-radius:9px;padding:9px 12px;font-size:13px;display:flex;gap:10px;align-items:center;justify-content:space-between}
.ak-note{border:1px solid var(--border);background:var(--muted);border-radius:9px;padding:10px 12px;font-size:13px}
.ak-hist{display:flex;flex-direction:column;gap:4px}
.ak-hist .r{display:flex;gap:6px;align-items:center}
.ak-hist .r button.o{flex:1;text-align:left;border:1px solid var(--border);background:var(--card);color:var(--fg);border-radius:8px;padding:7px 10px;cursor:pointer;font:inherit;font-size:13px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.ak-sr{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap}
.ak-adm{font-size:12px;color:var(--mfg)}.ak-adm summary{cursor:pointer}.ak-adm .row{display:flex;gap:6px;align-items:center;margin-top:6px}
.ak-adm input{width:90px;height:28px;padding:0 8px;border:1px solid var(--border);border-radius:7px;background:var(--bg);color:var(--fg)}
`;
const SUG={
  dashboard:['Aaj kitne videos upload honge?','Is there any problem I should fix right now?','Summarize my dashboard in 3 points'],
  clips:['What is next in my upload queue?','Which clips failed this week, and why?','Last 7 days ke uploads ke views kitne hain?'],
  sources:['Which source gave the most clips?','Kaunse sources band hain ya error de rahe hain?','How many clips did each source upload?'],
  analytics:['How did my channel do in the last 7 days?','What are my top 5 videos by views?','Pichhle 24 ghante mein subscribers kitne badhe?'],
  alerts:['What problems need my attention right now?','Kya YouTube ne koi video hataya?','Explain my latest alert simply']};
const PAGE_NAME={dashboard:'Dashboard',clips:'Clips',sources:'Sources',analytics:'Analytics',viral:'Viral today',ideas:'Ideas',alerts:'Alerts',settings:'My channels',guide:'Setup guide'};
const TOOL={get_dashboard_summary:'Dashboard summary',get_upload_queue:'Upload queue',get_recent_uploads:'Recent uploads',get_failed_clips:'Failed clips',
  get_sources:'Sources',get_channel_analytics:'Channel analytics',get_alerts_and_problems:'Alerts & problems'};
const MAXQ=2000;
const S={open:false,cid:null,page:null,pageOff:false,busy:false,ac:null,status:null,lastQ:null,btn:null};
const E=(h)=>{const d=document.createElement('div');d.innerHTML=h.trim();return d.firstChild};
const q=(s)=>S.el.querySelector(s);

/* ---- Markdown (safe: everything is escaped first; only a few marks become HTML) ---- */
function inline(s){return s.replace(/`([^`]+)`/g,'<code>$1</code>').replace(/\*\*([^*]+)\*\*/g,'<b>$1</b>').replace(/(^|[^*])\*([^*\s][^*]*)\*/g,'$1<i>$2</i>')}
function md(src){
  const L=esc(src||'').split('\n'),out=[];let i=0;
  const isRow=l=>/^\s*\|.*\|\s*$/.test(l);
  while(i<L.length){const l=L[i];
    if(isRow(l)&&i+1<L.length&&/^\s*\|[\s:|-]+\|\s*$/.test(L[i+1])){const cells=r=>r.trim().replace(/^\||\|$/g,'').split('|').map(c=>inline(c.trim()));
      const h=cells(l);i+=2;const rows=[];while(i<L.length&&isRow(L[i])){rows.push(cells(L[i]));i++}
      out.push(`<div class="ak-tw"><table><thead><tr>${h.map(c=>`<th>${c}</th>`).join('')}</tr></thead><tbody>${rows.map(r=>`<tr>${r.map(c=>`<td>${c}</td>`).join('')}</tr>`).join('')}</tbody></table></div>`);continue}
    if(/^\s*[-*•]\s+/.test(l)){const it=[];while(i<L.length&&/^\s*[-*•]\s+/.test(L[i])){it.push(inline(L[i].replace(/^\s*[-*•]\s+/,'')));i++}out.push('<ul>'+it.map(x=>`<li>${x}</li>`).join('')+'</ul>');continue}
    if(/^\s*\d+[.)]\s+/.test(l)){const it=[];while(i<L.length&&/^\s*\d+[.)]\s+/.test(L[i])){it.push(inline(L[i].replace(/^\s*\d+[.)]\s+/,'')));i++}out.push('<ol>'+it.map(x=>`<li>${x}</li>`).join('')+'</ol>');continue}
    if(/^#{1,6}\s+/.test(l)){out.push('<h4>'+inline(l.replace(/^#{1,6}\s+/,''))+'</h4>');i++;continue}
    if(!l.trim()){i++;continue}
    const p=[];while(i<L.length&&L[i].trim()&&!isRow(L[i])&&!/^\s*([-*•]|\d+[.)]|#{1,6})\s+/.test(L[i])){p.push(inline(L[i]));i++}out.push('<p>'+p.join('<br>')+'</p>')}
  return out.join('')}
function table(b){return `<div class="ak-tw">${b.title?`<div class="ak-tt">${esc(b.title)}</div>`:''}<table><thead><tr>${(b.columns||[]).map(c=>`<th>${esc(c)}</th>`).join('')}</tr></thead><tbody>${(b.rows||[]).map(r=>`<tr>${r.map(c=>`<td>${esc(c)}</td>`).join('')}</tr>`).join('')}</tbody></table></div>`}
function srcChips(list){const l=(list||[]).filter(s=>s.name!=='show_table');if(!l.length)return '';
  return `<div class="ak-src"><span>Data looked up:</span>${l.map(s=>`<span class="c${s.error?' x':''}" title="${esc(JSON.stringify(s.args||{}))} · ${s.ms||0} ms">${esc(TOOL[s.name]||s.name)}${s.error==='no_access'?' · no access':s.error?' · not read':' · '+(s.rows||0)+' row'+(s.rows===1?'':'s')}</span>`).join('')}</div>`}

/* ---- the drawer ---- */
function build(){
  const st=document.createElement('style');st.textContent=CSS;document.head.appendChild(st);
  S.scrim=E('<div class="ak-scrim" id="ask-scrim"></div>');
  S.el=E(`<aside class="ak" id="ask-drawer" role="dialog" aria-modal="true" aria-labelledby="ak-title" aria-hidden="true">
    <div class="ak-h"><div class="tt"><h3 id="ak-title">Claude Assistant</h3><p>Answers from your live dashboard data</p></div>
      <button class="btn ghost sm" id="ak-hist-b" title="Earlier chats">History</button>
      <button class="btn ghost sm" id="ak-new" title="Start a new chat">New chat</button>
      <button class="btn ghost icon sm" id="ak-x" title="Close (Esc)" aria-label="Close">✕</button></div>
    <div class="ak-body" id="ak-body"></div>
    <div class="ak-sr" aria-live="polite" id="ak-live"></div>
    <div class="ak-f">
      <div id="ak-ctx"></div>
      <div class="ak-in"><textarea id="ak-q" rows="1" maxlength="${MAXQ}" placeholder="Ask about your uploads, views…" aria-label="Your question"></textarea>
        <button class="btn brand sm" id="ak-send" style="height:40px">Send</button><button class="btn outline sm hide" id="ak-stop" style="height:40px">Stop</button></div>
      <div class="ak-meta"><span id="ak-left"></span><span id="ak-count">0 / ${MAXQ}</span></div>
      <div id="ak-adm"></div>
    </div></aside>`);
  document.body.append(S.scrim,S.el);
  q('#ak-x').onclick=close;S.scrim.onclick=close;q('#ak-new').onclick=newChat;q('#ak-hist-b').onclick=history;
  const ta=q('#ak-q');
  ta.addEventListener('input',()=>{ta.style.height='auto';ta.style.height=Math.min(160,ta.scrollHeight)+'px';q('#ak-count').textContent=ta.value.length+' / '+MAXQ});
  ta.addEventListener('keydown',e=>{if(e.key==='Enter'&&!e.shiftKey&&!e.isComposing){e.preventDefault();send()}});
  q('#ak-send').onclick=()=>send();q('#ak-stop').onclick=stop;
  document.addEventListener('keydown',e=>{if(e.key==='Escape'&&S.open){e.preventDefault();close()}});
}
function curPage(){const n=document.querySelector('.nav.on[data-p]');return n?n.dataset.p:'dashboard'}
function ctxChip(){const p=S.pageOff?null:S.page;S.ctxPage=p;
  q('#ak-ctx').innerHTML=p&&PAGE_NAME[p]?`<span class="ak-chip">Page: ${esc(PAGE_NAME[p])}<button aria-label="Remove page context" title="Don't send the page">✕</button></span>`:'';
  const b=q('#ak-ctx button');if(b)b.onclick=()=>{S.pageOff=true;ctxChip()}}
function live(t){q('#ak-live').textContent=t}
function scroll(){const b=q('#ak-body');b.scrollTop=b.scrollHeight}
function welcome(){
  const b=q('#ak-body'),s=S.status||{};b.innerHTML='';
  if(s.available===false){b.append(E(`<div class="ak-note"><b>AI is not available right now.</b><br>Please try again later.</div>`));setInput(false);return}
  if(s.paused||s.remaining===0){b.append(E(`<div class="ak-note">${s.paused?'Ask Claude is paused until the 1st of next month: this month\'s AI budget is used up.':`You have used today's ${s.limit} AI questions. You can ask again tomorrow.`}</div>`));setInput(false);return}
  setInput(true);
  const list=SUG[S.page]||SUG.dashboard;
  b.append(E(`<div class="ak-note">Ask anything about <b>your own</b> uploads, queue, sources, views or alerts. Claude only reads your data — it never changes anything.</div>`));
  const g=E('<div class="ak-sug"></div>');list.forEach(t=>{const x=document.createElement('button');x.textContent=t;x.onclick=()=>send(t);g.append(x)});b.append(g);
}
function setInput(on){q('#ak-q').disabled=!on;q('#ak-send').disabled=!on}
function left(){const s=S.status||{};q('#ak-left').textContent=s.remaining!=null?`${s.remaining} question${s.remaining===1?'':'s'} left today`:''}
async function refreshStatus(){try{S.status=await api('/api/assistant/status')}catch(e){S.status=null}return S.status}
async function open(){
  S.open=true;S.page=curPage();S.pageOff=false;ctxChip();S.el.classList.add('on');S.scrim.classList.add('on');S.el.setAttribute('aria-hidden','false');
  await refreshStatus();left();if(!S.cid&&!S.busy)welcome();admin();setTimeout(()=>q('#ak-q').focus(),60)}
function close(){S.open=false;S.el.classList.remove('on');S.scrim.classList.remove('on');S.el.setAttribute('aria-hidden','true');if(S.busy)stop();if(S.btn)S.btn.focus()}
function newChat(){if(S.busy)stop();S.cid=null;welcome();q('#ak-q').focus()}
async function history(){
  const b=q('#ak-body');let rows;try{rows=await api('/api/assistant/conversations')}catch(e){toast(e.message,true);return}
  b.innerHTML='';const w=E('<div class="ak-hist"></div>');
  if(!rows.length)w.append(E('<div class="ak-note">No earlier chats yet.</div>'));
  rows.forEach(c=>{const r=E(`<div class="r"><button class="o" title="${esc(c.title||'')}">${esc(c.title||'Chat')}</button><button class="btn ghost icon sm" title="Delete this chat" aria-label="Delete chat">🗑</button></div>`);
    r.firstChild.onclick=()=>load(c.id);
    r.lastChild.onclick=async()=>{if(!confirm('Delete this chat?'))return;try{await api('/api/assistant/conversations/'+c.id,'DELETE');if(S.cid===c.id)S.cid=null;r.remove()}catch(e){toast(e.message,true)}};w.append(r)});
  b.append(w)}
async function load(id){
  let c;try{c=await api('/api/assistant/conversations/'+id)}catch(e){toast(e.message,true);return}
  S.cid=c.id;const b=q('#ak-body');b.innerHTML='';
  c.messages.forEach(m=>{if(m.role==='user'){b.append(userBubble(m.text));S.lastQ=m.text}else{const a=answerBox();fill(a,m.text,m.blocks,m.sources);finishBox(a,{message_id:m.id,stop_reason:m.stop_reason,can_continue:m.stop_reason==='max_tokens',feedback:m.feedback},S.lastQ)}});
  scroll()}
function userBubble(t){const d=document.createElement('div');d.className='ak-u';d.textContent=t;return d}
function answerBox(){const a=E(`<div class="ak-a"><div class="ak-st"><span class="ak-dot"></span><span>Looking up the data…</span></div><div class="ak-md"></div><div class="ak-blocks"></div><div class="ak-srcs"></div><div class="ak-act"></div></div>`);a._text='';a._src=[];a._blocks=[];return a}
function fill(a,text,blocks,src){a._text=text||'';a._blocks=blocks||[];a._src=src||[];
  a.querySelector('.ak-md').innerHTML=md(a._text);a.querySelector('.ak-blocks').innerHTML=a._blocks.map(table).join('');a.querySelector('.ak-srcs').innerHTML=srcChips(a._src)}
function status(a,t){const s=a.querySelector('.ak-st');if(!s)return;if(t){s.lastChild.textContent=t;s.style.display=''}else s.style.display='none'}
function finishBox(a,d,question){status(a,null);const act=a.querySelector('.ak-act');act.innerHTML='';
  const btn=(label,title,fn)=>{const b=document.createElement('button');b.textContent=label;b.title=title;b.onclick=fn;act.append(b);return b};
  if(d.stop_reason==='cancelled')a.querySelector('.ak-md').insertAdjacentHTML('beforeend','<p class="mut sm">Stopped.</p>');
  if(d.message_id){const up=btn('👍','Good answer',()=>fb(d.message_id,up.classList.contains('on')?0:1,up,dn)),dn=btn('👎','Bad answer',()=>fb(d.message_id,dn.classList.contains('on')?0:-1,up,dn));
    if(d.feedback===1)up.classList.add('on');if(d.feedback===-1)dn.classList.add('on')}
  btn('Copy','Copy the answer',async()=>{try{await navigator.clipboard.writeText(a._text);toast('Copied')}catch(e){prompt('Copy this text:',a._text)}});
  if(question)btn('Retry','Ask the same question again',()=>send(question));
  if(d.can_continue)btn('Continue','The answer was cut off — continue it',()=>send(null,true))}
async function fb(mid,v,up,dn){try{await api(`/api/assistant/messages/${mid}/feedback`,'POST',{value:v});up.classList.toggle('on',v===1);dn.classList.toggle('on',v===-1);if(v)toast('Thanks for the feedback')}catch(e){toast(e.message,true)}}
function errBox(a,msg,retry,question){status(a,null);const e=E(`<div class="ak-err"><span>${esc(msg)}</span></div>`);
  if(retry&&question){const b=document.createElement('button');b.className='btn outline sm';b.textContent='Retry';b.onclick=()=>{e.remove();send(question)};e.append(b)}
  a.append(e)}
function busy(on){S.busy=on;q('#ak-send').classList.toggle('hide',on);q('#ak-stop').classList.toggle('hide',!on);q('#ak-q').disabled=on}
function stop(){if(S.ac)S.ac.abort()}

async function send(text,resume){
  if(S.busy)return;const ta=q('#ak-q');const question=resume?'Continue':(text!=null?text:ta.value).trim();
  if(!question)return;if(question.length>MAXQ){toast(`At most ${MAXQ} characters`,true);return}
  const body=q('#ak-body');if(!S.cid)body.innerHTML='';else body.querySelectorAll('.ak-hist,.ak-sug').forEach(e=>e.remove());
  if(text==null&&!resume){ta.value='';ta.dispatchEvent(new Event('input'))}
  body.append(userBubble(question));const a=answerBox();body.append(a);scroll();S.lastQ=resume?S.lastQ:question;const asked=S.lastQ;
  busy(true);live('Looking up the data…');S.ac=new AbortController();let done=null,failed=false;
  const headers={'Content-Type':'application/json'};if(window.ME&&ME.tenant)headers['X-Copy']=String(ME.tenant);
  try{
    const r=await fetch('/api/assistant/query',{method:'POST',headers,body:JSON.stringify({question:resume?'':question,conversation_id:S.cid,page:S.ctxPage||null,resume:!!resume}),signal:S.ac.signal});
    if(r.status===401){location.href='/login';return}
    if(!r.ok){let m=r.statusText;try{m=(await r.json()).detail||m}catch(e){}errBox(a,m,false);failed=true;return}
    const rd=r.body.getReader(),dec=new TextDecoder();let buf='';
    for(;;){const {value,done:end}=await rd.read();if(end)break;buf+=dec.decode(value,{stream:true});let k;
      while((k=buf.indexOf('\n\n'))>=0){const raw=buf.slice(0,k);buf=buf.slice(k+2);let ev='message',data='';
        raw.split('\n').forEach(l=>{if(l.startsWith('event:'))ev=l.slice(6).trim();else if(l.startsWith('data:'))data+=l.slice(5).trim()});
        let d={};try{d=JSON.parse(data||'{}')}catch(e){continue}
        if(ev==='status'){if(d.conversation_id)S.cid=d.conversation_id;if(!a._text)status(a,d.text||'Looking up the data…')}
        else if(ev==='text_delta'){status(a,null);a._text+=d.text||'';a.querySelector('.ak-md').innerHTML=md(a._text);scroll()}
        else if(ev==='source'){a._src.push(d);a.querySelector('.ak-srcs').innerHTML=srcChips(a._src);status(a,'Looking up the data…')}
        else if(ev==='block'){a._blocks.push(d);a.querySelector('.ak-blocks').innerHTML=a._blocks.map(table).join('');scroll()}
        else if(ev==='done'){done=d;fill(a,d.text||a._text,a._blocks,a._src);if(d.remaining!=null&&S.status){S.status.remaining=d.remaining;left()}}
        else if(ev==='error'){failed=true;if(d.code==='limit'||d.code==='budget'){if(S.status){S.status.remaining=0;left()}}
          errBox(a,d.message||'Something went wrong.',d.retry||d.code==='api',asked)}}}
  }catch(e){if(e.name==='AbortError'){finishBox(a,{stop_reason:'cancelled'},asked);live('Stopped');return}
    errBox(a,'Network problem — check your internet and try again.',true,asked);failed=true}
  finally{busy(false);S.ac=null;scroll();if(!S.open)return;setTimeout(()=>q('#ak-q').focus(),30)}
  if(done){finishBox(a,done,asked);live('Answer ready')}else if(!failed){finishBox(a,{stop_reason:'cancelled'},asked)}
}

/* ---- Super Admin: the monthly cost cap ---- */
async function admin(){const box=q('#ak-adm');if(!(window.ME&&ME.role==='super'&&!ME.viewing)){box.innerHTML='';return}
  let a;try{a=await api('/api/admin/assistant')}catch(e){box.innerHTML='';return}
  box.innerHTML=`<details class="ak-adm"><summary>AI budget (Super Admin): customers $${(a.customers_spend_usd||0).toFixed(2)}${a.monthly_cap_usd?` of $${a.monthly_cap_usd} cap`:''} · all $${a.month_spend_usd.toFixed(2)} in ${esc(a.month)} · ${a.month_questions} questions${a.key_set?'':' · no API key set'}</summary>
    <div class="row">Monthly cap for customers (USD, 0 = none): <input id="ak-cap" type="number" min="0" step="1" value="${a.monthly_cap_usd}"><button class="btn sm" id="ak-cap-s">Save</button></div>
    <div style="margin-top:6px">Model ${esc(a.model)} · effort ${esc(a.effort)}. Per-account switch and daily limit: Users → Access (Ask Claude, AI questions per day).</div></details>`;
  q('#ak-cap-s').onclick=async()=>{try{await api('/api/admin/assistant','POST',{monthly_cap_usd:Number(q('#ak-cap').value)||0});toast('Saved');admin()}catch(e){toast(e.message,true)}}}

/* ---- start: show the button only when this account may use it ---- */
async function init(){
  for(let i=0;i<40&&!(window.ME&&ME.tenant);i++)await new Promise(r=>setTimeout(r,250));
  const b=document.getElementById('top-ask');if(!b)return;S.btn=b;
  const s=await refreshStatus();if(!s||!s.allowed){b.classList.add('hide');return}
  build();b.classList.remove('hide');b.onclick=()=>S.open?close():open();
}
if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',init);else init();
})();
