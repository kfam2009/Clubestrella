"""Prueba de punta a punta: celular del administrador -> Render (server.mjs real) -> lector -> OBS simulado."""
import http.cookiejar
import json
import os
import shutil
import socket
import subprocess
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path

import obs_control
import remote_admin
from remote_admin import RemoteAdmin
from logo_library import LogoLibrary
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
TOKEN = 't' * 40
PASSWORD = 'clave-del-club'


class FakeOBS:
    state = None

    def __init__(self):
        self.s = FakeOBS.state

    def request(self, kind, data=None):
        s = self.s
        s['calls'].append(kind)
        if kind == 'GetStreamStatus':
            return {'outputActive': s['live'], 'outputReconnecting': False, 'outputTimecode': '00:01:02.000',
                    'outputSkippedFrames': 3, 'outputTotalFrames': 1500, 'outputBytes': s['bytes']}
        if kind == 'StartStream':
            if not s['config'].get('key'):
                raise RuntimeError('sin clave')
            s['live'] = True; return {}
        if kind == 'StopStream':
            s['live'] = False; return {}
        if kind == 'GetStreamServiceSettings':
            return {'streamServiceType': 'rtmp_custom', 'streamServiceSettings': dict(s['config'])}
        if kind == 'SetStreamServiceSettings':
            s['config'] = dict(data['streamServiceSettings']); return {}
        if kind == 'GetCurrentProgramScene':
            return {'currentProgramSceneName': 'Juego'}
        if kind == 'GetSourceScreenshot':
            return {'imageData': 'data:image/jpg;base64,/9j/4AAQ'}
        raise AssertionError(kind)

    def close(self):
        pass


class FakeGraphic:
    def __init__(self):
        self.ready, self.enabled = False, False

    def status(self):
        return {'ready': self.ready, 'enabled': self.enabled, 'scene': 'Juego', 'source': 'x', 'safetyLocked': False}

    def install(self, url):
        self.ready = True; return self.status()

    def set_enabled(self, enabled):
        self.enabled = enabled; return self.status()


class FakeFollower:
    mode = 'fixed'

    def set_mode(self, mode):
        if mode not in ('fixed', 'follow', 'test'):
            raise ValueError('Modo invalido')
        self.mode = mode

    def snapshot(self):
        return {'mode': self.mode, 'status': 'ok', 'connected': True}


def free_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0)); return s.getsockname()[1]


