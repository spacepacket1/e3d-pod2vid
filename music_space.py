"""music_space: continuous music-driven space journey (deterministic DSP + procedural rendering, no AI model).

usage: music_space.py AUDIO OUTDIR --plates DIR [--res 720] [--seed N] [--limit S]
Prints `PROGRESS <0..1>` lines on stdout. Plates are a pre-vetted image pack (see docs/music-space.md).
"""
import argparse, json, math, os, subprocess, sys
import numpy as np, cv2

ap = argparse.ArgumentParser()
ap.add_argument('audio'); ap.add_argument('outdir')
ap.add_argument('--plates', required=True)
ap.add_argument('--res', type=int, default=720)
ap.add_argument('--limit', type=float, default=0)
ap.add_argument('--seed', type=int, default=21)
ap.add_argument('--fill', type=int, default=1, help='1 = keep full-frame images (wide fields); 0 = cut out centred objects on black')
ap.add_argument('--stills', default='')
ap.add_argument('--plan', default='', help='journey plan JSON (see journey_director.py); validated and clamped before use')
ap.add_argument('--plot-only', action='store_true')
args = ap.parse_args()
FPS = 30
OUT_H = args.res; OUT_W = OUT_H*16//9
os.makedirs(args.outdir, exist_ok=True)
cache = os.path.join(args.outdir, 'cache'); os.makedirs(cache, exist_ok=True)
rng = np.random.default_rng(args.seed)
QUERIES = ['a', 'b', 'c', 'd', 'e', 'f']      # one image pool per stage of the journey

