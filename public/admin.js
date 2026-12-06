// Panel del administrador del club: todo pasa por Render, sin entrar a la PC.
const $ = id => document.getElementById(id);
const SETTINGS = ['homeName', 'awayName', 'homeLogo', 'awayLogo', 'eventLogo', 'tournament', 'category'];
let admin = null, score = null, pending = new Map(), timer = 0, dirty = false;
let draft = {}, previewsShown = {}, uploaded = {}, library = { hash: '', logos: [] }, picking = '';

function toast(text, kind = '') {
  const t = $('toast'); t.textContent = text; t.dataset.kind = kind; t.hidden = false;
  clearTimeout(toast.timer); toast.timer = setTimeout(() => { t.hidden = true; }, kind === 'error' ? 7000 : 3500);
}
function confirmBox(text, yes) {
  const d = $('confirm'); $('confirmText').textContent = text; $('confirmYes').textContent = yes;
  return new Promise(resolve => { d.onclose = () => resolve(d.returnValue === 'yes'); d.returnValue = ''; d.showModal(); });
}
async function api(path, options = {}) {
  const r = await fetch(path, { cache: 'no-store', credentials: 'same-origin', signal: AbortSignal.timeout(options.timeout || 8000), ...options,
    headers: options.body ? { 'Content-Type': 'application/json' } : {} });
  if (r.status === 401) { showLogin(); throw Object.assign(Error('Sesión vencida'), { auth: true }); }
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw Error(data.error || 'Error ' + r.status);
  return data;
}

// --- ingreso ---
function showLogin(message = '') {
  clearTimeout(timer); $('app').hidden = true; $('login').hidden = false; $('loginMsg').textContent = message;
  setTimeout(() => $('password').focus(), 50);
}
$('login').addEventListener('submit', async e => {
  e.preventDefault(); $('loginMsg').textContent = 'Ingresando...';
  try {
    const r = await fetch('api/admin/login', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ password: $('password').value }) });
    const data = await r.json().catch(() => ({}));
    if (!r.ok) { $('loginMsg').textContent = data.error || 'No se pudo ingresar'; return; }
    $('password').value = ''; start();
  } catch { $('loginMsg').textContent = 'Sin conexión. Probá de nuevo.'; }
});
$('logout').addEventListener('click', async () => { await fetch('api/admin/logout', { method: 'POST' }).catch(() => {}); showLogin(); });

// --- órdenes a la PC del club ---
async function send(type, data, { label, button, upload } = {}) {
  if (button) button.disabled = true;
  try {
    const { id } = await api('api/admin/command', { method: 'POST', body: JSON.stringify({ type, data, ...(upload ? { upload } : {}) }), timeout: 20000 });
    pending.set(id, { label, button, at: Date.now() });
    toast(label + ': enviando a la PC del club...');
    return id;
  } catch (e) { if (!e.auth) toast(e.message, 'error'); if (button) button.disabled = false; }
}
function checkResults() {
  for (const [id, p] of pending) {
    const r = admin?.results?.[id];
    if (r && (r.state === 'ok' || r.state === 'error')) {
      pending.delete(id); if (p.button) p.button.disabled = false;
      toast(r.state === 'ok' ? (r.message || p.label + ' listo') : (r.message || 'No se pudo: ' + p.label), r.state === 'ok' ? 'ok' : 'error');
      if (r.state === 'ok' && p.onOk) p.onOk();
    } else if (Date.now() - p.at > 20000) {
      pending.delete(id); if (p.button) p.button.disabled = false;
      toast('La PC del club no respondió. Revisá que el lector esté abierto.', 'error');
    }
  }
}

