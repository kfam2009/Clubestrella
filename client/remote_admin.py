"""Órdenes del administrador por internet (panel /admin en Render), sin ZeroTier ni puertos abiertos.

La PC del club pregunta a Render si hay órdenes nuevas (espera larga) y las aplica en OBS:
nombres y escudos, mostrar/ocultar marcador, Seguir juego, iniciar/detener transmisión, URL y clave.
La clave de transmisión nunca vuelve a Render: solo se informan sus últimos 4 caracteres.
"""
import base64
import datetime
import os
import uuid
from pathlib import Path
import hashlib
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.request

try:
    from core import OBS
except ImportError:  # pruebas
    OBS = object
from obs_control import read_graphic_settings, save_graphic_settings

STREAM_READ = {'GetStreamStatus', 'GetStreamServiceSettings', 'GetCurrentProgramScene', 'GetSourceScreenshot'}
STREAM_WRITE = {'StartStream', 'StopStream', 'SetStreamServiceSettings'}
SERVER_RE = re.compile(r'^(rtmps?|srt)://[^\s"\'<>]+$', re.I)
KEY_RE = re.compile(r'^[^\s"\'<>]{4,300}$')
FOLLOW_TEXT = {'fixed': 'Cámara fija', 'follow': 'Seguir juego', 'test': 'Prueba sin aire'}
VERSION = '2026.12.05.1'
SCHEDULE_PATH = Path(__file__).with_name('.programacion.json')
START_RE = re.compile(r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$')
LATE_LIMIT = 30 * 60   # si la PC estaba apagada, hasta 30 minutos tarde todavía arranca


class StreamOBS(OBS):
    """Conexión a OBS limitada a la transmisión y a capturas de la salida."""

    def request(self, kind, data=None):
        if kind not in STREAM_READ | STREAM_WRITE:
            raise ValueError('Operacion no permitida')
        rid = str(time.monotonic_ns())
        self.send({'op': 6, 'd': {'requestType': kind, 'requestId': rid, 'requestData': data or {}}})
        while True:
            message = self.receive()
            if message.get('op') == 7 and message['d'].get('requestId') == rid:
                response = message['d']
                if not response['requestStatus']['result']:
                    raise RuntimeError(response['requestStatus'].get('comment') or 'OBS rechazo la operacion')
                return response.get('responseData', {})


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def key_hint(key):
    return key[-4:] if isinstance(key, str) and len(key) >= 8 else ('••' if key else '')


def settings_hash(settings):
    return hashlib.sha1(json.dumps(settings, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


class RemoteAdmin:
    def __init__(self, config, graphic=None, follower=None, feed=None, graphic_url='', obs_factory=None, opener=None, logos=None):
        self.base = config['cloud_url'].rstrip('/')
        self.token = config['ingest_token']
        self.port = config.get('obs_port', 4455)
        self.password = config.get('obs_password', '')
        self.graphic, self.follower, self.feed, self.graphic_url = graphic, follower, feed, graphic_url
        self.logos = logos
        self.obs_factory = obs_factory or (lambda: StreamOBS('127.0.0.1', self.port, self.password))
        self.opener = opener or urllib.request.build_opener(NoRedirect())
        self.after = 0
        self.boot = ''
        self.stopped = threading.Event()
        self.stream_lock = threading.Lock()
        self.last_bytes = None
        self.config_cache = None
        self.config_at = 0
        self.message = 'Panel del administrador: conectando'
        self.schedule_path = Path(config.get('schedule_path') or SCHEDULE_PATH)
        self.schedule_lock = threading.Lock()
        self.now = datetime.datetime.now

    # --- programación (queda guardada en la PC del club) ---
    def load_schedule(self):
        try:
            data = json.loads(self.schedule_path.read_text(encoding='utf-8'))
            return [e for e in data if isinstance(e, dict) and START_RE.match(str(e.get('start', '')))]
        except Exception:
            return []

    def save_schedule(self, entries):
        tmp = self.schedule_path.with_suffix('.tmp')
        tmp.write_text(json.dumps(entries, ensure_ascii=False, indent=1), encoding='utf-8')
        os.replace(tmp, self.schedule_path)

    def schedule_add(self, start, server, key):
        start, server, key = str(start), str(server).strip(), str(key).strip()
        if not START_RE.match(start):
            raise ValueError('Fecha u hora inválida')
        when = datetime.datetime.strptime(start, '%Y-%m-%dT%H:%M')
        if when < self.now() - datetime.timedelta(minutes=1):
            raise ValueError('Esa fecha y hora ya pasó')
        if not SERVER_RE.match(server) or len(server) > 300:
            raise ValueError('La URL debe empezar con rtmp://, rtmps:// o srt://')
        if not KEY_RE.match(key):
            raise ValueError('Falta la clave de transmisión')
        with self.schedule_lock:
            entries = self.load_schedule()
            if len([e for e in entries if e.get('state') == 'pending']) >= 30:
                raise ValueError('Demasiadas transmisiones programadas')
            entries.append({'id': uuid.uuid4().hex[:10], 'start': start, 'server': server, 'key': key, 'state': 'pending', 'message': ''})
            self.save_schedule(entries)
        return f"Programada para el {when:%d/%m} a las {when:%H:%M}"

    def schedule_delete(self, entry_id):
        with self.schedule_lock:
            entries = self.load_schedule()
            kept = [e for e in entries if e.get('id') != entry_id]
            if len(kept) == len(entries):
                raise ValueError('Esa transmisión ya no está en la programación')
            self.save_schedule(kept)
        return 'Transmisión quitada de la programación'

    def schedule_public(self):
        """Lo que ve el administrador: sin la clave (solo los últimos 4 caracteres)."""
        out = []
        for e in sorted(self.load_schedule(), key=lambda e: e['start']):
            out.append({'id': e.get('id', ''), 'start': e['start'], 'server': str(e.get('server', ''))[:200],
                        'keyHint': key_hint(e.get('key', '')), 'state': e.get('state', 'pending'), 'message': str(e.get('message', ''))[:160]})
        return out[-40:]

    def run_schedule_once(self):
        now = self.now()
        with self.schedule_lock:
            entries = self.load_schedule()
            due = None
            changed = False
            for e in entries:
                if e.get('state') != 'pending':
                    continue
                when = datetime.datetime.strptime(e['start'], '%Y-%m-%dT%H:%M')
                if when > now:
                    continue
                if (now - when).total_seconds() > LATE_LIMIT:
                    e['state'], e['message'] = 'missed', 'No arrancó: a esa hora el lector u OBS no estaban abiertos'
                    changed = True
                elif due is None:
                    due = e
            # Las terminadas de hace más de 2 días se borran solas.
            old = now - datetime.timedelta(days=2)
            kept = [e for e in entries if e.get('state') == 'pending' or datetime.datetime.strptime(e['start'], '%Y-%m-%dT%H:%M') > old]
            if changed or len(kept) != len(entries):
                self.save_schedule(kept)
        if due is None:
            return None
        try:
            if self.stream_status()['active']:
                ok, message = False, 'No arrancó: ya había una transmisión al aire'
            else:
                self.set_stream_config(due['server'], due['key'])
                message, ok = self.stream('start'), True
        except Exception as exc:
            ok, message = False, 'No arrancó: ' + (str(exc) or 'error de OBS')[:120]
        with self.schedule_lock:
            entries = self.load_schedule()
            for e in entries:
                if e.get('id') == due['id']:
                    e['state'], e['message'] = ('done' if ok else 'error'), message
                    e['key'] = ''  # ya usada: no queda guardada
            self.save_schedule(entries)
        logging.info('Programación %s: %s', due['start'], 'arrancó' if ok else 'falló')
        return ok

    def run_schedule(self):
        while not self.stopped.is_set():
            try:
                self.run_schedule_once()
            except Exception:
                logging.exception('Programación')
            self.stopped.wait(5)

    # --- HTTP hacia Render ---
    def http(self, method, path, body=None, kind='application/json', timeout=8):
        data = body if isinstance(body, (bytes, type(None))) else json.dumps(body).encode()
        request = urllib.request.Request(self.base + path, data=data, method=method,
                                         headers={'Authorization': 'Bearer ' + self.token, **({'Content-Type': kind} if data is not None else {})})
        with self.opener.open(request, timeout=timeout) as response:
            raw = response.read(65536)
        return json.loads(raw or b'{}')

    # --- OBS ---
    def obs_call(self, *calls):
        obs = self.obs_factory()
        try:
            return [obs.request(kind, data) for kind, data in calls]
        finally:
            obs.close()

    def stream_status(self):
        (s,) = self.obs_call(('GetStreamStatus', None))
        now = time.monotonic()
        kbps = 0
        if s.get('outputActive') and self.last_bytes and s.get('outputBytes', 0) >= self.last_bytes[1]:
            dt = now - self.last_bytes[0]
            if dt > .5:
                kbps = round((s['outputBytes'] - self.last_bytes[1]) * 8 / 1000 / dt)
        self.last_bytes = (now, s.get('outputBytes', 0)) if s.get('outputActive') else None
        return {'active': bool(s.get('outputActive')), 'reconnecting': bool(s.get('outputReconnecting')),
                'timecode': s.get('outputTimecode', ''), 'skipped': s.get('outputSkippedFrames', 0),
                'total': s.get('outputTotalFrames', 0), 'kbps': kbps}

    def stream_config(self, force=False):
        if not force and self.config_cache and time.monotonic() - self.config_at < 10:
            return self.config_cache
        (c,) = self.obs_call(('GetStreamServiceSettings', None))
        settings = c.get('streamServiceSettings') or {}
        kind = c.get('streamServiceType', '')
        server = settings.get('server', '')
        if kind == 'rtmp_common':
            server = f"{settings.get('service', 'Servicio')} ({server or 'auto'})"
        self.config_cache = {'type': kind, 'server': server[:200], 'keyHint': key_hint(settings.get('key', ''))}
        self.config_at = time.monotonic()
        return self.config_cache

    # --- órdenes ---
    def execute(self, command):
        kind, data = command.get('type'), command.get('data') or {}
        if kind == 'settings':
            saved = []
            if self.logos:
                data = self.logos.resolve_settings(data)
                for side in ('home', 'away'):
                    logo, name = data.get(side + 'Logo', ''), data.get(side + 'Name', '')
                    if logo.startswith('data:image/') and name and command.get('upload', {}).get(side + 'Logo'):
                        try:
                            file = self.logos.keep_upload(name, logo)
                            if file:
                                saved.append(file)
                        except Exception:
                            pass
            save_graphic_settings(data)
            return 'Nombres y escudos aplicados al marcador' + (' · guardado en Escudos: ' + ', '.join(saved) if saved else '')
        if kind == 'graphic':
            if not self.graphic:
                raise RuntimeError('Control del marcador no disponible')
            enabled = data.get('enabled')
            if type(enabled) is not bool:
                raise ValueError('Orden invalida')
            if not self.graphic.status()['ready']:
                self.graphic.install(self.graphic_url)
            result = self.graphic.set_enabled(enabled)
            return 'Marcador en pantalla' if result['enabled'] else 'Marcador oculto'
        if kind == 'follow':
            if not self.follower:
                raise RuntimeError('Seguir juego no disponible')
            self.follower.set_mode(data.get('mode'))
            return FOLLOW_TEXT.get(data.get('mode'), 'Cámara') + ' activado'
        if kind == 'stream':
            return self.stream(data.get('action'))
        if kind == 'streamConfig':
            return self.set_stream_config(data.get('server', ''), data.get('key', ''))
        if kind == 'scheduleAdd':
            return self.schedule_add(data.get('start', ''), data.get('server', ''), data.get('key', ''))
        if kind == 'scheduleDelete':
            return self.schedule_delete(str(data.get('id', '')))
        raise ValueError('Orden desconocida')

    def stream(self, action):
        with self.stream_lock:
            active = self.stream_status()['active']
            if action == 'start':
                if active:
                    return 'La transmisión ya estaba al aire'
                self.obs_call(('StartStream', None))
                for _ in range(16):  # OBS tarda unos segundos en conectar con YouTube
                    time.sleep(.5)
                    if self.stream_status()['active']:
                        return 'Transmisión iniciada · AL AIRE'
                raise RuntimeError('OBS no pudo salir al aire: revisá la URL, la clave y el internet del club')
            if action == 'stop':
                if not active:
                    return 'La transmisión ya estaba detenida'
                self.obs_call(('StopStream', None))
                return 'Transmisión detenida'
            raise ValueError('Accion invalida')

    def set_stream_config(self, server, key):
        server, key = str(server).strip(), str(key).strip()
        if not SERVER_RE.match(server) or len(server) > 300:
            raise ValueError('La URL debe empezar con rtmp://, rtmps:// o srt://')
        if key and not KEY_RE.match(key):
            raise ValueError('Clave de transmisión inválida')
        with self.stream_lock:
            if self.stream_status()['active']:
                raise RuntimeError('No se puede cambiar la URL ni la clave con la transmisión al aire')
            if not key:
                (current,) = self.obs_call(('GetStreamServiceSettings', None))
                key = (current.get('streamServiceSettings') or {}).get('key', '')
                if not key:
                    raise ValueError('Falta la clave de transmisión')
            self.obs_call(('SetStreamServiceSettings', {'streamServiceType': 'rtmp_custom',
                                                         'streamServiceSettings': {'server': server, 'key': key, 'use_auth': False}}))
        self.stream_config(force=True)
        return 'URL y clave guardadas en OBS (clave terminada en ' + key_hint(key) + ')'

    def poll_commands(self):
        reply = self.http('GET', f'/api/agent/commands?after={self.after}', timeout=25)
        if reply.get('boot') != self.boot:  # Render se reinició: los números de orden empiezan de nuevo
            self.boot, self.after = reply.get('boot', ''), 0
        for command in reply.get('commands', []):
            self.after = max(self.after, int(command.get('id', 0)))
            try:
                message, ok = self.execute(command), True
            except Exception as exc:
                message, ok = (str(exc) or 'No se pudo aplicar')[:200], False
                logging.info('Orden del administrador rechazada (%s)', command.get('type'))
            try:
                self.http('POST', '/api/agent/result', {'id': command.get('id'), 'ok': ok, 'message': message})
            except Exception:
                pass

    def run_commands(self):
        while not self.stopped.is_set():
            try:
                self.poll_commands()
                self.message = 'Panel del administrador conectado'
            except urllib.error.HTTPError as exc:
                self.message = 'Render rechazó la clave del lector' if exc.code == 401 else f'Panel del administrador: HTTP {exc.code}'
                self.stopped.wait(5)
            except Exception:
                self.message = 'Panel del administrador: sin conexión, reintentando'
                self.stopped.wait(3)

    # --- estado hacia Render ---
    def collect(self):
        status = {'version': VERSION, 'obs': False}
        try:
            status['stream'] = self.stream_status()
            status['obs'] = True
            status['streamConfig'] = self.stream_config()
        except Exception:
            status['stream'] = {'active': False, 'error': 'Sin conexión con OBS'}
        if self.graphic:
            try:
                status['graphic'] = self.graphic.status()
            except Exception:
                status['graphic'] = {'ready': False, 'enabled': False, 'error': 'Sin conexión con OBS'}
        if self.follower:
            try:
                f = self.follower.snapshot()
                status['follow'] = {'mode': f['mode'], 'status': f['status'], 'connected': f['connected']}
            except Exception:
                pass
        if self.logos:
            try:
                self.logos.scan()
                status['logosHash'] = self.logos.catalog()['hash']
            except Exception:
                pass
        try:
            status['schedule'] = self.schedule_public()
            status['clock'] = self.now().strftime('%Y-%m-%dT%H:%M')
        except Exception:
            pass
        settings = read_graphic_settings()
        status['settingsHash'] = settings_hash(settings)
        return status, settings

    def upload_previews(self):
        try:
            (scene,) = self.obs_call(('GetCurrentProgramScene', None))
            (shot,) = self.obs_call(('GetSourceScreenshot', {'sourceName': scene['currentProgramSceneName'], 'imageFormat': 'jpg',
                                                             'imageWidth': 640, 'imageHeight': 360, 'imageCompressionQuality': 60}))
            image = base64.b64decode(shot['imageData'].split(',', 1)[1])
            self.http('POST', '/api/agent/preview?kind=program', image, kind='image/jpeg')
        except Exception:
            pass
        if self.feed is not None:
            try:
                with self.feed.lock:
                    board = self.feed.board
                if board and board[:2] == b'\xff\xd8':
                    self.http('POST', '/api/agent/preview?kind=board', board, kind='image/jpeg')
            except Exception:
                pass

    def run_status(self):
        last_preview = 0
        while not self.stopped.is_set():
            started = time.monotonic()
            try:
                status, settings = self.collect()
                reply = self.http('POST', '/api/agent/status', status)
                if reply.get('settingsHash') != status['settingsHash']:
                    self.http('POST', '/api/agent/settings', {'hash': status['settingsHash'], 'settings': settings}, timeout=20)
                if self.logos and 'logosHash' in status and reply.get('logosHash') != status['logosHash']:
                    self.http('POST', '/api/agent/logos', self.logos.catalog(), timeout=30)
                if reply.get('wantPreview') and time.monotonic() - last_preview >= 3:
                    last_preview = time.monotonic()
                    self.upload_previews()
            except Exception:
                pass
            self.stopped.wait(max(.3, 2 - (time.monotonic() - started)))

    def start(self):
        for target in (self.run_commands, self.run_status, self.run_schedule):
            threading.Thread(target=target, daemon=True).start()

    def close(self):
        self.stopped.set()
