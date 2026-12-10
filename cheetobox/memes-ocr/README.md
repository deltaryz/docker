# memes-ocr

Tesseract index for the Syncthing-shared memes folder on cheetobox.

    ~/doritostash/memes/          <- the synced folder (bind-mounted at /memes)
    ~/doritostash/memes/memes.json <- the index this keeps

A file is re-read only when its **sha256** changes (or `OCR_VERSION` is bumped),
so an mtime touch or a re-sync that rewrites identical bytes costs nothing.
Entries carry size, mtime, hash, character count and `present`; a file that
vanishes is flagged rather than deleted, because a Syncthing drop-out looks
exactly like a delete.

- `BATCH_SIZE` (default 50): work is done in slices with a rescan between, so a
  newly added meme is indexed within seconds even during a full backfill.
  Unseen files are always processed before re-reads.
- `POLL_SECONDS` (default 10).
- Images only: jpg/jpeg/png/gif/webp/bmp/tif/tiff — the first frame of an
  animation. PSD/AI/design files and videos are skipped, as are `.sync-conflict`
  copies and dotfiles.
- Writes are atomic (temp file in the same directory + rename): memory-mapped
  by the watcher and propagated by Syncthing otherwise.
- No network, no model downloads, no API keys.

Deploy: `cd ~/docker/cheetobox && docker compose up -d --build memes-ocr`.