// --- pantalla ---
function setPill(node, text, state) { node.textContent = text; node.dataset.state = state; }
function render() {
  const a = admin?.agent, online = admin?.online;
  setPill($('pc'), online ? 'PC conectada' : 'PC sin conexión', online ? 'on' : 'off');
  $('offline').hidden = !!online;

  const s = a?.stream || {};
  const live = online && s.active;
  setPill($('air'), !online ? 'SIN DATOS' : s.reconnecting ? 'RECONECTANDO' : live ? 'AL AIRE' : 'FUERA DEL AIRE', live ? (s.reconnecting ? 'warn' : 'live') : 'off');
  $('timecode').textContent = live && s.timecode ? String(s.timecode).slice(0, 8) : '--';
  $('kbps').textContent = live && s.kbps ? (s.kbps / 1000).toFixed(1) + ' Mbps' : '--';
  $('dropped').textContent = live && s.total ? `${s.skipped || 0} (${((s.skipped || 0) / s.total * 100).toFixed(1)}%)` : '--';
  const sb = $('streamButton');
  if (!pendingType('stream')) sb.disabled = !online || !a?.obs;
  sb.textContent = live ? 'Detener transmisión' : 'Iniciar transmisión';
  sb.classList.toggle('stop', !!live); sb.classList.toggle('go', !live);
  const c = a?.streamConfig;
  $('streamCurrent').textContent = c?.server ? `Configuración actual: ${c.server}${c.keyHint ? ' · clave terminada en ' + c.keyHint : ' · sin clave'}` : (c?.error || 'Configuración actual: --');
  if (!pendingType('streamConfig')) $('streamConfigButton').disabled = !online || !!live;
  if (c?.server && !$('streamServer').value && document.activeElement !== $('streamServer')) $('streamServer').value = c.server;

  const g = a?.graphic || {};
  setPill($('graphicState'), !online ? '--' : g.error ? 'OBS sin conexión' : !g.ready ? 'SIN AGREGAR' : g.enabled ? 'EN PANTALLA' : 'OCULTO', g.enabled ? 'on' : 'off');
  const gb = $('graphicButton');
  if (!pendingType('graphic')) gb.disabled = !online || !!g.error || (g.safetyLocked && !g.enabled);
  gb.textContent = g.enabled ? 'Ocultar marcador' : 'Mostrar marcador';

  const f = a?.follow;
  document.querySelectorAll('[data-follow]').forEach(b => {
    b.setAttribute('aria-pressed', String(f?.mode === b.dataset.follow));
    if (!pendingType('follow')) b.disabled = !online || !f;
  });
  $('followStatus').textContent = !online ? '--' : !f ? 'Seguir juego no disponible en este lector' : f.connected === false ? 'Sin conexión con OBS' : f.mode === 'test' ? 'En prueba desde la PC del club' : (f.status || '');

  renderSchedule(online);
  if (!pendingType('scheduleAdd')) $('schedButton').disabled = !online;
  if (!dirty && admin?.settings) fillMatch(admin.settings);
  $('logoHint').textContent = !online ? '' : admin?.logosCount ? `${admin.logosCount} escudos en la PC del club: tocá Elegir o escribí el nombre del equipo.` : 'No hay escudos en la carpeta de la PC del club.';
  loadLibrary();
  $('homeLabel').textContent = admin?.settings?.homeName || 'Local';
  $('awayLabel').textContent = admin?.settings?.awayName || 'Visita';

  for (const kind of ['program', 'board']) {
    const at = admin?.previews?.[kind];
    if (at && previewsShown[kind] !== at) {
      previewsShown[kind] = at; const img = $(kind + 'Preview');
      img.src = `api/admin/preview/${kind}.jpg?t=${at}`; img.hidden = false; $(kind + 'Empty').hidden = true;
    }
  }
  const age = admin?.previews?.program ? Math.round((admin.now - admin.previews.program) / 1000) : null;
  $('previewAge').textContent = age === null ? '' : age < 8 ? 'en vivo · cada 3 s' : `hace ${age} s`;
}
function renderScore() {
  if (!score) return;
  for (const k of ['clock', 'homeScore', 'awayScore', 'period']) $(k).textContent = score[k] ?? '--';
  $('readStatus').textContent = score.status || '';
}
function pendingType(type) { for (const id of pending.keys()) if (admin?.results?.[id]?.type === type) return true; return false; }

