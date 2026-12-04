const defaults = {
  homeName: 'ESTRELLA', awayName: 'VISITA', homeScore: '--', awayScore: '--',
  homeLogo: '', awayLogo: '', eventLogo: '', period: '--', clock: '--:--', shotClock: '',
  tournament: 'CLUB ESTRELLA', category: '',
};
const liveKeys = ['clock','homeScore','awayScore','period'];
const params = new URLSearchParams(location.search);
const liveMode = params.get('live') !== '0';
const storageKey = 'club-estrella-settings-v1';
function savedSettings() { try { return JSON.parse(localStorage.getItem(storageKey) || '{}'); } catch { return {}; } }
const state = {...defaults, ...savedSettings()};
for (const [key,value] of params) if (key in defaults && (!liveMode || !liveKeys.includes(key))) state[key] = value;
if (liveMode) for (const key of liveKeys) state[key] = defaults[key];
let lastFeed = null, lastEvent = 0, polling = false;
let remoteMonitorsActive = false, lastLocalEvent = 0;
let programStream=null;
let gameStatusHoldUntil=0; // un mensaje de error del video fluido queda visible unos segundos

function render() {
  document.querySelectorAll('[data-bind]').forEach(node => {
    const value = state[node.dataset.bind] || '';
    if (node.textContent !== value) node.textContent = value;
  });
  document.querySelectorAll('[data-logo]').forEach(img => {
    const value = state[img.dataset.logo] || '';
    img.hidden = !value;
    if (value && img.getAttribute('src') !== value) img.src = value;
    const holder=img.closest('.team-logo'); if(holder) holder.hidden = false;
  });
  document.querySelectorAll('input:not([type=file])').forEach(input => {
    if (input.id in state && document.activeElement !== input) input.value = state[input.id];
    if (liveMode && liveKeys.includes(input.id)) {input.readOnly = true; input.title = 'Lectura automática del tablero';}
  });
  const link = document.getElementById('rendererLink');
  if (link) {
    const query = new URLSearchParams(Object.fromEntries(Object.entries(state).filter(([k,v]) => v && v.length < 1000 && !liveKeys.includes(k))));
    query.set('live', liveMode ? '1' : '0');
    link.href = 'graphics.html?' + query;
  }
}
function showHealth() {
  if (!liveMode) return;
  const elapsed = Date.now() - lastEvent;
  const healthy = lastFeed && elapsed < 4000 && lastFeed.connected && ['ok','standby'].includes(lastFeed.ocrStatus);
  document.body.classList.toggle('feed-stale', !healthy);
  const status = document.getElementById('liveStatus');
  if (status) {
    status.textContent = elapsed > 4000 ? 'Sin actualización del lector' : (lastFeed?.status || 'Esperando lectura del tablero');
    status.dataset.ok = String(Boolean(healthy));
  }
  document.querySelectorAll('[data-bind]').forEach(node => {
    const key = node.dataset.bind;
    if (liveKeys.includes(key)) node.classList.toggle('value-stale', !lastFeed?.fields?.[key]?.valid || elapsed > 4000);
  });
  const stamp = document.getElementById('lastCapture');
  if (stamp) stamp.textContent = lastFeed?.updatedAt ? 'Captura: ' + new Date(lastFeed.updatedAt).toLocaleTimeString('es-AR') : 'Sin capturas';
}
function acceptFeed(live, local=false) {
  if(!local && Date.now()-lastLocalEvent<2500)return;
  if(local)lastLocalEvent=Date.now();
  if (!liveMode || live.service !== 'club-estrella') return;
  lastFeed = live; lastEvent = Date.now();
  for (const key of liveKeys) if (typeof live[key] === 'string') state[key] = live[key];
  render(); showHealth();
  for (const [key,id] of Object.entries({clock:'liveClock',homeScore:'liveHome',awayScore:'liveAway',period:'livePeriod'})) {
    const node = document.getElementById(id);
    if (node) {node.textContent = state[key];node.classList.toggle('value-stale',!live.fields?.[key]?.valid);}
  }
  updateMonitors(live);
  updateFollow(live.follow);
}
function updateMonitors(live) {
  if(remoteMonitorsActive && !live.gameMode)return;
  const game = document.getElementById('gamePreview');
  const gameStatus = document.getElementById('gameStatus');
  const gameLabel = document.getElementById('gameLabel'); if (gameLabel) gameLabel.textContent = live.gameView === 'program' ? '02 / Salida de OBS' : '02 / Cancha';
  const continuous = live.gameMode === 'continuous';
  const player = document.getElementById('gameVideo');
  if (player) player.hidden = !continuous;
  if (player && continuous && player.dataset.enabled !== 'true') {
    player.dataset.enabled = 'true';
    customElements.whenDefined('club-game').then(() => { player.src = '/video/ws'; });
  }
  if (continuous && game) game.hidden = true;
  if (gameStatus && !continuous && !programStream && Date.now() > gameStatusHoldUntil) gameStatus.textContent = live.gameConnected ? (live.gameView === 'program' ? 'Programa · sin audio' : 'Capturas de respaldo') : 'Sin actualización';
  if (gameStatus && continuous && !live.gameReady) gameStatus.textContent = live.gameStatus || 'Preparando video continuo';
  if (game && !continuous && !programStream) {
    game.classList.toggle('value-stale', !live.gameConnected);
    if (live.gameImage && live.gameRevision && game.dataset.revision !== String(live.gameRevision)) {
      game.hidden = false; game.src = live.gameImage + '?r=' + live.gameRevision; game.dataset.revision = live.gameRevision;
    }
  }
  const preview = document.getElementById('boardPreview');
  if (preview && live.updatedAt && preview.dataset.revision !== String(live.revision)) {
    preview.hidden = false;preview.src = (live.boardImage || 'board.png') + '?t=' + live.revision;preview.dataset.revision = live.revision;
  }
}
async function poll() {
  if (polling || !liveMode) return;
  polling = true;
  try {
    const r = await fetch('api/state', {cache:'no-store',signal:AbortSignal.timeout(2500)});
    if (r.ok) acceptFeed(await r.json());
  } catch {showHealth();} finally {polling = false;}
}
function persist() {
  const config = Object.fromEntries(Object.entries(state).filter(([key]) => !liveKeys.includes(key)));
  if (!liveMode) Object.assign(config, Object.fromEntries(liveKeys.map(k => [k,state[k]])));
  localStorage.setItem(storageKey, JSON.stringify(config));
  if (typeof lastLocalEdit !== 'undefined') lastLocalEdit = Date.now();
  scheduleOBSSettings();
}
document.querySelectorAll('[data-scorebug]').forEach(target => target.replaceChildren(document.getElementById('scorebugTemplate').content.cloneNode(true)));
document.querySelectorAll('input:not([type=file])').forEach(input => input.addEventListener('input', () => {
  if (input.id in state && !(liveMode && liveKeys.includes(input.id))) {state[input.id] = input.value.trim();persist();render();}
}));
for (const [id,key] of Object.entries({homeLogoFile:'homeLogo',awayLogoFile:'awayLogo',eventLogoFile:'eventLogo'})) {
  document.getElementById(id)?.addEventListener('change', e => {
    if (!e.target.files?.[0]) return;
    const reader = new FileReader();reader.onload = () => {state[key] = reader.result;persist();render();};reader.readAsDataURL(e.target.files[0]);
  });
}
window.addEventListener('storage', e => {if (e.key === storageKey) {Object.assign(state,savedSettings());render();}});
function fitStage() {
  document.querySelectorAll('.stage-preview,.stage-render').forEach(stage => {
    const parent = stage.classList.contains('stage-render') ? document.documentElement : stage.parentElement;
    const width = parent.clientWidth, height = stage.classList.contains('stage-render') ? innerHeight : Math.min(500, width*1080/1920);
    const scale = Math.min(width/1920,height/1080);
    stage.style.transform = stage.classList.contains('stage-render') ? `translate(-50%,-50%) scale(${scale})` : `scale(${scale})`;
    if (stage.classList.contains('stage-preview')) { const compact=innerWidth>1000&&innerWidth<=1400&&innerHeight<=850; stage.style.top = `${-(compact?890:820)*scale}px`; stage.parentElement.style.height = `${(compact?120:260)*scale}px`; }
  });
}
render();fitStage();window.addEventListener('resize',fitStage);
if (liveMode) {
  poll();
  const events = new EventSource('api/events');
  events.onmessage = event => {try {acceptFeed(JSON.parse(event.data));} catch {}};
  setInterval(() => {if (Date.now()-lastEvent > 2000) poll();showHealth();},1000);
} else {
  document.getElementById('liveStatus')?.replaceChildren('Modo manual');
}

