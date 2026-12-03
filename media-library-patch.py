#!/usr/bin/env python3
"""Show the file manager's «فیلم و سریال» folder inside WatchSync.

The file manager (files.darkfamily.ir) keeps its 2 GB media volume at
/opt/filemanager/files/media. This patch wires that folder into WatchSync:

1. nginx serves the folder read-only under /media/<path> (no directory
   listing) and /media-index.json, so the server's ffmpeg can fetch a file
   exactly like any other direct video URL.
2. The landing page gets a "Media library" section: it lists the files from
   /media-index.json and, on click, creates a room and hands the file URL to
   the server once the creator is seated as host.
3. A host cron regenerates /opt/watchsync/media-site/index.json every minute.

Idempotent: safe to re-run after setup.sh / a fresh upstream clone.

Usage: media-library-patch.py <path/to/watchsync/src>
"""

import sys
from pathlib import Path

MEDIA_LIBRARY_TSX = r"""import { useEffect, useMemo, useState } from 'react';
import { client } from '../client';
import { useStore } from '../store';

type Item = {
  path: string;
  name: string;
  dir: string;
  size: number;
  mtime: number;
};

/** Where the file manager lives; movies are uploaded to the shared media folder. */
const FILES_URL = 'https://files.darkfamily.ir';

function human(bytes: number): string {
  if (!bytes) return '';
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let i = 0;
  let v = bytes;
  while (v >= 1024 && i < units.length - 1) {
    v /= 1024;
    i++;
  }
  return `${v >= 10 || i === 0 ? Math.round(v) : v.toFixed(1)} ${units[i]}`;
}

/** Public, permanent link to a file in the media folder (served by nginx). */
function mediaUrl(path: string): string {
  return `${location.origin}/media/${path.split('/').map(encodeURIComponent).join('/')}`;
}

/**
 * The movies/series that users uploaded to the file manager's media folder.
 * The list comes from /media-index.json, regenerated on the host every minute.
 *
 * Picking one creates a room and hands the URL to the room once we are seated:
 * WatchSync transcodes every non-YouTube source to HLS server-side, so the file
 * is fetched by the server and plays identically for everyone in the room.
 */
export default function MediaLibrary() {
  const [items, setItems] = useState<Item[] | null>(null);
  const [error, setError] = useState('');
  const [query, setQuery] = useState('');
  const [busy, setBusy] = useState('');

  useEffect(() => {
    let alive = true;
    fetch('/media-index.json', { cache: 'no-store' })
      .then((r) => (r.ok ? r.json() : Promise.reject(new Error(String(r.status)))))
      .then((d: { items?: Item[] }) => {
        if (alive) setItems(Array.isArray(d.items) ? d.items : []);
      })
      .catch(() => {
        if (alive) {
          setItems([]);
          setError('Media list is unavailable.');
        }
      });
    return () => {
      alive = false;
    };
  }, []);

  const shown = useMemo(() => {
    const all = items || [];
    const q = query.trim().toLowerCase();
    if (!q) return all;
    return all.filter((i) => i.path.toLowerCase().includes(q));
  }, [items, query]);

  async function watch(item: Item) {
    if (busy) return;
    setBusy(item.path);
    try {
      const id = await client.createRoom();
      sessionStorage.setItem('ws_pending_media', mediaUrl(item.path));
      history.pushState(null, '', `/r/${id}`);
      const store = useStore.getState();
      store.setRoomId(id);
      store.setView('nickname');
    } catch (e) {
      useStore.getState().showToast(e instanceof Error ? e.message : 'Failed to create room');
      setBusy('');
    }
  }

  return (
    <section className="mt-7 border-t border-border pt-6 text-left">
      <div className="mb-2 flex items-baseline justify-between gap-2">
        <h2 className="text-sm font-semibold">Media library</h2>
        <a
          href={FILES_URL}
          target="_blank"
          rel="noreferrer"
          className="text-xs text-accent underline-offset-2 hover:underline"
        >
          Upload / manage →
        </a>
      </div>
      <p className="mb-3 text-xs text-dim">
        Movies and series from the shared «فیلم و سریال» folder. Pick one to start a room.
      </p>

      {error && <p className="mb-2 text-xs text-warn">{error}</p>}

      {items === null ? (
        <p className="text-xs text-dim">Loading…</p>
      ) : items.length === 0 ? (
        <p className="text-xs text-dim">
          No media yet — upload a video to the «فیلم و سریال» folder in the file manager and it
          shows up here within a minute.
        </p>
      ) : (
        <>
          <input
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="Search the library…"
            aria-label="Search the media library"
            className="mb-2 w-full rounded-lg border border-border bg-bg px-3 py-2 text-sm outline-none transition focus:border-accent"
          />
          <ul className="max-h-64 space-y-1 overflow-y-auto pr-1">
            {shown.map((item) => (
              <li key={item.path}>
                <button
                  type="button"
                  onClick={() => void watch(item)}
                  disabled={!!busy}
                  className="flex w-full items-center gap-3 rounded-lg border border-transparent px-2.5 py-2 text-left transition hover:border-border hover:bg-surface2 disabled:opacity-60"
                  title={item.path}
                >
                  <span className="min-w-0 flex-1">
                    <span className="block truncate text-sm">{item.name}</span>
                    <span className="block truncate text-xs text-dim">
                      {item.dir ? `${item.dir} · ` : ''}
                      {human(item.size)}
                    </span>
                  </span>
                  <span className="shrink-0 rounded-md bg-accent px-3 py-1 text-xs font-semibold text-white">
                    {busy === item.path ? '…' : '▶ Watch'}
                  </span>
                </button>
              </li>
            ))}
            {shown.length === 0 && <li className="px-1 py-2 text-xs text-dim">Nothing matches.</li>}
          </ul>
        </>
      )}
    </section>
  );
}
"""