// --- partido ---
function fillMatch(settings) {
  const form = $('matchForm');
  for (const k of ['homeName', 'awayName', 'tournament', 'category']) if (document.activeElement !== form.elements[k]) form.elements[k].value = settings[k] || '';
  for (const k of ['homeLogo', 'awayLogo', 'eventLogo']) showLogo(k, settings[k] || '');
  draft = {}; uploaded = {};
}
function showLogo(key, value) {
  const img = document.querySelector(`[data-logo="${key}"]`);
  img.hidden = !value; if (value && img.getAttribute('src') !== value) img.src = value;
}
$('matchForm').addEventListener('input', () => { dirty = true; });
function shrink(file) {
  // Escudos livianos: máximo 320 px, PNG para conservar la transparencia.
  return new Promise((resolve, reject) => {
    const url = URL.createObjectURL(file), img = new Image();
    img.onload = () => {
      const scale = Math.min(1, 320 / Math.max(img.width, img.height));
      const c = document.createElement('canvas'); c.width = Math.max(1, Math.round(img.width * scale)); c.height = Math.max(1, Math.round(img.height * scale));
      c.getContext('2d').drawImage(img, 0, 0, c.width, c.height); URL.revokeObjectURL(url);
      const png = c.toDataURL('image/png');
      resolve(png.length < 1_400_000 ? png : c.toDataURL('image/jpeg', .85));
    };
    img.onerror = () => { URL.revokeObjectURL(url); reject(Error('No se pudo abrir la imagen')); };
    img.src = url;
  });
}
document.querySelectorAll('[data-file]').forEach(input => input.addEventListener('change', async () => {
  const file = input.files?.[0]; if (!file) return;
  try { const data = await shrink(file); draft[input.dataset.file] = data; uploaded[input.dataset.file] = true; showLogo(input.dataset.file, data); dirty = true; }
  catch (e) { toast(e.message, 'error'); }
  input.value = '';
}));
document.querySelectorAll('[data-clear]').forEach(b => b.addEventListener('click', () => { draft[b.dataset.clear] = ''; delete uploaded[b.dataset.clear]; showLogo(b.dataset.clear, ''); dirty = true; }));

// --- escudos guardados en la PC del club ---
const norm = t => String(t || '').normalize('NFKD').replace(/[\u0300-\u036f]/g, '').toLowerCase().replace(/[^a-z0-9]+/g, ' ').trim();
async function loadLibrary() {
  if (!admin?.logosHash || admin.logosHash === library.hash) return;
  try { library = await api('api/admin/logos', { timeout: 20000 }); renderGallery(); } catch {}
}
function choose(key, entry) {
  draft[key] = 'club:' + entry.file; delete uploaded[key]; showLogo(key, entry.thumb); dirty = true;
}
function renderGallery() {
  const q = norm($('gallerySearch').value), grid = $('galleryGrid');
  const list = library.logos.filter(l => !q || norm(l.name).includes(q));
  grid.replaceChildren(...list.map(l => {
    const b = document.createElement('button'); b.type = 'button';
    const img = document.createElement('img'); img.src = l.thumb; img.alt = '';
    b.append(img, document.createTextNode(l.name));
    b.setAttribute('aria-current', String(draft[picking] === 'club:' + l.file));
    b.addEventListener('click', () => { choose(picking, l); $('gallery').close(); });
    return b;
  }));
  $('galleryEmpty').hidden = list.length > 0;
  $('galleryEmpty').textContent = library.logos.length ? 'No hay escudos con ese nombre.' : 'No hay escudos en la carpeta de la PC del club.';
}
document.querySelectorAll('[data-pick]').forEach(b => b.addEventListener('click', () => {
  picking = b.dataset.pick;
  $('galleryTitle').textContent = picking === 'eventLogo' ? 'Elegir logo' : 'Elegir escudo';
  const name = picking === 'eventLogo' ? '' : $('matchForm').elements[picking.replace('Logo', 'Name')].value;
  $('gallerySearch').value = ''; renderGallery(); $('gallery').showModal();
  if (name && library.logos.some(l => norm(l.name).includes(norm(name)))) { $('gallerySearch').value = name; renderGallery(); }
}));
$('gallerySearch').addEventListener('input', renderGallery);
$('galleryClose').addEventListener('click', () => $('gallery').close());
// Escudo automático: si el nombre coincide con un archivo de la carpeta, se carga solo.
for (const side of ['home', 'away']) $('matchForm').elements[side + 'Name'].addEventListener('change', e => {
  const key = side + 'Logo', want = norm(e.target.value);
  if (!want || uploaded[key]) return;
  const hit = library.logos.find(l => norm(l.name) === want);
  if (hit) { choose(key, hit); toast('Escudo de ' + hit.name + ' cargado de la PC del club', 'ok'); }
});
$('matchForm').addEventListener('submit', async e => {
  e.preventDefault();
  const form = e.target, data = { ...draft };
  for (const k of ['homeName', 'awayName', 'tournament', 'category']) data[k] = form.elements[k].value.trim();
  const id = await send('settings', data, { label: 'Datos del partido', button: $('matchButton'), upload: { ...uploaded } });
  if (id) pending.get(id).onOk = () => { dirty = false; draft = {}; };
});