// Responsive settings drawer keeps desktop controls visible and small screens compact.
const settingsDrawer = document.querySelector('.settings-drawer');
function fitSettingsDrawer() { if (settingsDrawer) settingsDrawer.open = innerWidth > 700; }
fitSettingsDrawer(); window.addEventListener('resize',fitSettingsDrawer);

// Dedicated OBS graphic control: initial reads never change visibility.
const obsGraphicButton=document.getElementById('obsGraphicButton');
const obsGraphicStatus=document.getElementById('obsGraphicStatus');
let obsGraphicToken='',obsGraphicState=null,obsGraphicBusy=false;
async function refreshOBSGraphic() {
 if (!obsGraphicButton || obsGraphicBusy) return;
 try {
  const r=await fetch('http://127.0.0.1:8774/state',{cache:'no-store',signal:AbortSignal.timeout(2500)});
  if(!r.ok)throw Error(); const s=await r.json();obsGraphicState=s;obsGraphicToken=s.token;
  if(s.safetyLocked&&!s.enabled){obsGraphicButton.disabled=true;obsGraphicButton.textContent='Prueba pausada';obsGraphicStatus.textContent='APAGADO EN OBS';return;}
  obsGraphicButton.disabled=false;
  obsGraphicButton.textContent=!s.ready?'Preparar en OBS':s.enabled?'Ocultar de OBS':'Mostrar en OBS';
  obsGraphicButton.dataset.on=String(s.enabled);obsGraphicButton.setAttribute('aria-pressed',String(s.enabled));
  obsGraphicStatus.textContent=!s.ready?'Sin agregar':s.enabled?'VISIBLE EN OBS':'APAGADO EN OBS';
  obsGraphicStatus.dataset.on=String(s.enabled);
 } catch {obsGraphicButton.disabled=true;obsGraphicStatus.textContent='Control OBS sin conexión';}
}
obsGraphicButton?.addEventListener('click',async()=>{
 if(obsGraphicBusy)return;
 await refreshOBSGraphic();if(!obsGraphicState||!obsGraphicToken)return;
 obsGraphicBusy=true;obsGraphicButton.disabled=true;
 try{
  if (!obsGraphicState.enabled && !(await syncOBSSettings())) throw Error();
  const route=obsGraphicState.ready?'visibility':'install';
  const r=await fetch('http://127.0.0.1:8774/'+route,{method:'POST',headers:{'Content-Type':'application/json','X-Panel-Token':obsGraphicToken},body:JSON.stringify({enabled:!obsGraphicState.enabled}),signal:AbortSignal.timeout(12000)});
  if(!r.ok)throw Error();
 }catch{obsGraphicStatus.textContent='No se pudo cambiar en OBS';}
 finally{obsGraphicBusy=false;await refreshOBSGraphic();}
});
if(obsGraphicButton){refreshOBSGraphic();setInterval(refreshOBSGraphic,3000);}

