import test from 'node:test';
import assert from 'node:assert/strict';
import { Readable } from 'node:stream';
import { EventEmitter } from 'node:events';
import { createHandler } from '../server.mjs';
import { AdminChannel, cleanCommand } from '../admin.mjs';

const token = 'x'.repeat(40);
const password = 'clave-del-club';
class Response extends EventEmitter {
  constructor() { super(); this.status = 0; this.headers = {}; this.chunks = []; this.headersSent = false; this.writableEnded = false; }
  setHeader(k, v) { this.headers[k] = v; }
  writeHead(status, headers) { this.status = status; Object.assign(this.headers, headers); this.headersSent = true; }
  write(data) { this.chunks.push(Buffer.from(data)); return true; }
  end(data) { if (data) this.write(data); this.writableEnded = true; this.emit('close'); }
  get body() { return Buffer.concat(this.chunks); }
  get json() { return JSON.parse(this.body.toString()); }
}
const HOST = 'clubestrella-panel.onrender.com';
async function call(app, { method = 'GET', url, body = null, cookie, auth, type = 'application/json', origin = method === 'POST' ? `https://${HOST}` : undefined } = {}) {
  const raw = body === null ? [] : [Buffer.isBuffer(body) ? body : typeof body === 'string' ? body : JSON.stringify(body)];
  const req = Readable.from(raw);
  req.method = method; req.url = url; req.socket = { remoteAddress: '1.2.3.4' };
  req.headers = { host: HOST, 'content-type': type, origin, cookie, authorization: auth };
  const res = new Response(); await app.handler(req, res); return res;
}
const app = () => createHandler({ token, admin: new AdminChannel({ password, secret: token }) });
async function login(a) {
  const res = await call(a, { method: 'POST', url: '/api/admin/login', body: { password } });
  assert.equal(res.status, 200);
  return res.headers['Set-Cookie'].split(';')[0];
}
const agent = { auth: `Bearer ${token}` };

test('admin needs the password; wrong tries are limited', async () => {
  const a = app();
  assert.equal((await call(a, { url: '/api/admin/state' })).status, 401);
  for (let i = 0; i < 6; i++) assert.equal((await call(a, { method: 'POST', url: '/api/admin/login', body: { password: 'nope' } })).status, 401);
  assert.equal((await call(a, { method: 'POST', url: '/api/admin/login', body: { password } })).status, 429);
  const b = app(); const cookie = await login(b);
  assert.match(cookie, /^pg_admin=\d+\./);
  assert.equal((await call(b, { url: '/api/admin/state', cookie })).status, 200);
  assert.equal((await call(b, { url: '/api/admin/state', cookie: cookie.slice(0, -2) + 'xx' })).status, 401);
});

test('without ADMIN_PASSWORD the admin panel stays closed', async () => {
  const a = createHandler({ token, admin: new AdminChannel({ password: '', secret: token }) });
  assert.equal((await call(a, { method: 'POST', url: '/api/admin/login', body: { password: '' } })).status, 503);
});

test('commands from another site are refused', async () => {
  const a = app(); const cookie = await login(a);
  const res = await call(a, { method: 'POST', url: '/api/admin/command', cookie, origin: 'https://evil.example', body: { type: 'stream', data: { action: 'start' } } });
  assert.equal(res.status, 403);
});

test('a command reaches the club PC, the stream key is not kept on Render, and the result comes back', async () => {
  const a = app(); const cookie = await login(a);
  const sent = await call(a, { method: 'POST', url: '/api/admin/command', cookie, body: { type: 'streamConfig', data: { server: 'rtmp://a.rtmp.youtube.com/live2', key: 'abcd-efgh-ijkl-mnop' } } });
  assert.equal(sent.status, 200);
  assert.equal((await call(a, { url: '/api/agent/commands' })).status, 401);
  const got = await call(a, { url: '/api/agent/commands?after=0', ...agent });
  assert.equal(got.json.commands[0].data.key, 'abcd-efgh-ijkl-mnop');
  assert.equal(JSON.stringify(a.admin.commands).includes('abcd'), false);
  assert.equal((await call(a, { url: '/api/admin/state', cookie })).body.toString().includes('abcd-efgh'), false);
  await call(a, { method: 'POST', url: '/api/agent/result', ...agent, origin: undefined, body: { id: sent.json.id, ok: true, message: 'Guardado en OBS' } });
  const state = (await call(a, { url: '/api/admin/state', cookie })).json;
  assert.equal(state.results[sent.json.id].state, 'ok');
});

