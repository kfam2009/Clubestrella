"""Seguir juego: recorta la cámara amplia de OBS para acompañar la jugada.

Corre en su propio hilo y con su propia conexión a OBS, separado del lector del tablero.
Analiza la cámara en 320x180 (gris) cinco veces por segundo: liviano para una PC vieja.

Modos:
  fixed  -> cámara fija: la fuente queda como estaba (se restaura su posición original).
  follow -> seguir juego: mueve el recorte en OBS.
  test   -> probar: calcula el recorte y lo muestra en el panel, sin tocar OBS.
"""
import base64
import io
import json
import logging
import math
import os
import threading
import time
from pathlib import Path

import importlib
import importlib.util
import sys

import numpy as np
from PIL import Image

from core import OBS
import follow_logic as logic

W, H = logic.W, logic.H
LOGIC_PATH = Path(logic.__file__)
MODES = ('fixed', 'follow', 'test')
STATE_PATH = Path(__file__).with_name('.follow-state.json')
# Cancha vista por la cámara amplia actual del club, en fracciones de la imagen (x, y).
DEFAULT_COURT = [(.06, .36), (.95, .36), (1., .75), (1., 1.), (0., 1.), (0., .72)]
TRANSFORM_KEYS = ('positionX', 'positionY', 'rotation', 'scaleX', 'scaleY', 'alignment', 'boundsType',
                  'boundsAlignment', 'boundsWidth', 'boundsHeight', 'cropLeft', 'cropRight', 'cropTop',
                  'cropBottom', 'cropToBounds')


def restorable(transform):
    """Solo los datos que OBS acepta de vuelta (los tamaños de recuadro en 0 se rechazan)."""
    out = {k: transform[k] for k in TRANSFORM_KEYS if k in transform}
    if out.get('boundsType', 'OBS_BOUNDS_NONE') == 'OBS_BOUNDS_NONE' or out.get('boundsWidth', 0) < 1 or out.get('boundsHeight', 0) < 1:
        out.pop('boundsWidth', None)
        out.pop('boundsHeight', None)
    return out


class FollowOBS(OBS):
    ALLOWED = {'GetCurrentProgramScene', 'GetSceneItemList', 'GetSceneItemTransform', 'SetSceneItemTransform',
               'GetVideoSettings', 'GetSourceScreenshot'}

    def request(self, kind, data=None):
        if kind not in self.ALLOWED:
            raise ValueError('Operacion no permitida')
        rid = str(time.monotonic_ns())
        self.send({'op': 6, 'd': {'requestType': kind, 'requestId': rid, 'requestData': data or {}}})
        while True:
            message = self.receive()
            if message.get('op') == 7 and message['d'].get('requestId') == rid:
                response = message['d']
                if not response['requestStatus']['result']:
                    raise RuntimeError(f'OBS rechazo {kind}')
                return response.get('responseData', {})


# Ajustes que se cambian en vivo desde el panel: (mínimo, máximo, valor de fábrica).
TUNING = {
    'speed': (.06, .45, .30),    # velocidad máxima del paneo (fracción del ancho por segundo)
    'zoom': (1.1, 2.0, 1.7),     # cuánto cierra el plano
    'open': (.55, .85, .68),     # qué tan repartido tiene que estar el juego para abrir (más alto = abre menos)
    'height': (.40, .80, .53),   # altura del recorte dentro de la imagen
    'side': (1.0, 2.0, 1.0),     # cuánto se va hacia la canasta cuando el juego está de un lado
}


def accel(speed):
    """Llega a la velocidad máxima en menos de medio segundo: arranque rápido pero sin golpe."""
    return max(.25, speed * 2.5)


def clean_tuning(values, base=None):
    out = dict(base or {k: v[2] for k, v in TUNING.items()})
    for key, value in (values or {}).items():
        if key not in TUNING:
            raise ValueError('Ajuste desconocido')
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError('Valor invalido')
        low, high, _ = TUNING[key]
        out[key] = round(min(max(float(value), low), high), 3)
    return out


