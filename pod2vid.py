#!/usr/bin/env python3
"""
pod2vid.py  —  e3d-pod2vid

Converts a diarized audio file (NotebookLM, podcast, interview) into a
YouTube-ready MP4 with:
  • Semantically matched Pexels B-roll per utterance
  • Burned-in subtitles (no libfreetype/libass required)
  • Speaker-labelled lower-third overlays (optional)
  • SRT file for YouTube CC upload

Pipeline:
  1. Upload audio → AssemblyAI (speaker diarization + transcription)
  2. Merge micro-utterances into natural segments
  3. GPT-4o-mini generates a specific Pexels search query per segment
  4. Download one Pexels clip per unique query (cached)
  5. Render each segment: B-roll + subtitle overlay + audio
  6. Concatenate → final MP4 + SRT

Usage:
  python3 pod2vid.py <audio.m4a> [output.mp4]

Environment variables (set in .env or export):
  ASSEMBLYAI_API_KEY
  OPENAI_API_KEY   (TTS only)
  CLAUDE_API_KEY   (B-roll query generation)
  PEXELS_API_KEY

Optional:
  SPEAKER_A_NAME   (default: "Host")
  SPEAKER_B_NAME   (default: "Guest")
  MIN_SEG_MS       (default: 2000 — merge utterances shorter than this ms)
  VIDEO_WIDTH      (default: 1920)
  VIDEO_HEIGHT     (default: 1080)
  FFMPEG_PATH      (default: ffmpeg)
"""

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont

import clips_backdrop as cb

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

# ── Config ────────────────────────────────────────────────────────────────────

ASSEMBLYAI_KEY = os.environ.get('ASSEMBLYAI_API_KEY', '')
OPENAI_KEY     = os.environ.get('OPENAI_API_KEY', '')   # TTS only
CLAUDE_KEY     = os.environ.get('CLAUDE_API_KEY', '')
PEXELS_KEY     = os.environ.get('PEXELS_API_KEY', '')
BROLL_PROVIDER = os.environ.get('BROLL_PROVIDER', 'pexels').lower()   # pexels | higgsfield | nasa | auto (pexels, but space-themed lines use the NASA images) | clips (the user's own clips, see clips_backdrop.py)
NASA_PLATES_DIR = os.environ.get('NASA_PLATES_DIR', str(Path(__file__).resolve().parent / 'assets' / 'music_space_plates'))
BACKDROP_SEED  = int(os.environ.get('BACKDROP_SEED', '0') or 0)
CLIPS_MANIFEST = os.environ.get('CLIPS_MANIFEST', '')                 # json list of {path, label, durationSeconds} for BROLL_PROVIDER=clips
HF_MAX_CLIPS   = int(os.environ.get('HIGGSFIELD_MAX_CLIPS', '8'))      # spend cap per run
HF_DURATION    = int(os.environ.get('HIGGSFIELD_DURATION', '5'))
HF_STYLE       = os.environ.get('HIGGSFIELD_STYLE', 'cinematic, soft volumetric light, shallow depth of field, slow camera move, no text, no logos, no real faces')
HF_DRY_RUN     = os.environ.get('HIGGSFIELD_DRY_RUN', '') == '1'
FFMPEG         = os.environ.get('FFMPEG_PATH', 'ffmpeg')

AUDIO_IN   = sys.argv[1] if len(sys.argv) > 1 else ''
OUTPUT     = sys.argv[2] if len(sys.argv) > 2 else 'output/video.mp4'

OUT_DIR    = Path(OUTPUT).parent
BROLL_DIR  = OUT_DIR / 'broll'
DIAR_CACHE = OUT_DIR / (Path(AUDIO_IN).stem + '-diarization.json')
QUERY_CACHE= OUT_DIR / (Path(AUDIO_IN).stem + '-queries.json')
SCRATCH    = tempfile.mkdtemp(prefix='pod2vid_')

W          = int(os.environ.get('VIDEO_WIDTH',  '1920'))
H          = int(os.environ.get('VIDEO_HEIGHT', '1080'))
MIN_SEG_MS = int(os.environ.get('MIN_SEG_MS',  '2000'))

SPEAKER_NAME = {
    'A': os.environ.get('SPEAKER_A_NAME', 'Host'),
    'B': os.environ.get('SPEAKER_B_NAME', 'Guest'),
}

def log(msg): print(f'[pod2vid] {msg}', flush=True)

