from PIL import Image, ImageDraw
import json
import time
from pathlib import Path
import numpy as np

READER_VERSION = '2026.12.05.2'

# Corners TL, TR, BR, BL in the native 1920x1080 camera frame.
QUADS = {
    'm1': [(1482,413),(1498,416),(1493,446),(1477,443)],
    'm2': [(1499,416),(1514,419),(1510,448),(1495,445)],
    's1': [(1520,421),(1535,424),(1532,454),(1517,451)],
    's2': [(1537,425),(1552,428),(1548,458),(1533,455)],
    'h1': [(1456,465),(1476,469),(1470,500),(1450,495)],
    'h2': [(1474,470),(1494,475),(1487,505),(1467,500)],
    'a1': [(1533,484),(1555,489),(1548,523),(1526,517)],
    'a2': [(1555,491),(1577,496),(1569,530),(1547,523)],
    'p': [(1499,490),(1517,494),(1512,518),(1494,514)],
}

def warp(im, pts):
    # PIL QUAD expects TL, BL, BR, TR.
    return im.transform((48,80),Image.Transform.QUAD,tuple(c for i in [0,3,2,1] for c in pts[i]),Image.Resampling.BICUBIC)

def mask(im):
    a=np.asarray(im.convert('RGB')).astype(float)
    r,g,b=a[:,:,0],a[:,:,1],a[:,:,2]
    return (r>180)&(r>g*1.03)&(r>b*1.08)


def board_power_state(im,digits=None):
    """A visible board with all LEDs dark differs from an unreadable/black feed."""
    if im.size!=(1920,1080):return 'unknown'
    if digits and any(value is not None for value in digits.values()):return 'on'
    if any(int(mask(warp(im,points)).sum())>=50 for points in QUADS.values()):return 'on'
    board=np.asarray(im.crop((1360,350,1700,610)).convert('L'))
    if float(board.mean())<10 or float(board.std())<8:return 'unknown'
    return 'off'

PROBES = {
    'a': (.43,.04,.60,.17),
    'b': (.72,.19,.94,.42),
    'c': (.72,.59,.94,.83),
    'd': (.43,.85,.60,.97),
    'e': (.18,.59,.36,.83),
    'f': (.18,.19,.36,.42),
    'g': (.40,.44,.60,.56),
}

def probes(m):
    ys,xs=np.where(m)
    if len(xs):
        m=m[ys.min():ys.max()+1,xs.min():xs.max()+1]
    h,w=m.shape
    return {k:round(float(m[int(y*h):int(v*h),int(x*w):int(u*w)].mean()),3) for k,(x,y,u,v) in PROBES.items()}

PATTERNS = {'ab cdef'.replace(' ',''):'0','bc':'1','abdeg':'2','abcdg':'3','bcfg':'4','acdfg':'5','acdefg':'6','abc':'7','abcdefg':'8','abcdfg':'9','cdefg':'6','abcfg':'9'}

def recognize(im,key):
    if key=='m1':maybe_align(im)
    return read_digit(im,QUADS[key])

def read_digit(im,points):
    m=mask(warp(im,points));ys,xs=np.where(m)
    if len(xs)<50: return None,{}
    if xs.max()-xs.min()+1 < m.shape[1]*.40:
        return '1',{'narrow':True}
    scores=probes(m)
    active=''.join(k for k in sorted(scores) if scores[k]>(.45 if k=='g' else .30))
    if active in PATTERNS:return PATTERNS[active],scores
    return nearest(scores),scores

def nearest(scores):
    # A segment near the threshold (angle or glare) must not discard a clear digit.
    costs={}
    for pattern,digit in PATTERNS.items():
        cost=sum((1-scores[k]) if k in pattern else scores[k] for k in 'abcdefg')
        costs[digit]=min(cost,costs.get(digit,cost))
    ranked=sorted(costs.items(),key=lambda item:item[1])
    best,second=ranked[0],ranked[1]
    if best[1]<=2.2 and second[1]-best[1]>=.5:return best[0]
    return None


# --- Acomodo automático: si la cámara del tablero se mueve unos píxeles, los recuadros la siguen ---
BASE = {k: list(v) for k, v in QUADS.items()}
GROUPS = {'clock': ('m1', 'm2', 's1', 's2'), 'score': ('h1', 'h2', 'a1', 'a2', 'p')}
MAX_SHIFT = 8
OFFSET_FILE = Path(__file__).with_name('.reader-offset.json')
ALIGN = {'offset': {'clock': (0, 0), 'score': (0, 0)}, 'last': 0.0, 'bad': 0, 'ref': 0.0, 'info': ''}