# ====================================================================== audio analysis
dur = float(subprocess.check_output(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', args.audio]))
SR, HOP, NFFT = 16000, 512, 2048
pcm = np.frombuffer(subprocess.check_output(['ffmpeg', '-v', 'error', '-i', args.audio, '-ac', '1', '-ar', str(SR), '-f', 's16le', '-']), dtype=np.int16).astype(np.float32)/32768
nfr = 1 + (len(pcm)-NFFT)//HOP
idx = np.arange(NFFT)[None, :] + HOP*np.arange(nfr)[:, None]
seg = pcm[idx]
mag = np.abs(np.fft.rfft(seg*np.hanning(NFFT), axis=1))
rms_f = np.sqrt((seg**2).mean(1))
flux_f = np.r_[0, np.maximum(0, np.diff(np.log1p(mag*50), axis=0)).sum(1)]
del seg, mag
NF = int(round(dur*FPS)); tt = np.arange(NF)/FPS
to30 = lambda a: np.interp(tt, np.arange(nfr)*HOP/SR, a)
def gauss(x, sigma_s):
    s = max(1, sigma_s*FPS); r = int(4*s); k = np.exp(-0.5*(np.arange(-r, r+1)/s)**2); k /= k.sum()
    return np.convolve(np.pad(x, (r, r), mode='edge'), k, mode='valid')
def norm01(x, lo=5, hi=95):
    a, b = np.percentile(x, [lo, hi]); return np.clip((x-a)/max(1e-9, b-a), 0, 1)
En = norm01(gauss(to30(rms_f), 1.0))
slope = np.gradient(gauss(En, 1.5))*FPS
flux = gauss(to30(flux_f), 0.08)
loc_mu = gauss(flux, 4.0); loc_sd = np.sqrt(np.maximum(gauss((flux-loc_mu)**2, 4.0), 1e-12))
onset_score = (flux-loc_mu)/loc_sd
onset_n = norm01(onset_score)
pulse = np.clip(gauss(onset_n, 0.12)*2.2, 0, 1)

def pick(score, min_gap_s, thresh, max_n=None, lo_s=2.0, hi_s=None):
    hi_s = (dur-2.0) if hi_s is None else hi_s; w = int(0.5*FPS)
    peaks = [i for i in range(w, len(score)-w) if score[i] >= thresh and score[i] == score[i-w:i+w+1].max() and lo_s <= i/FPS <= hi_s]
    peaks.sort(key=lambda i: -score[i]); out = []
    for i in peaks:
        if all(abs(i-j) >= min_gap_s*FPS for j in out): out.append(i)
        if max_n and len(out) >= max_n: break
    return sorted(out)
turn_idx = pick(onset_score, 6.0, 1.0, max_n=int(dur/6.5))
dip_idx = pick(-slope, 12.0, np.percentile(-slope, 92), max_n=int(dur/25))
swell_idx = pick(slope, 12.0, np.percentile(slope, 92), max_n=int(dur/25))

# ====================================================================== the journey script (timed to the music)
import journey_director as jd
LEGACY_SCRIPT = [('cruise', 8, 0), ('through', 10, 0), ('transit', 6, None), ('wormhole', 10, None),
          ('cruise', 6, 1), ('through', 10, 1), ('approach_hole', 18, None), ('fall', 7, None),
          ('cruise', 6, 2), ('through', 10, 2), ('transit', 6, None), ('wormhole', 10, None),
          ('cruise', 6, 3), ('through', 10, 3), ('transit', 4, None), ('wormhole', 8, None),
          ('cruise', 6, 4), ('through', 10, 4), ('approach_hole', 16, None), ('fall', 8, None),
          ('cruise', 6, 5), ('through', 12, 5), ('emerge', 4, None)]
if args.plan:
    with open(args.plan) as fh:
        plan = jd.validate_plan(json.load(fh), dur)          # untrusted input: only enums and clamped numbers survive
elif dur < 150:
    plan = jd.default_plan(dur)                           # short tracks: fewer, longer sections so nothing is rushed
else:
    plan = None                                           # long tracks keep the original full journey
SCRIPT = jd.script_from_plan(plan) if plan else LEGACY_SCRIPT
ENERGY = plan['energy'] if plan else 1.0
PALETTE = plan['palette'] if plan else 'any'
print('journey plan:', json.dumps(plan) if plan else 'legacy full journey', flush=True)
tot = sum(s[1] for s in SCRIPT)
B = [0.0]
for s in SCRIPT: B.append(B[-1]+s[1]*dur/tot)
anchors = sorted([i/FPS for i in swell_idx] + [i/FPS for i in turn_idx if onset_n[i] > 0.85])
for k, s in enumerate(SCRIPT):          # big transitions snap to the nearest strong cue
    if s[0] in ('wormhole', 'fall') and anchors:
        near = min(anchors, key=lambda a: abs(a-B[k]))
        if abs(near-B[k]) <= 5 and B[k-1]+6 < near < B[k+1]-6: B[k] = near
beats = [{'name': s[0], 'tag': s[2], 't0': B[k], 't1': B[k+1]} for k, s in enumerate(SCRIPT)]
for b in beats: print(f"  {b['t0']:6.1f}-{b['t1']:6.1f}s  {b['name']}" + (f" (nebula {'ABCDEFGH'[b['tag']]})" if b['tag'] is not None else ''))
fi_of = lambda t: int(min(NF-1, max(0, round(t*FPS))))
name_at = np.empty(NF, dtype=object); prog = np.zeros(NF)
for b in beats:
    i0, i1 = fi_of(b['t0']), (NF if b is beats[-1] else fi_of(b['t1']))
    name_at[i0:i1] = b['name']; prog[i0:i1] = np.linspace(0, 1, max(1, i1-i0), endpoint=False)
is_ = lambda *names: np.isin(name_at, names)
free = is_('cruise', 'through', 'transit', 'approach_hole'); worm = is_('wormhole'); fall = is_('fall')

# ====================================================================== flight (forward only; speed, banking, climbs from the music)
def spring(target, omega_of, zeta=0.95):
    x = np.zeros(len(target)); v = np.zeros(len(target)); x[0] = target[0]; dt = 1/FPS
    for i in range(1, len(target)):
        w = omega_of(i); a = w*w*(target[i-1]-x[i-1]) - 2*zeta*w*v[i-1]
        v[i] = v[i-1] + a*dt; x[i] = x[i-1] + v[i]*dt
    return x, v
ar = np.arange(NF)
lobe = lambda c, s: np.exp(-0.5*((ar-c)/(s*FPS))**2)
omega = lambda i: 2*math.pi/(7.0-3.5*En[i])

base = (2.5 + 5.5*gauss(En, 1.5)**1.2)*ENERGY
surge = np.zeros(NF); ease = np.zeros(NF)
for i in swell_idx: surge += lobe(i+0.5*FPS, 2.0)
for i in dip_idx: ease += lobe(i+1.0*FPS, 2.2)
st = np.where(free, (base+7*np.clip(surge, 0, 1.3))*(1-0.65*np.clip(ease, 0, 1)), base)
st = np.where(is_('through'), st*0.75, st)
st = np.where(is_('approach_hole'), st*(1+1.2*prog), st)
st = np.where(worm, 10+10*En, st)
st = np.where(fall, 10*(1+5*prog**1.5), st)
speed, _ = spring(st, lambda i: 2*math.pi/(1.1 if fall[i] else 2.2))
speed = np.clip(speed, 0.8, 70.0)

yaw_base = np.zeros(NF); sign = 1
for k, b in enumerate(beats):
    mag = {'transit': 35, 'approach_hole': 40, 'cruise': 30}.get(b['name'])
    if mag and k > 0:
        yaw_base[fi_of(b['t0']):] += sign*mag*(1 if rng.random() < 0.8 else -1); sign = -sign
weave = np.zeros(NF); ws = 1
for i in turn_idx:
    if free[i]:
        weave += ws*(4+5*onset_n[i])*np.where(ar >= i, np.exp(-(ar-i)/(3.0*FPS)), 0); ws = -ws
yaw, yaw_v = spring(np.radians(yaw_base+weave), omega)
freeg = gauss(free.astype(float), 1.0)
pitch_t = freeg*(np.radians(3)*np.sin(2*np.pi*tt/23))
for i in swell_idx: pitch_t = pitch_t + freeg*np.radians(6)*lobe(i+1.0*FPS, 2.2)
for i in dip_idx: pitch_t = pitch_t - freeg*np.radians(7)*lobe(i+1.5*FPS, 2.2)
pitch, _ = spring(pitch_t, omega)
bank = np.clip(3.0*yaw_v, -math.radians(28), math.radians(28))
spin_rate = np.where(fall, 0.25+2.4*prog**2, 0.0)                    # rad/s: the pull of the hole twists the view faster and faster
for b in beats:
    if b['name'] == 'fall':
        i1 = fi_of(b['t1']); end_rate = 0.25+2.4
        spin_rate[i1:] += end_rate*np.exp(-(np.arange(NF-i1))/(1.4*FPS))
spin = np.cumsum(spin_rate)/FPS
roll = bank+spin
fov = np.radians(np.where(worm, 70, 56 + 24*np.clip((speed-4)/30, 0, 1)))
fwd = np.stack([np.cos(pitch)*np.sin(yaw), np.sin(pitch), np.cos(pitch)*np.cos(yaw)], 1)
r0 = np.cross(np.array([0, 1, 0]), fwd); r0 /= np.linalg.norm(r0, axis=1, keepdims=True)
u0 = np.cross(fwd, r0)
right = r0*np.cos(roll)[:, None] - u0*np.sin(roll)[:, None]
up = u0*np.cos(roll)[:, None] + r0*np.sin(roll)[:, None]
pos = np.cumsum(fwd*speed[:, None]/FPS, axis=0)
print(f'speed {speed.min():.1f}-{speed.max():.1f} u/s, max bank {math.degrees(abs(bank).max()):.0f} deg, spin total {spin[-1]/(2*math.pi):.1f} turns')

# ====================================================================== plot: music vs journey
PW, PH = 1800, 640
img = np.full((PH, PW, 3), 20, np.uint8)
X_ = lambda t: int(40+(PW-80)*t/dur)
COLS_B = {'cruise': (90, 60, 30), 'through': (140, 90, 40), 'transit': (70, 70, 70), 'wormhole': (160, 60, 130), 'approach_hole': (40, 70, 120), 'fall': (30, 40, 200), 'emerge': (100, 100, 40)}
for b in beats:
    cv2.rectangle(img, (X_(b['t0']), 20), (X_(b['t1']), 60), COLS_B[b['name']], -1)
    cv2.putText(img, b['name'].replace('approach_hole', 'approach BH').replace('through', 'thru neb'), (X_(b['t0'])+2, 44), cv2.FONT_HERSHEY_SIMPLEX, 0.32, (255, 255, 255), 1)
def panel(y0, h, series, label):
    cv2.rectangle(img, (40, y0), (PW-40, y0+h), (60, 60, 60), 1)
    cv2.putText(img, label, (48, y0+16), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (200, 200, 200), 1)
    for arr, lo, hi, col in series:
        pts = np.array([[X_(t), int(y0+h-4-(h-8)*(np.clip(arr[int(t*FPS)], lo, hi)-lo)/(hi-lo))] for t in np.arange(0, dur-0.05, 0.2)], np.int32)
        cv2.polylines(img, [pts], False, col, 1, cv2.LINE_AA)
    for b in beats: cv2.line(img, (X_(b['t0']), y0), (X_(b['t0']), y0+h), (70, 70, 70), 1)
panel(80, 240, [(En, 0, 1, (255, 255, 255)), (onset_n, 0, 1, (255, 200, 0))], 'music: energy (white), onsets (cyan)')
for i in swell_idx: cv2.line(img, (X_(i/FPS), 80), (X_(i/FPS), 320), (0, 200, 0), 2)
for i in dip_idx: cv2.line(img, (X_(i/FPS), 80), (X_(i/FPS), 320), (0, 0, 230), 2)
panel(340, 280, [(speed, 0, 70, (0, 200, 0)), (np.degrees(bank)+35, 0, 70, (255, 200, 0)), ((np.degrees(spin) % 360)/360*70, 0, 70, (200, 120, 255))], 'camera speed u/s (green, 0-70), bank (cyan), spin angle mod 360 (violet)')
for t in range(0, int(dur), 30): cv2.putText(img, f'{t}s', (X_(t), PH-4), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (200, 200, 200), 1)
cv2.imwrite(os.path.join(args.outdir, 'journey_plot.png'), img)
if args.plot_only: sys.exit(0)

# ====================================================================== nebula plates from Pixabay (uint8, alpha-keyed on brightness)
def make_plate(path):
    im = cv2.imread(path)
    if im is None: return None
    h, w = im.shape[:2]; s = 1280/max(h, w)
    if s < 1: im = cv2.resize(im, (int(w*s), int(h*s)), interpolation=cv2.INTER_AREA)
    f = im.astype(np.float32)/255; h, w = f.shape[:2]; lum = f.max(2)
    border = np.concatenate([lum[:int(h*.1)].ravel(), lum[-int(h*.1):].ravel(), lum[:, :int(w*.1)].ravel(), lum[:, -int(w*.1):].ravel()]).mean()
    ground = lum[int(h*0.82):].mean() < 0.035 and lum[int(h*0.15):int(h*0.6)].mean() > 0.12      # dark foreground band = a landscape/silhouette scene, not deep space
    if ground: return None
    centre = lum[h//4:3*h//4, w//4:3*w//4].mean(); color = float((f.max(2)-f.min(2)).mean())
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    r = np.sqrt(((xx-w/2)/(w/2))**2+((yy-h/2)/(h/2))**2)
    if args.fill:      # full-frame fields: fade to nothing at the rectangle border (plates are rotated, so a hard edge shows as a seam)
        dpx = np.minimum(np.minimum(xx, w-1-xx), np.minimum(yy, h-1-yy))
        edge = np.clip(dpx/(0.16*min(h, w)), 0, 1); edge = edge*edge*(3-2*edge)
        edge = edge*np.clip(1.15-0.30*r*r, 0, 1)
        key = np.clip((lum-0.015)/0.22, 0, 1); key = key*key*(3-2*key)
        valid = cv2.morphologyEx((lum > 0.012).astype(np.uint8), cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (21, 21)))      # empty mosaic wedges
        valid = cv2.GaussianBlur(cv2.erode(valid, np.ones((25, 25), np.uint8)).astype(np.float32), (0, 0), 14)
        key = key*valid
    else:
        edge = np.clip((1.0-r)/0.45, 0, 1); edge = edge*edge*(3-2*edge)
        key = np.clip((lum-0.05)/0.40, 0, 1); key = key*key*(3-2*key)
    plate = f*(key*edge)[..., None]
    if args.fill:      # soften telescope diffraction spikes (thin bright lines) without flattening the nebula
        opened = cv2.morphologyEx(plate, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (9, 9)))
        plate = 0.55*plate+0.45*np.minimum(plate, opened*1.15)
        plate = np.clip(plate*float(np.clip(0.15/max(float(plate.mean()), 1e-3), 0.45, 1.5)), 0, 1)      # normalise exposure per plate: no blown cores, no muddy dim ones
    mass = plate.sum((0, 1)); mc = (mass/max(1e-6, mass.max()))            # mean colour (BGR), brightest channel = 1
    hue = float(cv2.cvtColor(np.clip(mc, 0, 1).reshape(1, 1, 3).astype(np.float32), cv2.COLOR_BGR2HSV)[0, 0, 0])
    return {'img8': (plate*255).astype(np.uint8), 'border': float(border), 'centre': float(centre), 'color': color, 'aspect': w/h, 'mc': mc, 'hue': hue}

_cand = []
for fn in sorted(os.listdir(args.plates)):
    if not fn.lower().endswith(('.jpg', '.jpeg', '.png')): continue
    pl = make_plate(os.path.join(args.plates, fn))
    if not pl or pl['border'] > (0.6 if args.fill else 0.16) or pl['centre'] < (0.05 if args.fill else 0.08): continue
    pl['id'] = fn; pl['score'] = pl['color']*2+min(pl['centre'], 0.5)-pl['border']
    _cand.append(pl)
_cand.sort(key=lambda c: -c['score'])
_kept = []
for c in _cand:      # drop near-duplicates (same object released in several crops)
    t = cv2.resize(c['img8'], (24, 24), interpolation=cv2.INTER_AREA).astype(np.float32).ravel(); t -= t.mean(); t /= (np.linalg.norm(t)+1e-6)
    if any(float(t@k) > 0.92 for k in (q['_sig'] for q in _kept)): continue
    c['_sig'] = t; _kept.append(c)
_cand = _kept
if PALETTE != 'any':      # favour warm (red/orange/gold) or cool (teal/blue/purple) fields when enough of them exist
    _pal = [c for c in _cand if (c['hue'] <= 25 or c['hue'] >= 165)] if PALETTE == 'warm' else [c for c in _cand if 80 <= c['hue'] <= 150]
    if len(_pal) >= 24:
        _cand = _pal
    print(f'palette {PALETTE}: {len(_pal)} matching plates' + ('' if len(_pal) >= 24 else ' (too few, using all)'), flush=True)
if len(_cand) < 12: sys.exit(f'plate pack too small ({len(_cand)} usable plates)')
if args.fill:      # each nebula gets its own hue-coherent set, no image shared between nebulae
    _by_hue = sorted(_cand, key=lambda c: c['hue']); _n = len(_by_hue)//len(QUERIES)
    pools = [_by_hue[k*_n:(k+1)*_n if k < len(QUERIES)-1 else _n*len(QUERIES)] for k in range(len(QUERIES))]
else:
    pools = [_cand[k::len(QUERIES)] for k in range(len(QUERIES))]
print(f'{len(_cand)} usable plates', flush=True)

used = set()
def cluster_for(neb):
    pool = [p for p in pools[neb % len(pools)] if p['id'] not in used] or pools[neb % len(pools)]
    seed = pool[0]
    close = pool[:9] if args.fill else ([p for p in pool if min(abs(p['hue']-seed['hue']), 180-abs(p['hue']-seed['hue'])) < 28][:7] or pool[:5])
    for p in close: used.add(p['id'])
    return close

# ====================================================================== place the set pieces on the camera's actual path
plates = []; wormholes = []; holes = []
for tag in sorted({b['tag'] for b in beats if b['tag'] is not None}):
    thr = next(b for b in beats if b['name'] == 'through' and b['tag'] == tag)
    ta, tb = thr['t0'], thr['t1']; clus = cluster_for(tag); m = 9
    tvis = next(b for b in beats if b['name'] == 'cruise' and b['tag'] == tag)['t0']      # a nebula only exists once the previous set piece has ended
    for j in range(m):
        tj = ta-2+j*(tb-ta+5)/(m-1); ip = fi_of(tj); size = float(rng.uniform(28, 52))
        off = (right[ip]*rng.uniform(-.10, .10)+up[ip]*rng.uniform(-.08, .08))*size
        pl = clus[j % len(clus)]
        plates.append({'p': pl, 'img': pl['img8'][:, ::-1].copy() if rng.random() < 0.5 else pl['img8'], 'c': pos[ip]+off, 'size': size, 'rot': float(rng.uniform(0, 360)), 'tag': tag, 'gain': 0.42*(0.62 if args.fill else 1.0), 'core': True, 'tvis': tvis})
    ip = fi_of((ta+tb)/2); pl = clus[0]
    plates.append({'p': pl, 'img': pl['img8'], 'c': pos[ip], 'size': 60.0, 'rot': float(rng.uniform(0, 360)), 'tag': tag, 'gain': 0.20*(0.62 if args.fill else 1.0), 'tvis': tvis})
for b in beats:      # the long approach to a black hole is lined with distant galaxies from the stage's spare images, so the sky is never empty
    if b['name'] != 'approach_hole': continue
    tg = next(q['tag'] for q in reversed(beats[:beats.index(b)]) if q['tag'] is not None)
    spare = [p for p in pools[tg % len(pools)] if p['id'] not in used]
    if len(spare) < 3:
        sp = pools[tg % len(pools)]; spare = sp[9:] or sp[-4:]
    nsp = 7
    for j in range(nsp):
        tj = b['t0']+(j+0.5)*(b['t1']-b['t0'])/nsp*0.92; ip = fi_of(tj); size = float(rng.uniform(70, 130))
        side = 1 if j % 2 == 0 else -1
        off = (right[ip]*side*rng.uniform(0.35, 0.7)+up[ip]*rng.uniform(-.3, .3))*size
        pl = spare[j % len(spare)]
        plates.append({'p': pl, 'img': pl['img8'][:, ::-1].copy() if rng.random() < 0.5 else pl['img8'], 'c': pos[ip]+off+fwd[ip]*rng.uniform(140, 300), 'size': size, 'rot': float(rng.uniform(0, 360)), 'tag': tg, 'gain': 0.40*(0.62 if args.fill else 1.0), 'tvis': max(0.0, b['t0']-2)})
for b in beats:
    if b['name'] == 'wormhole': wormholes.append({'t0': b['t0'], 't1': b['t1'], 'C': pos[fi_of(b['t0'])], 'R': 7.0})
    if b['name'] == 'fall':
        tc = b['t0']+0.92*(b['t1']-b['t0']); holes.append({'tc': tc, 'C': pos[fi_of(tc)], 'beat': b})
for h in holes:      # distance to the hole when its approach begins (it fades in from there)
    ap_b = next(b for b in beats if b['name'] == 'approach_hole' and abs(b['t1']-h['beat']['t0']) < 1e-6)
    i0 = fi_of(ap_b['t0']); h['z0'] = max(80.0, float((h['C']-pos[i0])@fwd[i0])); h['t_ap'] = ap_b['t0']
for h in holes:
    _f = lambda ii: OUT_W*0.9
    print('  hole: approach starts t=%.1f fall t=%.1f  distance along view at approach start %.0f u' % (h['t_ap'], h['beat']['t0'], h['z0']))
print(len(plates), 'nebula plates,', len(wormholes), 'wormholes,', len(holes), 'black holes placed on the flight path')
hole_times = [h['tc'] for h in holes]
HUE_SHIFT = [0, 150, 260, 60]
dim_at = lambda t: sum(1 for tc in hole_times if t >= tc)

# ====================================================================== star field
NS = 6500; L = 70.0
stars = rng.uniform(-L, L, (NS, 3)); star_mag = rng.power(3.0, NS); star_col = rng.choice(3, NS, p=[0.55, 0.25, 0.20])
SCOL = np.array([[1.0, 1.0, 1.0], [1.0, 0.82, 0.62], [0.62, 0.80, 1.0]])
yy, xx = np.mgrid[0:OUT_H, 0:OUT_W].astype(np.float32)
GX = xx-OUT_W/2; GY = yy-OUT_H/2
focal = lambda i: (OUT_W/2)/math.tan(fov[i]/2)

def draw_stars(i, dimmer):
    C = pos[i]; ip = max(0, i-1); rel = (stars-C+L) % (2*L)-L; relp = rel+(C-pos[ip])
    f = focal(i); x = rel@right[i]; y = rel@up[i]; z = rel@fwd[i]
    sx = OUT_W/2+f*x/np.where(z > 0.6, z, 1); sy = OUT_H/2-f*y/np.where(z > 0.6, z, 1)
    fp = focal(ip); zp = relp@fwd[ip]
    px = OUT_W/2+fp*(relp@right[ip])/np.where(zp > 0.6, zp, 1); py = OUT_H/2-fp*(relp@up[ip])/np.where(zp > 0.6, zp, 1)
    ok = (z > 0.6) & (zp > 0.6) & (sx > -50) & (sx < OUT_W+50) & (sy > -50) & (sy < OUT_H+50)
    layer = np.zeros((OUT_H, OUT_W, 3), np.uint8)
    fade = np.clip((L*1.5-z)/(L*0.5), 0, 1)*np.clip((z-0.6)/3.0, 0, 1)
    bright = np.clip(0.25+star_mag*1.6, 0, 1)*fade*dimmer
    for ci in range(3):
        for lo, hi, val in ((0.05, 0.3, 110), (0.3, 0.65, 190), (0.65, 9, 255)):
            m = ok & (star_col == ci) & (bright >= lo) & (bright < hi)
            if not m.any(): continue
            col = tuple(int(c*val) for c in SCOL[ci])
            a = np.stack([px[m], py[m]], 1); b2 = np.stack([sx[m], sy[m]], 1)
            cv2.polylines(layer, [np.round(np.stack([aa, bb])*16).astype(np.int32) for aa, bb in zip(a, b2)], False, col, 1, cv2.LINE_AA, shift=4)
    return layer.astype(np.float32)/255

def draw_plates(canvas, i):
    C = pos[i]; f = focal(i); vis = []
    imm = 0.0; wash = np.zeros(3, np.float32)
    T_ = i/FPS
    for pl in plates:
        if T_ < pl['tvis']: continue
        rel = pl['c']-C; z = rel@fwd[i]; dist = np.linalg.norm(rel)
        k = max(0.0, 1.0-dist/(0.55*pl['size']))
        if k > 0 and pl.get('core'):
            imm = max(imm, k); wash = np.maximum(wash, k*pl['p']['mc'])
        if z > 1.0: vis.append((z, pl, rel))
    vis.sort(key=lambda t: -t[0])
    for z, pl, rel in vis:
        sx = OUT_W/2+f*(rel@right[i])/z; sy = OUT_H/2-f*(rel@up[i])/z; pxw = f*pl['size']/z
        if pxw > OUT_W*10 or pxw < 10: continue
        alpha = np.clip((1100-z)/300, 0, 1)*np.clip((z-3.0)/22.0, 0, 1)*float(smooth((T_-pl['tvis'])/2.5))
        if alpha <= 0.002: continue
        img8 = pl['img']; h, w = img8.shape[:2]; s = pxw/w
        rad = 0.5*pxw*math.hypot(1, 1/pl['p']['aspect'])
        if sx+rad < 0 or sx-rad > OUT_W or sy+rad < 0 or sy-rad > OUT_H: continue
        M = cv2.getRotationMatrix2D((w/2, h/2), pl['rot']+math.degrees(roll[i]), s); M[0, 2] += sx-w/2; M[1, 2] += sy-h/2
        warped = cv2.warpAffine(img8, M, (OUT_W, OUT_H), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT, borderValue=0)
        contrib = np.clip(warped.astype(np.float32)*(float(alpha)*pl['gain']/255.0), 0, 1)
        canvas[:] = 1-(1-canvas)*(1-contrib)
    return imm, wash

# ====================================================================== wormhole tunnel (procedural)
def make_tile(seed, size=512):
    r = np.random.default_rng(seed); out = []
    fx = np.fft.fftfreq(size)[:, None]; fy = np.fft.fftfreq(size)[None, :]
    rad = np.sqrt(fx**2+fy**2); rad[0, 0] = 1
    for c in range(2):
        F = np.fft.fft2(r.normal(size=(size, size)))/(rad**1.5); F[0, 0] = 0
        a = np.real(np.fft.ifft2(F)); out.append((a-a.mean())/a.std())
    return np.stack(out, -1).astype(np.float32)
TILE = make_tile(5)
theta_g = np.arctan2(GY, GX).astype(np.float32); rad_g = np.hypot(GX, GY).astype(np.float32)
tun_phase = np.cumsum(0.30+0.025*np.clip(speed, 0, 40))/FPS         # scroll rate of the tunnel texture
def tunnel(i, rn, bright, theta=None):
    """rn: radius normalised so 1.0 = tunnel mouth rim; returns BGR float image"""
    u = 0.9/(rn+0.12)
    mapy = (u*36+tun_phase[i]*90) % 512; mapx = ((theta_g if theta is None else theta)/(2*math.pi)*512*3 + u*14) % 512
    tex = cv2.remap(TILE, mapx.astype(np.float32), mapy.astype(np.float32), cv2.INTER_LINEAR, borderMode=cv2.BORDER_WRAP)
    hp = 0.55+tt[i]*0.012
    idxp = (((tex[..., 0]*0.045+hp) % 1.0)*255).astype(np.int32)
    pal = 0.5+0.5*np.cos(2*math.pi*(np.arange(256)[:, None]/255.0+np.array([[0.0, 0.33, 0.67]])))
    col = pal[idxp].astype(np.float32)
    lum = 0.30+0.55*np.tanh(tex[..., 1])+0.25
    glow = 0.38/(1.0+(rn*6.5)**2)
    return col*(lum*bright)[..., None]+glow[..., None]*np.array([1.0, 0.95, 0.85], np.float32)*bright*1.2

# ====================================================================== black hole (ray-traced once, shaded every frame)
BH_G, BH_BMAX, BH_INC = 640, 13.0, math.radians(79)          # grid size, half-extent in units of M, inclination from the disk normal
BH_RIN, BH_ROUT = 6.0, 17.0
def build_bh_lookup():
    path = os.path.join(cache, f'bh_lookup_{BH_G}_{int(math.degrees(BH_INC))}.npz')
    if os.path.exists(path):
        z = np.load(path); return {k: z[k] for k in z.files}
    print('  ray-tracing the black hole lookup (one time)...', flush=True)
    G = BH_G; sc = 2*BH_BMAX/G
    X = ((np.arange(G)+0.5-G/2)*sc)[None, :].repeat(G, 0); Y = (-(np.arange(G)+0.5-G/2)*sc)[:, None].repeat(G, 1)
    b = np.hypot(X, Y).astype(np.float64); al = np.arctan2(Y, X)
    st, ct = math.sin(BH_INC), math.cos(BH_INC)
    phi0 = np.arctan2(-ct, np.sin(al)*st); phi1 = np.mod(phi0, math.pi); phi1 = np.where(phi1 < 1e-3, math.pi, phi1); phi2 = phi1+math.pi
    u = np.zeros_like(b); v = 1.0/np.maximum(b, 1e-3); dphi = 0.0125
    state = np.zeros(b.shape, np.int8)                  # 0 flying, 1 captured, 2 escaped
    u1 = np.zeros_like(b); u2 = np.zeros_like(b); ok1 = np.zeros(b.shape, bool); ok2 = np.zeros(b.shape, bool)
    ph = 0.0
    for k in range(int((2*math.pi+0.4)/dphi)):
        a = -u+3*u*u; vh = v+0.5*dphi*a; un = u+dphi*vh; v = vh+0.5*dphi*(-un+3*un*un)
        phn = ph+dphi; live = state == 0
        for phx, uu, ok in ((phi1, u1, ok1), (phi2, u2, ok2)):
            hit = live & (~ok) & (ph < phx) & (phx <= phn)
            if hit.any():
                fa = (phx-ph)/dphi; uu[hit] = (u+(un-u)*fa)[hit]; ok[hit] = True
        state[live & (un >= 0.5)] = 1
        state[live & (un < 0) & (state == 0)] = 2
        u = np.where(state == 0, un, u); ph = phn
    res = {'cap': (state == 1).astype(np.float32), 'b': b.astype(np.float32)}
    for n, (phx, uu, ok) in enumerate(((phi1, u1, ok1), (phi2, u2, ok2)), 1):
        r = 1.0/np.maximum(uu, 1e-6)
        e_x = np.cos(phx)*st-np.sin(phx)*np.sin(al)*ct; e_y = np.sin(phx)*np.cos(al)
        res[f'r{n}'] = np.where(ok, r, 0).astype(np.float32); res[f'az{n}'] = np.arctan2(e_y, e_x).astype(np.float32)
    np.savez_compressed(path, **res)
    return res
BH = build_bh_lookup() if holes else None
if BH is not None:
    BH['cap_soft'] = cv2.GaussianBlur(BH['cap'], (0, 0), 1.1)
    bc = 3*math.sqrt(3)
    BH['ring'] = (np.exp(-((BH['b']/bc-1.012)/0.022)**2)).astype(np.float32)
    BH['alpha'] = np.arctan2(-(np.arange(BH_G)+0.5-BH_G/2)[:, None].repeat(BH_G, 1), (np.arange(BH_G)+0.5-BH_G/2)[None, :].repeat(BH_G, 0)).astype(np.float32)
BH_RAMP = np.array([[0.02, 0.10, 0.55], [0.05, 0.35, 1.00], [0.30, 0.72, 1.00], [0.85, 0.93, 1.00], [1.00, 0.98, 0.95]], np.float32)     # BGR: deep red -> orange -> amber -> white
def ramp(t):
    t = np.clip(t, 0, 0.9999)*(len(BH_RAMP)-1); i = t.astype(np.int32); f = (t-i)[..., None]
    return BH_RAMP[i]*(1-f)+BH_RAMP[i+1]*f

def bh_image(t, pul):
    """disk emission seen through the precomputed rays; returns (G,G,3) float image"""
    G = BH_G; img = np.zeros((G, G, 3), np.float32); st = math.sin(BH_INC)
    for n in (1, 2):
        r = BH[f'r{n}']; az = BH[f'az{n}']
        m = (r > BH_RIN) & (r < BH_ROUT) & (BH['cap_soft'] < 0.999) | ((r > BH_RIN) & (r < BH_ROUT) & (BH['cap'] > 0))
        if not m.any(): continue
        rr = np.where(m, r, BH_RIN+1)
        omega = 1.0/(rr**1.5)*9.0
        tex = cv2.remap(TILE[..., :1], ((az+omega*t)/(2*math.pi)*512*1.5 % 512).astype(np.float32), (rr*34 % 512).astype(np.float32), cv2.INTER_LINEAR, borderMode=cv2.BORDER_WRAP)
        tex = 0.62+0.38*np.tanh(tex*1.1)
        beta = np.minimum(np.sqrt(1.0/np.maximum(rr-2.0, 0.3)), 0.8); gam = 1/np.sqrt(1-beta**2)
        D = 1.0/(gam*(1+beta*np.sin(az)*st)); gf = D*np.sqrt(np.maximum(1-2.0/rr, 0.02))
        edge = np.clip((rr-BH_RIN)/0.7, 0, 1)*np.clip((BH_ROUT-rr)/4.0, 0, 1)
        emis = (rr/BH_RIN)**-2.3*tex*edge*np.minimum(gf**3.2, 6.0)
        col = ramp(((rr/BH_RIN)**-0.6)*gf*0.95)
        img += (emis*m)[..., None]*col*(0.62 if n == 2 else 1.0)
    # photon ring: thin and bright, brighter on the approaching side
    img += (BH['ring']*(0.55+0.45*np.sin(-BH['alpha'])))[..., None]*np.array([0.75, 0.92, 1.0], np.float32)*0.75
    fade = np.clip((BH_BMAX*0.97-BH['b'])/4.5, 0, 1); fade = fade*fade*(3-2*fade)      # dissolve the disk before the lookup grid ends: no hard edge at close range
    return img*fade[..., None]*(1.0+0.45*pul)

def black_hole(canvas, i, sx, sy, shadow_px, vis, pul, t):
    s_px = min(shadow_px/(3*math.sqrt(3)), 4000.0)            # screen pixels per M
    # background lensing (point-lens approximation) so stars and nebulae bend around the hole
    thE = shadow_px*1.20
    dx = GX-(sx-OUT_W/2); dy = GY-(sy-OUT_H/2); r2 = dx*dx+dy*dy+1e-3; k = thE*thE
    bgl = cv2.remap(canvas, (xx-k*dx/r2).astype(np.float32), (yy-k*dy/r2).astype(np.float32), cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT)
    ang = -10.0+math.degrees(roll[i])
    M = cv2.getRotationMatrix2D((BH_G/2, BH_G/2), ang, s_px*(2*BH_BMAX/BH_G)); M[0, 2] += sx-BH_G/2; M[1, 2] += sy-BH_G/2
    disk = cv2.warpAffine(bh_image(t, pul), M, (OUT_W, OUT_H), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT)
    cap = cv2.warpAffine(BH['cap_soft'], M, (OUT_W, OUT_H), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT)
    # inside the hole's shadow beyond the lookup grid nothing should show either
    rr = np.sqrt(r2)
    cap = np.maximum(cap, np.clip((shadow_px*0.995-rr)/2.0, 0, 1))
    comp = bgl*(1-cap)[..., None]+disk*3.2
    return canvas*(1-vis)+comp*vis

def zoom_blur(img, amount, n=4):
    if amount < 0.004: return img
    acc = img.copy()
    for k in range(1, n+1):
        s = 1+amount*k/n; M = np.array([[s, 0, OUT_W/2*(1-s)], [0, s, OUT_H/2*(1-s)]], np.float32)
        acc += cv2.warpAffine(img, M, (OUT_W, OUT_H), flags=cv2.INTER_LINEAR)
    return acc/(n+1)

smooth = lambda x: (lambda c: c*c*(3-2*c))(np.clip(x, 0, 1))
vig = (1-0.35*(((xx-OUT_W/2)/(OUT_W/2))**2+((yy-OUT_H/2)/(OUT_H/2))**2)/2)[..., None].astype(np.float32)
grain = np.random.default_rng(3)

def frame(i):
    T = i/FPS; f = focal(i)
    canvas = np.zeros((OUT_H, OUT_W, 3), np.float32)
    # wormhole phases
    ia = 0.0; mouth = None; flash = 0.0
    for w in wormholes:
        if w['t0']-1.2 <= T < w['t0']: ia = float(smooth((T-(w['t0']-1.2))/1.2))
        elif w['t0'] <= T < w['t1']-0.6: ia = 1.0
        elif w['t1']-0.6 <= T < w['t1']+0.3: ia = float(1-smooth((T-(w['t1']-0.6))/0.9))
        if w['t1']-0.15 <= T < w['t1']+1.2: flash = max(flash, float(math.exp(-max(0, T-w['t1'])/0.35)))
        z = (w['C']-pos[i])@fwd[i]
        if w['t0']-22 <= T < w['t0'] and 0.8 < z < 450 and (mouth is None or z < mouth[1]): mouth = (w, z)
    imm = 0.0; wash = np.zeros(3, np.float32)
    if ia < 1.0:
        imm, wash = draw_plates(canvas, i)
        canvas += draw_stars(i, 1.0-0.6*imm)*1.3
        canvas += (wash*(0.12*imm**1.5))[None, None, :]
    # black hole
    fade_dark = 0.0; white = 0.0
    for h in holes:
        z = (h['C']-pos[i])@fwd[i]
        if T <= h['tc'] and h['t_ap']-14 <= T and 0.4 < z < 8000:
            rel = h['C']-pos[i]; sx = OUT_W/2+f*(rel@right[i])/max(z, 0.4); sy = OUT_H/2-f*(rel@up[i])/max(z, 0.4)
            shadow_px = min(f*6.5/max(z, 0.8), 20000.0)
            u_ap = float(np.clip((T-(h['t_ap']-6.0))/(h['tc']-(h['t_ap']-6.0)), 0.0, 1.0))
            shadow_px = max(shadow_px, 0.004*OUT_W*(0.35*OUT_W/(0.004*OUT_W))**(u_ap**1.4))      # cinematic growth: never smaller than a speck that swells exponentially toward us
            vis = float(smooth((shadow_px-0.6)/3.0))          # fades in by its own size: a sub-pixel speck that simply grows as we close in
            if vis > 0.002: canvas = black_hole(canvas, i, sx, sy, shadow_px, vis, float(pulse[i]), T)
        fade_dark = max(fade_dark, float(smooth((T-(h['tc']-1.4))/1.2))) if T < h['tc']+0.02 else fade_dark
        if h['tc']-0.5 <= T < h['tc']: white = max(white, float(smooth((T-(h['tc']-0.5))/0.5)))
        if h['tc'] <= T < h['tc']+1.6: white = max(white, float(math.exp(-(T-h['tc'])/0.55)))
    # wormhole mouth (approach) and inside
    if mouth is not None:
        w, z = mouth; rel = w['C']-pos[i]
        sx = OUT_W/2+f*(rel@right[i])/z; sy = OUT_H/2-f*(rel@up[i])/z
        Rpx = f*w['R']/z
        rn = np.hypot(GX-(sx-OUT_W/2), GY-(sy-OUT_H/2))/max(Rpx, 1.0)
        tun = tunnel(i, rn, 0.75+0.4*float(En[i]), np.arctan2(GY-(sy-OUT_H/2), GX-(sx-OUT_W/2)).astype(np.float32))
        # gravitational lensing of the background around the mouth: sample from nearer the centre, strongest at the rim
        k = np.where(rn > 1.0, np.clip(1.0-0.55/np.maximum(rn, 1.0)**2, 0.12, 1.0), 1.0).astype(np.float32)
        mx = (sx+(GX+OUT_W/2-sx)*k).astype(np.float32); my = (sy+(GY+OUT_H/2-sy)*k).astype(np.float32)
        canvas = cv2.remap(canvas, mx, my, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT)
        mask = np.clip((1.0-rn)/0.05, 0, 1)[..., None]
        halo = (np.exp(-np.maximum(rn-1.0, 0)/0.45)*0.5*(rn >= 1.0))[..., None]*np.array([1.0, 0.8, 0.6], np.float32)
        ring = (np.exp(-((rn-1.0)/0.04)**2)*1.2)[..., None]*np.array([1.0, 0.95, 0.9], np.float32)
        canvas = canvas*(1-mask)+tun*mask+halo*(1-mask)+ring
    if ia > 0.0:
        tun = tunnel(i, rad_g/(0.55*OUT_W), 0.80+0.45*float(En[i])+0.35*float(pulse[i]))
        canvas = canvas*(1-ia)+tun*ia
    # speed feel
    small = cv2.resize(canvas, (OUT_W//4, OUT_H//4), interpolation=cv2.INTER_AREA)
    canvas += cv2.resize(cv2.GaussianBlur(np.clip(small-0.35, 0, None), (0, 0), 5), (OUT_W, OUT_H))*0.9
    img = 1-np.exp(-canvas*1.5)
    img = img*vig*(1-0.97*fade_dark)
    img += white*np.array([1.0, 0.97, 0.92], np.float32)+flash*np.array([0.9, 0.85, 1.0], np.float32)*0.8
    img += grain.normal(0, 0.006, img.shape).astype(np.float32)
    img *= min(1, T/2.5)*min(1, (dur-T)/4.0)
    img = np.clip(img, 0, 1)
    if args.fill:      # full-frame plates fog the frame: add contrast (S-curve) and a little saturation back
        img = img*img*(3-2*img)*0.65+img*0.35
        lum = img.mean(2, keepdims=True); img = np.clip(lum+(img-lum)*1.35, 0, 1)
    px = (img*255).astype(np.uint8)
    sh = HUE_SHIFT[dim_at(T) % len(HUE_SHIFT)]
    if sh:
        hsv = cv2.cvtColor(px, cv2.COLOR_BGR2HSV); hsv[..., 0] = (hsv[..., 0].astype(np.int32)+sh//2) % 180
        px = cv2.cvtColor(hsv, cv2.COLOR_HSV2BGR)
    return px

total = int(round((args.limit or dur)*FPS))
stills = {int(round(float(t)*FPS)): float(t) for t in args.stills.split(',') if t}
if stills:
    for fi, t in stills.items():
        cv2.imwrite(os.path.join(args.outdir, f'still_{t:.0f}.jpg'), frame(min(fi, NF-1)))
    sys.exit(0)
out = os.path.join(args.outdir, 'journey.mp4')
enc = subprocess.Popen(['ffmpeg', '-v', 'error', '-y', '-f', 'rawvideo', '-pix_fmt', 'bgr24', '-s', f'{OUT_W}x{OUT_H}', '-r', str(FPS), '-i', '-', '-i', args.audio,
    '-t', f'{total/FPS:.3f}', '-map', '0:v', '-map', '1:a', '-c:v', 'libx264', '-preset', 'medium', '-crf', '21', '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-b:a', '192k', '-movflags', '+faststart', out], stdin=subprocess.PIPE)
for fi in range(total):
    enc.stdin.write(frame(fi).tobytes())
    if fi % (FPS*10) == 0: print(f'PROGRESS {fi/total:.3f}', flush=True)
enc.stdin.close(); enc.wait(); print('wrote', out)