# ── HTTP helpers ──────────────────────────────────────────────────────────────

def http_json(url, *, method='GET', headers=None, body=None, timeout=60):
    data = body.encode() if isinstance(body, str) else body
    req  = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            return json.loads(res.read())
    except urllib.error.HTTPError as e:
        raise RuntimeError(f'HTTP {e.code} {url}: {e.read().decode()[:300]}') from e

def download_file(url, out_path):
    req = urllib.request.Request(url, headers={'User-Agent': 'pod2vid/1.0'})
    with urllib.request.urlopen(req, timeout=300) as res, open(out_path, 'wb') as f:
        while True:
            chunk = res.read(65536)
            if not chunk:
                break
            f.write(chunk)

# ── AssemblyAI ─────────────────────────────────────────────────────────────────

def aai_upload(path):
    log(f'Uploading to AssemblyAI ({Path(path).stat().st_size // 1_000_000} MB)...')
    with open(path, 'rb') as f:
        data = f.read()
    return http_json(
        'https://api.assemblyai.com/v2/upload',
        method='POST',
        headers={'authorization': ASSEMBLYAI_KEY, 'content-type': 'application/octet-stream'},
        body=data, timeout=300,
    )['upload_url']

def aai_transcribe(upload_url):
    log('Submitting transcription + diarization...')
    r = http_json(
        'https://api.assemblyai.com/v2/transcript',
        method='POST',
        headers={'authorization': ASSEMBLYAI_KEY, 'content-type': 'application/json'},
        body=json.dumps({'audio_url': upload_url, 'speaker_labels': True}),
    )
    log(f'Job ID: {r["id"]}')
    return r['id']

def aai_poll(job_id):
    log('Waiting for transcription...')
    while True:
        r = http_json(f'https://api.assemblyai.com/v2/transcript/{job_id}',
                      headers={'authorization': ASSEMBLYAI_KEY})
        log(f'  status: {r["status"]}')
        if r['status'] == 'completed':
            log(f'  {len(r.get("utterances", []))} utterances')
            return r
        if r['status'] == 'error':
            raise RuntimeError(f'AssemblyAI error: {r.get("error")}')
        time.sleep(10)

# ── Segment processing ────────────────────────────────────────────────────────

def merge_short(utterances, min_ms=MIN_SEG_MS):
    result = []
    for u in utterances:
        if (u['end'] - u['start']) < min_ms and result:
            result[-1]['end']   = u['end']
            result[-1]['text'] += ' ' + u['text']
        else:
            result.append(dict(u))
    return result

# ── GPT semantic query generation ─────────────────────────────────────────────

QUERY_SYSTEM = """You are a video editor selecting B-roll clips for a podcast.
For each transcript segment, return a specific 3-5 word Pexels video search query
that best visually represents what is being discussed. Be concrete and literal.

Examples:
  "autonomous car, no map"         -> "car driving highway fog"
  "GPS, navigation, routing"       -> "GPS map navigation route"
  "payment protocol, micropayment" -> "digital micropayment transaction"
  "air traffic control"            -> "air traffic control radar"
  "machine learning, training"     -> "machine learning training loop"
  "financial risk, lending"        -> "bank lending credit risk"
  "blockchain, network nodes"      -> "blockchain network visualization"
  "stampede, crowd rush"           -> "crowd stampede rushing people"
  "courtroom, witnesses"           -> "courtroom judge testimony"

Return ONLY a JSON array of query strings, one per segment, in order."""

def generate_queries_batch(batch, offset):
    items = [{'i': offset + i, 'speaker': s['speaker'], 'text': s['text'][:200]}
             for i, s in enumerate(batch)]
    import anthropic
    r = anthropic.Anthropic(api_key=CLAUDE_KEY, timeout=60).messages.create(
        model='claude-haiku-5-5',
        thinking={'type': 'disabled'},  # thinking tokens would eat max_tokens
        max_tokens=800,
        system=QUERY_SYSTEM,
        messages=[{'role': 'user', 'content':
                   f'Generate a Pexels query for each of these {len(items)} segments:\n' +
                   json.dumps(items, indent=2)}],
    )
    content = ''.join(b.text for b in r.content if b.type == 'text').strip()
    start, end = content.find('['), content.rfind(']') + 1
    queries = json.loads(content[start:end])
    while len(queries) < len(batch):
        queries.append('technology abstract background')
    return queries[:len(batch)]

