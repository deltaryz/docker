# meme-librarian

Index for the Syncthing-shared memes folder on cheetobox, with two analyses per image.

    ~/doritostash/memes/           <- the synced folder (bind-mounted at /memes)
    ~/doritostash/memes/memes.json <- the index this keeps (written after every analysis)

**Fields per file:** `size`, `mtime`, `sha256`, `ocr` + `chars` (Tesseract),
`qwen {version, model, sha256, text, tokens, at}` (vision model), `present`.
Top level also carries a `vlm` block: model, how many are analysed, whether it is reachable, last error.

## Tesseract half
Always runs. `PSM 3 → 6 → 11`, stopping once it gets 40+ chars; images under
1000px are upscaled and alpha flattened onto white first. Offline, no keys.

## Vision half (optional, never starts anything)
Talks to LM Studio at `LM_URL` (default `http://192.168.69.132:1234`), model
`LM_MODEL` (default `qwen3-vl-8b@q8_0`).

- If LM Studio is **not running**, the pass just records `reachable: false` and
  carries on with Tesseract. **It never launches LM Studio.**
- It re-checks every `LM_RETRY_SECONDS` (120) and resumes filling in whatever
  is missing `qwen` as soon as the model answers again.
- **Two failures in a row** (load failure, compute error, timeout, empty reply)
  park it for `LM_COOLDOWN_SECONDS` (600) rather than hammering a broken model.
- `qwen.version` and `qwen.sha256` gate re-runs: unchanged file, unchanged
  version, no re-analysis. Bump `QWEN_VERSION` to redo them all.
- Context note: the model needs a **20000 token** context on this machine —
  `~/.lmstudio/bin/lms load qwen3-vl-8b@q8_0 --context-length 20000 -y`.
  Loading it at the default blows up with a ggml Metal "compute error".

## Shared rules
- Files are re-read only when their **sha256** changes (Syncthing rewrites files
  and touches mtimes without changing bytes), or a version constant is bumped.
- Work happens in slices (`BATCH_SIZE`, 25) with a rescan between, unseen files
  first, so new arrivals are indexed within seconds.
- Writes are atomic (temp file in the same dir + rename); a file that vanishes
  is flagged `present:false` rather than deleted, as a sync drop-out looks like
  a delete.
- Images only: jpg/jpeg/png/gif/webp/bmp/tif/tiff (first frame for animations).
  PSD/AI files, videos, `.sync-conflict` copies and dotfiles are skipped.

Deploy: `cd ~/docker/cheetobox && docker compose up -d --build memes-ocr`.