// Si el administrador cambió nombres o escudos desde el celular, este panel los toma (no los pisa).
let lastOBSSettings='',lastLocalEdit=0;
async function adoptOBSSettings(){
 if(Date.now()-lastLocalEdit<5000||document.activeElement?.matches?.('input'))return;
 try{
  const r=await fetch('http://127.0.0.1:8774/settings',{cache:'no-store',signal:AbortSignal.timeout(2500)});if(!r.ok)return;
  const settings=await r.json(),key=JSON.stringify(settings);if(key===lastOBSSettings)return;
  const first=!lastOBSSettings;lastOBSSettings=key;if(first&&!localStorage.getItem(storageKey))return;
  let changed=false;
  for(const k of ['homeName','awayName','homeLogo','awayLogo','eventLogo','tournament','category'])if(typeof settings[k]==='string'&&state[k]!==settings[k]){state[k]=settings[k];changed=true;}
  if(changed){localStorage.setItem(storageKey,JSON.stringify(Object.fromEntries(Object.entries(state).filter(([key])=>!liveKeys.includes(key)))));render();}
 }catch{}
}
if(obsGraphicButton){setTimeout(adoptOBSSettings,1500);setInterval(adoptOBSSettings,3000);}

// Names and logos are explicitly shared with the OBS renderer, not only localStorage.
const obsSettingsButton=document.getElementById('obsSettingsButton');
let obsSettingsTimer=0;
async function syncOBSSettings() {
 if(!obsSettingsButton)return false;
 if(!obsGraphicToken)await refreshOBSGraphic();
 if(!obsGraphicToken){obsSettingsButton.textContent='Sin conexión con OBS';return false;}
 obsSettingsButton.disabled=true;
 try{
  const settings=Object.fromEntries(['homeName','awayName','homeLogo','awayLogo','eventLogo','tournament','category'].map(k=>[k,state[k]||'']));
  const r=await fetch('http://127.0.0.1:8774/settings',{method:'POST',headers:{'Content-Type':'application/json','X-Panel-Token':obsGraphicToken},body:JSON.stringify(settings),signal:AbortSignal.timeout(5000)});
  if(!r.ok)throw Error();
  try{lastOBSSettings=JSON.stringify((await r.json()).settings);}catch{}
  localStorage.setItem('club-estrella-obs-linked','1');obsSettingsButton.textContent='Datos enviados a OBS ✓';return true;
 }catch{obsSettingsButton.textContent='No se pudieron enviar los datos';return false;}
 finally{obsSettingsButton.disabled=false;}
}
function scheduleOBSSettings(){
 clearTimeout(obsSettingsTimer);obsSettingsTimer=setTimeout(syncOBSSettings,350);
}
obsSettingsButton?.addEventListener('click',syncOBSSettings);
if(localStorage.getItem(storageKey)&&localStorage.getItem('club-estrella-obs-linked')!=='1')scheduleOBSSettings();

