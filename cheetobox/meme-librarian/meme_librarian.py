#!/usr/bin/env python3
"""Watch a folder of images and keep an adjacent memes.json of OCR + VLM text.

Two analyses per image, always both:
  * `ocr`  — Tesseract, cheap, offline, always available.
  * `qwen` — a vision model on the LAN (LM Studio), which reads dense/structured
             text far better and also describes the picture.

The VLM half is optional infrastructure: LM Studio may be off, mid-restart, or
the model may refuse to load. Nothing here ever starts LM Studio — it only
notices whether it is reachable, and backs off for a while after two failures
in a row. Images keep their Tesseract text meanwhile, and the next pass picks
up whatever is still missing `qwen`.

Other rules, learned the hard way:
  * Re-read a file only when its sha256 changes (Syncthing rewrites files and
    touches mtimes without changing a byte), or when a version constant below
    is bumped.
  * Work is done in slices with a rescan between them, so a file dropped in
    mid-backfill is picked up promptly; never-seen files go first.
  * The index is written after every single analysis, so it can be watched live.
    Writes are atomic (temp file in the same directory + rename) because
    Syncthing would otherwise propagate a half-written JSON.
  * Entries for files that vanish stay, flagged present:false — a sync drop-out
    looks exactly like a delete.
"""
import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

ROOT = os.environ.get('MEMES_ROOT', '/memes')
INDEX = os.path.join(ROOT, 'memes.json')
POLL = int(os.environ.get('POLL_SECONDS', '10'))
BATCH = int(os.environ.get('BATCH_SIZE', '25'))
IMAGE_EXT = {'.jpg', '.jpeg', '.png', '.gif', '.webp', '.bmp', '.tif', '.tiff'}
SKIP_SUFFIX = '.sync-conflict'

PSM_MODES = ('3', '6', '11')
OCR_VERSION = 2          # bump to re-run every Tesseract reading
QWEN_VERSION = 1         # bump to re-run every still-image analysis
GIF_VERSION = 5          # bump to re-run every animated-gif analysis
# Per-frame turns get a length cap so a long gif does not produce 16 essays:
# the picture description is two sentences, the transcription is unlimited.
GIF_FRAME_NOTE = ('Keep the description of the picture itself to at most two '
                  'sentences. The transcription of any text is not counted '
                  'against that limit and may be as complete as needed.')
GIF_SHORT_LIMIT = 10.0   # seconds: under this, sample every second
GIF_SHORT_EVERY = 1.0
GIF_LONG_EVERY = 3.0
GIF_MAX_FRAMES = 16      # cost ceiling: each turn re-sends the history, so 16
                         # frames fit inside the model's 20k context with room
                         # for the descriptions; more would truncate
GIF_FINAL_PROMPT = (
    'Consider the full sequence of images as a contiguous animated gif. What '
    'changed between frames? What is the animation depicting? Is the intent '
    'intelligible based on what you have seen? Do not guess, describe '
    'objectively what you can observe.')

LM_URL = os.environ.get('LM_URL', 'http://192.168.69.132:1234')
LM_MODEL = os.environ.get('LM_MODEL', 'qwen3-vl-8b@q8_0')
LM_RETRY = int(os.environ.get('LM_RETRY_SECONDS', '120'))      # poll while down
LM_COOLDOWN = int(os.environ.get('LM_COOLDOWN_SECONDS', '600'))  # after 2 errors
LM_MAX_ERRORS = 2
QWEN_PROMPT = (
    'Accurately transcribe all text in the image, and note the layout and styling '
    'of the text. In a separate paragraph, describe the image and any objects or '
    'figures depicted in it. Do not explain the humor or the context/history, just '
    'describe objectively what is present and observable in the image.')

# VLM availability state, module-level so the loop can consult it cheaply.
lm_state = {'up': None, 'errors': 0, 'cooldown_until': 0.0, 'last_error': ''}


def log(msg):
    print(time.strftime('%Y-%m-%dT%H:%M:%S'), msg, flush=True)


# ---------------------------------------------------------------- file hashing

def digest(path, chunk=1 << 20):
    h = hashlib.sha256()
    try:
        with open(path, 'rb') as fh:
            for block in iter(lambda: fh.read(chunk), b''):
                h.update(block)
    except OSError:
        return None
    return h.hexdigest()


# ------------------------------------------------------------------- tesseract

