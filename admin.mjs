// Panel del administrador: órdenes por internet hacia la PC del club, sin ZeroTier ni puertos abiertos.
// El lector de la PC del club pregunta a Render si hay órdenes nuevas y las aplica en OBS.
import { createHmac, randomBytes, timingSafeEqual } from 'node:crypto';
import { EventEmitter } from 'node:events';

const COOKIE = 'pg_admin';
const SESSION_HOURS = 12;
const COMMAND_TTL = 30_000;          // una orden vieja (p. ej. "iniciar transmisión") nunca se ejecuta tarde
const RESULT_TTL = 120_000;
const SETTING_KEYS = ['homeName', 'awayName', 'homeLogo', 'awayLogo', 'eventLogo', 'tournament', 'category'];
const FOLLOW_MODES = ['fixed', 'follow', 'test'];
export const LIMITS = { command: 2_500_000, status: 65_536, settings: 5_000_000, preview: 400_000, logos: 6_000_000 };

function safeEqual(a, b) {
  const x = Buffer.from(String(a)), y = Buffer.from(String(b));
  return x.length === y.length && timingSafeEqual(x, y);
}

export function validStreamServer(value) {
  return typeof value === 'string' && value.length <= 300 && /^(rtmps?|srt):\/\/[^\s"'<>]+$/i.test(value);
}
export function validStreamKey(value) {
  return typeof value === 'string' && value.length >= 4 && value.length <= 300 && !/[\s"'<>]/.test(value);
}

export function cleanSettings(input) {
  if (!input || typeof input !== 'object' || Array.isArray(input)) throw new Error('Datos invalidos');
  const out = {};
  for (const [key, value] of Object.entries(input)) {
    if (!SETTING_KEYS.includes(key)) throw new Error('Dato no permitido');
    if (typeof value !== 'string') throw new Error('Dato invalido');
    if (key.endsWith('Logo')) {
      if (value.length > 1_500_000) throw new Error('Imagen demasiado grande');
      if (value.startsWith('club:')) {
        const file = value.slice(5);
        if (!file || file.length > 200 || file.startsWith('/') || file.split(/[\\/]/).includes('..') || /[\x00-\x1f<>"]/.test(file)) throw new Error('Escudo invalido');
      } else if (value && !/^(assets\/|https?:\/\/|data:image\/(png|jpeg|webp|gif);base64,)/.test(value)) throw new Error('Imagen no permitida');
    } else if (value.length > 120) throw new Error('Texto demasiado largo');
    out[key] = value;
  }
  return out;
}

// Valida una orden del administrador. Devuelve {type,data} limpio o lanza un error en castellano.
export function cleanCommand(body) {
  if (!body || typeof body !== 'object') throw new Error('Orden invalida');
  const { type, data = {} } = body;
  if (type === 'settings') {
    const upload = {};
    for (const k of ['homeLogo', 'awayLogo']) if (body.upload?.[k] === true) upload[k] = true;
    return { type, data: cleanSettings(data), upload };
  }
  if (type === 'graphic') {
    if (typeof data.enabled !== 'boolean') throw new Error('Falta mostrar u ocultar');
    return { type, data: { enabled: data.enabled } };
  }
  if (type === 'follow') {
    if (!FOLLOW_MODES.includes(data.mode)) throw new Error('Modo de camara invalido');
    return { type, data: { mode: data.mode } };
  }
  if (type === 'stream') {
    if (!['start', 'stop'].includes(data.action)) throw new Error('Accion de transmision invalida');
    return { type, data: { action: data.action } };
  }
  if (type === 'scheduleAdd') {
    const start = typeof data.start === 'string' ? data.start : '';
    const server = typeof data.server === 'string' ? data.server.trim() : '';
    const key = typeof data.key === 'string' ? data.key.trim() : '';
    if (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$/.test(start)) throw new Error('Fecha u hora invalida');
    if (!validStreamServer(server)) throw new Error('La URL debe empezar con rtmp://, rtmps:// o srt://');
    if (!validStreamKey(key)) throw new Error('Falta la clave de transmision');
    return { type, data: { start, server, key } };
  }
  if (type === 'scheduleDelete') {
    if (typeof data.id !== 'string' || !/^[a-z0-9]{1,40}$/.test(data.id)) throw new Error('Programacion invalida');
    return { type, data: { id: data.id } };
  }
  if (type === 'streamConfig') {
    const server = typeof data.server === 'string' ? data.server.trim() : '';
    const key = typeof data.key === 'string' ? data.key.trim() : '';
    if (!validStreamServer(server)) throw new Error('La URL debe empezar con rtmp://, rtmps:// o srt://');
    if (key && !validStreamKey(key)) throw new Error('Clave de transmision invalida');
    return { type, data: { server, key } };
  }
  throw new Error('Orden desconocida');
}

export class AdminChannel extends EventEmitter {
  constructor({ password = '', secret = '', now = () => Date.now() } = {}) {
    super();
    this.setMaxListeners(50);
    this.password = password; this.now = now;
    this.secret = createHmac('sha256', 'panelgo-admin').update(secret + '\0' + password).digest();
    this.boot = randomBytes(6).toString('hex');
    this.nextId = 1; this.commands = []; this.results = new Map();
    this.agent = null; this.agentAt = 0;
    this.settings = null; this.settingsHash = '';
    this.previews = new Map();
    this.logos = null; this.logosHash = '';
    this.adminSeenAt = 0; this.failures = new Map();
  }
  get enabled() { return this.password.length >= 8; }

  // --- sesiones ---
  login(password, ip) {
    const now = this.now();
    const tries = (this.failures.get(ip) || []).filter(t => now - t < 10 * 60_000);
    if (tries.length >= 6) return { ok: false, status: 429, error: 'Demasiados intentos. Esperá unos minutos.' };
    if (!this.enabled || !safeEqual(password, this.password)) {
      tries.push(now); this.failures.set(ip, tries);
      if (this.failures.size > 5000) this.failures.clear();
      return { ok: false, status: 401, error: 'Contraseña incorrecta' };
    }
    this.failures.delete(ip);
    const expires = now + SESSION_HOURS * 3600_000;
    const sig = createHmac('sha256', this.secret).update(String(expires)).digest('base64url');
    return { ok: true, cookie: `${COOKIE}=${expires}.${sig}; Path=/; HttpOnly; Secure; SameSite=Strict; Max-Age=${SESSION_HOURS * 3600}` };
  }
  logoutCookie() { return `${COOKIE}=; Path=/; HttpOnly; Secure; SameSite=Strict; Max-Age=0`; }
  session(cookieHeader) {
    if (!this.enabled || typeof cookieHeader !== 'string') return false;
    const raw = cookieHeader.split(';').map(s => s.trim()).find(s => s.startsWith(COOKIE + '='));
    if (!raw) return false;
    const [expires, sig] = raw.slice(COOKIE.length + 1).split('.');
    if (!/^\d+$/.test(expires || '') || Number(expires) < this.now()) return false;
    const expected = createHmac('sha256', this.secret).update(expires).digest('base64url');
    return safeEqual(sig || '', expected);
  }

  // --- órdenes ---
  prune() {
    const now = this.now();
    this.commands = this.commands.filter(c => now - c.createdAt < COMMAND_TTL);
    for (const [id, r] of this.results) if (now - r.at > RESULT_TTL) this.results.delete(id);
  }
  push(body) {
    const command = cleanCommand(body);
    this.prune();
    if (this.commands.length >= 20) throw new Error('Demasiadas ordenes pendientes');
    const entry = { id: this.nextId++, ...command, createdAt: this.now() };
    this.commands.push(entry);
    this.results.set(entry.id, { state: 'pending', at: this.now(), type: entry.type });
    this.emit('command');
    return entry.id;
  }
  pending(after) {
    this.prune();
    return this.commands.filter(c => c.id > after);
  }
  // Entrega las órdenes y borra sus datos del servidor (la clave de transmisión no queda guardada en Render).
  take(after) {
    const list = this.pending(after).map(({ id, type, data, upload }) => ({ id, type, data, ...(upload ? { upload } : {}) }));
    const ids = new Set(list.map(c => c.id));
    this.commands = this.commands.filter(c => !ids.has(c.id));
    for (const c of list) { const r = this.results.get(c.id); if (r) { r.state = 'delivered'; r.at = this.now(); } }
    return list;
  }
  result(body) {
    const id = Number(body?.id);
    if (!Number.isInteger(id) || !this.results.has(id)) return false;
    const message = typeof body.message === 'string' ? body.message.slice(0, 200) : '';
    this.results.set(id, { ...this.results.get(id), state: body.ok === true ? 'ok' : 'error', message, at: this.now() });
    this.emit('result');
    return true;
  }

  // --- estado que manda el lector ---
  acceptStatus(body) {
    if (!body || typeof body !== 'object' || Array.isArray(body)) throw new Error('Estado invalido');
    const pick = (obj, keys) => obj && typeof obj === 'object' ? Object.fromEntries(keys.filter(k => k in obj).map(k => [k, obj[k]])) : null;
    const text = v => typeof v === 'string' ? v.slice(0, 200) : '';
    this.agent = {
      version: text(body.version),
      obs: body.obs === true,
      graphic: pick(body.graphic, ['ready', 'enabled', 'scene', 'safetyLocked', 'error']),
      stream: pick(body.stream, ['active', 'reconnecting', 'timecode', 'skipped', 'total', 'kbps', 'error']),
      streamConfig: pick(body.streamConfig, ['type', 'server', 'keyHint', 'error']),
      follow: pick(body.follow, ['mode', 'status', 'connected']),
      clock: /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$/.test(body.clock || '') ? body.clock : '',
      schedule: Array.isArray(body.schedule) ? body.schedule.slice(0, 40).map(e => ({
        id: text(e?.id).slice(0, 40), start: text(e?.start).slice(0, 16), server: text(e?.server), keyHint: text(e?.keyHint).slice(0, 4),
        state: ['pending', 'done', 'error', 'missed'].includes(e?.state) ? e.state : 'pending', message: text(e?.message) })) : [],
    };
    this.agentAt = this.now();
    if (typeof body.settingsHash === 'string' && body.settingsHash !== this.settingsHash) this.settings = null;
    if (typeof body.logosHash === 'string' && body.logosHash !== this.logosHash) this.logos = null;
    return { settingsHash: this.settings ? this.settingsHash : '', logosHash: this.logos ? this.logosHash : '', wantPreview: this.wantPreview() };
  }
  acceptSettings(body) {
    const hash = typeof body?.hash === 'string' ? body.hash.slice(0, 80) : '';
    this.settings = cleanSettings(body?.settings || {}); this.settingsHash = hash;
  }
  acceptLogos(body) {
    if (!body || !Array.isArray(body.logos) || body.logos.length > 400) throw new Error('Lista de escudos invalida');
    const logos = body.logos.map(l => {
      const file = typeof l?.file === 'string' ? l.file : '', name = typeof l?.name === 'string' ? l.name : '', thumb = typeof l?.thumb === 'string' ? l.thumb : '';
      if (!file || file.length > 200 || file.split(/[\\/]/).includes('..') || name.length > 120 || thumb.length > 60_000 || !thumb.startsWith('data:image/png;base64,')) throw new Error('Escudo invalido');
      return { file, name, thumb };
    });
    this.logos = logos; this.logosHash = typeof body.hash === 'string' ? body.hash.slice(0, 80) : '';
  }
  acceptPreview(kind, data) {
    if (!['program', 'board'].includes(kind)) throw new Error('Vista invalida');
    if (data.length < 4 || data[0] !== 0xff || data[1] !== 0xd8) throw new Error('Imagen invalida');
    this.previews.set(kind, { data, at: this.now() });
  }
  wantPreview() { return this.now() - this.adminSeenAt < 20_000; }
  agentOnline() { return this.agent !== null && this.now() - this.agentAt < 8_000; }

  adminState() {
    this.adminSeenAt = this.now(); this.prune();
    const results = Object.fromEntries([...this.results].map(([id, r]) => [id, { state: r.state, message: r.message || '', type: r.type }]));
    const previews = Object.fromEntries([...this.previews].map(([k, v]) => [k, v.at]));
    return { online: this.agentOnline(), lastSeen: this.agentAt || null, agent: this.agent, settings: this.settings, results, previews,
      logosHash: this.logos ? this.logosHash : '', logosCount: this.logos ? this.logos.length : 0, now: this.now() };
  }
}