def generate_queries(segments, batch_size=40):
    queries = []
    for i in range(0, len(segments), batch_size):
        batch = segments[i:i + batch_size]
        log(f'  Claude batch {i // batch_size + 1}: segments {i}–{i + len(batch) - 1}')
        queries.extend(generate_queries_batch(batch, i))
    return queries

# ── Pexels B-roll ─────────────────────────────────────────────────────────────

def query_cache_name(query):
    slug = hashlib.md5(query.encode()).hexdigest()[:10]
    safe = query.lower().replace(' ', '_')[:40]
    return f'{safe}_{slug}.mp4'

def pexels_fetch(query):
    url = (f'https://api.pexels.com/videos/search'
           f'?query={urllib.parse.quote(query)}&per_page=5&orientation=landscape&size=medium')
    r = http_json(url, headers={'Authorization': PEXELS_KEY, 'User-Agent': 'pod2vid/1.0'}, timeout=30)
    for v in r.get('videos', []):
        files = sorted(v.get('video_files', []), key=lambda f: f.get('width', 0), reverse=True)
        hd = next((f for f in files if f.get('width', 0) >= 1280), files[0] if files else None)
        if hd:
            return hd['link'], v['id']
    return None, None

def higgsfield_name(query):
    return 'hf_' + query_cache_name(query)

def download_clips(queries):
    BROLL_DIR.mkdir(parents=True, exist_ok=True)
    clip_map = {}
    unique   = list(dict.fromkeys(queries))
    use_hf   = BROLL_PROVIDER == 'higgsfield'
    hf_spent = 0
    log(f'Fetching clips for {len(unique)} unique queries ({BROLL_PROVIDER})...')
    if use_hf:
        new = [q for q in unique if not (BROLL_DIR / higgsfield_name(q)).exists()]
        log(f'  Higgsfield: {len(new)} uncached prompts, cap {HF_MAX_CLIPS} generations '
            f'x {HF_DURATION}s (paid); the rest fall back to Pexels when configured')
        if HF_DRY_RUN:
            sys.exit('HIGGSFIELD_DRY_RUN=1: stopping before any paid generation.')
    for query in unique:
        if use_hf:
            hf_path = BROLL_DIR / higgsfield_name(query)
            if hf_path.exists():
                log(f'  cached (higgsfield): "{query}"')
                clip_map[query] = str(hf_path)
                continue
            if hf_spent < HF_MAX_CLIPS:
                try:
                    from providers import higgsfield
                    log(f'  generating ({hf_spent + 1}/{HF_MAX_CLIPS}): "{query}"')
                    higgsfield.generate_video(f'{query}, {HF_STYLE}', str(hf_path), duration=HF_DURATION)
                    hf_spent += 1
                    clip_map[query] = str(hf_path)
                    continue
                except Exception as e:
                    hf_spent += 1
                    log(f'  higgsfield error "{query}": {e}')
            if not PEXELS_KEY:
                continue   # no Pexels fallback; make_clip reuses another clip
        path = BROLL_DIR / query_cache_name(query)
        if path.exists():
            log(f'  cached: "{query}"')
            clip_map[query] = str(path)
            continue
        try:
            url, vid_id = pexels_fetch(query)
            if url:
                log(f'  #{vid_id}: "{query}"')
                download_file(url, str(path))
                clip_map[query] = str(path)
            else:
                log(f'  no result: "{query}"')
        except Exception as e:
            log(f'  error "{query}": {e}')
    return clip_map

# ── NASA / ESA Hubble + Webb image backdrops (no API keys, no downloads) ──────

SPACE_RE = re.compile(r"\b(outer space|space|galaxy|galaxies|nebula|nebulae|cosmos|cosmic|universe|astronomy|astronomical|astronaut|planet|planets|black holes?|wormholes?|milky way|supernova|telescope|hubble|webb|solar system|interstellar|starfield|starry|constellations?|big bang|deep space)\b", re.I)

def is_space_query(q):
    return bool(SPACE_RE.search(q or ''))

def nasa_images(required=True):
    import random
    from PIL import Image as _Im
    d = Path(NASA_PLATES_DIR)
    files = sorted(p for p in d.glob('*') if p.suffix.lower() in ('.jpg', '.jpeg', '.png')) if d.is_dir() else []
    ok = []
    for p in files:
        try:
            with _Im.open(p) as im:
                w, h = im.size
            if min(w, h) >= 700:
                ok.append(p)
        except Exception:
            continue
    if not ok:
        if not required:
            return []
        sys.exit(f'Error: no usable NASA images in {d} (set NASA_PLATES_DIR)')
    random.Random(BACKDROP_SEED).shuffle(ok)
    return ok

