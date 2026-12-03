#!/bin/bash
# Regenerate the WatchSync media library index from the file manager's media
# folder. Runs from cron every minute; writes atomically inside the directory
# that the nginx container mounts read-only.
set -euo pipefail
SRC=/opt/filemanager/files/media
OUT=/opt/watchsync/media-site/index.json
TMP="${OUT}.tmp"
python3 - "$SRC" "$TMP" <<'PY'
import json, os, sys, time

src, out = sys.argv[1], sys.argv[2]
EXTS = {'.mp4', '.m4v', '.mkv', '.webm', '.mov', '.avi', '.ts', '.m3u8',
        '.mpg', '.mpeg', '.ogv', '.ogg', '.wmv', '.flv', '.mp3'}
items = []
if os.path.isdir(src):
    for root, dirs, files in os.walk(src):
        dirs[:] = sorted(d for d in dirs if not d.startswith('.') and d != 'lost+found')
        for name in sorted(files):
            if name.startswith('.'):
                continue
            ext = os.path.splitext(name)[1].lower()
            if ext not in EXTS:
                continue
            full = os.path.join(root, name)
            try:
                st = os.stat(full)
            except OSError:
                continue
            rel = os.path.relpath(full, src).replace(os.sep, '/')
            parent = os.path.dirname(rel).replace(os.sep, '/')
            items.append({
                'path': rel,
                'name': name,
                'dir': parent,
                'size': st.st_size,
                'mtime': int(st.st_mtime),
            })
items.sort(key=lambda i: (-i['mtime'], i['path'].lower()))
with open(out, 'w', encoding='utf-8') as f:
    json.dump({'generated': int(time.time()), 'items': items}, f, ensure_ascii=False)
PY
mv -f "$TMP" "$OUT"
chmod 644 "$OUT"
