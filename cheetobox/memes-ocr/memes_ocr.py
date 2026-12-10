#!/usr/bin/env python3
"""Watch a folder of images and keep an adjacent memes.json of OCR text.

Design notes:
  * Tesseract only (no network, no API, no model downloads) so it keeps working
    offline and costs nothing per image.
  * The JSON is an index, not a cache: an entry is keyed by relative path and
    keeps the size/mtime it was read at, so an edited file is re-read and an
    unchanged one is skipped. Entries for files that vanish are kept and marked
    present:false rather than deleted -- a synced folder drops files for a few
    seconds during a big move and we do not want to lose the text.
  * Writes are atomic (tmp file in the same directory + os.replace) because this
    folder is synced by Syncthing: a half-written JSON would propagate.
  * Animated GIFs are read from the first frame; PSD/AI/design files and videos
    are ignored entirely.
"""
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time

ROOT = os.environ.get('MEMES_ROOT', '/memes')
INDEX = os.path.join(ROOT, 'memes.json')
POLL = int(os.environ.get('POLL_SECONDS', '10'))
# Cap the work done between rescans. A first run over a few hundred images
# would otherwise hold the loop for minutes and a file dropped in mid-backfill
# would sit unindexed until it finished.
BATCH = int(os.environ.get('BATCH_SIZE', '50'))
IMAGE_EXT = {'.jpg', '.jpeg', '.png', '.gif', '.webp', '.bmp', '.tif', '.tiff'}
SKIP_SUFFIX = '.sync-conflict'  # Syncthing conflict copies are noise, not memes

# Tesseract on meme text: default PSM 3 for multi-line, falling back to 6
# (assume one uniform block) and 11 (sparse text) when the image is mostly art.
PSM_MODES = ('3', '6', '11')

# Bump when the preprocessing/reading changes, so every entry is read again.
# v2: upscale small images and composite transparency onto white first.
OCR_VERSION = 2


def log(msg):
    print(time.strftime('%Y-%m-%dT%H:%M:%S'), msg, flush=True)


def prepare(path):
    """Return a path to a PNG that tesseract reads better than the original.

    Memes are small and often transparent; both hurt recognition badly, so
    anything under ~1000px wide is doubled and any alpha is flattened onto
    white. Returns the original path when nothing needed changing.
    """
    from PIL import Image
    try:
        im = Image.open(path)
        im.seek(0)                      # first frame of an animation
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


def ocr(path):
    """Return the best of a few page-segmentation modes (longest non-empty text)."""
    prepared = prepare(path)
    best = ''
    for psm in PSM_MODES:
        try:
            out = subprocess.run(
                ['tesseract', prepared, 'stdout', '--psm', psm],
                capture_output=True, timeout=120, check=False)
        except subprocess.TimeoutExpired:
            continue
        text = out.stdout.decode('utf-8', 'replace')
        text = clean(text)
        if len(text) > len(best):
            best = text
        if len(best) > 40:      # good enough, stop paying for more passes
            break
    if prepared != path:
        try:
            os.unlink(prepared)
        except OSError:
            pass
    return best


def clean(text):
    text = text.replace('\x0c', '\n')
    lines = [re.sub(r'[ \t]+', ' ', ln).strip() for ln in text.splitlines()]
    lines = [ln for ln in lines if ln]
    return '\n'.join(lines)


def digest(path, chunk=1 << 20):
    """Content hash: Syncthing can touch mtimes and a re-sync rewrites the file
    without changing a byte, so mtime is not evidence that anything changed."""
    h = hashlib.sha256()
    try:
        with open(path, 'rb') as fh:
            for block in iter(lambda: fh.read(chunk), b''):
                h.update(block)
    except OSError:
        return None
    return h.hexdigest()


def scan():
    found = {}
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = [d for d in dirnames if d not in ('.stfolder', '.stversions')]
        for name in filenames:
            if name.startswith('.') or name == 'memes.json':
                continue
            ext = os.path.splitext(name)[1].lower()
            if ext not in IMAGE_EXT:
                continue
            full = os.path.join(dirpath, name)
            if SKIP_SUFFIX in name:
                continue
            try:
                st = os.stat(full)
            except FileNotFoundError:
                continue
            rel = os.path.relpath(full, ROOT)
            found[rel] = (full, int(st.st_size), int(st.st_mtime))
    return found


def load_index():
    try:
        with open(INDEX, encoding='utf-8') as fh:
            data = json.load(fh)
        if not isinstance(data.get('files'), dict):
            raise ValueError('bad shape')
        return data
    except (FileNotFoundError, ValueError, json.JSONDecodeError):
        return {'version': 1, 'files': {}}


def save_index(data):
    data['generated_at'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
    data['count'] = len(data['files'])
    data['indexed'] = sum(1 for v in data['files'].values() if v.get('ocr'))
    fd, tmp = tempfile.mkstemp(dir=ROOT, prefix='.memes-', suffix='.tmp')
    with os.fdopen(fd, 'w', encoding='utf-8') as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1, sort_keys=True)
    os.chmod(tmp, 0o644)                # mkstemp gives 0600; the other devices read this
    os.replace(tmp, INDEX)


def main():
    log(f'watching {ROOT} -> {INDEX} (poll {POLL}s)')
    index = load_index()
    files = index['files']
    while True:
        found = scan()
        todo = []
        flags_changed = False
        for rel, (full, size, mtime) in found.items():
            entry = files.get(rel)
            sha = digest(full)
            if entry and sha and entry.get('sha256') == sha and entry.get('ocr_version') == OCR_VERSION:
                if entry.get('present') is False:
                    entry['present'] = True
                    flags_changed = True
                continue
            if (entry and sha and not entry.get('sha256') and entry.get('ocr_version') == OCR_VERSION
                    and entry.get('size') == size):
                # migrating from the size/mtime index: record the hash, keep the text
                entry['sha256'] = sha
                entry['mtime'] = mtime
                flags_changed = True
                continue
            todo.append((rel, full, size, mtime, sha))
        # keep the text of files that are temporarily absent
        for rel, entry in files.items():
            if rel not in found and entry.get('present', True):
                entry['present'] = False
                flags_changed = True

        # brand-new files before re-reads, then a bounded slice
        todo.sort(key=lambda item: item[0] in files)
        if len(todo) > BATCH:
            log(f'{len(todo)} image(s) to read, taking {BATCH} this pass')
            todo = todo[:BATCH]
        elif todo:
            log(f'{len(todo)} image(s) to read')
        for count, (rel, full, size, mtime, sha) in enumerate(todo, 1):
            started = time.time()
            text = ocr(full)
            files[rel] = {
                'size': size,
                'mtime': mtime,
                'sha256': sha,
                'ocr': text,
                'chars': len(text),
                'present': True,
                'ocr_version': OCR_VERSION,
                'read_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
            }
            log(f'[{count}/{len(todo)}] {rel}: {len(text)} chars in {time.time() - started:.1f}s')
            if count % 10 == 0:
                save_index(index)
        if todo or flags_changed:
            save_index(index)
            log(f'index saved: {len(files)} entries')
        time.sleep(POLL)


if __name__ == '__main__':
    sys.exit(main())
