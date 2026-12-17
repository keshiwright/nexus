
"use strict";
const stream=$("#stream"), draft=$("#draft"), chat=$("#chat");
const channels={umum:"Umum",engineering:"Engineering",santai:"Santai"};
const workers={owner:{name:"Lu",role:"Product Owner"},tests:{name:"Test Runner",role:"Worker"},
  scheduler:{name:"Scheduler",role:"Worker"}};
const person=id=>model.team[id]||workers[id];
const avatar=id=>`<i class="avatar ${id}">${id==="owner"?"PO":person(id).name[0]}</i>`;
const roomName=id=>channels[id]?"# "+channels[id]:person(id).name;
const drafts=new Map();
let room="umum", activeKey="", parent=null, messages=[], unread=0;
const readKey=id=>"nexus.read."+JSON.stringify([model.state?.plan.project||"",id]);
const nearBottom=()=>stream.scrollHeight-stream.scrollTop-stream.clientHeight<55;
const jump=()=>{stream.scrollTop=stream.scrollHeight;markRead();};
function markRead(){
  if(page!==1||document.hidden||!nearBottom())return;
  const last=messages.at(-1);
  if(last && Number(localStorage.getItem(activeKey))<last.id){
    localStorage.setItem(activeKey,last.id);
    drawRooms();
  }
  $("#latest").hidden=true;
}
function drawRooms(){
  unread=0;
  const button=id=>{
    const seen=Number(localStorage.getItem(readKey(id)));
    const count=model.messages.filter(m=>m.room===id&&m.id>seen&&m.actor!=="owner").length;
    unread+=count;
    return `<button data-room="${id}" class="${id===room?"selected":""}">${channels[id]?"# "+channels[id]:avatar(id)+person(id).name}
      ${count?`<sup>${count}</sup>`:""}</button>`;
  };
  $("#rooms").innerHTML="<small>Channels</small>"+Object.keys(channels).map(button).join("")+
    "<small>Direct messages</small>"+Object.keys(model.team).map(button).join("");
  const nav=$('[data-action="nav1"]');
  if(nav){
    nav.querySelector("sup")?.remove();
    if(unread)nav.insertAdjacentHTML("beforeend",`<sup>${unread}</sup>`);
  }
}
function preview(m){
  return `<button type="button" class="preview" data-jump="${m.id}">${person(m.actor).name} · ${esc(m.body.slice(0,90))}</button>`;
}
function showReply(){
  const target=messages.find(m=>m.id===parent);
  $("#quote").innerHTML=target?preview(target)+'<button type="button" data-cancel="1" aria-label="Batal balas">×</button>':"";
}
function bubble(m,byId){
  const own=m.actor==="owner", p=person(m.actor);
  const time=new Date(m.sent).toLocaleString("id-ID",{day:"numeric",month:"short",hour:"2-digit",minute:"2-digit"});
  const reactions=model.reactions.map(emoji=>`<button data-emoji="${emoji}" aria-pressed="${m.reactions.includes(emoji)}">${emoji}</button>`).join("");
  return `<div id="m${m.id}" data-mid="${m.id}" class="line ${own?"own":""}">${avatar(m.actor)}
    <div class="bubble"><div class="meta"><strong>${p.name}</strong> ${p.role} ${own?"":m.live?"· Live":"· Simulasi"} <time>${time}</time></div>
      ${m.parent?preview(byId.get(m.parent)):""}
      <div class="body">${esc(m.body).replace(/@(Mira|Theo|Dana|Quinn|Sam|Robin)\b/gi,"<mark>$&</mark>")}</div>
      ${m.live?`<div class="meta">${m.pending?"Mengetik…":m.usage?
        `Token masuk ${m.usage.input_tokens??"?"} · keluar ${m.usage.output_tokens??"?"} · cache ${m.usage.cached_tokens??"?"} · penalaran ${m.usage.reasoning_tokens??"?"}`:"Penggunaan tidak diketahui"}</div>`:""}
      <div class="toolbar"><button data-reply="1">Balas</button>${reactions}</div>
    </div></div>`;
}
function renderChat(){
  const {mode,blocker}=model.conversation;
  $(".notice").textContent=mode==="mock"?"● Mock · Live Conversation terkunci · "+blocker:
    "● Live Conversation · Workflow tetap simulasi";
  drawRooms();
  if(page!==1){activeKey="";return;}
  const key=readKey(room), changed=activeKey!==key;
  const bottom=nearBottom(), top=stream.scrollTop;
  const old=messages.at(-1)?.id;
  if(changed){
    activeKey=key;
    draft.value=drafts.get(key)?.text||"";
    parent=drafts.get(key)?.parent||null;
    $("#mentions").hidden=true;
  }
  messages=model.messages.filter(m=>m.room===room);
  const byId=new Map(messages.map(m=>[m.id,m]));
  const hint=channels[room]?"Mention hingga 3 rekan atau ketik /help":person(room).role;
  $("#topic").innerHTML=`<div><strong>${roomName(room)}</strong><span>${hint}</span></div>`+
    (model.state?btn(model.state.status==="awaiting-owner"?"review":"nav0",model.state.status==="awaiting-owner"?"Review plan →":"Overview →"):btn("nav0","Coba demo →"));
  draft.placeholder="Pesan ke "+roomName(room);
  showReply();
  stream.innerHTML=messages.map(m=>bubble(m,byId)).join("")||
    `<div class="welcome"><i>${channels[room]?"#":person(room).name[0]}</i><h2>${roomName(room)}</h2>
    <p>${channels[room]?"Mention hingga 3 rekan atau pilih Direct messages.":person(room).role}</p>
    <div>${["Halo!","/status","/budget","/help"].map(x=>`<button data-prompt="${x}">${x}</button>`).join("")}</div></div>`;
  if(changed||bottom)jump();
  else{
    stream.scrollTop=top;
    if(old!==messages.at(-1)?.id)$("#latest").hidden=false;
  }
}
function saveDraft(){drafts.set(activeKey,{text:draft.value,parent});}
function payload(action){return {action,room,project:model.state?.plan.project||""};}
stream.addEventListener("scroll",markRead);
document.addEventListener("visibilitychange",markRead);
$("#latest").onclick=jump;
chat.addEventListener("click",e=>{
  const button=e.target.closest("button");
  if(!button||busy)return;
  const d=button.dataset, mid=Number(button.closest(".line")?.dataset.mid);
  if(d.room){room=d.room;renderChat();return;}
  if(d.emoji)return send({...payload("react"),parent:mid,emoji:d.emoji});
  if(d.jump)return $("#m"+d.jump).scrollIntoView({block:"center"});
  if(d.reply||d.cancel){parent=d.reply?mid:null;showReply();}
  else if(d.prompt)draft.value=d.prompt;
  else if(d.name){
    draft.value=draft.value.replace(/@$/,"")+"@"+d.name+" ";
    $("#mentions").hidden=true;
  }else return;
  saveDraft();
  draft.focus();
});
function mentions(show){
  $("#mentions").hidden=!show;
  $("#mentions").innerHTML=Object.values(model.team).map(p=>`<button type="button" data-name="${p.name}">@${p.name}</button>`).join("");
}
$("#mention").onclick=()=>mentions($("#mentions").hidden);
draft.oninput=()=>{saveDraft();mentions(draft.value.endsWith("@"));};
draft.onkeydown=e=>{
  if(e.key==="Enter"&&!e.shiftKey&&!e.isComposing){e.preventDefault();$("#composer").requestSubmit();}
};
$("#composer").onsubmit=async e=>{
  e.preventDefault();
  if(busy||!draft.value.trim())return;
  const key=activeKey;
  draft.readOnly=true;
  const sent=await send({...payload("message"),text:draft.value,parent});
  draft.readOnly=false;
  if(sent){
    drafts.delete(key);
    if(activeKey===key){
      parent=null;draft.value="";showReply();mentions(false);jump();draft.focus();
    }
  }
};