// A fresh installation inherits the saved match names and logos from its local controller.
if (!localStorage.getItem(storageKey)) {
 fetch('http://127.0.0.1:8774/settings',{signal:AbortSignal.timeout(5000)}).then(r=>r.ok?r.json():{}).then(settings=>{
  if(localStorage.getItem(storageKey)||!Object.keys(settings).length)return;
  for(const key of ['homeName','awayName','homeLogo','awayLogo','eventLogo','tournament','category'])if(typeof settings[key]==='string')state[key]=settings[key];
  localStorage.setItem(storageKey,JSON.stringify(Object.fromEntries(Object.entries(state).filter(([key])=>!liveKeys.includes(key)))));
  localStorage.setItem('club-estrella-obs-linked','1');render();
 }).catch(()=>{});
}

// The hosted panel reads monitors only from the reader on this same PC.
if(location.hostname==='clubestrella-panel.onrender.com') {
 const note=document.querySelector('.cloud-note');
 const cameras=document.createElement('div');cameras.className='camera-pair';cameras.hidden=true;
 cameras.innerHTML='<figure><figcaption>01 / Tablero <small>Lectura automática · esta PC</small></figcaption><div class="camera-image"><img id="boardPreview" alt="Captura del tablero" hidden></div></figure><figure><figcaption><span id="gameLabel">02 / Salida de OBS</span> <small id="gameStatus">Conectando</small></figcaption><div class="camera-image"><img id="gamePreview" alt="Salida de OBS de esta PC" hidden></div></figure>';
 note?.before(cameras);
 if(note)note.textContent='Conectando con los monitores de esta PC. Mantené abierto el lector; si el navegador pide acceso a la red local, permitilo para este panel.';
 function acceptLocalState(local){
  if(local.service!=='club-estrella')return;
  remoteMonitorsActive=true;cameras.hidden=false;if(note)note.hidden=true;
  cameras.querySelectorAll('img').forEach(img=>img.classList.remove('value-stale'));
  acceptFeed({...local,gameMode:'snapshots',gameImage:'http://127.0.0.1:8771/game.jpg',boardImage:'http://127.0.0.1:8771/board.png'},true);
 }
 let busy=false;
 const localEvents=new EventSource('http://127.0.0.1:8771/api/events');
 localEvents.onmessage=event=>{try{acceptLocalState(JSON.parse(event.data));}catch{}};
 async function pollLocalMonitors(){
  if(busy||Date.now()-lastLocalEvent<800)return;busy=true;
  try{
   const response=await fetch('http://127.0.0.1:8771/api/state',{cache:'no-store',signal:AbortSignal.timeout(2500)});
   if(!response.ok)throw Error();const local=await response.json();if(local.service!=='club-estrella')throw Error();
   acceptLocalState(local);
  }catch{
   if(note){note.hidden=false;note.textContent='Monitores sin conexión con esta PC. Abrí el lector actualizado y permití el acceso a la red local si el navegador lo solicita.';}
   cameras.querySelectorAll('img').forEach(img=>img.classList.add('value-stale'));
  }finally{busy=false;}
 }
 pollLocalMonitors();setInterval(pollLocalMonitors,500);
}

