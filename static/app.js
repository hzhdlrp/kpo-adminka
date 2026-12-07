'use strict';
const $ = (s, p=document) => p.querySelector(s);
const $$ = (s, p=document) => [...p.querySelectorAll(s)];
const THEME_KEY='defense-booking-theme';
function setTheme(theme){
  const dark=theme==='dark';
  document.documentElement.dataset.theme=dark?'dark':'light';
  const toggle=$('#theme-toggle');
  if(toggle){toggle.textContent=dark?'☀':'☾';toggle.setAttribute('aria-pressed',String(dark));toggle.setAttribute('aria-label',dark?'Включить светлую тему':'Включить тёмную тему');toggle.title=dark?'Светлая тема':'Тёмная тема'}
  const meta=$('meta[name="theme-color"]');if(meta)meta.content=dark?'#171a18':'#f5f4f0';
}
let savedTheme='light';try{savedTheme=localStorage.getItem(THEME_KEY)==='dark'?'dark':'light'}catch{}
setTheme(savedTheme);
$('#theme-toggle').onclick=()=>{const next=document.documentElement.dataset.theme==='dark'?'light':'dark';setTheme(next);try{localStorage.setItem(THEME_KEY,next)}catch{}};
const state = {user:null,slots:[],teachers:[],view:'all',week:null,day:null,users:[]};
const GROUPS=Array.from({length:8},(_,i)=>[1,2].map(n=>`${251+i}-${n}`)).flat();
const fmt = (ts, options) => new Intl.DateTimeFormat('ru-RU',{timeZone:'Europe/Moscow',...options}).format(new Date(ts*1000));
const esc = s => String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const dayKey = ts => {const d=new Date((ts+10800)*1000);return d.toISOString().slice(0,10)};
const dayTs = key => Date.parse(key+'T00:00:00+03:00')/1000;
const today = () => dayTs(dayKey(Date.now()/1000));
const monday = ts => ts-((new Date((ts+10800)*1000).getUTCDay()+6)%7)*86400;
let loginPoll=null, loginStarted=0, booking=null, editingSlot=null, toastTimer=null, confirmResolve=null, loading=false;

