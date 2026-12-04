"""Runs on the client's PC. OBS stays on localhost; only score data goes to Render."""
import argparse
import html
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

from core import Feed, OBS
from continuous_video import ContinuousVideo
from obs_control import GraphicControl,make_control_server
from follow_game import GameFollower
from program_preview import ProgramPreview
try:
    from remote_admin import RemoteAdmin
except ImportError:  # instalación sin el panel del administrador
    RemoteAdmin = None
try:
    from logo_library import LogoLibrary
except ImportError:
    LogoLibrary = None

ROOT = Path(__file__).resolve().parent


def load_config(path,local_only=False):
    config=json.loads(Path(path).read_text(encoding='utf-8-sig')) if Path(path).exists() else {}
    cloud=config.get('cloud_url','').strip().rstrip('/')
    url=urllib.parse.urlsplit(cloud)
    local=url.hostname in ('localhost','127.0.0.1')
    if not local_only and (not url.hostname or url.username or url.password or url.query or url.fragment or url.path not in ('','/')):
        raise ValueError('Usar la URL base del panel, sin ruta, usuario ni clave.')
    if not local_only and url.scheme!='https' and not (local and url.scheme=='http'):
        raise ValueError('La URL de Render debe usar https://')
    token=config.get('ingest_token','')
    if not local_only and (not isinstance(token,str) or len(token)<32 or 'REPLACE_' in token):
        raise ValueError('Configurar la clave INGEST_TOKEN del servicio de Render.')
    if config.get('obs_host','127.0.0.1') not in ('127.0.0.1','localhost'):
        raise ValueError('Este lector debe ejecutarse en la misma PC que OBS.')
    port=int(config.get('obs_port',4455))
    if not 1<=port<=65535:raise ValueError('Puerto OBS invalido')
    return {**config,'cloud_url':'' if local_only else cloud,'ingest_token':token,'obs_port':port}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):return None


class Uplink:
    def __init__(self,feed,config):
        self.feed=feed;self.config=config;self.message='Esperando envio a Render';self.last_ok=None
        self.opener=urllib.request.build_opener(NoRedirect())

    def run(self):
        last_signature=None;last_sent=0
        while True:
            state=self.feed.snapshot()
            signature=tuple(state.get(k) for k in ('clock','homeScore','awayScore','period','connected','boardOff'))+tuple(state['fields'][k]['valid'] for k in ('clock','homeScore','awayScore','period'))
            if signature==last_signature and time.monotonic()-last_sent<1:
                with self.feed.lock:self.feed.lock.wait_for(lambda:self.feed.revision!=state['revision'],timeout=.2)
                continue
            # Keep frames, source details, PID and credentials on the client PC.
            payload={k:state[k] for k in ('clock','homeScore','awayScore','period','fields','connected','updatedAt','boardOff')}
            request=urllib.request.Request(self.config['cloud_url']+'/api/ingest',data=json.dumps(payload).encode(),
                headers={'Content-Type':'application/json','Authorization':'Bearer '+self.config['ingest_token']},method='POST')
            try:
                with self.opener.open(request,timeout=3) as response:
                    if response.status!=200:raise RuntimeError('Respuesta inesperada de Render')
                    response.read(2048)
                self.last_ok=time.time();self.message='Datos enviados a Render'
                last_signature=signature;last_sent=time.monotonic()
            except urllib.error.HTTPError as exc:
                self.message='Clave rechazada por Render' if exc.code==401 else f'Render respondio HTTP {exc.code}'
            except Exception:
                self.message='No se pudo enviar a Render; reintentando'
            if self.message!='Datos enviados a Render':time.sleep(1)