// Live preview stays on this PC and captures only OBS Virtual Camera.
function mountProgramVideo(){
 const image=document.getElementById('gamePreview');if(!image)return;
 const frame=image.closest('.camera-image'),caption=frame?.previousElementSibling;if(!frame||!caption)return;
 const video=document.createElement('video');video.id='programLiveVideo';video.autoplay=true;video.muted=true;video.playsInline=true;video.hidden=true;frame.append(video);
 const button=document.createElement('button');button.type='button';button.className='monitor-video-button';button.textContent='Video fluido';caption.append(button);
 function stopPreview(){
  if(programStream)programStream.getTracks().forEach(track=>track.stop());
  programStream=null;video.srcObject=null;video.hidden=true;button.disabled=false;button.textContent='Video fluido';
 }
 button.addEventListener('click',async()=>{
  const status=document.getElementById('gameStatus');
  if(programStream){stopPreview();if(status)status.textContent='Capturas de respaldo';return;}
  button.disabled=true;let acquired=null;
  try{
   if(!navigator.mediaDevices?.getUserMedia)throw Error('Abrí el panel en Chrome o Edge actualizado.');
   if(status)status.textContent='Preparando video de OBS...';
   await refreshOBSGraphic();if(!obsGraphicToken)throw Error('Abrí el lector actualizado en esta PC.');
   const response=await fetch('http://127.0.0.1:8774/virtual-camera',{method:'POST',headers:{'Content-Type':'application/json','X-Panel-Token':obsGraphicToken},body:'{}',signal:AbortSignal.timeout(10000)});
   if(!response.ok)throw Error('Actualizá el lector con el BAT de video fluido.');
   let devices=await navigator.mediaDevices.enumerateDevices();
   const findOBS=()=>devices.find(device=>device.kind==='videoinput'&&/obs.*(virtual|camera)|obs-camera/i.test(device.label));
   let obsDevice=findOBS();
   if(!obsDevice){
    if(status)status.textContent='Permití el acceso a cámaras para encontrar OBS Virtual Camera.';
    const permission=await navigator.mediaDevices.getUserMedia({video:true,audio:false});
    permission.getTracks().forEach(track=>track.stop());
    devices=await navigator.mediaDevices.enumerateDevices();obsDevice=findOBS();
   }
   if(!obsDevice)throw Error('No aparece OBS Virtual Camera. Revisá la instalación de OBS en esta PC.');
   acquired=await navigator.mediaDevices.getUserMedia({audio:false,video:{deviceId:{exact:obsDevice.deviceId},width:{ideal:1280},height:{ideal:720},frameRate:{ideal:25,max:30}}});
   programStream=acquired;video.srcObject=programStream;await video.play();
   video.hidden=false;image.hidden=true;button.textContent='Volver a capturas';
   const fps=programStream.getVideoTracks()[0]?.getSettings().frameRate;
   if(status)status.textContent='Video de OBS · '+(fps?Math.round(fps)+' fps · ':'')+'sin audio';
   programStream.getVideoTracks()[0]?.addEventListener('ended',()=>{stopPreview();if(status)status.textContent='Se desconectó el video de OBS';},{once:true});
  }catch(error){
   acquired?.getTracks().forEach(track=>track.stop());stopPreview();
   gameStatusHoldUntil=Date.now()+10000;
   if(status)status.textContent=error.name==='NotAllowedError'?'Permití el acceso a cámaras para ver OBS.':error.message||'No se pudo abrir el video de OBS.';
  }finally{button.disabled=false;}
 });
 window.addEventListener('pagehide',stopPreview,{once:true});
}
mountProgramVideo();

// Refit when the compact grid settles after images and fonts are loaded.
const stageSizeObserver=new ResizeObserver(entries=>{
 const changed=entries.some(entry=>{
  const width=String(Math.round(entry.contentRect.width));
  if(entry.target.dataset.fitWidth===width)return false;
  entry.target.dataset.fitWidth=width;return true;
 });
 if(changed)fitStage();
});
document.querySelectorAll('.stage-frame').forEach(frame=>stageSizeObserver.observe(frame));