def prepare(path):
    """Return a PNG path tesseract reads better than the original.

    Memes are small and often transparent; both hurt recognition, so sub-1000px
    images are upscaled and alpha is flattened onto white. Returns the original
    path when nothing needed changing.
    """
    from PIL import Image
    try:
        im = Image.open(path)
        im.seek(0)
        im.load()
    except Exception:
        return path
    changed = im.mode in ('RGBA', 'LA', 'P', 'PA')
    if changed:
        im = im.convert('RGBA')
        bg = Image.new('RGB', im.size, 'white')
        bg.paste(im, mask=im.split()[-1])
        im = bg
    if im.width < 1000:
        factor = 2 if im.width < 600 else 1.5
        im = im.resize((int(im.width * factor), int(im.height * factor)), Image.LANCZOS)
        changed = True
    if not changed:
        return path
    scaled = os.path.join(tempfile.gettempdir(), f'ocr-{os.getpid()}.png')
    im.save(scaled)
    return scaled


def clean(text):
    text = text.replace('\x0c', '\n')
    lines = [re.sub(r'[ \t]+', ' ', ln).strip() for ln in text.splitlines()]
    return '\n'.join(ln for ln in lines if ln)


def ocr(path):
    """Best of a few page-segmentation modes (longest non-empty text)."""
    prepared = prepare(path)
    best = ''
    for psm in PSM_MODES:
        try:
            out = subprocess.run(['tesseract', prepared, 'stdout', '--psm', psm],
                                 capture_output=True, timeout=120, check=False)
        except subprocess.TimeoutExpired:
            continue
        text = clean(out.stdout.decode('utf-8', 'replace'))
        if len(text) > len(best):
            best = text
        if len(best) > 40:
            break
    if prepared != path:
        try:
            os.unlink(prepared)
        except OSError:
            pass
    return best


# ------------------------------------------------------------------------ VLM

def lm_up():
    """Is LM Studio answering? Never starts it."""
    try:
        with urllib.request.urlopen(LM_URL + '/v1/models', timeout=4) as r:
            return r.status == 200
    except Exception as exc:
        lm_state['last_error'] = f'{type(exc).__name__}: {exc}'[:200]
        return False


def frame_png(path, index=0):
    """Render one frame of a (possibly animated) image to PNG bytes."""
    from PIL import Image
    im = Image.open(path)
    im.seek(index)
    im = im.convert('RGB')
    buf = os.path.join(tempfile.gettempdir(), f'vlm-{os.getpid()}-{index}.png')
    im.save(buf)
    with open(buf, 'rb') as fh:
        data = base64.b64encode(fh.read()).decode()
    os.unlink(buf)
    return data


def qwen_image(path):
    """Return (mime, base64) for a still image.

    Only PNG and JPEG go up as they are. Anything else is re-encoded to PNG
    first, because LM Studio answers 400 Bad Request for a data URI whose
    declared type it will not decode — that failed every .webp and, twice in a
    row, would have tripped the backoff.
    """
    ext = os.path.splitext(path)[1].lower()
    if ext in ('.png', '.jpg', '.jpeg'):
        with open(path, 'rb') as fh:
            return ('image/png' if ext == '.png' else 'image/jpeg',
                    base64.b64encode(fh.read()).decode())
    return 'image/png', frame_png(path, 0)


def gif_plan(path):
    """Describe an animation: total frames and which ones to look at.

    First and last frame are always included (deltaryz: the punchline often only
    exists for half a second at the end), plus one frame per second up to 10s and
    one every 3s beyond. Capped at GIF_MAX_FRAMES by thinning the middle evenly,
    never by dropping the ends. Frames are addressed by real index, so "frame 7
    of 40" stays truthful when only a few are shown.
    """
    from PIL import Image
    try:
        im = Image.open(path)
        total = getattr(im, 'n_frames', 1)
        if total <= 1:
            return None
        total_ms = 0
        for i in range(total):
            im.seek(i)
            total_ms += im.info.get('duration', 0) or 0
        seconds = total_ms / 1000.0 if total_ms else total * 0.1
    except Exception:
        return None
    every = GIF_SHORT_EVERY if seconds < GIF_SHORT_LIMIT else GIF_LONG_EVERY
    wanted, t = {0, total - 1}, 0.0
    while t < seconds:
        wanted.add(min(int(round(t / max(seconds, 0.001) * (total - 1))), total - 1))
        t += every
    wanted = sorted(wanted)
    if len(wanted) > GIF_MAX_FRAMES:
        keep = [wanted[0]]
        inner = wanted[1:-1]
        budget = GIF_MAX_FRAMES - 2
        if budget > 0 and inner:
            step = len(inner) / budget
            keep += [inner[min(int(i * step), len(inner) - 1)] for i in range(budget)]
        keep.append(wanted[-1])
        wanted = sorted(set(keep))
    return {'total': total, 'seconds': round(seconds, 1), 'indices': wanted}


