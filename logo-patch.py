#!/usr/bin/env python3
"""Swap the WatchSync play-glyph logo for the Dark Family crest.

Three places showed the old mark:

* the landing card (a purple gradient square with a "▶"),
* the room top bar (a purple "▶" before the word WatchSync),
* the browser tab icon (`favicon.svg`).

The crest is shipped as static files in `public/` (copied into the image by the
frontend Dockerfile), so this patch only rewrites the three references. It is
idempotent: re-running after setup.sh / a fresh upstream clone is safe.
"""

import shutil
import sys
from pathlib import Path


def replace_once(text: str, old: str, new: str, label: str) -> str:
    if new in text:
        return text
    if old not in text:
        raise SystemExit(f"{label}: anchor not found")
    return text.replace(old, new, 1)


LANDING_OLD = """        <div className="mx-auto mb-5 flex h-16 w-16 items-center justify-center rounded-[18px] bg-gradient-to-br from-accent to-violet-500 text-2xl text-white shadow-lg shadow-accent/40">
          ▶
        </div>
"""

LANDING_NEW = """        <img
          src="/darkfamily-logo.png"
          alt="Dark Family"
          className="mx-auto mb-5 h-28 w-28 rounded-[22px] object-cover shadow-lg shadow-accent/40 ring-1 ring-white/10"
        />
"""

TOPBAR_OLD = """          <span className="text-accent">▶</span> WatchSync
"""

TOPBAR_NEW = """          <img
            src="/darkfamily-logo.png"
            alt=""
            aria-hidden
            className="h-5 w-5 flex-shrink-0 rounded-[5px] object-cover"
          />
          WatchSync
"""

ICON_OLD = '    <link rel="icon" href="/favicon.svg" type="image/svg+xml" />\n'

ICON_NEW = (
    '    <link rel="icon" href="/favicon.png" type="image/png" sizes="64x64" />\n'
    '    <link rel="apple-touch-icon" href="/apple-touch-icon.png" />\n'
)


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("usage: logo-patch.py <path/to/src>")
    root = Path(sys.argv[1])
    frontend = root / "frontend"

    # The images live next to this script (project root `logo/`) so a fresh
    # upstream clone — which has no logo in `public/` — still gets them. The
    # Dockerfile copies `public/` into the image, so this is the only place
    # they need to end up.
    assets = root.parent / "logo"
    public = frontend / "public"
    public.mkdir(parents=True, exist_ok=True)
    for name in ("darkfamily-logo.png", "favicon.png", "apple-touch-icon.png"):
        dest = public / name
        if dest.exists():
            continue
        src = assets / name
        if not src.exists():
            raise SystemExit(f"missing {src} and {dest} — copy the logo files first")
        shutil.copyfile(src, dest)
        print(f"   public/{name}: copied from logo/")

    landing = frontend / "src/components/Landing.tsx"
    s = landing.read_text(encoding="utf-8")
    s = replace_once(s, LANDING_OLD, LANDING_NEW, "Landing logo")
    landing.write_text(s, encoding="utf-8")
    print("   Landing.tsx: crest replaces the play square")

    topbar = frontend / "src/components/TopBar.tsx"
    s = topbar.read_text(encoding="utf-8")
    s = replace_once(s, TOPBAR_OLD, TOPBAR_NEW, "TopBar logo")
    topbar.write_text(s, encoding="utf-8")
    print("   TopBar.tsx: crest replaces the ▶ glyph")

    index = frontend / "index.html"
    s = index.read_text(encoding="utf-8")
    s = replace_once(s, ICON_OLD, ICON_NEW, "favicon")
    index.write_text(s, encoding="utf-8")
    print("   index.html: PNG favicon + apple-touch-icon")


if __name__ == "__main__":
    main()
