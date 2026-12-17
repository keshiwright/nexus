
"use strict";
const $=s=>document.querySelector(s);
const pages=["Overview","Group Chat","Task Board","Employees","Resources","Approvals"];
const icons=["⊞","#","▥","♙","◴","☑"];
const demos=["Happy path","One correction","QA escalation","Budget pause","Uncertain run","Dependencies"];
const esc=v=>String(v).replaceAll("&","&amp;").replaceAll("<","&lt;").replaceAll(">","&gt;").replaceAll('"',"&quot;");
const btn=(a,label,c="")=>`<button data-action="${a}" class="${c}">${label}</button>`;
const editor=$("#editor"), form=$("#create");
pages.push("Event Log");
icons.push("≡");
let model, project="", page=1, busy=false, generation=0;

async function api(path,options){
  const res=await fetch(path,options);
  const body=await res.json();
  if(!res.ok) throw Error(body);
  return body;
}
async function refresh(force=false){
  if(busy)return;
  const n=++generation;
  try{
    const data=await api("/state/"+project);
    if(n!==generation)return;
    if(!force && JSON.stringify(data)===JSON.stringify(model))return;
    $("#error").textContent=data.error||"";
    model=data;
    project=data.state?.plan.project||"~";
    $("#projects").innerHTML='<option value="~">Lobi · Workspace</option>'+data.projects.map(p=>`<option>${esc(p)}</option>`).join("");
    $("#projects").value=project;
    render();
  }catch(e){if(n===generation)$("#error").textContent=e.message;}
}
async function send(payload){
  if(busy||!model)return;
  busy=true;
  generation++;
  try{
    const result=await api("/command",{method:"POST",headers:{"Content-Type":"application/json","X-Nexus":model.key},
      body:JSON.stringify(payload)});
    project=result.project||"~";
    if(!payload.action){
      page=0;
      editor.close();
      form.reset();
      $("#tasks").replaceChildren();
    }
  }catch(e){
    $(editor.open?"#problem":"#error").textContent=e.message;
    return;
  }finally{busy=false;}
  await refresh(true);
  return true;
}
function scenarios(){
  return `<h2>Demo scenarios</h2><p>Choose a project to create, start planning, then review the plan.</p>
    <div class="grid">${demos.map((label,i)=>{
      const code="ABCDEF"[i];
      return btn("demo"+code,`<i>${code}</i>${label}<b>↗</b>`,"demo");
    }).join("")}</div>`;
}
function message(e){
  const t=esc(e.task||""), r=e.revision?" · "+esc(e.revision.slice(0,10)):"";
  const action={plan:"planning",implement:"implementation",approve:"QA review"}[e.action];
  return ({
    submitted:"Project submitted for planning.",
    admitted:`Started ${action} for ${t} · ${esc(e.effort)} effort`,
    settled:`Finished ${action} for ${t} · ${e.units} units`,
    "awaiting-owner":"Plan ready for Product Owner approval.",
    "owner-approved":"Product Owner approved the plan.",
    tested:`${t} · Tests ${e.passed?"passed":"failed"}`,
    reviewed:`${t} · ${e.approved?"Approved":"Rejected"} revision`,
    correction:`${t} · Correction ${e.cycle} requested`,
    accepted:`${t} accepted`, escalated:`${t} escalated to the owner`,
    blocked:`${t} blocked · ${esc(e.reason)}`,
    uncertain:`${t} · Reconciliation required. ${esc(e.reason||"")}`
  })[e.event]+r;
}
function feed(events){
  return events.map(e=>{
    const name=model.team[e.actor]?.name||(e.actor==="tests"?"Test Runner":"Workflow");
    return `<details><summary><i>${name[0]}</i><div><strong>${name}</strong> <span>#${e.seq} · ${esc(e.event)}</span>
      <div>${message(e)}</div></div></summary><pre>${esc(JSON.stringify(e,null,2))}</pre></details>`;
  }).join("");
}
function tasks(s,items){
  return items.map(t=>{
    const info=s.tasks[t.id];
    return `<article><strong>${esc(t.id)}</strong><p>Priority ${t.priority} · ${t.complex?"Complex":"Standard"} · Cycle ${info.cycle}</p>
      ${t.dependencies.length?"After "+esc(t.dependencies.join(", ")):""}
      <small>Requirements</small>${t.requirements.map(esc).join("<br>")}
      <small>Acceptance criteria</small>${t.criteria.map(esc).join("<br>")}
      ${info.revision?`<p>Revision ${esc(info.revision.slice(0,10))} · Tests ${info.test.passed?"passed":"failed"}</p>`:""}</article>`;
  }).join("");
}
function people(s){
  return Object.entries(model.team).map(([id,person])=>{
    const last=s.events.findLast(e=>e.actor===id);
    const status=({uncertain:"Uncertain",admitted:"Admitted"})[last?.event]||"Idle";
    return `<article><div class="row"><i>${person.name[0]}</i><strong>${person.name}</strong><span>${status}</span></div>
      <p>${person.role} · ${id}</p>${last?"Last event #"+last.seq+" · "+message(last):"No activity in this project"}</article>`;
  }).join("");
}
const total=(rows,k)=>rows.reduce((a,r)=>a+r[k],0);
function resources({budgets,attempts}){
  return budgets.map(b=>{
    const rows=attempts.filter(a=>!b.task||b.task===a.task);
    const charge=total(rows,"charge"), held=total(rows,"qa_hold");
    return `<article><div class="row"><strong>${esc(b.task||"Whole project")}</strong>${charge} charged · ${held} QA hold · ${b.amount} limit</div>
      <progress max="${b.amount||1}" value="${charge+held}"></progress>${b.amount-charge-held} units remaining</article>`;
  }).join("")+"<h2>Ledger attempts</h2>"+(attempts.map(a=>`<article>${esc(a.task)} · ${esc(a.actor)} · ${esc(a.action)} · ${esc(a.state)}
    <p>${esc(a.run.slice(0,10))} · ${a.charge} charged · ${a.qa_hold} held for QA</p>${a.usage?esc(JSON.stringify(a.usage)):"Usage unknown"}</article>`).join("")||"<p>No attempts yet</p>");
}