NGINX_MARKER = "    # SPA: room URLs (/r/<id>) and everything else fall through to index.html."

NGINX_BLOCK = '''    # --- media library -------------------------------------------------------
    # The 2 GB media volume of the file manager is mounted read-only at
    # /srv/media. Files are served under /media/<path> so every room's video URL
    # is a stable link the server can hand to ffmpeg. No directory listing: the
    # library UI uses /media-index.json, regenerated on the host every minute.
    location ^~ /media/ {
        alias /srv/media/;
        autoindex off;
        include /etc/nginx/security-headers.conf;
        add_header Cache-Control "public, max-age=3600" always;
        add_header X-Robots-Tag "noindex" always;
        types {
            video/mp4        mp4 m4v;
            video/x-matroska mkv;
            video/webm       webm;
            video/quicktime  mov;
            video/x-msvideo  avi;
            video/mp2t       ts;
            video/ogg        ogv ogg;
            audio/mpeg       mp3;
            application/vnd.apple.mpegurl m3u8;
        }
        default_type application/octet-stream;
    }

    # Generated list of playable files (host cron: /opt/watchsync/media-index.sh).
    location = /media-index.json {
        alias /srv/media-index/index.json;
        default_type application/json;
        include /etc/nginx/security-headers.conf;
        add_header Cache-Control "no-cache" always;
        add_header X-Robots-Tag "noindex" always;
    }

'''

CLIENT_OLD = """      const changed = !sameMedia(m.snapshot.video.media, this.currentMedia);
      this.applySnapshot(m.snapshot);"""

CLIENT_NEW = """      // A media-library pick: the room was created empty and we hold its host
      // token, so hand the server the file URL now that the socket is open and
      // we are seated. The server proxies/transcodes it to HLS for the room.
      if (!m.snapshot.video.media && m.snapshot.host_client_id === this.clientId) {
        const pending = sessionStorage.getItem('ws_pending_media');
        if (pending) {
          sessionStorage.removeItem('ws_pending_media');
          this.submitVideo(pending);
        }
      }
      const changed = !sameMedia(m.snapshot.video.media, this.currentMedia);
      this.applySnapshot(m.snapshot);"""

DOCKERFILE_LOCAL = """# Local build variant: public.ecr.aws / Docker Hub pulls are blocked on this
# host, so stage 2 reuses the already-present watchsync-client image (nginx +
# the previous static build) instead of pulling nginx:1.27-alpine.
FROM public.ecr.aws/docker/library/node:20-alpine AS build
WORKDIR /app
COPY package.json package-lock.json* ./
RUN npm ci
COPY tsconfig.json vite.config.ts tailwind.config.js postcss.config.js index.html ./
COPY public ./public
COPY src ./src
RUN npm run build

FROM watchsync-client:pre-library
RUN rm -f /etc/nginx/conf.d/default.conf
RUN rm -rf /usr/share/nginx/html/*
COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY security-headers.conf /etc/nginx/security-headers.conf
COPY --from=build /app/dist /usr/share/nginx/html
EXPOSE 80
"""