def nasa_clip(image, out_path, dur=10, fps=25):
    """slow push-in over one Hubble/Webb image, slightly darkened so captions stay readable"""
    bw, bh = int(W * 1.25) // 2 * 2, int(H * 1.25) // 2 * 2
    vf = (f'scale={bw}:{bh}:force_original_aspect_ratio=increase,crop={bw}:{bh},'
          f"zoompan=z='min(1+0.0009*on,1.22)':x='(iw-iw/zoom)/2':y='(ih-ih/zoom)/2':d={dur*fps}:s={W}x{H}:fps={fps},"
          f'eq=brightness=-0.07:saturation=1.1,format=yuv420p')
    cmd = [FFMPEG, '-y', '-loglevel', 'error', '-loop', '1', '-i', str(image), '-t', str(dur), '-vf', vf,
           '-r', str(fps), '-c:v', 'libx264', '-preset', 'fast', '-crf', '22', '-pix_fmt', 'yuv420p', str(out_path)]
    r = subprocess.run(cmd, capture_output=True)
    if r.returncode != 0:
        raise RuntimeError(f'ffmpeg nasa clip failed:\n{r.stderr.decode()[-300:]}')

def nasa_clips(n_segments):
    """one image per segment (cycling through the pack in a seeded order); returns (queries, clip_map)"""
    BROLL_DIR.mkdir(parents=True, exist_ok=True)
    imgs = nasa_images()
    queries, clip_map = [], {}
    for i in range(n_segments):
        img = imgs[i % len(imgs)]
        q = f'nasa:{img.name}'
        queries.append(q)
        if q not in clip_map:
            out = BROLL_DIR / ('nasa_' + hashlib.md5(f'{q}{W}x{H}'.encode()).hexdigest()[:10] + '.mp4')
            if not out.exists():
                log(f'  backdrop: {img.name}')
                nasa_clip(img, out)
            clip_map[q] = str(out)
    return queries, clip_map

def nasa_clips_for_queries(queries):
    """auto mode: every distinct space-themed query gets its own Hubble/Webb image; returns {query: clip}"""
    imgs = nasa_images(required=False)
    space = [q for q in dict.fromkeys(queries) if is_space_query(q)]
    if not imgs or not space:
        return {}
    BROLL_DIR.mkdir(parents=True, exist_ok=True)
    clip_map = {}
    for i, q in enumerate(space):
        img = imgs[i % len(imgs)]
        out = BROLL_DIR / ('nasa_' + hashlib.md5(f'{img.name}{W}x{H}'.encode()).hexdigest()[:10] + '.mp4')
        if not out.exists():
            nasa_clip(img, out)
        log(f'  space line "{q}" -> {img.name}')
        clip_map[q] = str(out)
    return clip_map

# ── PIL rendering ─────────────────────────────────────────────────────────────

def load_font(size):
    candidates = [
        '/System/Library/Fonts/HelveticaNeue.ttc',
        '/System/Library/Fonts/Helvetica.ttc',
        '/System/Library/Fonts/Supplemental/Arial Bold.ttf',
        '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf',
        '/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf',
    ]
    for p in candidates:
        try:
            return ImageFont.truetype(p, size)
        except Exception:
            pass
    return ImageFont.load_default(size)