def chat(messages, max_tokens=900):
    """One completion against LM Studio; returns (text, usage)."""
    payload = {'model': LM_MODEL, 'max_tokens': max_tokens, 'temperature': 0,
               'messages': messages}
    req = urllib.request.Request(LM_URL + '/v1/chat/completions',
                                 data=json.dumps(payload).encode(),
                                 headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=300) as r:
        data = json.load(r)
    content = (data['choices'][0]['message'].get('content') or '').strip()
    if not content:
        raise ValueError('empty completion')
    return content, data.get('usage', {})


def qwen_still(path):
    mime, b64 = qwen_image(path)
    text, usage = chat([{'role': 'user', 'content': [
        {'type': 'text', 'text': QWEN_PROMPT},
        {'type': 'image_url', 'image_url': {'url': f'data:{mime};base64,{b64}'}},
    ]}])
    return {'mode': 'single', 'text': text, 'tokens': usage.get('total_tokens')}


def qwen_gif(path):
    """Walk a gif frame by frame in ONE conversation, then ask what changed.

    Every frame is a separate user turn carrying the full description prompt
    plus "This is frame X of Y", so the model sees each one independently but
    keeps the thread. The closing turn is text-only and asks for the animation
    as a whole.
    """
    plan = gif_plan(path)
    if not plan:
        return qwen_still(path)
    messages, frames, numbers, tokens = [], [], [], 0
    for n, idx in enumerate(plan['indices'], 1):
        b64 = frame_png(path, idx)
        messages.append({'role': 'user', 'content': [
            {'type': 'text', 'text': f'This is frame {idx + 1} of {plan["total"]} '
                                     f'in an animated gif.\n\n{QWEN_PROMPT}\n\n'
                                     f'{GIF_FRAME_NOTE}'},
            {'type': 'image_url', 'image_url': {'url': f'data:image/png;base64,{b64}'}},
        ]})
        text, usage = chat(messages)
        tokens += usage.get('total_tokens') or 0
        messages.append({'role': 'assistant', 'content': text})
        frames.append(text)
        numbers.append(idx + 1)
    messages.append({'role': 'user', 'content': GIF_FINAL_PROMPT + ' Length is '
                                                    'not limited here.'})
    summary, usage = chat(messages)
    tokens += usage.get('total_tokens') or 0
    # Fields are kept strictly separate (deltaryz's spec): `summary` is the
    # animation-level description on its own, `frames` is a plain array of one
    # string per sampled frame, and `frame_numbers` says which frames those were.
    # Nothing is concatenated into `text` for gifs.
    return {'mode': 'gif', 'summary': summary,
            'frames': frames, 'frame_numbers': numbers,
            'total_frames': plan['total'], 'tokens': tokens,
            'gif_version': GIF_VERSION,
            'seconds': plan['seconds'], 'sampled': len(plan['indices'])}


def is_animated(path):
    if os.path.splitext(path)[1].lower() not in ('.gif', '.webp'):
        return False
    try:
        from PIL import Image
        return getattr(Image.open(path), 'n_frames', 1) > 1
    except Exception:
        return False


def vlm_current(q, sha, path):
    """Is this entry's VLM block up to date for this file?

    Stills and animations are versioned separately so bumping the gif handling
    does not re-run 700 single images.
    """
    if not q or q.get('sha256') != sha:
        return False
    if is_animated(path):
        return q.get('mode') == 'gif' and q.get('gif_version') == GIF_VERSION
    return q.get('mode', 'single') == 'single' and q.get('version') == QWEN_VERSION


def qwen_try(path, rel, entry):
    """Attempt one VLM pass. Returns True when the entry gained a result."""
    now = time.time()
    if now < lm_state['cooldown_until']:
        return False
    if lm_state['up'] is None or not lm_state['up']:
        lm_state['up'] = lm_up()
        if not lm_state['up']:
            log(f'VLM unavailable ({lm_state["last_error"] or "no response"}), '
                f'retrying in {LM_RETRY}s')
            lm_state['cooldown_until'] = now + LM_RETRY
            return False
        log('VLM reachable again')
    try:
        result = qwen_gif(path) if is_animated(path) else qwen_still(path)
    except Exception as exc:
        lm_state['errors'] += 1
        lm_state['last_error'] = f'{type(exc).__name__}: {exc}'[:200]
        log(f'VLM error ({lm_state["errors"]}/{LM_MAX_ERRORS}) on {rel}: '
            f'{lm_state["last_error"]}')
        if lm_state['errors'] >= LM_MAX_ERRORS:
            lm_state['up'] = False
            lm_state['cooldown_until'] = time.time() + LM_COOLDOWN
            log(f'backing off for {LM_COOLDOWN}s')
        return False
    lm_state['errors'] = 0
    entry['qwen'] = {
        'version': QWEN_VERSION,
        'model': LM_MODEL,
        'sha256': entry.get('sha256'),
        'at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
        **result,
    }
    return True