COMPOSE_OLD = """    volumes:
      - ./streams:/dev/shm/streams
    healthcheck:
      test: ["CMD", "wget", "-qO-", "http://127.0.0.1:80/"]"""

COMPOSE_NEW = """    volumes:
      - ./streams:/dev/shm/streams
      # Media library: the file manager's 2 GB «فیلم و سریال» volume, read-only.
      - /opt/filemanager/files/media:/srv/media:ro
      # Generated library index (see media-index.sh / cron).
      - ./media-site:/srv/media-index:ro
      # Config is mounted so library changes ship without an image rebuild.
      - ./nginx.conf:/etc/nginx/conf.d/default.conf:ro
    healthcheck:
      test: ["CMD", "wget", "-qO-", "http://127.0.0.1:80/"]"""


def replace_once(text: str, old: str, new: str, label: str) -> str:
    if new in text:
        return text
    if old not in text:
        raise SystemExit(f"{label}: anchor not found")
    return text.replace(old, new, 1)


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("usage: media-library-patch.py <path/to/watchsync/src>")
    root = Path(sys.argv[1])
    repo = root.parent

    comp = root / "frontend/src/components/MediaLibrary.tsx"
    comp.write_text(MEDIA_LIBRARY_TSX, encoding="utf-8")
    print("   MediaLibrary.tsx: written")

    landing = root / "frontend/src/components/Landing.tsx"
    s = landing.read_text(encoding="utf-8")
    s = replace_once(
        s,
        "import MyRooms from './MyRooms';",
        "import MediaLibrary from './MediaLibrary';\nimport MyRooms from './MyRooms';",
        "Landing import",
    )
    s = replace_once(
        s,
        "        </ul>\n\n        {account ? (",
        "        </ul>\n\n        <MediaLibrary />\n\n        {account ? (",
        "Landing render",
    )
    s = replace_once(
        s,
        'className="my-12 w-full max-w-md rounded-card',
        'className="my-12 w-full max-w-lg rounded-card',
        "Landing width",
    )
    landing.write_text(s, encoding="utf-8")
    print("   Landing.tsx: media library section")

    client = root / "frontend/src/client.ts"
    s = client.read_text(encoding="utf-8")
    s = replace_once(s, CLIENT_OLD, CLIENT_NEW, "client pending media")
    client.write_text(s, encoding="utf-8")
    print("   client.ts: consume ws_pending_media after join")

    nginx = root / "frontend/nginx.conf"
    s = nginx.read_text(encoding="utf-8")
    if "/media-index.json" not in s:
        if NGINX_MARKER not in s:
            raise SystemExit("nginx.conf: SPA marker not found")
        s = s.replace(NGINX_MARKER, NGINX_BLOCK + NGINX_MARKER, 1)
        nginx.write_text(s, encoding="utf-8")
        print("   nginx.conf: /media/ and /media-index.json")
    else:
        print("   nginx.conf: already patched")

    (root / "frontend/Dockerfile.local").write_text(DOCKERFILE_LOCAL, encoding="utf-8")
    print("   Dockerfile.local: written (build without registry pulls)")

    compose = repo / "docker-compose.yml"
    if compose.exists():
        s = compose.read_text(encoding="utf-8")
        s = replace_once(s, COMPOSE_OLD, COMPOSE_NEW, "compose mounts")
        compose.write_text(s, encoding="utf-8")
        print("   docker-compose.yml: media/config mounts")

    print(
        "\nRemaining host steps:\n"
        "  cp frontend/nginx.conf /opt/watchsync/nginx.conf\n"
        "  ./media-index.sh && echo '* * * * * root /opt/watchsync/media-index.sh' "
        "> /etc/cron.d/watchsync-media-index\n"
        "  cd src/frontend && docker build -f Dockerfile.local -t watchsync-client:latest .\n"
        "  cd /opt/watchsync && docker compose up -d watchsync-client"
    )


if __name__ == "__main__":
    main()
