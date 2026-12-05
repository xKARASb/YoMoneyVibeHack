const el = id => document.getElementById(id);
const esc = value => String(value).replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const fmt = (date, options) => new Date(date).toLocaleString("ru-RU",{timeZone:"Europe/Moscow",...options});
const time = value => fmt(value,{hour:"2-digit",minute:"2-digit"});
let run = location.pathname.split("/")[2], state, selected = 15, busy = false;
async function api(path,method="GET"){
  const res=await fetch(path,{method,cache:"no-store"});
  if(!res.ok)throw Error((await res.json()).detail || "Не удалось загрузить расписание");
  return res.json();
}
function render(){
  const s=state, item=s.slots.find(x=>x.hour===selected);
  el("date").textContent=fmt(s.date+"T12:00:00+03:00",{day:"numeric",month:"long"});
  el("master").textContent=s.master;
  el("slots").innerHTML=s.slots.map(x=>`<button class="row ${x.client?"":"free"} ${selected===x.hour?"selected":""}" aria-pressed="${selected===x.hour}" data-hour="${x.hour}"><strong>${x.hour}:00</strong>${esc(x.client || "Свободно · 45 мин")}<span>›</span></button>`).join("");
  el("detail").innerHTML=`<small>${selected}:00 — ${selected}:45</small><h3>${esc(item.client || "Свободное окно")}</h3><p>Мужская стрижка<br><small>45 минут · 2 400 ₽</small></p>`+
    (selected===15 && !s.case?'<button id="cancel" class="action cancel">Отменить запись</button>':"");
  el("people").innerHTML=s.requests.map(p=>`<div class="person"><span class="avatar">${esc(p.name[0])}</span><div><b>${esc(p.name)}</b><small>Хочет с ${time(p.earliest)} до ${time(p.latest)}</small><small>Запрос в ${time(p.requested_at)}</small><a href="/studio/${encodeURIComponent(run)}/client/${encodeURIComponent(p.client_id)}" target="_blank" rel="noopener">От лица клиента ↗</a></div></div>`).join("");
  let events=s.case?[`Отмена записи · ${esc(s.cancelled)}`,`Агент отправил приглашения · ${s.requests.filter(p=>p.dialogue).length}`]:["Денис записан на 15:00"];
  if(s.payment==="pending")events.push("Ссылка выдана · ожидание оплаты");
  if(s.winner)events.push(`${s.status==="rebooked"?"Запись перенесена":"Учебная оплата"} · ${esc(s.winner)}`);
  if(s.status==="refund")events.push("Требуется возврат");
  if(s.status==="expired")events.push("Срок предложения вышел");
  el("events").innerHTML=events.map(e=>`<div class="event">${e}</div>`).join("")+
    s.requests.filter(p=>p.dialogue).map(p=>`<a class="chat" target="_blank" rel="noopener" href="/chat/${encodeURIComponent(p.dialogue)}">Чат · ${esc(p.name)} ↗</a> `).join("");
}
async function refresh(){ const s=await api("/api/studio/"+run); if(JSON.stringify(s)!==JSON.stringify(state)){state=s;render();} }
async function start(){run=(await api("/api/studio","POST")).id;history.replaceState(null,"","/studio/"+run);state=null;selected=15;await refresh();}
async function act(fn){if(busy)return;busy=true;try{await fn();el("error").textContent="";}catch(e){el("error").textContent=e.message;}finally{busy=false;}}
el("slots").onclick=e=>{const b=e.target.closest("[data-hour]");if(b){selected=Number(b.dataset.hour);render();}};
el("detail").onclick=e=>{if(e.target.id==="cancel")act(async()=>{e.target.disabled=true;try{await api("/api/studio/"+run+"/cancel","POST");await refresh();}finally{e.target.disabled=false;}});};
el("new").onclick=()=>act(start);
function nav(){document.querySelectorAll("nav a").forEach(a=>a.classList.toggle("active",a.hash===(location.hash||"#schedule")));}
onhashchange=nav;nav();act(run?refresh:start);
setInterval(()=>{if(run&&!document.hidden)act(refresh);},4000);
