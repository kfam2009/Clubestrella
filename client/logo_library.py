"""Biblioteca de escudos en la PC del club: el administrador los elige desde el celular sin subirlos.

El lector manda a Render solo una miniatura de cada escudo. Al elegir uno, la orden trae
"club:<archivo>" y el lector lo lee de la carpeta y lo pone en el marcador.
"""
import base64
import hashlib
import io
import re
import threading
import time
import unicodedata
from pathlib import Path

from PIL import Image

DEFAULT_DIRS = [Path(r'C:\Users\Livego 4\Videos\Estrella Basket\Escudos'), Path(__file__).with_name('Escudos')]
EXTENSIONS = {'.png', '.jpg', '.jpeg', '.webp', '.gif', '.bmp'}
MAX_FILES = 400
THUMB = 72
FULL = 512
PREFIX = 'club:'


def normalize(text):
    text = unicodedata.normalize('NFKD', str(text)).encode('ascii', 'ignore').decode().lower()
    return re.sub(r'[^a-z0-9]+', ' ', text).strip()


def to_data_url(image, size):
    image = image.convert('RGBA') if image.mode not in ('RGBA', 'RGB') else image
    image.thumbnail((size, size), Image.LANCZOS)
    out = io.BytesIO()
    image.save(out, 'PNG', optimize=True)
    return 'data:image/png;base64,' + base64.b64encode(out.getvalue()).decode()


class LogoLibrary:
    def __init__(self, folder=None):
        candidates = [Path(folder)] if folder else DEFAULT_DIRS
        self.folder = next((p for p in candidates if p.is_dir()), candidates[0])
        self.lock = threading.Lock()
        self.signature = None
        self.entries = []
        self.thumbs = {}
        self.hash = ''
        self.scanned_at = 0

    def files(self):
        if not self.folder.is_dir():
            return []
        found = [p for p in self.folder.rglob('*') if p.is_file() and p.suffix.lower() in EXTENSIONS and not p.name.startswith('.')]
        return sorted(found, key=lambda p: normalize(p.stem))[:MAX_FILES]

    def scan(self, force=False):
        """Relee la carpeta si cambió (cada 20 s como mucho). Devuelve True si hubo cambios."""
        if not force and time.monotonic() - self.scanned_at < 20:
            return False
        self.scanned_at = time.monotonic()
        files = self.files()
        signature = tuple((str(p), p.stat().st_mtime_ns, p.stat().st_size) for p in files)
        if signature == self.signature:
            return False
        entries, thumbs = [], {}
        for path in files:
            rel = path.relative_to(self.folder).as_posix()
            key = (rel, path.stat().st_mtime_ns)
            thumb = self.thumbs.get(key)
            if thumb is None:
                try:
                    with Image.open(path) as image:
                        thumb = to_data_url(image, THUMB)
                except Exception:
                    continue
            thumbs[key] = thumb
            entries.append({'file': rel, 'name': path.stem, 'thumb': thumb})
        with self.lock:
            self.signature, self.entries, self.thumbs = signature, entries, thumbs
            self.hash = hashlib.sha1('|'.join(e['file'] + e['thumb'][-24:] for e in entries).encode()).hexdigest()
        return True

    def catalog(self):
        with self.lock:
            return {'hash': self.hash, 'folder': str(self.folder), 'logos': list(self.entries)}

    def resolve(self, file):
        """Archivo elegido -> imagen lista para el marcador. No permite salir de la carpeta."""
        root = self.folder.resolve()
        path = (root / str(file)).resolve()
        if root not in path.parents or path.suffix.lower() not in EXTENSIONS or not path.is_file():
            raise ValueError('Escudo no encontrado en la PC del club')
        with Image.open(path) as image:
            return to_data_url(image, FULL)

    def resolve_settings(self, settings):
        out = dict(settings)
        for key, value in settings.items():
            if key.endswith('Logo') and isinstance(value, str) and value.startswith(PREFIX):
                out[key] = self.resolve(value[len(PREFIX):])
        return out

    def keep_upload(self, name, data_url):
        """Escudo subido desde el celular: se guarda en la carpeta para la próxima vez (sin pisar uno existente)."""
        clean = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '', str(name)).strip().strip('.')[:60]
        match = re.match(r'^data:image/(png|jpeg|webp|gif);base64,(.+)$', data_url or '', re.S)
        if not clean or not match or not self.folder.is_dir():
            return None
        if any(normalize(e['name']) == normalize(clean) for e in self.entries):
            return None
        target = self.folder / f'{clean}.png'
        if target.exists():
            return None
        with Image.open(io.BytesIO(base64.b64decode(match.group(2)))) as image:
            image.save(target, 'PNG')
        self.scanned_at = 0
        return target.name