// --- botones ---
$('graphicButton').addEventListener('click', () => {
  const enabled = !admin?.agent?.graphic?.enabled;
  send('graphic', { enabled }, { label: enabled ? 'Mostrar marcador' : 'Ocultar marcador', button: $('graphicButton') });
});
$('streamButton').addEventListener('click', async () => {
  const live = admin?.agent?.stream?.active;
  const ok = await confirmBox(live ? '¿Detener la transmisión? El vivo se corta para todos.' : '¿Iniciar la transmisión en vivo?', live ? 'Detener' : 'Iniciar');
  if (ok) send('stream', { action: live ? 'stop' : 'start' }, { label: live ? 'Detener transmisión' : 'Iniciar transmisión', button: $('streamButton') });
});
document.querySelectorAll('[data-follow]').forEach(b => b.addEventListener('click', () => {
  if (b.getAttribute('aria-pressed') === 'true') return;
  send('follow', { mode: b.dataset.follow }, { label: b.textContent });
}));
document.querySelectorAll('[data-server]').forEach(b => b.addEventListener('click', () => { $('streamServer').value = b.dataset.server; }));
$('showKey').addEventListener('click', () => {
  const k = $('streamKey'); k.type = k.type === 'password' ? 'text' : 'password'; $('showKey').textContent = k.type === 'password' ? 'Ver' : 'Ocultar';
});
$('streamConfigButton').addEventListener('click', async () => {
  const server = $('streamServer').value.trim(), key = $('streamKey').value.trim();
  if (!/^(rtmps?|srt):\/\/\S+$/i.test(server)) { toast('La URL debe empezar con rtmp://, rtmps:// o srt://', 'error'); return; }
  const id = await send('streamConfig', { server, key }, { label: 'URL y clave', button: $('streamConfigButton') });
  if (id) pending.get(id).onOk = () => { $('streamKey').value = ''; $('streamKey').type = 'password'; $('showKey').textContent = 'Ver'; };
});

