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
import os
import threading
import time
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

from core import OBS

W, H = 320, 180
MODES = ('fixed', 'follow', 'test')
STATE_PATH = Path(__file__).with_name('.follow-state.json')
# Cancha vista por la cámara amplia actual del club, en fracciones de la imagen (x, y).
DEFAULT_COURT = [(.06, .36), (.95, .36), (1., .75), (1., 1.), (0., 1.), (0., .72)]
TRANSFORM_KEYS = ('positionX', 'positionY', 'rotation', 'scaleX', 'scaleY', 'alignment', 'boundsType',
                  'boundsAlignment', 'boundsWidth', 'boundsHeight', 'cropLeft', 'cropRight', 'cropTop',
                  'cropBottom', 'cropToBounds')


def court_mask(polygon, exclude=()):
    m = Image.new('L', (W, H), 0)
    d = ImageDraw.Draw(m)
    d.polygon([(x * W, y * H) for x, y in polygon], fill=255)
    for x0, y0, x1, y1 in exclude:
        d.rectangle((x0 * W, y0 * H, x1 * W, y1 * H), fill=0)
    return np.asarray(m) > 0


class Follower:
    """Recorte que acompaña el juego como un camarógrafo tranquilo.

    - Sigue dónde están los jugadores (quietos o no) y dónde se mueve el juego.
    - Zoom en dos posiciones (cerrado / abierto) con espera: no "respira".
    - Paneo lento con arranque y frenado suaves."""

    def __init__(self, mask, fps=5, min_width=2 / 3, pan_speed=.14, pan_accel=.20, zoom_speed=.18,
                 threshold=18, open_after=3.5, close_after=3.0, hold=8.0, presence_weight=.6):
        self.mask = mask
        self.fps = fps
        self.min_width = min_width          # 1,5x de zoom como máximo
        self.pan_speed = pan_speed          # fracción del ancho por segundo
        self.pan_accel = pan_accel
        self.zoom_speed = zoom_speed
        self.threshold = threshold
        self.open_after, self.close_after, self.hold = open_after, close_after, hold
        self.presence_weight = presence_weight
        self.prev = None
        self.bg = None
        self.center, self.velocity = .5, 0.
        self.width = 1.
        self.opened = True
        self.since_change = 99.
        self.wide_for = self.tight_for = 0.
        self.target_center = .5
        self.history = []

    @staticmethod
    def clean(m):
        # Quita puntos sueltos (ruido de compresión): exige vecinos marcados.
        return m[1:-1, 1:-1] & (m[:-2, 1:-1] | m[2:, 1:-1]) & (m[1:-1, :-2] | m[1:-1, 2:])

    def columns(self, frame):
        f = frame.astype(np.float32)
        if self.prev is None:
            self.prev, self.bg = frame, f.copy()
            return None
        moving = (np.abs(frame.astype(np.int16) - self.prev.astype(np.int16)) > self.threshold) & self.mask
        self.prev = frame
        # Piso vacío aprendido: se actualiza rápido donde no hay nadie y muy lento donde hay
        # alguien, así un jugador quieto en un tiro libre sigue contando como jugador.
        present = (np.abs(f - self.bg) > 28) & self.mask
        self.bg += np.where(present, .002, .03) * (f - self.bg)
        moving, present = self.clean(moving), self.clean(present)
        return present.sum(axis=0) * self.presence_weight + moving.sum(axis=0)

    def update(self, frame, wide=False):
        """frame: imagen gris 320x180. wide=True abre al plano completo (reloj parado)."""
        dt = 1 / self.fps
        cols = self.columns(frame)
        if cols is not None:
            self.history = (self.history + [cols])[-int(self.fps * 2):]
        total = sum(self.history) if self.history else None
        spread = 1.
        if total is not None and total.sum() >= 40:
            cdf = np.cumsum(total) / total.sum()
            q = lambda p: (np.searchsorted(cdf, p) + 1) / (len(total) + 2)
            spread = q(.90) - q(.10)
            self.target_center = q(.5)
        else:
            self.target_center = .5
        # Zoom: cambia solo si la situación se sostiene y después espera antes de volver a cambiar.
        self.since_change += dt
        self.wide_for = self.wide_for + dt if (wide or spread > .68) else 0.
        self.tight_for = self.tight_for + dt if (not wide and spread < .50) else 0.
        if wide and not self.opened:
            self.opened, self.since_change = True, 0.        # reloj parado: abre enseguida
        elif self.since_change >= self.hold:
            if not self.opened and self.wide_for >= self.open_after:
                self.opened, self.since_change = True, 0.
            elif self.opened and self.tight_for >= self.close_after:
                self.opened, self.since_change = False, 0.
        goal_w = 1. if self.opened else self.min_width
        self.width += float(np.clip(goal_w - self.width, -self.zoom_speed * dt, self.zoom_speed * dt))
        # Paneo con zona muerta, velocidad máxima y aceleración limitada.
        half = self.width / 2
        goal = min(max(self.target_center, half), 1 - half)
        error = goal - self.center
        desired = 0. if abs(error) < .05 else float(np.clip(error * .8, -self.pan_speed, self.pan_speed))
        if abs(error) <= self.velocity ** 2 / (2 * self.pan_accel) and np.sign(error) == np.sign(self.velocity):
            desired = 0.
        self.velocity += float(np.clip(desired - self.velocity, -self.pan_accel * dt, self.pan_accel * dt))
        self.center += self.velocity * dt
        if self.center < half:
            self.center, self.velocity = half, max(self.velocity, 0.)
        if self.center > 1 - half:
            self.center, self.velocity = 1 - half, min(self.velocity, 0.)
        return self.center, self.width


