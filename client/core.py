"""Club Estrella: OBS screenshot reader and local graphics server.

The OBS allowlist below contains only queries. No scene, source or stream changes.
"""
import base64
import hashlib
import io
import importlib
import json
import logging
import math
import os
import socket
import struct
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image
from reader import QUADS, recognize, mask, warp
import reader as reader_module

ROOT = Path(__file__).resolve().parent
KEYS = ('clock', 'homeScore', 'awayScore', 'period')
GROUPS = {'clock':('m1','m2','s1','s2'), 'homeScore':('h1','h2'), 'awayScore':('a1','a2'), 'period':('p',)}
ALLOWLIST = {'GetSourceScreenshot', 'GetInputList', 'GetSceneList', 'GetInputSettings', 'GetCurrentProgramScene'}
READER_MTIME = Path(reader_module.__file__).stat().st_mtime_ns


def reload_reader_if_changed():
    global READER_MTIME, QUADS, recognize, mask, warp
    current=Path(reader_module.__file__).stat().st_mtime_ns
    if current != READER_MTIME:
        READER_MTIME=current
        importlib.invalidate_caches()
        try:importlib.reload(reader_module)
        except Exception as exc:
            # A reader.py saved with an error must not stop the reading: keep the previous one.
            logging.warning('reader.py con error, se sigue usando la version anterior: %s',exc);return
        QUADS,recognize,mask,warp=(reader_module.QUADS,reader_module.recognize,reader_module.mask,reader_module.warp)
        logging.info('Lector actualizado: %s',reader_module.READER_VERSION)


