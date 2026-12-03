#!/usr/bin/env python3
"""Cut the two remaining sources of multi-viewer stutter.

1. hls.js kept an unbounded back buffer. The server's event playlist grows for
   the whole film, and hls.js's default `backBufferLength` is Infinity, so every
   played segment stayed in page memory: a two-hour 720p film accumulated over a
   gigabyte per viewer. With three to ten tabs open — or one tab on a 4 GB
   laptop — the browser starts thrashing late in the film and the player stalls
   even though the segments are on disk and the network is idle. A 60 s back
   buffer still covers a rewind nudge; a 45 s forward buffer rides out a dip.

2. A viewer's buffer report paused the whole room after 500 ms. With several
   viewers that is a coin flip on every network hiccup, and each pause shows the
   spinner to everyone. 1.5 s still catches a real stall (the room loses no
   content — it pauses 1.5 s later) but ignores jitter.

Idempotent: safe to re-run after setup.sh / a fresh upstream clone.
"""

import sys
from pathlib import Path


def replace_once(text: str, old: str, new: str, label: str) -> str:
    if new in text:
        return text
    if old not in text:
        raise SystemExit(f"{label}: anchor not found")
    return text.replace(old, new, 1)


HLS_OLD = "    const hls = new Hls({ maxBufferLength: 30, enableWorker: true });\n"

HLS_NEW = """    // `backBufferLength` is the important one: hls.js defaults it to
    // Infinity, and this stream is a growing *event* playlist, so every
    // segment ever played stayed in memory. A two-hour film reached well over
    // a gigabyte per viewer and low-RAM machines began stalling late in the
    // film. 60 s still covers a rewind nudge. The forward buffer is 45 s so a
    // brief network dip does not empty it.
    const hls = new Hls({
      maxBufferLength: 45,
      maxMaxBufferLength: 90,
      backBufferLength: 60,
      enableWorker: true,
    });
"""

DEBOUNCE_OLD = "const BUFFER_DEBOUNCE_MS = 500;\n"
DEBOUNCE_NEW = "const BUFFER_DEBOUNCE_MS = 1500;\n"

DEBOUNCE_COMMENT_OLD = """  /** Bring the server's view of our buffering in line with what holds us. Going
   *  into buffering is debounced, so a hiccup of a few hundred ms does not pause
   *  the whole room; coming out is immediate. */"""

DEBOUNCE_COMMENT_NEW = """  /** Bring the server's view of our buffering in line with what holds us. Going
   *  into buffering is debounced, so a short hiccup does not pause the whole
   *  room; coming out is immediate. The wait matters more as a room fills: with
   *  ten viewers the chance that one of them is momentarily starved is high, and
   *  a 500 ms trigger turned every such blip into a spinner for everybody. */"""


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("usage: playback-scale-patch.py <path/to/src>")
    root = Path(sys.argv[1])

    player = root / "frontend/src/sync/players/Html5Player.ts"
    s = player.read_text(encoding="utf-8")
    s = replace_once(s, HLS_OLD, HLS_NEW, "Html5Player hls config")
    player.write_text(s, encoding="utf-8")
    print("   Html5Player.ts: bounded buffers (60 s back / 45 s forward)")

    sync = root / "frontend/src/sync/SyncEngine.ts"
    s = sync.read_text(encoding="utf-8")
    s = replace_once(s, DEBOUNCE_OLD, DEBOUNCE_NEW, "SyncEngine debounce")
    s = replace_once(s, DEBOUNCE_COMMENT_OLD, DEBOUNCE_COMMENT_NEW, "SyncEngine debounce comment")
    sync.write_text(s, encoding="utf-8")
    print("   SyncEngine.ts: buffering debounce 1.5 s")


if __name__ == "__main__":
    main()
