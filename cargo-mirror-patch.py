#!/usr/bin/env python3
"""Point Cargo at the rsproxy.cn mirror inside the backend build image.

crates.io / index.crates.io are unreachable from this server (every download
times out), so an unmodified `cargo build` can never finish here. The mirror is
configured as a source replacement, which keeps Cargo.lock and the build
reproducible. Idempotent: run once per checkout, before `docker build`.

Note: the official rust image sets CARGO_HOME=/usr/local/cargo, so the config
must live there (not /root/.cargo) or Cargo silently ignores it.
"""

import sys
from pathlib import Path

MARKER = "WATCHSYNC_CARGO_MIRROR"
ANCHOR = "WORKDIR /app\n"
CARGO_HOME = '${CARGO_HOME:-/root/.cargo}'
BLOCK = f"""WORKDIR /app

# WATCHSYNC_CARGO_MIRROR: crates.io is unreachable from this network (downloads
# time out); fetch the sparse index and crates through rsproxy.cn instead.
RUN mkdir -p "{CARGO_HOME}" && printf '%s\\n' \\
    '[source.crates-io]' \\
    'replace-with = "rsproxy-sparse"' \\
    '[source.rsproxy-sparse]' \\
    'registry = "sparse+https://rsproxy.cn/index/"' \\
    > "{CARGO_HOME}/config.toml"
"""


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("usage: cargo-mirror-patch.py <backend/Dockerfile>")
    path = Path(sys.argv[1])
    source = path.read_text(encoding="utf-8")
    if MARKER in source:
        # Normalise a block written before the CARGO_HOME fix.
        source = source.replace("mkdir -p /root/.cargo", f'mkdir -p "{CARGO_HOME}"')
        source = source.replace(
            "> /root/.cargo/config.toml", f'> "{CARGO_HOME}/config.toml"'
        )
        path.write_text(source, encoding="utf-8")
        print("   cargo mirror already configured (normalised)")
        return
    if ANCHOR not in source:
        raise SystemExit("WORKDIR /app anchor not found")
    path.write_text(source.replace(ANCHOR, BLOCK, 1), encoding="utf-8")
    print("   cargo mirror configured")


if __name__ == "__main__":
    main()
