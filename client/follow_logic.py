"""Lógica de Seguir juego: dónde está el juego y qué recorte mostrar.

Este archivo se puede reemplazar con el lector abierto: se toma solo en unos segundos.
Si el archivo nuevo tiene un error, se sigue usando el anterior.
"""
import numpy as np
from PIL import Image, ImageDraw

LOGIC_VERSION = '2026.12.05.4'
W, H = 320, 180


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

    def __init__(self, mask, fps=5, min_width=2 / 3, pan_speed=.14, pan_accel=.20, zoom_speed=.25,
                 threshold=18, open_after=3.5, close_after=3.0, hold=8.0, presence_weight=.6, open_spread=.68, side_bias=1.0):
        self.mask = mask
        self.fps = fps
        self.min_width = min_width          # 1,5x de zoom como máximo
        self.pan_speed = pan_speed          # fracción del ancho por segundo
        self.pan_accel = pan_accel
        self.zoom_speed = zoom_speed
        self.threshold = threshold
        self.open_after, self.close_after, self.hold = open_after, close_after, hold
        self.presence_weight = presence_weight
        self.open_spread = open_spread      # cuánto repartido tiene que estar el juego para abrir
        self.side_bias = side_bias          # >1: con el juego de un lado, el recorte se va más hacia esa canasta
        self.prev = None
        self.bg = None
        self.center, self.velocity = .5, 0.
        self.desired_s = 0.
        self.width = 1.
        self.opened = True
        self.since_change = 99.
        self.wide_for = self.tight_for = 0.
        self.target_center = .5
        self.history = []
        self.motion_history = []
        self.motion_cols = None
        self.lead_pos, self.lead_hold = .5, 0.
        self.rushing = False
        self.opened_by_clock = False
        self.running_for = 0.
        self.stopped_for = 0.
        self.on_court = 0.          # cuánta gente hay en la cancha ahora
        self.typical = None         # cuánta gente hay normalmente con el juego corriendo
        self.empty_for = 0.

    @staticmethod
    def clean(m):
        # Quita puntos sueltos (ruido de compresión): exige vecinos marcados.
        return m[1:-1, 1:-1] & (m[:-2, 1:-1] | m[2:, 1:-1]) & (m[1:-1, :-2] | m[1:-1, 2:])

    @staticmethod
    def split(frame):
        """Gris para detectar personas y un peso por color: camisetas de color pesan más que lo gris u oscuro
        (árbitros de gris o negro, gente al costado). Acepta imagen a color (alto, ancho, 3) o en gris."""
        if frame.ndim == 2:
            return frame, None
        rgb = frame.astype(np.float32)
        top, low = rgb.max(axis=2), rgb.min(axis=2)
        gray = (rgb[..., 0] * .299 + rgb[..., 1] * .587 + rgb[..., 2] * .114).astype(np.uint8)
        saturation = (top - low) / (top + 1)
        colorful = ((saturation > .35) & (top > 70)) | (top > 185)    # camisetas de color o blancas
        dark = top <= 70                                                # camisetas negras o sombras: a medias
        return gray, np.where(colorful, 1., np.where(dark, .5, .1))     # gris medio (árbitros): casi nada

    def columns(self, frame):
        frame, color_weight = self.split(frame)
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
        self.on_court = float(present.sum())
        weight = present * self.presence_weight + moving
        motion = moving.astype(np.float32)
        if color_weight is not None:
            weight = weight * color_weight[1:-1, 1:-1]
            motion = motion * color_weight[1:-1, 1:-1]
        self.motion_cols = motion.sum(axis=0)
        return weight.sum(axis=0)

    @staticmethod
    def median(cols):
        if cols is None or cols.sum() < 10:
            return None
        cdf = np.cumsum(cols) / cols.sum()
        return (np.searchsorted(cdf, .5) + 1) / (len(cols) + 2)

    def update(self, frame, wide=False, force_open=False):
        """frame: imagen 320x180. wide=True: reloj parado. force_open=True: siempre plano abierto
        (tablero apagado o reloj en el tiempo inicial)."""
        dt = 1 / self.fps
        cols = self.columns(frame)
        if cols is not None:
            self.history = (self.history + [cols])[-max(2, int(self.fps * 1.6)):]
            self.motion_history = (self.motion_history + [self.motion_cols])[-max(2, int(self.fps * 1.6)):]
        total = sum(self.history) if self.history else None
        # Contraataque: si en las últimas lecturas la gente se fue toda hacia un lado, no esperar el promedio
        # de 1,6 s; seguir solo el último medio segundo para arrancar enseguida.
        self.rushing = False
        if total is not None and len(self.history) >= 5 and total.sum() >= 40:
            recent = self.history[-3:]
            meds = [self.median(c) for c in recent]
            full = self.median(total)
            if None not in meds and full is not None:
                side = [m - full for m in meds]
                same = all(d > .08 for d in side) or all(d < -.08 for d in side)
                going = (meds[2] - meds[0]) * np.sign(side[-1]) >= -.01
                if same and going and sum(c.sum() for c in recent) >= 40:
                    total, self.rushing = sum(recent), True
        # Contraataque de pocos (solo con el reloj corriendo; en un tiro libre el reloj está parado):
        # 2 o 3 corren y el resto queda atrás. Se mira dónde "llegó" gente en el último medio segundo
        # y se apunta ahí, al frente de la jugada, no al medio de todos.
        lead = None
        if not wide and len(self.history) >= 5:
            arrived = np.clip(self.history[-1] - self.history[-4], 0, None)
            before = np.clip(self.history[-2] - self.history[-5], 0, None)
            base = self.median(sum(self.history))
            a, b = self.median(arrived), self.median(before)
            if a is not None and b is not None and base is not None and arrived.sum() >= .15 * self.history[-1].sum():
                d, e = a - base, b - base
                if abs(d) > .12 and np.sign(d) == np.sign(e) and abs(e) > .06 and (a - b) * np.sign(d) >= -.02:
                    lead, self.rushing = a + np.sign(d) * .03, True
        # Después del contraataque la jugada queda donde llegaron los que corrieron: se mantiene ahí un rato
        # (aunque el resto siga atrás) en vez de volver al medio de todos.
        if lead is not None:
            self.lead_pos, self.lead_hold = lead, 3.0
        elif self.lead_hold > 0 and not wide:
            self.lead_hold -= dt
            lead = self.lead_pos
        else:
            self.lead_hold = 0.
        spread = 1.
        if total is not None and total.sum() >= 40:
            cdf = np.cumsum(total) / total.sum()
            q = lambda p: (np.searchsorted(cdf, p) + 1) / (len(total) + 2)
            spread = q(.90) - q(.10)
            raw = min(max(.5 + (q(.5) - .5) * self.side_bias, 0.), 1.)
        else:
            raw = .5
        if lead is not None:
            raw = min(max(lead, 0.), 1.)
        # El punto a seguir se corre de forma gradual (unas décimas), nunca de golpe: sin tirones.
        self.target_center += (raw - self.target_center) * min(1., dt / .3)
        # Zoom: el reloj manda. Parado: abre enseguida. Cuando vuelve a correr: cierra en un segundo.
        # Durante el juego, abrir o cerrar por cómo está repartido exige que se sostenga y espera entre cambios.
        self.since_change += dt
        self.running_for = 0. if wide else self.running_for + dt
        self.stopped_for = self.stopped_for + dt if wide else 0.
        self.wide_for = self.wide_for + dt if (not wide and spread > self.open_spread) else 0.
        self.tight_for = self.tight_for + dt if (not wide and spread < self.open_spread - .18) else 0.
        # Gente en la cancha: con el juego corriendo se aprende cuánta hay normalmente.
        if not wide and self.on_court > 0:
            self.typical = self.on_court if self.typical is None else self.typical * .98 + self.on_court * .02
        empty = self.typical is not None and self.on_court < self.typical * .35
        self.empty_for = self.empty_for + dt if (wide and empty) else 0.
        # Reloj parado: si la cancha queda casi vacía (tiempo muerto, fin del cuarto) abre.
        # Si los jugadores siguen en la cancha (tiro libre) se queda cerrado mirando la llave.
        # Sin haber visto juego todavía (no sabe cuánta gente es "normal"), abre como antes.
        if force_open:
            if not self.opened:
                self.opened, self.since_change = True, 0.
            self.opened_by_clock = True
        elif wide and ((self.typical is not None and self.empty_for >= 3.0) or (self.typical is None and self.stopped_for >= 2.0)):
            if not self.opened:
                self.opened, self.since_change = True, 0.
            self.opened_by_clock = True
        elif wide:
            pass
        elif self.opened and self.opened_by_clock:
            if self.running_for >= 1.5:
                self.opened, self.opened_by_clock, self.since_change = False, False, 0.
        elif self.opened and not self.opened_by_clock and self.tight_for >= self.close_after:
            self.opened, self.since_change = False, 0.     # arrancó abierto: cierra cuando el juego se arma
        # Con el reloj corriendo el zoom no cambia: se acompaña la jugada solo con paneo (como un camarógrafo).
        goal_w = 1. if self.opened else self.min_width
        # Abrir es lento (unos 4 segundos, como un camarógrafo que se va abriendo); cerrar, algo más ágil.
        out_speed = self.zoom_speed * .4
        self.width += float(np.clip(goal_w - self.width, -self.zoom_speed * dt, out_speed * dt))
        # Paneo con zona muerta, velocidad máxima y aceleración limitada.
        half = self.width / 2
        goal = min(max(self.target_center, half), 1 - half)
        error = goal - self.center
        # Jugada que se escapa (contraataque): el paneo acelera para alcanzarla, sin abrir el plano.
        # Arranca a apurarse antes (8 % de la cancha) y llega al doble de la velocidad elegida.
        far = min(max((abs(error) - .08) / .12, 0.), 1.)
        speed = self.pan_speed * (1 + 1.0 * far)
        # Contra un borde va hasta el final (que la canasta quede bien adentro); en el medio, zona muerta.
        at_edge = goal <= half + 1e-6 or goal >= 1 - half - 1e-6
        dead = .005 if at_edge else .05
        # Lejos, persigue con más ganas (antes iba siempre al 80 % de la distancia por segundo y llegaba tarde).
        gain = .8 + 1.2 * far
        desired = 0. if abs(error) < dead else float(np.clip(error * gain if not at_edge else np.sign(error) * max(abs(error) * gain, .03),
                                                                  -speed, speed))
        if abs(error) <= self.velocity ** 2 / (2 * self.pan_accel) and np.sign(error) == np.sign(self.velocity):
            desired = 0.
        boost = self.pan_accel * (1 + .75 * far)
        # La velocidad buscada también cambia de a poco: arranca suave, toma ritmo y frena suave (sin tirón).
        self.desired_s += (desired - self.desired_s) * min(1., dt / .3)
        self.velocity += float(np.clip(self.desired_s - self.velocity, -boost * dt, boost * dt))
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