function content(s){
  if(!s)return `<h1>${pages[page]}</h1><div class="banner"><h2>Start your first workflow</h2>
    Create a project or try a demo to explore ${pages[page]}.</div>`+scenarios();
  const {plan,status,events}=s, list=plan.tasks;
  const waiting=status==="awaiting-owner", runnable=["planning","active","paused"].includes(status);
  const controls=model.running?btn("pause","Ⅱ Pause"):waiting&&page!==5?btn("review","Review plan →","primary"):
    runnable?btn("step","Single step")+btn("start",status==="paused"?"Retry":"▶ Start","primary"):"";
  const hint=({planning:"Plan tasks before owner review.",active:"Approved for simulated implementation and QA.",
    paused:"Resource pause · Check blocked events and budgets.",uncertain:"Frozen for manual reconciliation.",
    escalated:"Correction limit reached.",accepted:"All tasks accepted.","awaiting-owner":"Implementation requires owner approval."})[status];
  let html=`<div class="row"><h1>${pages[page]}</h1><div class="actions">${controls}</div></div>
    <div class="banner"><div class="row"><strong>${esc(plan.project)}</strong><em>${model.running?"Running · ":runnable&&status!=="paused"?"Stopped · ":""}${status}</em></div>
    <p>${esc(plan.objective)}</p>${hint}</div>`;
  if(page===0){
    const {attempts,budgets}=model.ledger;
    const done=list.filter(t=>s.tasks[t.id].stage==="accepted").length;
    html+=`<div class="grid stats"><article>Tasks accepted<h2>${done} / ${list.length}</h2></article>
      <article>Units charged<h2>${total(attempts,"charge")} / ${budgets.find(b=>!b.task)?.amount??"?"}</h2></article>
      <article>Workflow events<h2>${events.length}</h2></article></div>
      <div class="row"><h2>Recent activity</h2>${btn("chat","All events →")}</div>${feed(events.slice(-4))}${scenarios()}`;
  }
  if(page===6)html+="<p>Ordered workflow events · Select an event to inspect its data.</p>"+feed(events);
  if(page===2)html+='<div class="board">'+["plan","implement","approve","accepted","escalated"].map((stage,i)=>{
    const group=list.filter(t=>s.tasks[t.id].stage===stage);
    return i===4&&!group.length?"":`<div><h3>${["Planning","Implementation","QA review","Accepted","Escalated"][i]} · ${group.length}</h3>${tasks(s,group)}</div>`;
  }).join("")+"</div>";
  if(page===3)html+='<p>Project activity at the last committed step</p><div class="grid">'+people(s)+"</div>";
  if(page===4)html+="<h2>Budget and reservations</h2>"+resources(model.ledger);
  if(page===5)html+=`<h2>${s.owner_digest?"Approved plan":waiting?"Review frozen plan":"Plan pending"}</h2><pre>${esc(s.digest)}</pre>
    ${tasks(s,list)}${waiting?"<p>Approval covers this plan and up to two simulated corrections per task.</p>"+btn("approve","Approve this plan","primary"):""}`;
  return html;
}
function render(){
  $("#page").hidden=page===1;
  $("#chat").hidden=page!==1;
  $("nav").innerHTML=pages.map((p,i)=>btn("nav"+i,`<b>${icons[i]}</b>${p}${i===5&&model.state?.status==="awaiting-owner"?" •":""}`,i===page?"selected":"")).join("");
  const opened=[...document.querySelectorAll("details[open] span")].map(el=>el.textContent);
  renderChat();
  if(page===1)return;
  $("#page").innerHTML=content(model.state);
  document.querySelectorAll("details").forEach(el=>el.open=opened.includes(el.querySelector("span").textContent));
}
document.addEventListener("click",e=>{
  const a=e.target.closest("button")?.dataset.action;
  if(!a||!model)return;
  if(a.startsWith("demo"))return send({demo:a.at(-1)});
  if(a.startsWith("nav")||a==="review"||a==="chat"){
    page=a==="review"?5:a==="chat"?6:Number(a.at(-1));
    render();
    window.scrollTo(0,0);
  }else if(a==="approve"){
    const {digest,plan}=model.state;
    if(confirm("Approve "+plan.project+" · "+digest+" for simulated execution?"))send({action:a,project:plan.project,digest});
  }else send({action:a,project:model.state.plan.project});
});
$("#projects").onchange=e=>{if(!busy){project=e.target.value; refresh(true);}};
function addTask(){
  const field=$("#task").content.firstElementChild.cloneNode(true);
  field.querySelector("button").onclick=()=>{if($("#tasks").childElementCount>1)field.remove();};
  $("#tasks").append(field);
}
$("#add").onclick=addTask;
$("#close").onclick=()=>editor.close();
$("#new").onclick=()=>{
  if(!$("#tasks").children.length)addTask();
  $("#problem").textContent="";
  editor.showModal();
};
form.onsubmit=e=>{
  e.preventDefault();
  const tasks=[...form.querySelectorAll("fieldset")].map(f=>{
    const val=k=>f.elements.namedItem(k).value.trim();
    const lines=k=>val(k).split("\n").map(x=>x.trim()).filter(Boolean);
    return {id:val("id"),requirements:lines("requirements"),criteria:lines("criteria"),
      dependencies:val("dependencies").split(",").map(d=>d.trim()).filter(Boolean),
      priority:Number(val("priority")),complex:f.elements.namedItem("complex").checked};
  });
  send({project:form.elements.project.value,objective:form.elements.objective.value,budget:Number(form.elements.budget.value),tasks});
};
window.addEventListener("DOMContentLoaded",()=>refresh());
setInterval(refresh,900);
