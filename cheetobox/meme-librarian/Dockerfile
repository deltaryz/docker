# OCR watcher for the synced memes folder. Tesseract, no ML/vision API: the
# point is a cheap, offline, deterministic text dump of every image.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8

RUN apt-get update \
 && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-eng libtiff6 \
 && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir pillow

COPY meme_librarian.py /usr/local/bin/meme_librarian.py
RUN chmod 755 /usr/local/bin/meme_librarian.py

# /memes is the synced folder (bind-mounted); memes.json is written beside the images.
VOLUME ["/memes"]
ENTRYPOINT ["python3", "/usr/local/bin/meme_librarian.py"]