def local_server(feed,uplink,game,port,follower=None):
    page='''<!doctype html><html lang="es"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Club Estrella - Lector local</title><style>body{margin:32px auto;max-width:850px;padding:0 20px;background:#101620;color:#eef2f8;font:16px Arial}h1{color:#ffd348}section{display:grid;grid-template-columns:repeat(4,1fr);gap:10px}section div{padding:20px 10px;background:#1d2939;border-radius:10px}strong{display:block;margin-top:12px;font-size:34px}img{width:100%;max-height:300px;object-fit:contain;background:#080b10;margin:20px 0}a{color:#76e4b2}.stale{opacity:.45}@media(max-width:500px){section{grid-template-columns:1fr 1fr}}</style>
<h1>Club Estrella · lector local</h1><p id="status">Conectando con OBS local...</p><p id="cloud"></p>
<section><div>Reloj<strong id="clock">--:--</strong></div><div>Local<strong id="homeScore">--</strong></div><div>Visita<strong id="awayScore">--</strong></div><div>Período<strong id="period">--</strong></div></section>
<style>.monitors{display:grid;grid-template-columns:1fr 1.7fr;gap:15px;margin-top:24px}.monitors figure{margin:0;min-width:0}.monitors img{height:240px;object-fit:contain;margin:8px 0;background:#050505}figcaption{font-weight:bold}#gameStatus{font-size:12px;font-weight:normal}club-game{display:block;height:240px;background:#050505;margin:8px 0}club-game video{object-fit:contain}@media(max-width:520px){.monitors{grid-template-columns:1fr}}</style>
<div class="monitors"><figure><figcaption>Tablero</figcaption><img id="board" alt="Última captura del tablero"></figure><figure><figcaption>Juego <span id="gameStatus">Conectando video continuo</span></figcaption><club-game data-enabled="true" aria-label="Video continuo del juego"></club-game></figure></div>
<p id="videoBackend"></p><p><a href="CLOUD_URL" target="_blank" rel="noopener">Abrir panel en Render</a></p><small>OBS local · sin ZeroTier · cámara en video continuo · lectura del tablero independiente</small>
<script type="module" src="/video-monitor.js"></script>
<script>let revision=-1;async function poll(){try{const r=await fetch('/api/state',{cache:'no-store',signal:AbortSignal.timeout(2500)});const s=await r.json();for(const k of ['clock','homeScore','awayScore','period']){document.getElementById(k).textContent=s[k];document.getElementById(k).classList.toggle('stale',!s.fields[k].valid);}document.getElementById('status').textContent=s.status+' · lector '+s.version;document.getElementById('cloud').textContent=s.uplink;document.getElementById('videoBackend').textContent=s.gameStatus||'';if(s.revision!==revision){revision=s.revision;document.getElementById('board').src='/board.png?r='+revision;}}catch{document.getElementById('status').textContent='Sin conexión con el lector local';}finally{setTimeout(poll,1000)}}poll();</script></html>'''.replace('CLOUD_URL',html.escape(uplink.config['cloud_url'],quote=True))
    if not uplink.config['cloud_url']:
        page=page.replace('<a href="" target="_blank" rel="noopener">Abrir panel en Render</a>','Prueba local · no se envian datos a Render')
    public=ROOT.parent/'public'
    if not public.is_dir():public=ROOT/'panel'
    if (public/'index.html').is_file():
        page=(public/'index.html').read_text(encoding='utf-8')
        monitors='<div class="camera-pair"><figure><figcaption>01 / Tablero <small>Lectura automática</small></figcaption><div class="camera-image"><img id="boardPreview" alt="Captura del tablero" hidden></div></figure><figure><figcaption><span id="gameLabel">02 / Salida de OBS</span> <small id="gameStatus">Conectando</small></figcaption><div class="camera-image"><club-game id="gameVideo" aria-label="Video continuo del juego"></club-game><img id="gamePreview" hidden alt="Cámara del juego"></div></figure></div>'
        page=re.sub(r'<div class="cloud-note">.*?</div>',monitors,page,flags=re.S)
        page=page.replace('<script src="script.js','<script type="module" src="/video-monitor.js"></script><script src="script.js')
    cloud_origin=uplink.config.get('cloud_url','').rstrip('/')
    allowed_origins={f'http://127.0.0.1:{port}',f'http://localhost:{port}'}
    if cloud_origin.startswith('https://'):allowed_origins.add(cloud_origin)
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def end_headers(self):
            origin=self.headers.get('Origin')
            if origin in allowed_origins:
                self.send_header('Access-Control-Allow-Origin',origin)
                self.send_header('Vary','Origin')
            super().end_headers()
        def do_OPTIONS(self):
            if self.headers.get('Origin') not in allowed_origins:self.send_error(403);return
            if self.path.split('?',1)[0] not in ('/api/state','/api/events','/board.png','/game.jpg','/api/follow'):self.send_error(404);return
            self.send_response(204)
            self.send_header('Access-Control-Allow-Methods','GET, POST, OPTIONS')
            self.send_header('Access-Control-Allow-Headers','Content-Type')
            self.send_header('Access-Control-Allow-Private-Network','true')
            self.end_headers()
        def do_POST(self):
            # Seguir juego: solo desde el panel (esta PC o el panel en Render), nunca desde otra página.
            if self.path!='/api/follow' or not follower:self.send_error(404);return
            if self.headers.get('Origin') not in allowed_origins or self.headers.get('Content-Type')!='application/json':self.send_error(403);return
            try:
                length=int(self.headers.get('Content-Length','0'))
                if not 0<length<=400:raise ValueError()
                body=json.loads(self.rfile.read(length))
                if not isinstance(body,dict):raise ValueError()
                result=follower.set_tuning(body['tuning']) if 'tuning' in body else follower.set_mode(body.get('mode'))
                data=json.dumps(result).encode()
            except Exception:self.send_error(400);return
            self.send_response(200);self.send_header('Content-Type','application/json');self.send_header('Cache-Control','no-store');self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data)
        def do_GET(self):
            origin=self.headers.get('Origin')
            if origin and origin not in allowed_origins:self.send_error(403);return
            route=self.path.split('?',1)[0]
            if route=='/video/ws':game.forward_websocket(self);return
            if route in ('/','/index.html'):data=page.encode();kind='text/html; charset=utf-8'
            elif route=='/api/state':
                state=feed.snapshot();state.update(game.snapshot());state['uplink']=uplink.message
                if follower:state['follow']=follower.snapshot()
                data=json.dumps(state).encode();kind='application/json'
            elif route=='/board.png':
                with feed.lock:data=feed.board
                kind='image/jpeg'
            elif route=='/game.jpg' and isinstance(game,ProgramPreview):
                with game.lock:data=game.image
                kind='image/jpeg'
            elif route in ('/video-monitor.js','/vendor/video-rtc.js'):
                data=(ROOT/route.lstrip('/')).read_bytes();kind='text/javascript; charset=utf-8'
            elif route=='/api/events':
                self.send_response(200);self.send_header('Content-Type','text/event-stream');self.send_header('Cache-Control','no-store');self.end_headers()
                try:
                    while True:
                        state=feed.snapshot();state.update(game.snapshot());state['uplink']=uplink.message
                        if follower:state['follow']=follower.snapshot()
                        self.wfile.write(('data: '+json.dumps(state)+'\n\n').encode());self.wfile.flush()
                        with feed.lock:feed.lock.wait_for(lambda:feed.revision!=state['revision'],timeout=1)
                except (OSError,ConnectionError):pass
                return
            elif route in ('/graphics.html','/styles.css','/script.js') or route.startswith('/assets/') and '..' not in route:
                file=(public/route.lstrip('/')).resolve()
                if not file.is_relative_to(public.resolve()) or not file.is_file():self.send_error(404);return
                data=file.read_bytes();kind={'.html':'text/html; charset=utf-8','.css':'text/css','.js':'text/javascript','.png':'image/png'}.get(file.suffix,'application/octet-stream')
            else:self.send_error(404);return
            self.send_response(200);self.send_header('Content-Type',kind);self.send_header('Cache-Control','no-store');self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data)
    return ThreadingHTTPServer(('127.0.0.1',port),Handler)


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--config',default=str(ROOT/'config.json'));parser.add_argument('--no-browser',action='store_true');parser.add_argument('--local-only',action='store_true');args=parser.parse_args()
    try:config=load_config(args.config,args.local_only)
    except Exception as exc:raise SystemExit('Configuracion invalida: '+str(exc))
    os.environ['OBS_PASSWORD']=config.get('obs_password','')
    feed=Feed(SimpleNamespace(host='127.0.0.1',obs_port=config['obs_port'],source=config.get('source','Camara 2'),game_source=config.get('game_source','camara 01'),interval=.2,
                             game_rtsp=config.get('game_rtsp',''),video_port=int(config.get('video_port',1987))))
    uplink=Uplink(feed,config)
    game=ContinuousVideo(feed.args,OBS,ROOT) if config.get('monitor_mode','program')=='camera' else ProgramPreview(feed.args,OBS)
    port=int(config.get('local_port',8771))
    follower=GameFollower(feed,port=config['obs_port'],source=config.get('game_source','camara 01'),court=config.get('follow_court'),vertical=float(config.get('follow_vertical',.66)),full_clock=str(config.get('follow_full_clock','10:00')))
    server=local_server(feed,uplink,game,port,follower)
    control_server=None
    graphic=GraphicControl(port=config['obs_port']);graphic_url=f'http://127.0.0.1:{port}/graphics.html'
    try:
        # Older installations have an obs_control.py without cloud_origin: keep working with them.
        try:control_server=make_control_server(graphic,graphic_url=graphic_url,cloud_origin=config.get('cloud_url',''))
        except TypeError:control_server=make_control_server(graphic,graphic_url=graphic_url)
        threading.Thread(target=control_server.serve_forever,daemon=True).start()
    except OSError:logging.info('El control OBS ya esta abierto o su puerto no esta disponible.')
    threading.Thread(target=feed.run,daemon=True).start()
    remote=None
    if not args.local_only:
        threading.Thread(target=uplink.run,daemon=True).start()
        # Panel del administrador por internet: nombres, marcador, cámara y transmisión desde el celular.
        if RemoteAdmin and config.get('remote_admin',True) is not False:
            logos=LogoLibrary(config.get('logos_dir')) if LogoLibrary else None
            remote=RemoteAdmin(config,graphic=graphic,follower=follower,feed=feed,graphic_url=graphic_url,logos=logos);remote.start()
    else:uplink.message='Panel local · activo'
    threading.Thread(target=game.run,daemon=True).start()
    threading.Thread(target=follower.run,daemon=True).start()
    address=f'http://127.0.0.1:{port}/'
    print('Lector activo: '+address,flush=True)
    if not args.no_browser:webbrowser.open(address)
    try:server.serve_forever()
    except KeyboardInterrupt:pass
    finally:
        game.close();follower.close();server.server_close()
        if remote:remote.close()
        if control_server:control_server.shutdown();control_server.server_close()


if __name__=='__main__':
    logging.basicConfig(level=logging.INFO,format='%(asctime)s %(message)s')
    main()