def _load_offset():
    try:
        data = json.loads(OFFSET_FILE.read_text())
        for g in GROUPS:
            dx, dy = (int(v) for v in data.get(g, (0, 0)))
            if abs(dx) <= MAX_SHIFT and abs(dy) <= MAX_SHIFT: ALIGN['offset'][g] = (dx, dy)
    except Exception:
        pass

def _apply():
    for g, keys in GROUPS.items():
        dx, dy = ALIGN['offset'][g]
        for k in keys: QUADS[k] = [(x + dx, y + dy) for x, y in BASE[k]]

def quality(im, keys, dx, dy):
    """Qué tan claro se ven los dígitos con los recuadros corridos dx, dy (más alto = mejor)."""
    total = 0.0
    for k in keys:
        digit, scores = read_digit(im, [(x + dx, y + dy) for x, y in BASE[k]])
        if digit is None:
            continue
        if scores.get('narrow'):
            total += 6.0; continue
        clear = sum(min(1.0, abs(v - .38) * 2.6) for v in scores.values())
        active = ''.join(c for c in sorted(scores) if scores[c] > (.45 if c == 'g' else .30))
        total += clear + (2.0 if active in PATTERNS else 0.0)
    return total

def align_group(im, keys, current, full=True):
    """Busca el corrimiento con dígitos más claros; solo cambia si mejora de verdad.
    full=False revisa solo alrededor del lugar actual (liviano, para el control periódico)."""
    cache = {}
    def q(o):
        if o not in cache: cache[o] = quality(im, keys, *o)
        return cache[o]
    here = q(current)
    best, best_q = current, here
    if full:
        for dx in range(-MAX_SHIFT, MAX_SHIFT + 1, 2):
            for dy in range(-MAX_SHIFT, MAX_SHIFT + 1, 2):
                v = q((dx, dy))
                if v > best_q + 1e-9 or (abs(v - best_q) < 1e-9 and abs(dx) + abs(dy) < abs(best[0]) + abs(best[1])): best, best_q = (dx, dy), v
    for _ in range(MAX_SHIFT):  # subir paso a paso hasta el mejor lugar cercano
        step = max(((dx, dy) for dx in range(best[0] - 1, best[0] + 2) for dy in range(best[1] - 1, best[1] + 2)
                    if abs(dx) <= MAX_SHIFT and abs(dy) <= MAX_SHIFT), key=q)
        if q(step) <= best_q + 1e-9: break
        best, best_q = step, q(step)
    # Elegir el centro de la zona buena: promedio de los vecinos que leen casi igual de bien.
    good = [(dx, dy) for dx in range(best[0] - 2, best[0] + 3) for dy in range(best[1] - 2, best[1] + 3)
            if abs(dx) <= MAX_SHIFT and abs(dy) <= MAX_SHIFT and q((dx, dy)) >= best_q - 1.0]
    if good:
        cx = round(sum(p[0] for p in good) / len(good)); cy = round(sum(p[1] for p in good) / len(good))
        if q((cx, cy)) >= best_q - 1.0: best, best_q = (cx, cy), q((cx, cy))
    return (best, best_q, here) if best_q > here + 1.5 else (current, here, here)

def realign(im, full=True):
    if getattr(im, 'size', None) != (1920, 1080): return False
    moved = False
    for g, keys in GROUPS.items():
        new, new_q, old_q = align_group(im, keys, ALIGN['offset'][g], full)
        if new != ALIGN['offset'][g]:
            ALIGN['offset'][g] = new; moved = True
            ALIGN['info'] = f'{g} {new} ({old_q:.1f} -> {new_q:.1f})'
    if moved:
        _apply()
        try: OFFSET_FILE.write_text(json.dumps({g: list(o) for g, o in ALIGN['offset'].items()}))
        except OSError: pass
    return moved

def maybe_align(im):
    """Cada 30 s, o antes si el reloj no se entiende varias lecturas seguidas."""
    now = time.monotonic()
    digits = [read_digit(im, QUADS[k])[0] for k in GROUPS['clock']]
    if not any(digits):  # reloj apagado: nada que acomodar
        ALIGN['bad'] = 0
    else:
        # Lectura floja = dígitos que no se entienden o mucho menos nítidos que lo normal.
        here = quality(im, GROUPS['clock'], *ALIGN['offset']['clock'])
        ALIGN['ref'] = max(here, ALIGN['ref'] * .999)
        weak = any(d is None for d in digits[1:]) or here < .8 * ALIGN['ref']
        ALIGN['bad'] = ALIGN['bad'] + 1 if weak else 0
    lost = ALIGN['bad'] >= 3 and now - ALIGN['last'] > 5
    if lost or now - ALIGN['last'] > 30:
        ALIGN['last'] = now
        try: realign(im, full=lost)
        except Exception: pass

_load_offset(); _apply()