async function api(path,data){
  const res=await fetch(path,{method:data===undefined?'GET':'POST',credentials:'same-origin',headers:data===undefined?{}:{'Content-Type':'application/json'},body:data===undefined?undefined:JSON.stringify(data)});
  const type=res.headers.get('content-type')||'';
  if(!type.includes('application/json'))throw new Error(res.status===429?'Слишком много запросов. Подождите немного.':'Сервер временно недоступен. Попробуйте ещё раз.');
  const result=await res.json();
  if(!res.ok)throw new Error(result.error||'Не удалось выполнить запрос');
  return result;
}
function toast(message,error=false){const el=$('#toast');el.textContent=message;el.classList.toggle('error',error);el.hidden=false;clearTimeout(toastTimer);toastTimer=setTimeout(()=>el.hidden=true,6500)}
function isTeacher(){return ['teacher','admin'].includes(state.user?.role)}
function managing(s){return state.user&&(state.user.role==='admin'||s.teacher_id===state.user.id)}
function initials(name){return name.split(/\s+/).filter(Boolean).slice(0,2).map(n=>n[0]).join('').toUpperCase()}
function updateAccount(){
  const u=state.user;
  $('#name-notice').hidden=!u?.awaiting_full_name;
  $('#bookings-tab').hidden=!u;$('#teacher-tab').hidden=!isTeacher();$('#admin-tab').hidden=u?.role!=='admin';
  if(u){$('#account').innerHTML=`<span>${esc(u.name)}<span class="role">${{admin:'Администратор',teacher:'Ассистент',student:'Студент'}[u.role]}</span></span><button class="text-button" id="logout">Выйти</button>`;$('#logout').onclick=async()=>{try{await api('/api/logout',{});state.user=null;state.view='all';updateAccount();await switchView('all')}catch(e){toast(e.message,true)}}}
  else{$('#account').innerHTML='<button id="login" class="button dark">Войти через Telegram ↗</button>';$('#login').onclick=startLogin}
}
async function startLogin(){
  try{const r=await api('/api/auth/start',{});$('#bot-link').href=r.url;$('#login-code').textContent=r.code;$('#login-status').textContent='Ожидаем подтверждение… Ссылка действует 10 минут.';$('#login-dialog').showModal();clearInterval(loginPoll);loginStarted=Date.now();loginPoll=setInterval(checkLogin,2500)}catch(e){toast(e.message,true)}
}
async function checkLogin(){
  if(Date.now()-loginStarted>600000){clearInterval(loginPoll);$('#login-status').textContent='Ссылка истекла. Закройте окно и начните вход заново.';return}
  if(document.hidden)return;
  try{const r=await api('/api/auth/check',{});if(r.ready){clearInterval(loginPoll);$('#login-dialog').close();state.user=(await api('/api/me')).user;updateAccount();await load();toast('Вы вошли. Можно выбирать время!')}}catch(e){$('#login-status').textContent='Проверяем соединение…'}
}
function filteredSlots(){
  const teacher=$('#teacher-filter').value, group=$('#group-filter').value;
  return state.slots.filter(s=>(!teacher||s.teacher_id===Number(teacher))&&(!group||!s.groups?.length||s.groups.includes(group))&&(state.view!=='bookings'||s.mine)&&(state.view!=='teacher'||s.teacher_id===state.user?.id));
}
function render(){
  $('#week-title').textContent=fmt(state.week,{day:'numeric',month:'short'})+' — '+fmt(state.week+6*86400,{day:'numeric',month:'short',year:'numeric'});
  $('#add-slot').hidden=!isTeacher();
  const slots=filteredSlots();
  $('#calendar').innerHTML=Array.from({length:7},(_,i)=>{
    const day=state.week+i*86400, daySlots=slots.filter(s=>dayKey(s.starts)===dayKey(day));
    const available=daySlots.filter(s=>!s.occupied&&!s.closed).length;
    return `<button class="day ${day===state.day?'selected':''} ${day===today()?'today':''}" data-day="${day}" aria-pressed="${day===state.day}"><span class="day-name">${esc(fmt(day,{weekday:'short'}))}</span><span class="day-number">${fmt(day,{day:'numeric'})}</span><span class="day-markers">${daySlots.slice(0,6).map(s=>`<i class="dot ${s.mine?'mine':s.occupied||s.closed?'booked':'free'}"></i>`).join('')}</span><span class="day-total">${state.view==='teacher'?daySlots.length+' слотов':available?'свободно '+available:daySlots.length?'нет свободных':'нет слотов'}</span></button>`;
  }).join('');
  $$('.day').forEach(b=>b.onclick=()=>{state.day=Number(b.dataset.day);render()});
  $('#day-title').textContent=fmt(state.day,{weekday:'long',day:'numeric',month:'long'});
  const selected=slots.filter(s=>dayKey(s.starts)===dayKey(state.day));
  $('#slot-count').textContent=selected.length?selected.length+' слотов · по 20 минут':'';
  $('#slots').innerHTML=selected.length?selected.map(slotCard).join(''):`<div class="empty"><strong>${state.view==='bookings'?'На этот день записей нет':'Пока нет слотов на этот день'}</strong>${state.view==='teacher'?'Добавьте удобное время с помощью кнопки «Добавить слоты».':'Выберите другой день или ассистента.'}</div>`;
  $$('[data-book]').forEach(b=>b.onclick=()=>openBooking(Number(b.dataset.book)));
  $$('[data-cancel]').forEach(b=>b.onclick=()=>changeSlot(Number(b.dataset.cancel),'cancel'));
  $$('[data-name]').forEach(b=>b.onclick=openFullName);
  $$('[data-delete]').forEach(b=>b.onclick=()=>changeSlot(Number(b.dataset.delete),'delete'));
  $$('[data-edit-groups]').forEach(b=>b.onclick=()=>openGroupsEditor(Number(b.dataset.editGroups)));
}
function slotCard(s){
  const available=!s.occupied&&!s.closed;
  const label=s.mine?'Ваша запись':s.occupied?'Занято':s.closed?'Запись закрыта':'Запись открыта';
  const nick=s.student_username?'@'+s.student_username:s.student_id?'ID '+s.student_id:'';
  let detail='';
  if(s.student_id)detail=`<div class="detail">${s.full_name?'<strong>'+esc(s.full_name)+'</strong><br>':'<span class="muted">ФИО пока не указано</span><br>'}${esc(s.student_name)}${nick?'<br>'+(s.student_username?`<a href="https://t.me/${encodeURIComponent(s.student_username)}" target="_blank" rel="noopener noreferrer">${esc(nick)} ↗</a>`:esc(nick)):''}${s.repository?`<br><a href="${esc(s.repository)}" target="_blank" rel="noopener noreferrer">Открыть репозиторий ↗</a>`:''}</div>`;
  const cutoff=fmt(s.starts-s.min_hours*3600,{day:'numeric',month:'short',hour:'2-digit',minute:'2-digit'});
  const groups=s.groups?.length?`<div class="group-tags">${s.groups.map(g=>`<span class="group-tag">${esc(g)}</span>`).join('')}</div>`:'<div class="group-tags"><span class="group-tag universal">Все группы</span></div>';
  const teacherIndex=state.teachers.findIndex(teacher=>teacher.id===s.teacher_id);
  const tint=teacherIndex<0?'':'assistant-card-'+(teacherIndex%8);
  return `<article class="slot ${tint} ${s.occupied?'occupied':''} ${s.mine?'is-mine':''}"><div class="slot-top"><span class="slot-time">${fmt(s.starts,{hour:'2-digit',minute:'2-digit'})} <span class="muted">—</span> ${fmt(s.starts+1200,{hour:'2-digit',minute:'2-digit'})}</span><span class="badge ${s.occupied?'status-occupied':s.closed?'status-closed':'status-open'}">${label}</span></div><div class="teacher"><span class="avatar">${esc(initials(s.teacher_name))}</span><span>${esc(s.teacher_name)}</span></div>${groups}<p class="small muted">Запись до ${esc(cutoff)} МСК · за ${esc(s.min_hours)} ч.</p>${detail}<div class="slot-actions">${available&&state.user?.id!==s.teacher_id?`<button class="button dark" data-book="${s.id}">Записаться →</button>`:''}${s.mine&&!s.full_name?'<button class="button dark" data-name>Указать ФИО</button>':''}${s.occupied&&(s.mine||managing(s))?`<button class="button" data-cancel="${s.id}">Отменить запись</button>`:''}${managing(s)?`<button class="button" data-edit-groups="${s.id}">Изменить группы</button>`:''}${!s.occupied&&managing(s)?`<button class="button" data-delete="${s.id}">Удалить слот</button>`:''}</div></article>`;
}
function renderGroupPicker(container, selected){
  $(container).innerHTML=GROUPS.map(g=>`<label class="group-choice"><input type="checkbox" value="${g}" ${selected.includes(g)?'checked':''}><span>${g}</span></label>`).join('');
}
function openGroupsEditor(id){
  editingSlot=state.slots.find(s=>s.id===id);
  if(!editingSlot)return;
  const form=$('#edit-groups-form');form.reset();$('.form-error',form).textContent='';
  renderGroupPicker('#edit-groups',editingSlot.groups||[]);
  $('#edit-universal').checked=!editingSlot.groups?.length;
  $('#edit-universal').dispatchEvent(new Event('change'));
  $('#edit-groups-dialog').showModal();
}
async function load(){
  const teacher=$('#teacher-filter').value;
  const r=await api('/api/slots?from='+state.week+'&to='+(state.week+7*86400));state.slots=r.slots;state.teachers=r.teachers;
  $('#teacher-filter').innerHTML='<option value="">Все ассистенты</option>'+r.teachers.map(t=>`<option value="${t.id}">${esc(t.name)}</option>`).join('');
  if($('#group-filter').options.length===1){$('#group-filter').innerHTML='<option value="">Все группы</option>'+GROUPS.map(g=>`<option value="${g}">${g}</option>`).join('');renderGroupPicker('#create-groups',GROUPS)}
  if(r.teachers.some(t=>String(t.id)===teacher))$('#teacher-filter').value=teacher;
  $('#teacher-filter').hidden=state.view==='teacher';render();
}
async function switchView(view){
  state.view=view;$$('.tab').forEach(b=>b.classList.toggle('active',b.dataset.view===view));$('#schedule').hidden=view==='admin';$('#admin').hidden=view!=='admin';
  try{if(view==='admin'){state.users=(await api('/api/users')).users;renderUsers()}else await load()}catch(e){toast(e.message,true)}
}
function renderUsers(){
  const search=$('#user-search').value.toLowerCase().replace(/^@/,'');
  const users=state.users.filter(u=>(u.name+' '+u.username+' '+u.id).toLowerCase().includes(search));
  $('#users').innerHTML=users.length?users.map(u=>`<div class="user-row"><div class="user-info"><span class="avatar">${esc(initials(u.name))}</span><span>${esc(u.name)}<small>${u.username?'@'+esc(u.username):'Telegram ID '+u.id} · ${{admin:'Администратор',teacher:'Ассистент',student:'Студент'}[u.role]}</small></span></div>${u.role==='admin'?'<span class="muted small">Администратор</span>':`<button class="button ${u.role==='student'?'dark':''}" data-role="${u.id}" data-value="${u.role==='student'?'teacher':'student'}">${u.role==='student'?'Сделать ассистентом':'Убрать доступ'}</button>`}</div>`).join(''):'<div class="empty">Пока никого нет. Пользователь появится здесь после входа через Telegram.</div>';
  $$('[data-role]').forEach(b=>b.onclick=async()=>{const target=state.users.find(u=>u.id===Number(b.dataset.role));if(!await ask('Изменить доступ?',`${target.name} получит роль «${b.dataset.value==='teacher'?'Ассистент':'Студент'}».`))return;b.disabled=true;try{await api('/api/users/role',{id:target.id,role:b.dataset.value});state.users=(await api('/api/users')).users;renderUsers();toast('Доступ обновлён')}catch(e){toast(e.message,true);b.disabled=false}});
}
function openBooking(id){if(!state.user)return startLogin();booking=state.slots.find(s=>s.id===id);$('#booking-summary').innerHTML=`<strong>${esc(fmt(booking.starts,{weekday:'long',day:'numeric',month:'long'}))}</strong><br>${fmt(booking.starts,{hour:'2-digit',minute:'2-digit'})}–${fmt(booking.starts+1200,{hour:'2-digit',minute:'2-digit'})} МСК<br>${esc(booking.teacher_name)}`;$('#book-form').reset();$('#book-form').elements.full_name.value=state.user.full_name||'';const choices=booking.groups||[];$('#book-group-wrap').hidden=!choices.length;$('#book-group').innerHTML=choices.map(g=>`<option value="${g}">${g}</option>`).join('');$('#book-group').required=Boolean(choices.length);$('#book-form .form-error').textContent='';$('#book-dialog').showModal()}
function openFullName(){const f=$('#name-form');f.reset();f.elements.full_name.value=state.user?.full_name||'';$('.form-error',f).textContent='';$('#name-dialog').showModal()}
$('#name-notice-button').onclick=openFullName;
$('#name-form').onsubmit=async e=>{e.preventDefault();const f=e.target,b=$('button[type=submit]',f);b.disabled=true;$('.form-error',f).textContent='';try{await api('/api/profile/name',{full_name:new FormData(f).get('full_name')});state.user=(await api('/api/me')).user;updateAccount();$('#name-dialog').close();await load();toast('ФИО сохранено. Ваша запись и время защиты сохранены.')}catch(err){$('.form-error',f).textContent=err.message}finally{b.disabled=false}};
function ask(title,text){$('#confirm-title').textContent=title;$('#confirm-text').textContent=text;$('#confirm-dialog').showModal();return new Promise(resolve=>confirmResolve=resolve)}
function resolveConfirm(value){$('#confirm-dialog').close();if(confirmResolve){confirmResolve(value);confirmResolve=null}}
async function changeSlot(id,action){if(!await ask(action==='delete'?'Удалить слот?':'Отменить запись?',action==='delete'?'Это время исчезнет из расписания.':'Студент и ассистент получат уведомление в Telegram. Слот снова освободится, если срок записи ещё не истёк.'))return;try{await api('/api/slots/'+action,{id});await load();toast(action==='delete'?'Слот удалён':'Запись отменена')}catch(e){toast(e.message,true);await load()}}
function createPreview(){const f=$('#create-form'),d=new FormData(f),start=Date.parse(d.get('date')+'T'+d.get('time')+':00+03:00')/1000,count=Number(d.get('count'));$('#create-preview').textContent=Number.isFinite(start)&&count>0?`${count} × 20 минут: ${fmt(start,{hour:'2-digit',minute:'2-digit'})}–${fmt(start+count*1200,{hour:'2-digit',minute:'2-digit'})} МСК. Каждый слот доступен для отдельной записи.`:''}
$$('[data-close]').forEach(b=>b.onclick=()=>b.closest('dialog').close());
$('#login-dialog').addEventListener('close',()=>clearInterval(loginPoll));
$('#confirm-no').onclick=()=>resolveConfirm(false);$('#confirm-yes').onclick=()=>resolveConfirm(true);$('#confirm-dialog').addEventListener('cancel',e=>{e.preventDefault();resolveConfirm(false)});
$$('.tab').forEach(b=>b.onclick=()=>switchView(b.dataset.view));
$('#prev').onclick=()=>moveWeek(-1);$('#next').onclick=()=>moveWeek(1);$('#today').onclick=()=>{state.day=today();state.week=monday(state.day);safeLoad()};
function moveWeek(direction){state.week+=direction*7*86400;state.day+=direction*7*86400;safeLoad()}
async function safeLoad(){try{await load()}catch(e){toast(e.message,true)}}
$('#teacher-filter').onchange=render;$('#group-filter').onchange=render;$('#user-search').oninput=renderUsers;
$('#add-slot').onclick=()=>{const f=$('#create-form');f.elements.date.value=dayKey(Math.max(state.day,today()));f.elements.date.min=dayKey(today());$('#create-universal').checked=true;$('#create-universal').dispatchEvent(new Event('change'));$('.form-error',f).textContent='';createPreview();$('#create-dialog').showModal()};
$('#create-form').oninput=createPreview;
$('#create-universal').onchange=e=>{$$('#create-groups input').forEach(input=>input.disabled=e.target.checked)};
$('#edit-universal').onchange=e=>{$$('#edit-groups input').forEach(input=>input.disabled=e.target.checked)};
$('#create-form').onsubmit=async e=>{e.preventDefault();const f=e.target,d=new FormData(f),button=$('button[type=submit]',f);button.disabled=true;$('.form-error',f).textContent='';try{const start=Date.parse(d.get('date')+'T'+d.get('time')+':00+03:00')/1000,groups=$('#create-universal').checked?[]:$$('#create-groups input:checked').map(i=>i.value);if(!$('#create-universal').checked&&!groups.length)throw new Error('Выберите хотя бы одну группу или отметьте «Для всех групп».');await api('/api/slots/create',{starts:Array.from({length:Number(d.get('count'))},(_,i)=>start+i*1200),min_hours:Number(d.get('min_hours')),groups});state.day=dayTs(d.get('date'));state.week=monday(state.day);$('#create-dialog').close();await load();toast('Слоты добавлены в календарь')}catch(err){$('.form-error',f).textContent=err.message}finally{button.disabled=false}};
$('#edit-groups-form').onsubmit=async e=>{e.preventDefault();if(!editingSlot)return;const f=e.target,button=$('button[type=submit]',f),groups=$('#edit-universal').checked?[]:$$('#edit-groups input:checked').map(i=>i.value);button.disabled=true;$('.form-error',f).textContent='';try{if(!$('#edit-universal').checked&&!groups.length)throw new Error('Выберите хотя бы одну группу или отметьте «Для всех групп».');await api('/api/slots/groups',{id:editingSlot.id,groups});$('#edit-groups-dialog').close();editingSlot=null;await load();toast('Группы слота обновлены')}catch(err){$('.form-error',f).textContent=err.message}finally{button.disabled=false}};
$('#book-form').onsubmit=async e=>{e.preventDefault();const f=e.target,b=$('button[type=submit]',f);b.disabled=true;$('.form-error',f).textContent='';try{await api('/api/slots/book',{id:booking.id,repository:new FormData(f).get('repository'),full_name:new FormData(f).get('full_name'),...(booking.groups?.length?{group:$('#book-group').value}:{})});$('#book-dialog').close();state.user=(await api('/api/me')).user;updateAccount();await load();toast('Вы записаны! Подтверждение придёт в Telegram.')}catch(err){$('.form-error',f).textContent=err.message;safeLoad()}finally{b.disabled=false}};
async function refresh(){if(document.hidden||loading||$$('dialog[open]').length)return;loading=true;try{const u=(await api('/api/me')).user;if(JSON.stringify(u)!==JSON.stringify(state.user)){state.user=u;updateAccount();if(state.view==='admin'&&u?.role!=='admin'||state.view==='teacher'&&!isTeacher()||state.view==='bookings'&&!u)await switchView('all')}if(state.view!=='admin')await load()}catch(e){/* keep last calendar on transient network error */}finally{loading=false}}
document.addEventListener('visibilitychange',()=>{if(!document.hidden){if($('#login-dialog').open)checkLogin();else refresh()}});
(async()=>{state.day=today();state.week=monday(state.day);try{state.user=(await api('/api/me')).user;updateAccount();await load()}catch(e){$('#slots').innerHTML='<div class="empty"><strong>Не удалось загрузить расписание</strong>Обновите страницу, чтобы попробовать ещё раз.</div>';toast(e.message,true)}setInterval(refresh,30000)})();