class OBS:
    def __init__(self, host, port, password=''):
        self.sock = socket.create_connection((host,port),timeout=6)
        self.sock.settimeout(12)
        self.buffer = bytearray()
        try:
            key=base64.b64encode(os.urandom(16)).decode()
            self.sock.sendall((f'GET / HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n').encode())
            header=bytearray()
            while b'\r\n\r\n' not in header:
                chunk=self.sock.recv(4096)
                if not chunk: raise ConnectionError('OBS cerro el handshake')
                header.extend(chunk)
                if len(header)>65536: raise ConnectionError('Handshake demasiado grande')
            head,tail=bytes(header).split(b'\r\n\r\n',1)
            expected=base64.b64encode(hashlib.sha1((key+'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest())
            headers={k.strip().lower():v.strip() for k,v in (line.split(b':',1) for line in head.split(b'\r\n')[1:] if b':' in line)}
            if b' 101 ' not in head.split(b'\r\n',1)[0] or headers.get(b'sec-websocket-accept') != expected:
                raise ConnectionError('Respuesta WebSocket no valida')
            self.buffer.extend(tail)
            hello=self.receive()
            identify={'rpcVersion':1,'eventSubscriptions':0}
            auth=hello.get('d',{}).get('authentication')
            if auth:
                if not password: raise ConnectionError('OBS requiere OBS_PASSWORD')
                secret=base64.b64encode(hashlib.sha256((password+auth['salt']).encode()).digest()).decode()
                identify['authentication']=base64.b64encode(hashlib.sha256((secret+auth['challenge']).encode()).digest()).decode()
            self.send({'op':1,'d':identify})
            if self.receive().get('op') != 2: raise ConnectionError('OBS no identifico la sesion')
        except Exception:
            self.close()
            raise

    def exact(self,n):
        while len(self.buffer)<n:
            chunk=self.sock.recv(max(4096,n-len(self.buffer)))
            if not chunk: raise ConnectionError('OBS desconectado')
            self.buffer.extend(chunk)
        result=bytes(self.buffer[:n]);del self.buffer[:n]
        return result

    def frame(self,data,opcode=1):
        key=os.urandom(4);n=len(data);header=bytearray([0x80|opcode])
        if n<126: header.append(0x80|n)
        elif n<65536: header.extend(bytes([0x80|126])+struct.pack('!H',n))
        else: header.extend(bytes([0x80|127])+struct.pack('!Q',n))
        header.extend(key)
        self.sock.sendall(header+bytes(v^key[i%4] for i,v in enumerate(data)))

    def send(self,obj): self.frame(json.dumps(obj,separators=(',',':')).encode())

    def receive(self):
        message=bytearray()
        while True:
            first,second=self.exact(2);opcode=first&15;n=second&127
            if n==126:n=struct.unpack('!H',self.exact(2))[0]
            elif n==127:n=struct.unpack('!Q',self.exact(8))[0]
            if n>32*1024*1024: raise ConnectionError('Imagen OBS demasiado grande')
            key=self.exact(4) if second&128 else None
            payload=self.exact(n)
            if key:payload=bytes(v^key[i%4] for i,v in enumerate(payload))
            if opcode==8: raise ConnectionError('OBS cerro la sesion')
            if opcode==9:self.frame(payload,10);continue
            if opcode==10:continue
            message.extend(payload)
            if first&0x80:return json.loads(message)

    def request(self,kind,data=None):
        if kind not in ALLOWLIST:raise ValueError('Operacion OBS no permitida')
        rid=str(time.monotonic_ns())
        self.send({'op':6,'d':{'requestType':kind,'requestId':rid,'requestData':data or {}}})
        while True:
            msg=self.receive()
            if msg.get('op')==7 and msg['d'].get('requestId')==rid:
                reply=msg['d']
                if not reply['requestStatus']['result']:raise RuntimeError(str(reply['requestStatus']))
                return reply.get('responseData',{})

    def capture(self,source):
        r=self.request('GetSourceScreenshot',{'sourceName':source,'imageFormat':'png','imageWidth':1920,'imageHeight':1080})
        return Image.open(io.BytesIO(base64.b64decode(r['imageData'].split(',',1)[1]))).convert('RGB')

    def close(self):self.sock.close()


def read_values(im):
    digits={k:recognize(im,k)[0] for k in QUADS}
    values={}
    for key,names in GROUPS.items():
        if any(digits[n] is None for n in names):continue
        text=''.join(digits[n] for n in names)
        if key=='clock':
            if int(text[2:])>59 or int(text[:2])>20:continue
            text=text[:2]+':'+text[2:]
        if key=='period' and not 1<=int(text)<=9:continue
        values[key]=text
    # The board uses SS:T below one minute and leaves the fourth digit dark.
    # Only accept this layout when the fourth position has no illuminated LED;
    # an unreadable but lit digit must not be mistaken for decimal mode.
    if 'clock' not in values and all(digits[k] is not None for k in ('m1','m2','s1')):
        fourth_pixels=int(mask(warp(im,QUADS['s2'])).sum())
        seconds=int(digits['m1']+digits['m2'])
        if fourth_pixels<50 and seconds<60:
            values['clock']=f"{seconds:02d}.{digits['s1']}"
    return values,digits


def clock_seconds(value):
    if ':' in value:
        minutes,seconds=value.split(':')
        return int(minutes)*60+int(seconds)
    return float(value)


class ClockTracker:
    """The panel runs the clock itself; board readings only start it, stop it and keep it in step.

    Misread frames of a running clock (13:01 among 13:05) never reach the graphic.
    """
    def __init__(self):self.reset()

    def reset(self):
        self.running=False;self.anchor=0.;self.anchor_time=0.;self.tenths=False;self.recent=[];self.stopped_at=None;self.stop_time=0.

    def remaining(self,now):return max(0.,self.anchor-(now-self.anchor_time))

    def text(self,now):
        left=self.remaining(now)
        if left<60:return f'{math.ceil(left*10-1e-6)/10:04.1f}'
        whole=math.ceil(left-1e-6);return f'{whole//60:02d}:{whole%60:02d}'

    def start(self,value,since):
        self.running=True;self.anchor=value;self.anchor_time=since;self.stopped_at=None

    def stop(self,value,now=0.):
        self.running=False;self.stopped_at=value;self.stop_time=now

    def update(self,text,now):
        """Feeds one reading. Returns the value to show when the clock is stopped, else None."""
        value=clock_seconds(text);self.tenths='.' in text
        self.recent=[(t,v) for t,v in self.recent if now-t<=4.]+[(now,value)]
        same=[t for t,v in self.recent if v==value]
        if not self.running:
            # Starts when, after the stop, the board shows a lower value twice (2 of the last 3 readings).
            after=[(t,v) for t,v in self.recent if t>=self.stop_time]
            last3=[v for _,v in after[-3:]]
            values=[x for _,x in after]
            bases=[v for v in values if 0<v-value<=3 and values.count(v)>=2]
            if self.stopped_at is not None and 0<self.stopped_at-value<=3:bases.append(self.stopped_at)
            # Tenths change faster than the readings: three readings going down in small steps.
            if self.tenths and len(after)>=3 and all(0<after[i][1]-after[i+1][1]<=.6 for i in (-3,-2)):
                self.start(value,now);return None
            if bases and last3.count(value)>=2:
                self.start(value,[t for t,v in after if v==value][0])
                return None
            # Slow readers (about one reading per second on an old PC) never see the same second twice:
            # two readings in a row that go down as much as the time between them also mean it is running.
            if len(after)>=2:
                (t1,v1),(t2,v2)=after[-2:]
                if t2-t1<=3 and 0<v1-v2<=3 and abs((v1-v2)-(t2-t1))<=.6:
                    self.start(v2,t2)
            return None
        guess=self.remaining(now)
        # Stopped: the board kept showing the same second longer than a running clock can
        # (a little over one second; with tenths, under half a second).
        hold=.45 if value<60 and self.tenths else 1.2
        if same and now-same[0]>=hold:
            since=[v for t,v in self.recent if t>=same[0]]
            if len(since)>=3 and since.count(value)>=len(since)*.7 and value>=guess+.1:
                self.stop(value,now);return value
            # Slow readers: the last two readings show the same second, far enough apart in time.
            (t1,v1),(t2,v2)=self.recent[-2:] if len(self.recent)>=2 else ((0,None),(0,None))
            if v1==v2==value and t2-t1>=hold-.1 and value>=guess+.1:
                self.stop(value,now);return value
        last3=[v for _,v in self.recent[-3:]]
        if last3.count(value)>=2:
            # A new second seen on the board: put our clock in step (only small corrections).
            first=[t for t,v in self.recent[-3:] if v==value][0]
            if abs(value-self.remaining(first))<=1.2 and value<self.remaining(first)+.05:
                if abs(value-self.remaining(first))>.15 or first>self.anchor_time+1.5:self.start(value,first)
        # The operator set another time: the same value far from ours for two whole seconds.
        window=[(t,v) for t,v in self.recent if now-t<=2.]
        if len(window)>=6 and now-window[0][0]>=1.8 and all(v==value for _,v in window) and abs(value-guess)>2.5:
            self.stop(value,now);return value
        if guess<=0:self.stop(0.,now);return 0.
        return None

class GamePreview:
    """Independent low-bandwidth monitor; never delays the scoreboard reader."""
    def __init__(self,args):
        self.args=args;self.lock=threading.Lock();self.image=b'';self.updated=0.;self.revision=0;self.connected=False

    def snapshot(self):
        with self.lock:
            age=time.time()-self.updated if self.updated else None
            return {'gameImage':'game.jpg','gameConnected':self.connected and age is not None and age<4,
                    'gameRevision':self.revision,'gameAge':round(age,1) if age is not None else None}

    def run(self):
        obs=None
        while True:
            try:
                if obs is None:obs=OBS(self.args.host,self.args.obs_port,os.environ.get('OBS_PASSWORD',''))
                reply=obs.request('GetSourceScreenshot',{'sourceName':getattr(self.args,'game_source','camara 01'),'imageFormat':'jpg','imageWidth':960,'imageHeight':540})
                data=base64.b64decode(reply['imageData'].split(',',1)[1])
                with self.lock:
                    self.image=data;self.updated=time.time();self.revision+=1;self.connected=True
                time.sleep(.75)
            except Exception:
                if obs:
                    try:obs.close()
                    except OSError:pass
                obs=None
                with self.lock:self.connected=False
                time.sleep(2)


class Feed:
    def __init__(self,args):
        self.args=args;self.lock=threading.Condition();self.revision=0
        self.values={'clock':'--:--','homeScore':'--','awayScore':'--','period':'--'}
        self.confirmed={};self.pending={};self.connected=False;self.captured=0.;self.board=b'';self.error='Esperando OBS'
        self.last_samples={};self.digits={}
        self.board_off=False;self.dark_since=None
        self.clock=ClockTracker()

    def snapshot(self):
        now=time.time()
        with self.lock:
            fields={k:{'age':round(now-self.confirmed[k],1) if k in self.confirmed else None,
                       'valid':k in self.confirmed and now-self.confirmed[k]<4} for k in KEYS}
            fresh=self.connected and now-self.captured<4
            good=fresh and all(v['valid'] for v in fields.values())
            values=dict(self.values)
            if self.clock.running and not self.board_off:values['clock']=self.clock.text(now)
            return {**values,'service':'club-estrella','version':reader_module.READER_VERSION,'pid':os.getpid(),'connected':fresh,'ocrStatus':'standby' if fresh and self.board_off else 'ok' if good else 'waiting','boardOff':fresh and self.board_off,
                    'status':'Tablero apagado · listo para iniciar' if fresh and self.board_off else 'Lectura automatica activa' if good else ('Verificando lectura del tablero' if fresh else self.error),
                    'fields':fields,'updatedAt':datetime.fromtimestamp(self.captured,timezone.utc).isoformat() if self.captured else None,
                    'boardImage':'board.png','source':self.args.source,'revision':self.revision,'digits':self.digits}

    def process(self,im,now=None):
        now=now or time.time();raw,digits=read_values(im)
        power=reader_module.board_power_state(im,digits)
        # Small JPEG preview: a PNG took most of the time of each reading on slower PCs.
        out=io.BytesIO();im.crop((1360,350,1700,610)).save(out,format='JPEG',quality=80)
        with self.lock:
            self.board=out.getvalue();self.connected=True;self.captured=now;self.digits=digits
            self.error='Sin capturas recientes; esperando OBS'
            if power=='off':
                if self.dark_since is None:self.dark_since=now
                if now-self.dark_since>=2:
                    self.board_off=True
                    self.values.update(clock='10:00',homeScore='0',awayScore='0')
                    self.pending.clear();self.last_samples.clear();self.clock.reset()
                    for key in ('clock','homeScore','awayScore'):self.confirmed[key]=now
                    self.revision+=1;self.lock.notify_all();return
            else:
                self.dark_since=None
                if self.board_off:
                    self.board_off=False;self.confirmed.clear();self.pending.clear();self.last_samples.clear();self.clock.reset()
            for key in KEYS:
                value=raw.get(key)
                # One unreadable frame (glare, blur) must not throw away the readings already collected.
                if value is None:continue
                recent=self.pending.get(key,(None,0,[]))
                prior,streak=recent[0],recent[1];history=(recent[2] if len(recent)>2 else [])[-4:]+[value]
                streak=streak+1 if value==prior else 1
                # A change is accepted with two equal readings in a row, or in two of the last three.
                accept=streak>=2 or history[-3:].count(value)>=2
                # Scores may take a little longer: four equal readings in a row (about half a second).
                if key in ('homeScore','awayScore'):accept=streak>=4 or history.count(value)>=4
                if key=='clock' and prior is not None:
                    elapsed=now-self.last_samples.get(key,now)
                    delta=clock_seconds(prior)-clock_seconds(value)
                    # A running clock need not repeat the same second on two screenshots.
                    if 0<=delta<=max(2,elapsed*1.7+1) and elapsed<10:accept=True
                # Implausible jumps (0 to 81 points, the clock jumping minutes) need a longer streak to be believed.
                if key in self.confirmed and value!=self.values[key]:
                    try:
                        if key in ('homeScore','awayScore') and abs(int(value)-int(self.values[key]))>4:accept=streak>=5
                        if key=='clock' and abs(clock_seconds(value)-clock_seconds(self.values[key]))>max(5,now-self.confirmed[key]+3):accept=streak>=4
                    except ValueError:pass
                self.last_samples[key]=now
                self.pending[key]=(value,streak,history)
                if key=='clock':
                    was_running=self.clock.running
                    if not was_running and key in self.confirmed and self.clock.stopped_at is None:
                        try:self.clock.stopped_at=clock_seconds(self.values['clock'])
                        except ValueError:pass
                    try:held=self.clock.update(value,now)
                    except ValueError:held=None
                    if self.clock.running:
                        self.values[key]=self.clock.text(now);self.confirmed[key]=now;continue
                    if held is not None:
                        self.values[key]=self.clock.text(now) if was_running and held==0 else value;self.confirmed[key]=now;continue
                    if was_running:continue
                # Previously confirmed values refresh immediately.
                if (value==self.values[key] and key in self.confirmed) or accept:
                    self.values[key]=value;self.confirmed[key]=now
                    if key=='clock' and not self.clock.running:
                        try:self.clock.stopped_at=clock_seconds(value)
                        except ValueError:pass
            self.revision+=1;self.lock.notify_all()

    def run(self):
        obs=None
        while True:
            try:
                cycle_started=time.monotonic()
                reload_reader_if_changed()
                if obs is None:obs=OBS(self.args.host,self.args.obs_port,os.environ.get('OBS_PASSWORD',''))
                self.process(obs.capture(self.args.source))
                time.sleep(max(0,self.args.interval-(time.monotonic()-cycle_started)))
            except Exception as exc:
                logging.warning('OBS: %s',exc)
                if obs:
                    try:obs.close()
                    except OSError:pass
                obs=None
                with self.lock:
                    self.connected=False;self.dark_since=None;self.pending.clear();self.error='Sin conexion con OBS; reintentando'
                    self.revision+=1;self.lock.notify_all()
                time.sleep(2)