def crop_transform(center, width, source_w, source_h, canvas_w, canvas_h, vertical=.66):
    """Transformación de OBS que muestra el recorte (centro y ancho en fracciones) llenando la pantalla."""
    cw, ch = width * source_w, width * source_h
    left = min(max(center * source_w - cw / 2, 0), source_w - cw)
    top = min(max(vertical * source_h - ch / 2, 0), source_h - ch)
    return {'positionX': 0., 'positionY': 0., 'rotation': 0., 'alignment': 5,
            'boundsType': 'OBS_BOUNDS_SCALE_INNER', 'boundsAlignment': 0,
            'boundsWidth': float(canvas_w), 'boundsHeight': float(canvas_h),
            'cropLeft': int(round(left)), 'cropRight': int(round(source_w - left - cw)),
            'cropTop': int(round(top)), 'cropBottom': int(round(source_h - top - ch))}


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


class GameFollower:
    """Hilo de Seguir juego. `feed` da el estado del reloj (corriendo / parado / tablero apagado)."""

    def __init__(self, feed, host='127.0.0.1', port=4455, source='camara 01', court=None, vertical=.66,
                 state_path=STATE_PATH, obs_factory=None):
        self.feed, self.host, self.port, self.source = feed, host, port, source
        self.vertical = vertical
        self.mask = court_mask(court or DEFAULT_COURT)
        self.state_path = Path(state_path)
        self.obs_factory = obs_factory or (lambda: FollowOBS(self.host, self.port, os.environ.get('OBS_PASSWORD', '')))
        self.lock = threading.Lock()
        saved = self.load()
        # Siempre arranca en cámara fija. Si el lector se cerró siguiendo, la cámara se restaura sola.
        self.mode = 'fixed'
        self.original = saved.get('original')     # transformación de la cámara antes de tocarla
        self.follower = Follower(self.mask)
        self.connected = False
        self.message = 'Cámara fija'
        self.center, self.width = .5, 1.
        self.stopped = threading.Event()
        self.applied = False

    # --- estado guardado: si el lector se cierra siguiendo, al volver restaura la cámara ---
    def load(self):
        try:
            return json.loads(self.state_path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return {}

    def save(self):
        data = {'mode': self.mode, 'original': self.original}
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

    def snapshot(self):
        with self.lock:
            return {'mode': self.mode, 'connected': self.connected, 'status': self.message,
                    'center': round(self.center, 3), 'width': round(self.width, 3), 'vertical': self.vertical}

    def clock_stopped(self):
        """Plano completo con el reloj parado, el tablero apagado o sin lectura del reloj."""
        feed = self.feed
        with feed.lock:
            if getattr(feed, 'board_off', False):
                return True
            clock = getattr(feed, 'clock', None)
            return not (clock and clock.running)

    def describe(self, wide):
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
        return np.asarray(Image.open(io.BytesIO(raw)).convert('L').resize((W, H)))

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
        transform = crop_transform(self.center, self.width, info['sourceWidth'], info['sourceHeight'],
                                   canvas[0], canvas[1], self.vertical)
        obs.request('SetSceneItemTransform', {'sceneName': scene, 'sceneItemId': item, 'sceneItemTransform': transform})

    def run(self):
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
                if obs:
                    try:
                        obs.close()
                    except OSError:
                        pass
                obs = None
                self.stopped.wait(3)

    def cycle(self, obs):
        """Un segundo de trabajo: 5 análisis y 20 movimientos suaves del recorte."""
        mode = self.mode
        if mode == 'fixed':
            if self.original:
                self.restore(obs)
            with self.lock:
                self.message = 'Cámara fija'
                self.center, self.width = .5, 1.
            self.follower = Follower(self.mask)
            self.stopped.wait(.5)
            return
        scene, item = self.locate(obs)
        info = obs.request('GetSceneItemTransform', {'sceneName': scene, 'sceneItemId': item})['sceneItemTransform']
        video = obs.request('GetVideoSettings')
        canvas = (video['baseWidth'], video['baseHeight'])
        if mode == 'follow' and not self.original:
            with self.lock:
                self.original = info      # se guarda antes del primer cambio
                self.save()
        if mode == 'test' and self.original:
            self.restore(obs)
        for _ in range(5):
            if self.mode != mode or self.stopped.is_set():
                return
            started = time.monotonic()
            wide = self.clock_stopped()
            before = (self.center, self.width)
            target = self.follower.update(self.capture(obs), wide=wide)
            # Entre análisis, el recorte se mueve en 4 pasos para que el deslizamiento sea parejo.
            for step in range(1, 5):
                c = before[0] + (target[0] - before[0]) * step / 4
                w = before[1] + (target[1] - before[1]) * step / 4
                with self.lock:
                    self.center, self.width = c, w
                    self.message = ('Probando · ' if mode == 'test' else '') + self.describe(wide)
                if mode == 'follow':
                    self.apply(obs, scene, item, info, canvas)
                self.stopped.wait(max(0., started + step * .05 - time.monotonic()))
            self.stopped.wait(max(0., started + .2 - time.monotonic()))

    def close(self):
        self.stopped.set()