// --- programación ---
const STATE_TEXT = { pending: ['PROGRAMADA', 'on'], done: ['ARRANCÓ', 'off'], error: ['NO ARRANCÓ', 'warn'], missed: ['NO ARRANCÓ', 'warn'] };
let scheduleKey = '';
function renderSchedule(online) {
  const list = admin?.agent?.schedule || [];
  const pc = admin?.agent?.clock;
  $('pcClock').textContent = online && pc ? 'Hora de la PC: ' + pc.slice(11) : '';
  const key = JSON.stringify(list) + online;
  if (key === scheduleKey) return; scheduleKey = key;
  const ul = $('scheduleList');
  if (!list.length) { ul.innerHTML = '<li class="empty">No hay transmisiones programadas</li>'; return; }
  ul.replaceChildren(...list.map(e => {
    const li = document.createElement('li'); li.dataset.state = e.state;
    const [date, time] = e.start.split('T'), [y, m, d] = date.split('-');
    const t = document.createElement('span'); t.className = 't'; t.textContent = `${d}/${m} · ${time}`;
    const st = document.createElement('span'); st.className = 'pill st'; [st.textContent, st.dataset.state] = STATE_TEXT[e.state] || ['', 'off'];
    const info = document.createElement('span'); info.className = 'd';
    info.textContent = `${e.server}${e.keyHint ? ' · clave …' + e.keyHint : ''}${e.message ? ' — ' + e.message : ''}`;
    li.append(t, st, info);
    if (e.state === 'pending') {
      const del = document.createElement('button'); del.type = 'button'; del.textContent = 'Quitar'; del.disabled = !online;
      del.addEventListener('click', async () => {
        if (await confirmBox(`¿Quitar la transmisión del ${d}/${m} a las ${time}?`, 'Quitar')) send('scheduleDelete', { id: e.id }, { label: 'Quitar programación', button: del });
      });
      li.append(del);
    }
    return li;
  }));
}
document.querySelectorAll('[data-sched-server]').forEach(b => b.addEventListener('click', () => { $('schedServer').value = b.dataset.schedServer; }));
$('showSchedKey').addEventListener('click', () => {
  const k = $('schedKey'); k.type = k.type === 'password' ? 'text' : 'password'; $('showSchedKey').textContent = k.type === 'password' ? 'Ver' : 'Ocultar';
});
$('schedButton').addEventListener('click', async () => {
  const date = $('schedDate').value, time = $('schedTime').value, server = $('schedServer').value.trim(), key = $('schedKey').value.trim();
  if (!date || !time) { toast('Elegí la fecha y la hora de inicio', 'error'); return; }
  if (!/^(rtmps?|srt):\/\/\S+$/i.test(server)) { toast('La URL debe empezar con rtmp://, rtmps:// o srt://', 'error'); return; }
  if (key.length < 4) { toast('Falta la clave de transmisión', 'error'); return; }
  const id = await send('scheduleAdd', { start: `${date}T${time.slice(0, 5)}`, server, key }, { label: 'Programar transmisión', button: $('schedButton') });
  if (id) pending.get(id).onOk = () => { $('schedKey').value = ''; $('schedKey').type = 'password'; $('showSchedKey').textContent = 'Ver'; $('scheduleBox').open = false; };
});
(() => { const n = new Date(), p = v => String(v).padStart(2, '0'); $('schedDate').value = `${n.getFullYear()}-${p(n.getMonth() + 1)}-${p(n.getDate())}`; })();

// --- ciclo ---
async function tick() {
  clearTimeout(timer);
  try {
    const [a, s] = await Promise.all([api('api/admin/state'), fetch('api/state', { cache: 'no-store' }).then(r => r.json()).catch(() => null)]);
    admin = a; score = s; render(); renderScore(); checkResults();
  } catch (e) { if (e.auth) return; setPill($('pc'), 'Sin internet', 'off'); }
  timer = setTimeout(tick, document.hidden ? 5000 : 1500);
}
function start() { $('login').hidden = true; $('app').hidden = false; tick(); }
document.addEventListener('visibilitychange', () => { if (!document.hidden && !$('app').hidden) tick(); });
fetch('api/admin/state', { cache: 'no-store' }).then(r => r.status === 401 ? r.json().then(d => showLogin(d.configured === false ? 'Falta configurar la contraseña en Render.' : '')) : start()).catch(() => showLogin('Sin conexión.'));