# ---------------------------------------------------------------------- index

def scan():
    found = {}
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = [d for d in dirnames if d not in ('.stfolder', '.stversions')]
        for name in filenames:
            if name.startswith('.') or name == 'memes.json':
                continue
            if os.path.splitext(name)[1].lower() not in IMAGE_EXT:
                continue
            if SKIP_SUFFIX in name:
                continue
            full = os.path.join(dirpath, name)
            try:
                st = os.stat(full)
            except FileNotFoundError:
                continue
            found[os.path.relpath(full, ROOT)] = (full, int(st.st_size), int(st.st_mtime))
    return found


def load_index():
    try:
        with open(INDEX, encoding='utf-8') as fh:
            data = json.load(fh)
        if not isinstance(data.get('files'), dict):
            raise ValueError('bad shape')
        return data
    except (FileNotFoundError, ValueError, json.JSONDecodeError):
        return {'version': 2, 'files': {}}


def save_index(data):
    data['version'] = 2
    data['generated_at'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
    data['count'] = len(data['files'])
    data['indexed'] = sum(1 for v in data['files'].values() if v.get('ocr'))
    data['vlm'] = {'model': LM_MODEL, 'analysed': sum(1 for v in data['files'].values() if v.get('qwen')),
                   'reachable': bool(lm_state['up']),
                   'last_error': lm_state['last_error'] or None}
    fd, tmp = tempfile.mkstemp(dir=ROOT, prefix='.memes-', suffix='.tmp')
    with os.fdopen(fd, 'w', encoding='utf-8') as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1, sort_keys=True)
    os.chmod(tmp, 0o644)
    os.replace(tmp, INDEX)


# ----------------------------------------------------------------------- main

def main():
    log(f'watching {ROOT} -> {INDEX} (poll {POLL}s, batch {BATCH}, vlm {LM_MODEL})')
    index = load_index()
    files = index['files']

    while True:
        found = scan()
        todo = []
        flags_changed = False
        for rel, (full, size, mtime) in found.items():
            entry = files.get(rel)
            sha = digest(full)
            fresh = not entry or not sha or entry.get('sha256') != sha
            if fresh:
                todo.append((rel, full, size, mtime, sha, True))
                continue
            if entry.get('present') is False:
                entry['present'] = True
                flags_changed = True
            need_ocr = entry.get('ocr_version') != OCR_VERSION
            need_vlm = not vlm_current(entry.get('qwen'), sha, full)
            if need_ocr or need_vlm:
                todo.append((rel, full, size, mtime, sha, need_ocr))
        for rel, entry in files.items():
            if rel not in found and entry.get('present', True):
                entry['present'] = False
                flags_changed = True

        # never-seen images before re-reads, then a bounded slice
        todo.sort(key=lambda item: item[0] in files)
        if len(todo) > BATCH:
            log(f'{len(todo)} to process, taking {BATCH} this pass')
            todo = todo[:BATCH]
        elif todo:
            log(f'{len(todo)} to process')

        progress = False
        for count, (rel, full, size, mtime, sha, need_ocr) in enumerate(todo, 1):
            entry = files.get(rel) or {}
            entry.update({'size': size, 'mtime': mtime, 'sha256': sha, 'present': True})
            if need_ocr or entry.get('ocr_version') != OCR_VERSION:
                started = time.time()
                text = ocr(full)
                entry.update({'ocr': text, 'chars': len(text), 'ocr_version': OCR_VERSION,
                              'read_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())})
                log(f'[{count}/{len(todo)}] ocr  {rel}: {len(text)} chars '
                    f'in {time.time() - started:.1f}s')
            files[rel] = entry
            save_index(index)
            progress = True

            if not vlm_current(entry.get('qwen'), sha, full):
                started = time.time()
                if qwen_try(full, rel, entry):
                    result = entry['qwen']
                    size = len(result.get('text') or result.get('summary') or '')
                    log(f'[{count}/{len(todo)}] vlm  {rel}: {size} chars '
                        f'in {time.time() - started:.1f}s')
                    files[rel] = entry
                    save_index(index)

        if not progress and flags_changed:
            save_index(index)
        time.sleep(POLL)


if __name__ == '__main__':
    sys.exit(main())
