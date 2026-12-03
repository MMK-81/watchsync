#!/usr/bin/env python3
"""Make room playback survive long films and ~10 concurrent viewers.

Two limits caused mid-film buffering:

* HLS segments lived on a 512 MB tmpfs. A finite source uses an *event*
  playlist that keeps every segment, so a 100-minute film (about 1 GB) filled
  the RAM disk after ~45 minutes and ffmpeg started writing empty segments.
* `-fs` capped each room at 1 GB, so even with more RAM the writer stopped
  before the end of a long film.

The streams now live on a bind-mounted host directory (`./streams`, disk) and
the per-room cap is raised to 4 GB. One ffmpeg process per room is shared by
every viewer, so ten viewers do not multiply CPU or storage work; nginx serves
the segments. A bind mount is used instead of a named volume because a named
volume is created root:root 0755, while the container runs as uid 10001 and
must create a directory per room (world-writable 1777 fixes that).

Idempotent: safe to re-run after setup.sh / a fresh upstream clone.
"""

import os
import re
import sys
from pathlib import Path


def replace_once(text: str, old: str, new: str, label: str) -> str:
    if new in text:
        return text
    if old not in text:
        raise SystemExit(f"{label}: anchor not found")
    return text.replace(old, new, 1)


def patch_compose(root: Path) -> None:
    path = root / "docker-compose.yml"
    s = path.read_text(encoding="utf-8")
    s = s.replace("watchsync-streams-disk:/dev/shm/streams", "./streams:/dev/shm/streams")
    s = s.replace("watchsync-streams:/dev/shm/streams", "./streams:/dev/shm/streams")
    # Drop the old named-volume definitions (tmpfs or the short-lived disk one).
    s = re.sub(
        r"\n(?:  #[^\n]*\n)*  watchsync-streams(?:-disk)?:\n(?:    [^\n]*\n)*",
        "\n",
        s,
    )
    path.write_text(s, encoding="utf-8")

    streams = root / "streams"
    streams.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(streams, 0o1777)
    except OSError:
        pass
    print("   docker-compose.yml: streams bind-mounted from ./streams (1777)")


def patch_env(root: Path) -> None:
    path = root / ".env"
    if not path.exists():
        return
    s = path.read_text(encoding="utf-8")
    value = "STREAM_MAX_BYTES=4294967296"
    if re.search(r"^STREAM_MAX_BYTES=", s, re.M):
        s = re.sub(r"^STREAM_MAX_BYTES=.*$", value, s, count=1, flags=re.M)
    else:
        s = s.rstrip("\n") + "\n" + value + "\n"
    path.write_text(s, encoding="utf-8")
    print("   .env: STREAM_MAX_BYTES=4 GiB")


def patch_env_example(root: Path) -> None:
    path = root / ".env.example"
    if not path.exists():
        return
    s = path.read_text(encoding="utf-8")
    if "STREAM_MAX_BYTES=" not in s:
        s = s.rstrip("\n") + (
            "\n# Per-room HLS budget on disk. Long films need more than the old 1 GiB.\n"
            "STREAM_MAX_BYTES=4294967296\n"
        )
        path.write_text(s, encoding="utf-8")
        print("   .env.example: documented 4 GiB stream budget")


def patch_stream_log(root: Path) -> None:
    path = root / "src/backend/src/stream.rs"
    if not path.exists():
        return
    s = path.read_text(encoding="utf-8")
    if "raise STREAMS_TMPFS_SIZE" in s:
        s = s.replace("raise STREAMS_TMPFS_SIZE", "check free disk space")
        path.write_text(s, encoding="utf-8")
        print("   stream.rs: disk-oriented ENOSPC hint")


def patch_setup(root: Path) -> None:
    path = root / "setup.sh"
    if not path.exists():
        return
    s = path.read_text(encoding="utf-8")
    s = replace_once(
        s,
        'python3 voice-error-patch.py "$SRC_DIR"\n',
        'python3 voice-error-patch.py "$SRC_DIR"\n\n'
        'echo "==> اعمال پچ مقیاسپذیری پخش (دیسک + ۱۰ بیننده)"\n'
        'python3 streaming-scale-patch.py "$SRC_DIR"\n',
        "setup streaming-scale call",
    )
    path.write_text(s, encoding="utf-8")
    print("   setup.sh: streaming-scale patch step added")


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("usage: streaming-scale-patch.py <path/to/src>")
    root = Path(sys.argv[1]).parent
    patch_compose(root)
    patch_env(root)
    patch_env_example(root)
    patch_stream_log(root)
    patch_setup(root)


if __name__ == "__main__":
    main()
