import base64
import io
import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

import numpy as np
from PIL import Image

from follow_game import GameFollower, restorable, W, H
from follow_logic import Follower, court_mask, crop_transform

FULL = [(0, 0), (1, 0), (1, 1), (0, 1)]


def players(xs, y=120, floor=90):
    """Cancha lisa con jugadores (rectángulos oscuros) en las columnas xs."""
    frame = np.full((H, W), floor, np.uint8)
    for x in xs:
        frame[y - 12:y + 12, int(x) - 3:int(x) + 3] = 20
    return frame


class FollowerTests(unittest.TestCase):
    def run_frames(self, follower, frames, wide=False):
        out = None
        for frame in frames:
            out = follower.update(frame, wide=wide)
        return out

    def test_follows_the_side_where_the_players_are(self):
        f = Follower(court_mask(FULL))
        self.run_frames(f, [players([])] * 5)                    # aprende el piso vacío
        frames = [players([40 + i % 3, 60 - i % 3, 80, 95 + i % 2, 70]) for i in range(150)]
        center, width = self.run_frames(f, frames)
        self.assertLess(center, .45)
        self.assertLess(width, .75)

    def test_static_players_keep_the_shot_when_two_run_away(self):
        f = Follower(court_mask(FULL))
        self.run_frames(f, [players([])] * 5)
        self.run_frames(f, [players([250 + i % 3, 260, 270, 280 - i % 2, 290, 240, 265]) for i in range(150)])
        # Tiro libre: siete quietos en la derecha, dos corriendo hacia la izquierda.
        frames = [players([250, 260, 270, 280, 290, 240, 265, 200 - i * 2, 210 - i * 2]) for i in range(40)]
        center, _ = self.run_frames(f, frames, wide=True)   # tiro libre: reloj parado
        self.assertGreater(center, .55)

    def test_fast_break_follows_the_runners_not_the_ones_left_behind(self):
        # Reloj corriendo: tres salen corriendo a la izquierda, cuatro quedan atrás en la derecha.
        f = Follower(court_mask(FULL), pan_speed=.45, pan_accel=1.1)
        self.run_frames(f, [players([])] * 5)
        self.run_frames(f, [players([250 + i % 3, 260, 270, 280 - i % 2, 240, 265, 255]) for i in range(60)])
        frames = [players([250, 262, 270, 280] + [max(40, 250 - i * 8), max(50, 260 - i * 8), max(45, 265 - i * 8)]) for i in range(20)]
        center, _ = self.run_frames(f, frames)
        self.assertLess(center, .45)

    def test_grey_referee_weighs_less_than_colored_players(self):
        def scene(players_x, referee_x):
            f = np.full((H, W, 3), (150, 110, 60), np.uint8)              # piso de madera
            for x in players_x:
                f[108:132, int(x) - 3:int(x) + 3] = (220, 40, 40)         # camisetas rojas
            f[108:132, int(referee_x) - 3:int(referee_x) + 3] = (125, 125, 125)   # árbitro gris
            return f
        f = Follower(court_mask(FULL))
        self.run_frames(f, [np.full((H, W, 3), (150, 110, 60), np.uint8)] * 5)
        frames = [scene([60 + i % 3, 75, 90 - i % 2], 240 + 2 * (i % 10)) for i in range(150)]
        center, _ = self.run_frames(f, frames)
        self.assertLess(center, .45)                                     # se queda con los jugadores
        # Un equipo de blanco sí cuenta como jugadores.
        g = Follower(court_mask(FULL))
        self.run_frames(g, [np.full((H, W, 3), (150, 110, 60), np.uint8)] * 5)
        def white(xs):
            fr = np.full((H, W, 3), (150, 110, 60), np.uint8)
            for x in xs:
                fr[108:132, int(x) - 3:int(x) + 3] = (235, 235, 235)
            return fr
        center, _ = self.run_frames(g, [white([250 + i % 3, 265, 280 - i % 2]) for i in range(150)])
        self.assertGreater(center, .55)

    def test_clock_stopped_opens_the_shot(self):
        # Tiempo muerto: el reloj se para y los jugadores se van a los bancos (cancha vacía): abre.
        f = Follower(court_mask(FULL))
        self.run_frames(f, [players([])] * 5)
        self.run_frames(f, [players([40 + i % 3, 60, 80 - i % 2]) for i in range(150)])
        _, width = self.run_frames(f, [players([])] * 50, wide=True)
        self.assertGreater(width, .95)

    def test_free_throw_stays_tight(self):
        # Tiro libre: el reloj se para pero los jugadores quedan en la llave: no abre.
        f = Follower(court_mask(FULL))
        self.run_frames(f, [players([])] * 5)
        self.run_frames(f, [players([40 + i % 3, 60, 80 - i % 2, 70, 50]) for i in range(150)])
        center, width = self.run_frames(f, [players([45, 55, 65, 75, 85])] * 150, wide=True)
        self.assertLess(width, .75)
        self.assertLess(center, .45)

    def test_zoom_does_not_breathe(self):
        f = Follower(court_mask(FULL))
        self.run_frames(f, [players([])] * 5)
        changes, last = 0, None
        for i in range(400):
            spread = [30, 300] if (i // 10) % 2 else [150 + i % 3, 160]  # alterna cada 2 s
            _, w = f.update(players(spread + [100 + i % 4]))
            state = w > .83
            changes += last is not None and state != last
            last = state
        self.assertLessEqual(changes, 10)


class TransformTests(unittest.TestCase):
    def test_crop_fills_the_canvas(self):
        t = crop_transform(.25, 2 / 3, 1920, 1080, 1280, 720, vertical=.66)
        self.assertEqual(t['cropLeft'], 0)                       # no se pasa del borde
        self.assertEqual(t['cropLeft'] + t['cropRight'], 640)
        self.assertEqual(t['cropTop'] + t['cropBottom'], 360)
        self.assertEqual((t['boundsWidth'], t['boundsHeight']), (1280., 720.))

    def test_restore_skips_empty_bounds(self):
        out = restorable({'positionX': 0, 'boundsType': 'OBS_BOUNDS_NONE', 'boundsWidth': 0, 'boundsHeight': 0,
                          'sourceWidth': 1920, 'scaleX': .66})
        self.assertNotIn('boundsWidth', out)
        self.assertNotIn('sourceWidth', out)
        self.assertEqual(out['scaleX'], .66)


class FakeOBS:
    def __init__(self):
        self.calls = []
        self.transform = {'positionX': 0., 'positionY': 0., 'rotation': 0., 'scaleX': 2 / 3, 'scaleY': 2 / 3,
                          'alignment': 5, 'boundsType': 'OBS_BOUNDS_NONE', 'boundsAlignment': 0, 'boundsWidth': 0.,
                          'boundsHeight': 0., 'cropLeft': 0, 'cropRight': 0, 'cropTop': 0, 'cropBottom': 0,
                          'sourceWidth': 1920., 'sourceHeight': 1080., 'width': 1280., 'height': 720.}
        self.n = 0

    def request(self, kind, data=None):
        self.calls.append(kind)
        if kind == 'GetCurrentProgramScene':
            return {'currentProgramSceneName': 'Escena'}
        if kind == 'GetSceneItemList':
            return {'sceneItems': [{'sourceName': 'camara 01', 'sceneItemId': 1}]}
        if kind == 'GetSceneItemTransform':
            return {'sceneItemTransform': dict(self.transform)}
        if kind == 'SetSceneItemTransform':
            self.transform.update(data['sceneItemTransform'])
            return {}
        if kind == 'GetVideoSettings':
            return {'baseWidth': 1280, 'baseHeight': 720}
        if kind == 'GetSourceScreenshot':
            self.n += 1
            buf = io.BytesIO()
            Image.fromarray(players([40 + self.n % 3, 60, 80 - self.n % 2])).save(buf, format='JPEG')
            return {'imageData': 'data:image/jpeg;base64,' + base64.b64encode(buf.getvalue()).decode()}
        raise AssertionError(kind)

    def close(self):
        pass


def feed(running=True, clock='08:00', board_off=False):
    return SimpleNamespace(lock=threading.Lock(), board_off=board_off, clock=SimpleNamespace(running=running),
                           values={'clock': clock})


class GameFollowerTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / 'state.json'
        self.obs = FakeOBS()

    def tearDown(self):
        self.dir.cleanup()

    def make(self, running=True):
        return GameFollower(feed(running), court=FULL, state_path=self.path, obs_factory=lambda: self.obs)

    def test_starts_fixed_and_does_not_touch_obs(self):
        g = self.make()
        g.cycle(self.obs)
        self.assertNotIn('SetSceneItemTransform', self.obs.calls)
        self.assertEqual(g.snapshot()['mode'], 'fixed')

    def test_follow_saves_original_and_fixed_restores_it(self):
        g = self.make()
        g.set_mode('follow')
        for _ in range(3):
            g.cycle(self.obs)
            for _ in range(25):
                g.move_step(self.obs, .04)
        self.assertIn('SetSceneItemTransform', self.obs.calls)
        self.assertEqual(self.obs.transform['boundsType'], 'OBS_BOUNDS_SCALE_INNER')
        self.assertIsNotNone(json.loads(self.path.read_text())['original'])
        g.set_mode('fixed')
        g.cycle(self.obs)
        self.assertEqual(self.obs.transform['boundsType'], 'OBS_BOUNDS_NONE')
        self.assertEqual(self.obs.transform['cropLeft'], 0)
        self.assertIsNone(json.loads(self.path.read_text())['original'])

    def test_restart_after_a_crash_restores_the_camera(self):
        g = self.make()
        g.set_mode('follow')
        g.cycle(self.obs)
        for _ in range(10):
            g.move_step(self.obs, .04)
        cropped = dict(self.obs.transform)
        self.assertEqual(cropped['boundsType'], 'OBS_BOUNDS_SCALE_INNER')
        # El lector se cierra siguiendo; al volver a abrirlo arranca en cámara fija y la restaura.
        again = self.make()
        self.assertEqual(again.snapshot()['mode'], 'fixed')
        again.cycle(self.obs)
        self.assertEqual(self.obs.transform['boundsType'], 'OBS_BOUNDS_NONE')

    def test_test_mode_never_moves_obs(self):
        g = self.make()
        g.set_mode('test')
        for _ in range(3):
            g.cycle(self.obs)
            for _ in range(25):
                g.move_step(self.obs, .04)
        self.assertNotIn('SetSceneItemTransform', self.obs.calls)
        self.assertTrue(g.snapshot()['status'].startswith('Probando'))

    def test_clock_stopped_keeps_full_shot(self):
        g = self.make(running=False)
        g.set_mode('test')
        for _ in range(6):
            g.cycle(self.obs)
            for _ in range(25):
                g.move_step(self.obs, .04)
        self.assertGreater(g.snapshot()['width'], .95)
        self.assertIn('Reloj parado', g.snapshot()['status'])

    def test_tuning_is_validated_saved_and_applied_live(self):
        g = self.make()
        g.set_tuning({'speed': .2, 'zoom': 9})                 # zoom fuera de rango: se limita
        self.assertEqual(g.tuning['zoom'], 2.0)
        self.assertAlmostEqual(g.follower.min_width, .5)
        self.assertEqual(g.follower.pan_speed, .2)
        self.assertEqual(json.loads(self.path.read_text())['tuning']['speed'], .2)
        self.assertEqual(self.make().tuning['speed'], .2)       # se recuerda al volver a abrir
        for bad in ({'borrar': 1}, {'speed': 'rapido'}, {'zoom': True}):
            with self.assertRaises(ValueError):
                g.set_tuning(bad)

    def test_logic_file_is_reloaded_and_a_broken_one_is_ignored(self):
        import follow_game, os, shutil, time as _time
        src = Path(follow_game.LOGIC_PATH)
        copy = Path(self.dir.name) / 'follow_logic.py'
        shutil.copy(src, copy)
        g = GameFollower(feed(), court=FULL, state_path=self.path, obs_factory=lambda: self.obs, logic_path=copy)
        original = g.follower
        copy.write_text(src.read_text() + '\nthis is not python(\n')
        os.utime(copy, (_time.time() + 5, _time.time() + 5))
        g.reload_logic_if_changed()
        self.assertIs(g.follower, original)                     # con error: sigue con el anterior
        copy.write_text(src.read_text().replace("LOGIC_VERSION = '", "LOGIC_VERSION = 'nueva-"))
        os.utime(copy, (_time.time() + 10, _time.time() + 10))
        g.reload_logic_if_changed()
        self.assertIsNot(g.follower, original)                  # archivo bueno: se toma solo
        self.assertTrue(g.snapshot()['version'].startswith('nueva-'))
        # Deja el módulo real para los demás tests.
        import importlib.util, sys
        spec = importlib.util.spec_from_file_location('follow_logic', src)
        real = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(real)
        follow_game.logic = sys.modules['follow_logic'] = real

    def test_movement_is_continuous(self):
        g = self.make()
        g.set_mode('follow')
        g.cycle(self.obs)
        g.center, g.width = .5, 2 / 3
        lefts = []
        # El análisis mueve el objetivo de a escalones cada 0,2 s; el movimiento los reparte en pasos chicos.
        for k in range(10):
            g.target = (.5 - .015 * (k + 1), 2 / 3)
            for _ in range(5):
                g.move_step(self.obs, .04)
                lefts.append(self.obs.transform['cropLeft'])
        steps = [abs(b - a) for a, b in zip(lefts, lefts[1:])]
        self.assertLess(max(steps), 30)                          # nunca un salto grande (de 1920 px)
        self.assertGreaterEqual(sum(1 for d in steps if d), 35)  # se mueve casi en cada paso

    def test_board_off_or_full_clock_always_opens(self):
        for kwargs in ({'running': False, 'clock': '10:00'}, {'running': False, 'board_off': True}):
            g = GameFollower(feed(**kwargs), court=FULL, state_path=self.path, obs_factory=lambda: self.obs)
            g.set_mode('test')
            g.follower.typical = 1e9       # aunque haya gente en la cancha
            for _ in range(8):
                g.cycle(self.obs)
                for _ in range(25):
                    g.move_step(self.obs, .04)
            self.assertGreater(g.snapshot()['width'], .95, kwargs)
            self.assertIn('plano completo', g.snapshot()['status'])

    def test_invalid_mode_is_rejected(self):
        with self.assertRaises(ValueError):
            self.make().set_mode('borrar')


class EndpointTests(unittest.TestCase):
    def test_only_the_panel_can_change_the_mode(self):
        import urllib.request, urllib.error
        from agent import local_server
        from unittest.mock import MagicMock
        follower = MagicMock()
        follower.set_mode.side_effect = lambda mode: {'mode': mode}
        feed = MagicMock()
        uplink = SimpleNamespace(config={'cloud_url': ''}, message='')
        server = local_server(feed, uplink, MagicMock(), 0, follower)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            def post(origin):
                req = urllib.request.Request(f'http://127.0.0.1:{port}/api/follow', data=b'{"mode":"follow"}', method='POST',
                                             headers={'Content-Type': 'application/json', 'Origin': origin})
                try:
                    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=5) as r:
                        return r.status, json.loads(r.read())
                except urllib.error.HTTPError as e:
                    return e.code, None
            self.assertEqual(post('http://evil.example')[0], 403)
            follower.set_mode.assert_not_called()
        finally:
            server.shutdown()
            server.server_close()


if __name__ == '__main__':
    unittest.main()