class GameFollower:
    """Hilo de Seguir juego. `feed` da el estado del reloj (corriendo / parado / tablero apagado)."""

    def __init__(self, feed, host='127.0.0.1', port=4455, source='camara 01', court=None, vertical=None,
                 state_path=STATE_PATH, obs_factory=None, logic_path=None, full_clock='10:00'):
        self.feed, self.host, self.port, self.source = feed, host, port, source
        self.full_clock = full_clock
        self.court = court or DEFAULT_COURT
        self.mask = logic.court_mask(self.court)
        self.logic_path = Path(logic_path or LOGIC_PATH)
        self.logic_mtime = self.mtime()
        self.state_path = Path(state_path)
        self.obs_factory = obs_factory or (lambda: FollowOBS(self.host, self.port, os.environ.get('OBS_PASSWORD', '')))
        self.lock = threading.Lock()
        saved = self.load()
        # Siempre arranca en cámara fija. Si el lector se cerró siguiendo, la cámara se restaura sola.
        self.mode = 'fixed'
        self.original = saved.get('original')     # transformación de la cámara antes de tocarla
        base = clean_tuning({'height': vertical}) if vertical is not None else None
        try:
            self.tuning = clean_tuning(saved.get('tuning'), base)
        except ValueError:
            self.tuning = clean_tuning({}, base)
        self.follower = self.new_follower()
        self.connected = False
        self.message = 'Cámara fija'
        self.center, self.width = .5, 1.
        self.stopped = threading.Event()
        self.applied = False
        self.target = (.5, 1.)
        self.place = None
        self.move_lock = threading.Lock()
        self.applied_key = None
        self.tick = 1 / 30           # se ajusta a los cuadros por segundo de OBS al conectarse

    # --- estado guardado: si el lector se cierra siguiendo, al volver restaura la cámara ---
    def load(self):
        try:
            return json.loads(self.state_path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return {}

    def save(self):
        data = {'mode': self.mode, 'original': self.original, 'tuning': self.tuning}
        tmp = self.state_path.with_suffix('.tmp')
        tmp.write_text(json.dumps(data), encoding='utf-8')
        tmp.replace(self.state_path)

    def set_mode(self, mode):
        if mode not in MODES:
            raise ValueError('Modo invalido')
        with self.lock:
            self.mode = mode
            self.save()
        return self.snapshot()

    @property
    def vertical(self):
        return self.tuning['height']

    def new_follower(self):
        t = self.tuning
        return logic.Follower(self.mask, min_width=1 / t['zoom'], pan_speed=t['speed'], pan_accel=accel(t['speed']),
                              open_spread=t['open'], side_bias=t['side'])

    def set_tuning(self, values):
        """Cambia los ajustes en vivo, sin perder lo que el seguimiento ya aprendió del piso."""
        with self.lock:
            self.tuning = clean_tuning(values, self.tuning)
            f, t = self.follower, self.tuning
            f.min_width, f.pan_speed, f.open_spread = 1 / t['zoom'], t['speed'], t['open']
            f.pan_accel = accel(t['speed'])
            f.side_bias = t['side']
            self.save()
        return self.snapshot()

    def mtime(self):
        try:
            return self.logic_path.stat().st_mtime
        except OSError:
            return None

    def reload_logic_if_changed(self):
        """follow_logic.py reemplazado con el lector abierto: se toma solo. Con error, sigue el anterior."""
        global logic
        current = self.mtime()
        if current is None or current == self.logic_mtime:
            return
        self.logic_mtime = current
        try:
            spec = importlib.util.spec_from_file_location('follow_logic', self.logic_path)
            fresh = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(fresh)
            mask = fresh.court_mask(self.court)
            follower = fresh.Follower(mask, min_width=1 / self.tuning['zoom'], pan_speed=self.tuning['speed'],
                                      pan_accel=accel(self.tuning['speed']), open_spread=self.tuning['open'],
                                      side_bias=self.tuning['side'])
        except Exception as exc:
            logging.warning('follow_logic.py con error, se sigue usando la version anterior: %s', exc)
            return
        logic = fresh
        sys.modules['follow_logic'] = fresh
        self.mask, self.follower = mask, follower
        logging.info('Seguir juego actualizado: %s', getattr(fresh, 'LOGIC_VERSION', '?'))

    def snapshot(self):
        with self.lock:
            return {'mode': self.mode, 'connected': self.connected, 'status': self.message,
                    'center': round(self.center, 3), 'width': round(self.width, 3), 'vertical': self.vertical,
                    'tuning': dict(self.tuning), 'limits': {k: [v[0], v[1], v[2]] for k, v in TUNING.items()},
                    'version': getattr(logic, 'LOGIC_VERSION', '?')}

    def clock_stopped(self):
        """Reloj parado, tablero apagado o sin lectura del reloj."""
        feed = self.feed
        with feed.lock:
            if getattr(feed, 'board_off', False):
                return True
            clock = getattr(feed, 'clock', None)
            return not (clock and clock.running)

    def must_open(self):
        """Siempre plano abierto: tablero apagado o reloj parado en el tiempo inicial (10:00): previa,
        partido terminado o tablero reiniciado."""
        feed = self.feed
        with feed.lock:
            if getattr(feed, 'board_off', False):
                return True
            clock = getattr(feed, 'clock', None)
            if clock and clock.running:
                return False
            return str(getattr(feed, 'values', {}).get('clock', '')) == self.full_clock

    def describe(self, wide):
        if self.must_open() and self.width > .95:
            return 'Tablero apagado o en 10:00 · plano completo'
        if wide and self.width > .95:
            return 'Reloj parado · plano completo'
        if self.width > .95:
            return 'Juego abierto · plano completo'
        side = 'izquierda' if self.center < .42 else 'derecha' if self.center > .58 else 'centro'
        return 'Siguiendo · ' + side

    # --- OBS ---
    def locate(self, obs):
        scene = obs.request('GetCurrentProgramScene')['currentProgramSceneName']
        items = obs.request('GetSceneItemList', {'sceneName': scene})['sceneItems']
        item = next((i for i in items if i['sourceName'] == self.source), None)
        if not item:
            raise RuntimeError(f'No esta "{self.source}" en la escena al aire')
        return scene, item['sceneItemId']

    def capture(self, obs):
        reply = obs.request('GetSourceScreenshot', {'sourceName': self.source, 'imageFormat': 'jpg',
                                                    'imageWidth': W, 'imageHeight': H, 'imageCompressionQuality': 60})
        raw = base64.b64decode(reply['imageData'].split(',', 1)[1])
        # A color: el seguimiento le da menos peso a lo gris u oscuro (árbitros).
        return np.asarray(Image.open(io.BytesIO(raw)).convert('RGB').resize((W, H)))

    def restore(self, obs):
        if not self.original:
            return
        scene, item = self.locate(obs)
        obs.request('SetSceneItemTransform', {'sceneName': scene, 'sceneItemId': item,
                                              'sceneItemTransform': restorable(self.original)})
        with self.lock:
            self.original = None
            self.applied = False
            self.save()

    def apply(self, obs, scene, item, info, canvas):
        transform = logic.crop_transform(self.center, self.width, info['sourceWidth'], info['sourceHeight'],
                                   canvas[0], canvas[1], self.vertical)
        obs.request('SetSceneItemTransform', {'sceneName': scene, 'sceneItemId': item, 'sceneItemTransform': transform})

    def run(self):
        threading.Thread(target=self.run_mover, daemon=True).start()
        obs = None
        while not self.stopped.is_set():
            try:
                if obs is None:
                    obs = self.obs_factory()
                    with self.lock:
                        self.connected = True
                self.cycle(obs)
            except Exception as exc:
                logging.warning('Seguir juego: %s', exc)
                with self.lock:
                    self.connected = False
                    self.message = 'Sin conexión con OBS' if obs is None else str(exc)
                    self.place = None
                if obs:
                    try:
                        obs.close()
                    except OSError:
                        pass
                obs = None
                self.stopped.wait(3)

    def cycle(self, obs):
        """Análisis: 5 veces por segundo decide hacia dónde ir. No mueve OBS (eso lo hace el otro hilo)."""
        mode = self.mode
        if mode != 'fixed':
            self.reload_logic_if_changed()
        if mode == 'fixed':
            with self.move_lock:
                if self.original:
                    self.restore(obs)
            with self.lock:
                self.message = 'Cámara fija'
                self.center, self.width = .5, 1.
                self.target = (.5, 1.)
                self.place = None
            self.follower = self.new_follower()
            self.reload_logic_if_changed()
            self.stopped.wait(.5)
            return
        scene, item = self.locate(obs)
        info = obs.request('GetSceneItemTransform', {'sceneName': scene, 'sceneItemId': item})['sceneItemTransform']
        video = obs.request('GetVideoSettings')
        canvas = (video['baseWidth'], video['baseHeight'])
        try:
            fps = video['fpsNumerator'] / video['fpsDenominator']
            self.tick = 1 / min(max(fps, 20.), 60.)
        except (KeyError, ZeroDivisionError, TypeError):
            pass
        with self.move_lock:
            if mode == 'follow' and not self.original:
                with self.lock:
                    self.original = info      # se guarda antes del primer cambio
                    self.save()
            if mode == 'test' and self.original:
                self.restore(obs)
        with self.lock:
            self.place = (scene, item, info, canvas)
        for _ in range(5):
            if self.mode != mode or self.stopped.is_set():
                return
            started = time.monotonic()
            wide = self.clock_stopped()
            force = self.must_open()
            target = self.follower.update(self.capture(obs), wide=wide, force_open=force)
            with self.lock:
                self.target = target
                self.message = ('Probando · ' if mode == 'test' else '') + self.describe(wide)
            self.stopped.wait(max(0., started + .2 - time.monotonic()))

    def glide(self, dt, tau=.12):
        """Acerca el recorte mostrado al objetivo con un movimiento continuo (sin escalones)."""
        k = 1 - math.exp(-dt / tau)
        with self.lock:
            tc, tw = self.target
            self.center += (tc - self.center) * k
            self.width += (tw - self.width) * k
            return self.center, self.width

    def move_step(self, obs, dt):
        """Un paso del movimiento: acerca el recorte y, en Seguir juego, se lo manda a OBS si cambió."""
        if self.mode == 'fixed':
            self.applied_key = None
            return False
        center, width = self.glide(dt)
        with self.lock:
            place = self.place
        if self.mode != 'follow' or not place:
            return False
        scene, item, info, canvas = place
        transform = logic.crop_transform(center, width, info['sourceWidth'], info['sourceHeight'],
                                         canvas[0], canvas[1], self.vertical)
        key = tuple(transform[k] for k in ('cropLeft', 'cropRight', 'cropTop', 'cropBottom'))
        with self.move_lock:
            # Solo con el modo y la cámara original guardada: nunca después de volver a fija.
            if key == self.applied_key or self.mode != 'follow' or not self.original:
                return False
            obs.request('SetSceneItemTransform', {'sceneName': scene, 'sceneItemId': item, 'sceneItemTransform': transform})
            self.applied_key = key
            return True

    def run_mover(self):
        """Mueve el recorte en OBS al mismo ritmo que dibuja OBS (un paso por cuadro), parejo, con su propia conexión."""
        obs, last = None, time.monotonic()
        while not self.stopped.is_set():
            now = time.monotonic()
            dt, last = min(now - last, .2), now
            try:
                if self.mode == 'follow' and self.place and obs is None:
                    obs = self.obs_factory()
                self.move_step(obs, dt)
            except Exception as exc:
                logging.warning('Seguir juego (movimiento): %s', exc)
                if obs:
                    try:
                        obs.close()
                    except OSError:
                        pass
                obs, self.applied_key = None, None
                self.stopped.wait(1)
            self.stopped.wait(max(0., last + self.tick - time.monotonic()))

    def close(self):
        self.stopped.set()