@unittest.skipUnless(shutil.which('node'), 'node no instalado')
class EndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.port = free_port()
        cls.base = f'http://127.0.0.1:{cls.port}'
        cls.node = subprocess.Popen(['node', str(ROOT / 'server.mjs')], env={**os.environ, 'PORT': str(cls.port), 'INGEST_TOKEN': TOKEN, 'ADMIN_PASSWORD': PASSWORD},
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(50):
            try:
                urllib.request.urlopen(cls.base + '/healthz', timeout=1); break
            except Exception:
                time.sleep(.1)
        cls.tmp = tempfile.TemporaryDirectory()
        obs_control.SETTINGS_PATH = Path(cls.tmp.name) / 'settings.json'
        remote_admin.read_graphic_settings = lambda: obs_control.read_graphic_settings(obs_control.SETTINGS_PATH)
        remote_admin.save_graphic_settings = lambda v: obs_control.save_graphic_settings(v, obs_control.SETTINGS_PATH)
        FakeOBS.state = {'live': False, 'bytes': 0, 'calls': [], 'config': {'server': 'rtmp://a.rtmp.youtube.com/live2', 'key': 'vieja-clave-1234'}}
        cls.graphic, cls.follower = FakeGraphic(), FakeFollower()
        cls.logo_dir = Path(cls.tmp.name) / 'Escudos'; (cls.logo_dir / 'Liga').mkdir(parents=True)
        Image.new('RGBA', (900, 900), (200, 0, 0, 255)).save(cls.logo_dir / 'Pacífico.png')
        Image.new('RGB', (300, 200), (0, 0, 200)).save(cls.logo_dir / 'Liga' / 'Provincial.jpg')
        cls.logos = LogoLibrary(cls.logo_dir)
        cls.agent = RemoteAdmin({'cloud_url': cls.base, 'ingest_token': TOKEN, 'schedule_path': str(Path(cls.tmp.name) / 'prog.json')}, graphic=cls.graphic, follower=cls.follower, obs_factory=FakeOBS, logos=cls.logos)
        cls.agent.start()
        # "Celular": login con cookie
        body = json.dumps({'password': PASSWORD}).encode()
        r = urllib.request.urlopen(urllib.request.Request(cls.base + '/api/admin/login', data=body, method='POST',
                                   headers={'Content-Type': 'application/json', 'Origin': cls.base}), timeout=5)
        cls.cookie = r.headers['Set-Cookie'].split(';')[0]

    @classmethod
    def tearDownClass(cls):
        cls.agent.close(); cls.node.terminate(); cls.node.wait(5); cls.tmp.cleanup()

    def admin(self, path, body=None):
        req = urllib.request.Request(self.base + path, data=None if body is None else json.dumps(body).encode(), method='GET' if body is None else 'POST',
                                     headers={'Content-Type': 'application/json', 'Origin': self.base, 'Cookie': self.cookie})
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.load(r)

    def run_command(self, type_, data, wait=12):
        cid = self.admin('/api/admin/command', {'type': type_, 'data': data})['id']
        end = time.time() + wait
        while time.time() < end:
            r = self.admin('/api/admin/state')['results'].get(str(cid))
            if r and r['state'] in ('ok', 'error'):
                return r
            time.sleep(.1)
        self.fail('sin respuesta de la PC del club')

    def test_1_names_and_logos(self):
        r = self.run_command('settings', {'homeName': 'ESTRELLA', 'awayName': 'PACÍFICO', 'homeLogo': 'data:image/png;base64,iVBORw0KGgo='})
        self.assertEqual(r['state'], 'ok', r)
        self.assertEqual(obs_control.read_graphic_settings(obs_control.SETTINGS_PATH)['awayName'], 'PACÍFICO')
        time.sleep(2.5)
        self.assertEqual(self.admin('/api/admin/state')['settings']['awayName'], 'PACÍFICO')

    def test_1b_club_shields(self):
        time.sleep(2.5)
        st = self.admin('/api/admin/state')
        self.assertEqual(st['logosCount'], 2)
        lib = self.admin('/api/admin/logos')
        self.assertEqual(sorted(l['file'] for l in lib['logos']), ['Liga/Provincial.jpg', 'Pacífico.png'])
        r = self.run_command('settings', {'awayLogo': 'club:Pacífico.png', 'eventLogo': 'club:Liga/Provincial.jpg'})
        self.assertEqual(r['state'], 'ok', r)
        saved = obs_control.read_graphic_settings(obs_control.SETTINGS_PATH)
        self.assertTrue(saved['awayLogo'].startswith('data:image/png;base64,'))
        self.assertTrue(saved['eventLogo'].startswith('data:image/png;base64,'))
        import urllib.error
        with self.assertRaises(urllib.error.HTTPError):  # Render lo rechaza
            self.run_command('settings', {'homeLogo': 'club:../settings.json'})
        with self.assertRaises(ValueError):  # y el lector también
            self.logos.resolve('../settings.json')
        # escudo subido desde el celular: queda guardado en la carpeta
        import base64, io
        b = io.BytesIO(); Image.new('RGBA', (64, 64), (0, 200, 0, 255)).save(b, 'PNG')
        data = 'data:image/png;base64,' + base64.b64encode(b.getvalue()).decode()
        cid = self.admin('/api/admin/command', {'type': 'settings', 'data': {'homeName': 'Villa Mitre', 'homeLogo': data}, 'upload': {'homeLogo': True}})['id']
        for _ in range(100):
            res = self.admin('/api/admin/state')['results'].get(str(cid))
            if res and res['state'] != 'pending' and res['state'] != 'delivered':
                break
            time.sleep(.1)
        self.assertIn('Villa Mitre.png', res['message'])
        self.assertTrue((self.logo_dir / 'Villa Mitre.png').exists())

    def test_2_show_scoreboard(self):
        r = self.run_command('graphic', {'enabled': True})
        self.assertEqual((r['state'], r['message']), ('ok', 'Marcador en pantalla'))
        self.assertTrue(self.graphic.ready and self.graphic.enabled)

    def test_3_follow(self):
        self.assertEqual(self.run_command('follow', {'mode': 'follow'})['state'], 'ok')
        self.assertEqual(self.follower.mode, 'follow')

    def test_4_stream_key_and_live(self):
        r = self.run_command('streamConfig', {'server': 'rtmp://a.rtmp.youtube.com/live2', 'key': 'abcd-efgh-ijkl-9876'})
        self.assertEqual(r['state'], 'ok', r); self.assertIn('9876', r['message']); self.assertNotIn('abcd', r['message'])
        self.assertEqual(FakeOBS.state['config']['key'], 'abcd-efgh-ijkl-9876')
        r = self.run_command('streamConfig', {'server': 'rtmp://otro/live', 'key': ''})
        self.assertEqual(FakeOBS.state['config'], {'server': 'rtmp://otro/live', 'key': 'abcd-efgh-ijkl-9876', 'use_auth': False})
        self.assertEqual(self.run_command('stream', {'action': 'start'})['message'], 'Transmisión iniciada · AL AIRE')
        r = self.run_command('streamConfig', {'server': 'rtmp://x/live', 'key': 'zzzz-zzzz'})
        self.assertEqual(r['state'], 'error')  # no se cambia al aire
        time.sleep(2.5)
        st = self.admin('/api/admin/state')
        self.assertTrue(st['online']); self.assertTrue(st['agent']['stream']['active'])
        self.assertEqual(st['agent']['streamConfig']['keyHint'], '9876')
        self.assertNotIn('abcd-efgh', json.dumps(st))
        self.assertEqual(self.run_command('stream', {'action': 'stop'})['message'], 'Transmisión detenida')
        self.assertFalse(FakeOBS.state['live'])


    def test_5_schedule(self):
        import datetime
        FakeOBS.state['live'] = False
        now = datetime.datetime.now().replace(second=0, microsecond=0)
        soon = (now + datetime.timedelta(minutes=10)).strftime('%Y-%m-%dT%H:%M')
        r = self.run_command('scheduleAdd', {'start': soon, 'server': 'rtmp://a.rtmp.youtube.com/live2', 'key': 'prog-clave-5555'})
        self.assertEqual(r['state'], 'ok', r)
        past = (now - datetime.timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M')
        self.assertEqual(self.run_command('scheduleAdd', {'start': past, 'server': 'rtmp://x/live', 'key': 'abcd1234'})['state'], 'error')
        time.sleep(2.5)
        st = self.admin('/api/admin/state')
        sched = st['agent']['schedule']
        self.assertEqual([(e['start'], e['keyHint'], e['state']) for e in sched], [(soon, '5555', 'pending')])
        self.assertNotIn('prog-clave', json.dumps(st))
        # Llega la hora (simulada): pone URL y clave en OBS e inicia
        real_now = self.agent.now
        self.agent.now = lambda: now + datetime.timedelta(minutes=10, seconds=20)
        try:
            self.assertTrue(self.agent.run_schedule_once())
        finally:
            self.agent.now = real_now
        self.assertTrue(FakeOBS.state['live'])
        self.assertEqual(FakeOBS.state['config']['key'], 'prog-clave-5555')
        entry = self.agent.load_schedule()[0]
        self.assertEqual((entry['state'], entry['key']), ('done', ''))
        FakeOBS.state['live'] = False
        # Una vencida (PC apagada más de 30 min) no arranca tarde
        later = (now + datetime.timedelta(minutes=20)).strftime('%Y-%m-%dT%H:%M')
        self.run_command('scheduleAdd', {'start': later, 'server': 'rtmp://x/live', 'key': 'abcd1234'})
        self.agent.now = lambda: now + datetime.timedelta(minutes=60)
        try:
            self.assertIsNone(self.agent.run_schedule_once())
        finally:
            self.agent.now = real_now
        self.assertFalse(FakeOBS.state['live'])
        self.assertEqual([e['state'] for e in self.agent.load_schedule()], ['done', 'missed'])
        # Quitar una programada
        third = (now + datetime.timedelta(days=1)).strftime('%Y-%m-%dT%H:%M')
        self.run_command('scheduleAdd', {'start': third, 'server': 'rtmp://x/live', 'key': 'abcd1234'})
        entry = [e for e in self.agent.load_schedule() if e['start'] == third][0]
        self.assertEqual(self.run_command('scheduleDelete', {'id': entry['id']})['state'], 'ok')
        self.assertNotIn(third, [e['start'] for e in self.agent.load_schedule()])


if __name__ == '__main__':
    unittest.main()
