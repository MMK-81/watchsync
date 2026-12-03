#!/usr/bin/env python3
"""Show the real getUserMedia error instead of a generic permission message.

Users often grant site permission but still fail because the OS blocks the
device, no mic is attached, or the device is busy. The old handler hid that
behind "Microphone permission was denied", making support impossible.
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


OLD = """    } catch {
      this.toast('Microphone permission was denied', true);
      return;
    }
"""

NEW = """    } catch (err) {
      const e = err as DOMException | Error | null;
      const name = e?.name || 'Error';
      const detail = e?.message ? `: ${e.message}` : '';
      let hint = '';
      if (name === 'NotFoundError' || name === 'DevicesNotFoundError') {
        hint = ' No microphone was found on this device.';
      } else if (name === 'NotReadableError' || name === 'TrackStartError') {
        hint = ' The microphone is busy or blocked in the operating system.';
      } else if (name === 'NotAllowedError' || name === 'PermissionDeniedError') {
        hint = ' Microphone access is blocked in browser site settings.';
      } else if (name === 'OverconstrainedError') {
        hint = ' This microphone does not support the requested audio settings.';
      } else if (!window.isSecureContext) {
        hint = ' The page must be opened over HTTPS.';
      }
      this.toast(`Microphone unavailable (${name}${detail}).${hint}`, true);
      return;
    }
"""


def patch_voice(root: Path) -> None:
    path = root / "frontend/src/lib/voice.ts"
    s = path.read_text(encoding="utf-8")
    s = replace_once(s, OLD, NEW, "voice getUserMedia error")
    path.write_text(s, encoding="utf-8")
    print("   voice.ts: real microphone error details added")


def patch_permissions_policy(root: Path) -> None:
    """The default security header blocks microphone at the browser level.

    Permissions-Policy: microphone=() makes getUserMedia fail with
    NotAllowedError even when the user allowed the site in browser settings.
    The app needs its own origin to use the mic, so allow (self).
    """
    path = root / "frontend/security-headers.conf"
    s = path.read_text(encoding="utf-8")
    if "microphone=()" in s:
        s = s.replace("microphone=()", "microphone=(self)")
        path.write_text(s, encoding="utf-8")
        print("   security-headers.conf: microphone=(self) allowed")


def patch_setup(root: Path) -> None:
    path = root / "setup.sh"
    s = path.read_text(encoding="utf-8")
    s = replace_once(
        s,
        'python3 subs-async-patch.py "$SRC_DIR"\n',
        'python3 subs-async-patch.py "$SRC_DIR"\n\n'
        'echo "==> اعمال پچ نمایش خطای دقیق میکروفون"\n'
        'python3 voice-error-patch.py "$SRC_DIR"\n',
        "setup voice-error call",
    )
    path.write_text(s, encoding="utf-8")
    print("   setup.sh: voice-error patch step added")


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("usage: voice-error-patch.py <path/to/src>")
    root = Path(sys.argv[1])
    patch_voice(root)
    patch_permissions_policy(root)
    patch_setup(root.parent)


if __name__ == "__main__":
    main()