// Seguir juego: cámara fija, seguir la jugada o probar sin salir al aire. Solo con el lector de esta PC.
const followActions=document.getElementById('followActions');
const followStatus=document.getElementById('followStatus');
let followMode='',followBusy=false;
function followFrame(follow){
 const image=document.getElementById('gamePreview');const box=image?.parentElement;if(!box)return;
 let frame=box.querySelector('.follow-frame');
 if(!follow||follow.mode!=='test'||image.hidden){frame?.remove();return;}
 if(!frame){frame=document.createElement('div');frame.className='follow-frame';box.append(frame);}
 // La imagen se muestra con object-fit: contain; el recuadro se ubica sobre la imagen visible.
 const bw=box.clientWidth,bh=box.clientHeight,ratio=(image.naturalWidth||16)/(image.naturalHeight||9);
 const iw=Math.min(bw,bh*ratio),ih=iw/ratio,ox=(bw-iw)/2,oy=(bh-ih)/2;
 const w=follow.width,h=follow.width,top=Math.min(Math.max(follow.vertical-h/2,0),1-h);
 frame.style.left=(ox+(follow.center-w/2)*iw)+'px';frame.style.top=(oy+top*ih)+'px';
 frame.style.width=(w*iw)+'px';frame.style.height=(h*ih)+'px';
}
function updateFollow(follow){
 if(!followActions)return;
 if(!follow){followActions.hidden=true;return;}
 followActions.hidden=false;followMode=follow.mode;
 followActions.querySelectorAll('[data-follow-mode]').forEach(button=>{
  const on=button.dataset.followMode===follow.mode;button.setAttribute('aria-pressed',String(on));button.disabled=followBusy;
 });
 followStatus.textContent=follow.connected?follow.status:'Seguir juego sin conexión con OBS';
 followFrame(follow);
 showTuning(follow);
}
// Ajustes en vivo: se ven al instante en el recuadro de Probar y quedan guardados en esta PC.
const tuningText={speed:v=>Math.round(v*100)+'%',zoom:v=>Number(v).toFixed(2)+'x',open:v=>v<.62?'abre más':v>.75?'abre menos':'normal',height:v=>Math.round(v*100)+'%',side:v=>v<1.05?'centrado':Math.round((v-1)*100)+'%'};
let tuningTimer=0,tuningTouched=0;
function showTuning(follow){
 if(!follow.tuning||!follow.limits)return;
 document.querySelectorAll('[data-tune]').forEach(input=>{
  const key=input.dataset.tune,[min,max]=follow.limits[key];input.min=min;input.max=max;
  if(Date.now()-tuningTouched>1500)input.value=follow.tuning[key];
  const out=document.querySelector(`output[data-for="${key}"]`);if(out)out.textContent=tuningText[key](input.value);
 });
}
document.querySelectorAll('[data-tune]').forEach(input=>input.addEventListener('input',()=>{
 tuningTouched=Date.now();const key=input.dataset.tune;
 const out=document.querySelector(`output[data-for="${key}"]`);if(out)out.textContent=tuningText[key](input.value);
 clearTimeout(tuningTimer);
 tuningTimer=setTimeout(async()=>{
  const tuning=Object.fromEntries([...document.querySelectorAll('[data-tune]')].map(i=>[i.dataset.tune,Number(i.value)]));
  try{const r=await fetch('http://127.0.0.1:8771/api/follow',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({tuning}),signal:AbortSignal.timeout(5000)});if(!r.ok)throw Error();}
  catch{followStatus.textContent='No se pudo guardar el ajuste';}
 },250);
}));
followActions?.addEventListener('click',async event=>{
 const button=event.target.closest('[data-follow-mode]');if(!button||followBusy||button.dataset.followMode===followMode)return;
 followBusy=true;followActions.querySelectorAll('button').forEach(b=>b.disabled=true);
 try{
  const r=await fetch('http://127.0.0.1:8771/api/follow',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({mode:button.dataset.followMode}),signal:AbortSignal.timeout(5000)});
  if(!r.ok)throw Error();followBusy=false;updateFollow(await r.json());
 }catch{followStatus.textContent='No se pudo cambiar la cámara de juego';}
 finally{followBusy=false;followActions.querySelectorAll('button').forEach(b=>b.disabled=false);}
});