test('the long wait wakes up as soon as the admin presses a button', async () => {
  const a = app(); const cookie = await login(a);
  const waiting = call(a, { url: '/api/agent/commands?after=0', ...agent });
  await new Promise(r => setTimeout(r, 30));
  await call(a, { method: 'POST', url: '/api/admin/command', cookie, body: { type: 'graphic', data: { enabled: true } } });
  const res = await waiting;
  assert.deepEqual(res.json.commands.map(c => c.type), ['graphic']);
});

test('an old command never runs late', () => {
  let now = 0; const admin = new AdminChannel({ password, secret: token, now: () => now });
  admin.push({ type: 'stream', data: { action: 'start' } });
  now += 31_000;
  assert.deepEqual(admin.take(0), []);
});

test('invalid orders are rejected', () => {
  for (const body of [{ type: 'rm' }, { type: 'stream', data: { action: 'delete' } }, { type: 'streamConfig', data: { server: 'http://x', key: 'abcd' } },
    { type: 'streamConfig', data: { server: 'rtmp://x/live', key: 'a b' } }, { type: 'settings', data: { obs_password: 'x' } },
    { type: 'settings', data: { homeLogo: 'javascript:alert(1)' } }, { type: 'follow', data: { mode: 'crazy' } }])
    assert.throws(() => cleanCommand(body));
  assert.equal(cleanCommand({ type: 'streamConfig', data: { server: ' rtmps://live-api-s.facebook.com:443/rtmp/ ', key: '' } }).data.server, 'rtmps://live-api-s.facebook.com:443/rtmp/');
});

test('status, settings and previews from the club PC reach the admin', async () => {
  const a = app(); const cookie = await login(a);
  await call(a, { url: '/api/admin/state', cookie });
  const st = await call(a, { method: 'POST', url: '/api/agent/status', ...agent, body: { obs: true, settingsHash: 'h1', stream: { active: true, kbps: 5900, key: 'secret' }, streamConfig: { server: 'rtmp://a', keyHint: 'mnop' } } });
  assert.equal(st.json.settingsHash, ''); assert.equal(st.json.wantPreview, true);
  await call(a, { method: 'POST', url: '/api/agent/settings', ...agent, body: { hash: 'h1', settings: { homeName: 'ESTRELLA', awayName: 'PACÍFICO' } } });
  const jpeg = Buffer.from([0xff, 0xd8, 0xff, 0xe0, 1, 2, 3]);
  assert.equal((await call(a, { method: 'POST', url: '/api/agent/preview?kind=program', ...agent, type: 'image/jpeg', body: jpeg })).status, 200);
  const state = (await call(a, { url: '/api/admin/state', cookie })).json;
  assert.equal(state.online, true); assert.equal(state.settings.awayName, 'PACÍFICO');
  assert.equal(state.agent.stream.kbps, 5900); assert.equal('key' in state.agent.stream, false);
  const img = await call(a, { url: '/api/admin/preview/program.jpg', cookie });
  assert.equal(img.status, 200); assert.deepEqual(img.body, jpeg);
  assert.equal((await call(a, { url: '/api/admin/preview/program.jpg' })).status, 401);
});

test('the admin page is served and cannot be framed', async () => {
  const a = app();
  const res = await call(a, { url: '/admin' });
  assert.equal(res.status, 200); assert.equal(res.headers['X-Frame-Options'], 'DENY');
  assert.equal((await call(a, { url: '/admin.js' })).status, 200);
});