def render_subtitle(text, out_path):
    img  = Image.new('RGBA', (W, H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    font = load_font(36)
    max_px = W - 160
    words, lines, line = text.split(), [], []
    for word in words:
        test = ' '.join(line + [word])
        if draw.textbbox((0, 0), test, font=font)[2] > max_px and line:
            lines.append(' '.join(line))
            line = [word]
        else:
            line.append(word)
    if line:
        lines.append(' '.join(line))
    line_h, pad = 46, 14
    total_h = len(lines) * line_h + pad * 2
    y0 = H - total_h - 30
    draw.rectangle([(0, y0), (W, y0 + total_h)], fill=(0, 0, 0, 150))
    for i, ln in enumerate(lines):
        bbox = draw.textbbox((0, 0), ln, font=font)
        x = (W - (bbox[2] - bbox[0])) // 2
        y = y0 + pad + i * line_h
        draw.text((x + 1, y + 1), ln, font=font, fill=(0, 0, 0, 200))
        draw.text((x, y), ln, font=font, fill=(255, 255, 255, 255))
    img.save(out_path)

# ── Per-segment rendering ─────────────────────────────────────────────────────

def make_clip(seg, idx, total, broll_path, subtitle_png, broll_offset=0.0):
    start_s  = seg['start'] / 1000.0
    end_s    = seg['end']   / 1000.0
    duration = end_s - start_s
    out_path = str(Path(SCRATCH) / f'seg_{idx:04d}.mp4')
    fc = (
        f"[1:v]scale={W}:{H}:force_original_aspect_ratio=increase,"
        f"crop={W}:{H},setpts=PTS-STARTPTS[bg];"
        f"[2:v]scale={W}:{H}[sub];"
        f"[bg][sub]overlay=0:0[out]"
    )
    cmd = [
        FFMPEG, '-y', '-loglevel', 'error',
        '-ss', str(start_s), '-to', str(end_s), '-i', AUDIO_IN,
        '-stream_loop', '-1', *(['-ss', f'{broll_offset:.2f}'] if broll_offset > 0 else []), '-i', broll_path,
        '-loop', '1', '-framerate', '25', '-i', subtitle_png,
        '-filter_complex', fc,
        '-map', '[out]', '-map', '0:a',
        '-t', str(duration),
        '-r', '25',
        '-c:v', 'libx264', '-preset', 'fast', '-crf', '22',
        '-c:a', 'aac', '-b:a', '192k',
        '-pix_fmt', 'yuv420p',
        '-shortest', out_path,
    ]
    result = subprocess.run(cmd, capture_output=True)
    if result.returncode != 0:
        raise RuntimeError(f'ffmpeg seg {idx} failed:\n{result.stderr.decode()[-300:]}')
    log(f'  [{idx+1}/{total}] {seg["speaker"]} ({start_s:.0f}s–{end_s:.0f}s) ✓')
    return out_path

def concat_clips(clip_paths, output_path):
    list_file = Path(SCRATCH) / 'concat.txt'
    with open(list_file, 'w') as f:
        for p in clip_paths:
            f.write(f"file '{p}'\n")
    result = subprocess.run([
        FFMPEG, '-y', '-loglevel', 'error',
        '-f', 'concat', '-safe', '0', '-i', str(list_file),
        '-c', 'copy', output_path,
    ], capture_output=True)
    if result.returncode != 0:
        raise RuntimeError(f'concat failed:\n{result.stderr.decode()[-300:]}')

# ── SRT ───────────────────────────────────────────────────────────────────────

def write_srt(segments, srt_path):
    def fmt(ms):
        h, ms  = divmod(ms, 3_600_000)
        m, ms  = divmod(ms, 60_000)
        s, ms  = divmod(ms, 1_000)
        return f'{h:02d}:{m:02d}:{s:02d},{ms:03d}'
    with open(srt_path, 'w') as f:
        for i, seg in enumerate(segments, 1):
            name = SPEAKER_NAME.get(seg['speaker'], seg['speaker'])
            f.write(f'{i}\n{fmt(seg["start"])} --> {fmt(seg["end"])}\n'
                    f'[{name}] {seg["text"]}\n\n')
    log(f'SRT -> {srt_path}')

# ── Main ──────────────────────────────────────────────────────────────────────

def run():
    if BROLL_PROVIDER not in ('pexels', 'higgsfield', 'nasa', 'auto', 'clips'):
        sys.exit(f'Error: unknown BROLL_PROVIDER {BROLL_PROVIDER!r} (pexels | higgsfield | nasa | auto | clips)')
    nasa = BROLL_PROVIDER == 'nasa'
    own_clips = BROLL_PROVIDER == 'clips'
    required = [(ASSEMBLYAI_KEY, 'ASSEMBLYAI_API_KEY'),
                (OPENAI_KEY, 'OPENAI_API_KEY')]
    if own_clips:
        required.append((CLAUDE_KEY, 'CLAUDE_API_KEY'))   # clip matching; falls back to upload order if the call fails
    elif not nasa:
        required.append((CLAUDE_KEY, 'CLAUDE_API_KEY'))
        required.append((os.environ.get('HIGGSFIELD_API_KEY', ''), 'HIGGSFIELD_API_KEY')
                        if BROLL_PROVIDER == 'higgsfield' else (PEXELS_KEY, 'PEXELS_API_KEY'))
    for key, name in required:
        if not key:
            sys.exit(f'Error: {name} not set. Copy .env.example to .env and fill in your keys.')
    if not AUDIO_IN or not Path(AUDIO_IN).exists():
        sys.exit(f'Error: audio file not found: {AUDIO_IN}')

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    log(f'Audio:   {AUDIO_IN}')
    log(f'Output:  {OUTPUT}')

    # 1. Diarize
    if DIAR_CACHE.exists():
        log(f'Loading cached diarization -> {DIAR_CACHE.name}')
        utterances = json.loads(DIAR_CACHE.read_text())['utterances']
    else:
        upload_url = aai_upload(AUDIO_IN)
        job_id     = aai_transcribe(upload_url)
        result     = aai_poll(job_id)
        utterances = result.get('utterances', [])
        DIAR_CACHE.write_text(json.dumps({'utterances': utterances}, indent=2))
        log(f'Diarization cached -> {DIAR_CACHE.name}')

    segments = merge_short(utterances)
    log(f'{len(utterances)} utterances -> {len(segments)} segments')

    cuts = None
    if own_clips:
        # 2+3. The user's own clips: choose one per line from the labels (text only), plan where each line is cut
        try:
            clips = cb.validate_clips(json.loads(Path(CLIPS_MANIFEST).read_text()), cb.uploads_dir())
        except (OSError, ValueError) as error:
            sys.exit(f'Error: clips are not usable: {error}')
        assignment, info = cb.match_with_model([c['label'] for c in clips], [seg['text'] for seg in segments])
        log(f'Clips: {len(clips)} clips for {len(segments)} lines ({info["source"]}: {info["note"]})')
        cuts = cb.plan_cuts(assignment, [(seg['end'] - seg['start']) / 1000.0 for seg in segments], clips, BACKDROP_SEED)
        queries, clip_map, fallback = [''] * len(segments), {}, clips[0]['path']
    elif nasa:
        # 2+3. Hubble/Webb backdrops: one image per segment, no queries or downloads
        queries, clip_map = nasa_clips(len(segments))
        fallback = next(iter(clip_map.values()))
    else:
        # 2. Generate Pexels queries
        if QUERY_CACHE.exists():
            log(f'Loading cached queries -> {QUERY_CACHE.name}')
            queries = json.loads(QUERY_CACHE.read_text())
        else:
            log(f'Generating {len(segments)} Pexels queries via GPT...')
            queries = generate_queries(segments)
            QUERY_CACHE.write_text(json.dumps(queries, indent=2))
            log(f'Queries cached -> {QUERY_CACHE.name}')

        # 3. Download Pexels clips (auto: space-themed lines use the NASA images instead)
        space_map = nasa_clips_for_queries(queries) if BROLL_PROVIDER == 'auto' else {}
        clip_map = download_clips([q for q in queries if q not in space_map])
        clip_map.update(space_map)
        fallback = next(iter(clip_map.values())) if clip_map else None
        if not fallback:
            sys.exit('Error: no B-roll clips downloaded — check PEXELS_API_KEY / HIGGSFIELD_API_KEY')

    # 4. Pre-render subtitles
    log(f'Rendering {len(segments)} subtitle overlays...')
    subtitle_pngs = []
    for i, seg in enumerate(segments):
        png = str(Path(SCRATCH) / f'sub_{i:04d}.png')
        render_subtitle(seg['text'], png)
        subtitle_pngs.append(png)

    # 5. Render segments
    log(f'Rendering {len(segments)} clips...')
    clip_paths = []
    for i, (seg, query) in enumerate(zip(segments, queries)):
        if cuts:
            broll, offset = cuts[i]['path'], cuts[i]['offset']
        else:
            broll, offset = clip_map.get(query) or fallback, 0.0
        clip_paths.append(make_clip(seg, i, len(segments), broll, subtitle_pngs[i], offset))

    # 6. Concat
    log('Concatenating...')
    concat_clips(clip_paths, OUTPUT)
    log(f'Video -> {OUTPUT}  ({Path(OUTPUT).stat().st_size / 1_000_000:.1f} MB)')

    # 7. SRT
    write_srt(segments, str(Path(OUTPUT).with_suffix('.srt')))
    log('Done.')

if __name__ == '__main__':
    run()
