#!/usr/bin/env python3
"""Prepare embedded subtitles in the background instead of holding the request.

ffmpeg must read an entire remote MKV to collect all cues. A 900 MB file takes
many minutes, which is longer than Caddy's 60 s response-header timeout. This
patch keeps the VTT endpoint, but answers 202 immediately and exposes a small
status endpoint the frontend polls. The finished WebVTT is cached as before.
Idempotent: safe to re-run after setup.sh / a fresh upstream clone.
"""

import re
import sys
from pathlib import Path


def replace_once(text: str, old: str, new: str, label: str) -> str:
    if new in text:
        return text
    if old not in text:
        raise SystemExit(f"{label}: anchor not found")
    return text.replace(old, new, 1)


def write(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")


VTT_RESPONSE = """fn embedded_vtt_response(body: Vec<u8>) -> Response {
    (
        StatusCode::OK,
        [
            (
                axum::http::header::CONTENT_TYPE,
                "text/vtt; charset=utf-8".to_string(),
            ),
            (
                axum::http::header::CACHE_CONTROL,
                "private, max-age=3600".to_string(),
            ),
        ],
        body,
    )
        .into_response()
}

"""

HELPERS = r'''fn embedded_part_path(cache_path: &std::path::Path) -> std::path::PathBuf {
    cache_path.with_extension("vtt.part")
}

fn embedded_err_path(cache_path: &std::path::Path) -> std::path::PathBuf {
    cache_path.with_extension("err")
}

fn embedded_source_path(part_path: &std::path::Path) -> std::path::PathBuf {
    part_path.with_extension("source")
}

/// Progress during the parallel download: the merged copy appears only at the
/// very end, so add up the in-flight range pieces too.
fn embedded_progress_bytes(part_path: &std::path::Path) -> u64 {
    let mut total = std::fs::metadata(part_path).map(|m| m.len()).unwrap_or(0);
    let local = embedded_source_path(part_path);
    total += std::fs::metadata(&local).map(|m| m.len()).unwrap_or(0);
    for i in 0..16 {
        let piece = local.with_extension(format!("part{i}"));
        total += std::fs::metadata(piece).map(|m| m.len()).unwrap_or(0);
    }
    total
}

/// Jobs currently extracting, keyed by the final cache path. Guards against
/// two viewers starting ffmpeg for the same track at the same time.
fn extracting_jobs() -> &'static tokio::sync::Mutex<std::collections::HashSet<std::path::PathBuf>> {
    static JOBS: std::sync::OnceLock<
        tokio::sync::Mutex<std::collections::HashSet<std::path::PathBuf>>,
    > = std::sync::OnceLock::new();
    JOBS.get_or_init(|| tokio::sync::Mutex::new(std::collections::HashSet::new()))
}

/// Some CDNs throttle a single connection to ~130 KB/s. Fetching ranges in
/// parallel turns a 950 MB subtitle source from hours into minutes. The file
/// is only a temporary local copy and is deleted once WebVTT is produced.
async fn download_source(url: &str, part_path: &std::path::Path) -> Result<std::path::PathBuf, String> {
    use tokio::io::AsyncWriteExt;

    let local = embedded_source_path(part_path);
    let head = tokio::process::Command::new("curl")
        .args(["-sSIL", url])
        .output()
        .await
        .map_err(|e| format!("curl HEAD failed: {e}"))?;
    let len: u64 = String::from_utf8_lossy(&head.stdout)
        .lines()
        .filter_map(|line| {
            let lower = line.to_ascii_lowercase();
            lower
                .trim_start()
                .strip_prefix("content-length:")
                .and_then(|v| v.trim().trim_end_matches('\r').parse().ok())
        })
        .last()
        .unwrap_or(0);

    if len == 0 {
        // Server does not advertise a length: fall back to one request.
        let out = tokio::process::Command::new("curl")
            .args(["-sSL", "--fail", "-o", &local.to_string_lossy(), url])
            .output()
            .await
            .map_err(|e| format!("curl failed: {e}"))?;
        if !out.status.success() {
            return Err(String::from_utf8_lossy(&out.stderr).trim().to_string());
        }
        return Ok(local);
    }

    const CHUNKS: u64 = 16;
    let chunk = len.div_ceil(CHUNKS);
    let mut children = Vec::new();
    let mut ranges = Vec::new();
    for i in 0..CHUNKS {
        let start = i * chunk;
        if start >= len {
            break;
        }
        let end = std::cmp::min(start + chunk - 1, len - 1);
        let piece = local.with_extension(format!("part{i}"));
        let child = tokio::process::Command::new("curl")
            .args([
                "-sSL",
                "--fail",
                "--retry",
                "2",
                "-r",
                &format!("{start}-{end}"),
                "-o",
                &piece.to_string_lossy(),
                url,
            ])
            .spawn()
            .map_err(|e| format!("curl spawn failed: {e}"))?;
        children.push(child);
        ranges.push((piece, (end - start + 1) as usize));
    }
    for (child, (piece, expected)) in children.into_iter().zip(ranges.into_iter()) {
        let out = child
            .wait_with_output()
            .await
            .map_err(|e| format!("curl wait failed: {e}"))?;
        if !out.status.success() {
            return Err(String::from_utf8_lossy(&out.stderr).trim().to_string());
        }
        let bytes = tokio::fs::read(&piece).await.map_err(|e| e.to_string())?;
        if bytes.len() != expected {
            return Err(format!("incomplete download: {} != {expected}", bytes.len()));
        }
    }

    let mut merged = tokio::fs::File::create(&local)
        .await
        .map_err(|e| e.to_string())?;
    for i in 0..CHUNKS {
        let piece = local.with_extension(format!("part{i}"));
        if let Ok(bytes) = tokio::fs::read(&piece).await {
            merged.write_all(&bytes).await.map_err(|e| e.to_string())?;
            let _ = tokio::fs::remove_file(&piece).await;
        }
    }
    if tokio::fs::metadata(&local).await.map(|m| m.len()).unwrap_or(0) != len {
        return Err("incomplete merged download".to_string());
    }
    Ok(local)
}

/// Run ffmpeg off the request path. The partial file doubles as progress for
/// the status endpoint; the final rename makes the cache atomic.
async fn extract_embedded(
    url: String,
    stream: u32,
    part_path: std::path::PathBuf,
    cache_path: std::path::PathBuf,
) -> Result<(), String> {
    if let Some(dir) = part_path.parent() {
        tokio::fs::create_dir_all(dir).await.map_err(|e| e.to_string())?;
    }
    let local = download_source(&url, &part_path).await?;
    let local_arg = local.to_string_lossy().to_string();
    // Keep the result until after cleanup so a timeout cannot leave a 950 MB
    // temporary copy behind.
    let result = tokio::time::timeout(
        std::time::Duration::from_secs(3600),
        tokio::process::Command::new("ffmpeg")
            .args([
                "-nostdin",
                "-v",
                "error",
                "-i",
                &local_arg,
                "-map",
                &format!("0:{}", stream),
                "-c:s",
                "webvtt",
                "-f",
                "webvtt",
                "-",
            ])
            .stderr(std::process::Stdio::piped())
            .output(),
    )
    .await;
    let _ = tokio::fs::remove_file(&local).await;
    let out = result
        .map_err(|_| "Subtitle extraction timed out".to_string())?
        .map_err(|e| format!("ffmpeg failed: {e}"))?;
    if !out.status.success() {
        return Err(String::from_utf8_lossy(&out.stderr).trim().to_string());
    }
    // `Command::output()` captures stdout itself; write those bytes instead
    // of relying on a pre-created Stdio file (which can stay empty).
    tokio::fs::write(&part_path, &out.stdout)
        .await
        .map_err(|e| e.to_string())?;
    tokio::fs::rename(&part_path, &cache_path)
        .await
        .map_err(|e| e.to_string())?;
    Ok(())
}

'''

HANDLER = r'''async fn subtitles_embedded(
    State(state): State<SharedState>,
    ConnectInfo(peer): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    Query(q): Query<EmbeddedTrackQuery>,
) -> Response {
    if !state
        .resolve_limiter
        .allow(&client_ip(&headers, peer.ip(), &state.config))
        .await
    {
        return too_many_requests();
    }
    let url = q.url.trim();
    if !valid_forward_url(url) || q.stream > 256 {
        return (StatusCode::BAD_REQUEST, Json(json!({ "error": "Invalid request" }))).into_response();
    }
    if !state.config.allow_private_urls && !crate::media::is_public_target(url).await {
        return (
            StatusCode::BAD_REQUEST,
            Json(json!({ "error": "URL host is not allowed" })),
        )
            .into_response();
    }

    let cache_path = subs_cache_path(url, q.stream);
    let part_path = embedded_part_path(&cache_path);
    let err_path = embedded_err_path(&cache_path);

    if let Ok(body) = tokio::fs::read(&cache_path).await {
        if !body.is_empty() {
            return embedded_vtt_response(body);
        }
    }
    if let Ok(detail) = tokio::fs::read_to_string(&err_path).await {
        if !detail.trim().is_empty() {
            return (
                StatusCode::BAD_GATEWAY,
                Json(json!({
                    "error": "Subtitle extraction failed",
                    "detail": detail.trim(),
                })),
            )
                .into_response();
        }
    }

    let mut jobs = extracting_jobs().lock().await;
    if !jobs.contains(&cache_path) {
        jobs.insert(cache_path.clone());
        drop(jobs);
        let job_url = url.to_string();
        let job_stream = q.stream;
        let job_part = part_path.clone();
        let job_cache = cache_path.clone();
        let job_err = err_path.clone();
        tokio::spawn(async move {
            match extract_embedded(job_url, job_stream, job_part.clone(), job_cache.clone()).await {
                Ok(()) => {
                    let _ = tokio::fs::remove_file(&job_err).await;
                }
                Err(e) => {
                    let _ = tokio::fs::remove_file(&job_part).await;
                    let _ = tokio::fs::write(&job_err, e).await;
                }
            }
            extracting_jobs().lock().await.remove(&job_cache);
        });
    } else {
        drop(jobs);
    }

    // The browser starts polling immediately; no proxy has to hold this open.
    (
        StatusCode::ACCEPTED,
        Json(json!({ "status": "pending" })),
    )
        .into_response()
}

/// Cheap progress probe used by the frontend while ffmpeg reads the file.
async fn subtitles_embedded_status(
    State(state): State<SharedState>,
    Query(q): Query<EmbeddedTrackQuery>,
) -> Response {
    // No rate limit here: this only reads local progress files, and polling
    // for several minutes must not exhaust the resolver bucket.
    let url = q.url.trim();
    if !valid_forward_url(url) || q.stream > 256 {
        return (StatusCode::BAD_REQUEST, Json(json!({ "error": "Invalid request" }))).into_response();
    }
    if !state.config.allow_private_urls && !crate::media::is_public_target(url).await {
        return (
            StatusCode::BAD_REQUEST,
            Json(json!({ "error": "URL host is not allowed" })),
        )
            .into_response();
    }

    let cache_path = subs_cache_path(url, q.stream);
    if let Ok(body) = tokio::fs::read(&cache_path).await {
        if !body.is_empty() {
            return Json(json!({ "status": "ready", "bytes": body.len() })).into_response();
        }
    }
    if let Ok(detail) = tokio::fs::read_to_string(embedded_err_path(&cache_path)).await {
        if !detail.trim().is_empty() {
            return Json(json!({ "status": "failed", "error": detail.trim() })).into_response();
        }
    }
    let bytes = embedded_progress_bytes(&embedded_part_path(&cache_path));
    let running = extracting_jobs().lock().await.contains(&cache_path);
    Json(json!({
        "status": if running { "pending" } else { "queued" },
        "bytes": bytes,
    }))
        .into_response()
}

'''


def upgrade_patched_source(s: str) -> str:
    """Bring an already-patched server up to the parallel-download version."""
    doc = "/// Run ffmpeg off the request path."
    dl_comment = "/// Some CDNs throttle"
    if "fn download_source(" not in s:
        start = s.find(doc)
        download = HELPERS[HELPERS.index(dl_comment) : HELPERS.index(doc)]
        if start < 0:
            raise SystemExit("backend upgrade: extract helper not found")
        s = s[:start] + download + s[start:]

    # Refresh extract_embedded (cleanup on timeout) without touching the
    # sibling helpers, which may already be present from an earlier run.
    start = s.find(doc)
    end = s.find("fn embedded_vtt_response(", start) if start >= 0 else -1
    if start < 0 or end < 0:
        raise SystemExit("backend upgrade: helper span not found")
    s = s[:start] + HELPERS[HELPERS.index(doc) :] + s[end:]

    # An earlier upgrade could leave two copies of the job registry after the
    # helper block was split; keep exactly one.
    marker = "fn extracting_jobs()"
    if s.count(marker) > 1:
        first = s.find(marker)
        docstart = s.rfind("/// Jobs currently extracting", 0, first)
        end = s.find("\n}\n", first) + 3
        if docstart >= 0 and end > first:
            s = s[:docstart] + s[end:]

    old_status = """    let bytes = tokio::fs::metadata(embedded_part_path(&cache_path))
        .await
        .map(|m| m.len())
        .unwrap_or(0);
"""
    new_status = "    let bytes = embedded_progress_bytes(&embedded_part_path(&cache_path));\n"
    if old_status in s:
        s = s.replace(old_status, new_status, 1)
    return s


def patch_main(path: Path) -> None:
    s = path.read_text(encoding="utf-8")
    s = replace_once(
        s,
        '        .route("/api/subtitles/embedded", get(subtitles_embedded))\n',
        '        .route("/api/subtitles/embedded", get(subtitles_embedded))\n'
        '        .route("/api/subtitles/embedded/status", get(subtitles_embedded_status))\n',
        "main status route",
    )

    # Insert helpers right before the query struct that both handlers use.
    anchor = "#[derive(Deserialize)]\nstruct EmbeddedTrackQuery {\n"
    if "fn embedded_part_path(" not in s:
        s = replace_once(s, anchor, HELPERS + anchor, "backend helpers")
        s = replace_once(
            s,
            anchor,
            VTT_RESPONSE + anchor,
            "vtt response helper",
        )

    # Replace the whole blocking handler with the async job version.
    if "StatusCode::ACCEPTED" not in s:
        pattern = re.compile(
            r"async fn subtitles_embedded\(",
            re.S,
        )
        m = pattern.search(s)
        if not m:
            raise SystemExit("backend handler: start not found")
        end_marker = "#[derive(Deserialize)]\nstruct SubtitlesTrackQuery {"
        end = s.find(end_marker, m.start())
        if end < 0:
            raise SystemExit("backend handler: end not found")
        s = s[: m.start()] + HANDLER + s[end:]
    s = upgrade_patched_source(s)
    write(path, s)
    print("   backend: parallel download + background extraction added")


CAPTION_FETCH_OLD = """  private async fetchCues(url: string): Promise<Cue[] | null> {
    try {
      const res = await fetch(url);
      if (!res.ok) return null;
      const cues = parseVtt(await res.text());
      return cues.length ? cues : null;
    } catch {
      return null;
    }
  }
"""

CAPTION_FETCH_NEW = """  private async fetchCues(url: string): Promise<Cue[] | null> {
    try {
      // Embedded tracks are prepared in the background; wait for the cache.
      if (url.includes('/api/subtitles/embedded?')) return await this.fetchEmbeddedCues(url);
      const res = await fetch(url);
      if (!res.ok) return null;
      const cues = parseVtt(await res.text());
      return cues.length ? cues : null;
    } catch {
      return null;
    }
  }
"""

LANG_HELPER = """const DIRECT_MEDIA_RE = /\\.(mkv|mp4|m4v|mov|webm|avi|ts)(?:[?#]|$)/i;

/** fa/fas/per and en/eng are the same choice to a viewer. A sticky preference
 *  stored as `fas` must not hide a track labelled `per` in the next file. */
function langFamily(lang: string): string {
  const base = lang.toLowerCase().split(/[-_]/)[0];
  if (base === 'fa' || base === 'fas' || base === 'per' || base === 'farsi') return 'fa';
  if (base === 'en' || base === 'eng') return 'en';
  return base;
}

"""

CAPTION_EMBEDDED = """  /** The first request starts ffmpeg and returns 202. Poll until the cached
   *  WebVTT is ready, then fetch it normally. Large files can take minutes;
   *  showing progress keeps the room from looking broken in the meantime. */
  private async fetchEmbeddedCues(url: string): Promise<Cue[] | null> {
    const statusUrl = url.replace('/api/subtitles/embedded?', '/api/subtitles/embedded/status?');
    let res = await fetch(url);
    if (res.status === 202) {
      const s = useStore.getState();
      s.setStatus('Preparing subtitles… large files can take a few minutes.');
      for (let i = 0; i < 1800; i++) {
        await new Promise((r) => setTimeout(r, 1000));
        let st: { status?: string; bytes?: number; error?: string } | null = null;
        try {
          const sr = await fetch(statusUrl);
          if (sr.ok) st = await sr.json();
        } catch {
          // Transient network hiccup: keep polling.
        }
        if (st?.status === 'ready') {
          res = await fetch(url);
          break;
        }
        if (st?.status === 'failed') {
          s.setStatus(`Subtitles could not be prepared: ${st.error ?? 'unknown error'}`, true);
          return null;
        }
        if (i % 10 === 0 && st?.bytes) {
          s.setStatus(`Preparing subtitles… ${(st.bytes / 1024).toFixed(0)} KB written.`);
        }
      }
      if (res.status !== 200) return null;
    }
    if (!res.ok) return null;
    const cues = parseVtt(await res.text());
    return cues.length ? cues : null;
  }

"""


def patch_captions(path: Path) -> None:
    s = path.read_text(encoding="utf-8")
    s = replace_once(s, CAPTION_FETCH_OLD, CAPTION_FETCH_NEW, "captions fetchCues")
    if "fetchEmbeddedCues(" not in s or "private async fetchEmbeddedCues" not in s:
        s = replace_once(
            s,
            "  private start() {\n",
            CAPTION_EMBEDDED + "  private start() {\n",
            "captions embedded poller",
        )
    write(path, s)
    print("   frontend: subtitle progress polling added")


def patch_captions_lang(path: Path) -> None:
    s = path.read_text(encoding="utf-8")
    if "function langFamily(" not in s:
        s = replace_once(
            s,
            "const TICK_MS = 250;\n",
            "const TICK_MS = 250;\n\n" + LANG_HELPER,
            "language alias helper",
        )

    s = replace_once(
        s,
        """    if (pref) void this.select(pref, true);
    else if (src && /\\.(mkv|mp4|m4v|mov|webm|avi|ts)(?:[?#]|$)/i.test(src)) {
      void this.autoSelect();
    }
""",
        """    if (pref) {
      void this.select(pref, true).then((ok) => {
        if (!ok && src && DIRECT_MEDIA_RE.test(src)) void this.autoSelect();
      });
    } else if (src && DIRECT_MEDIA_RE.test(src)) {
      void this.autoSelect();
    }
""",
        "sticky preference fallback",
    )

    s = replace_once(
        s,
        "  async select(lang: string | null, quiet = false) {\n    const src = this.source;\n    if (!src) return;\n",
        "  async select(lang: string | null, quiet = false): Promise<boolean> {\n    const src = this.source;\n    if (!src) return false;\n",
        "select signature",
    )
    s = replace_once(
        s,
        "      s.setCaptionText(null);\n      return;\n    }\n    s.setCaptionLang(lang);\n",
        "      s.setCaptionText(null);\n      return true;\n    }\n    s.setCaptionLang(lang);\n",
        "select off return",
    )
    s = replace_once(
        s,
        "    if (seq !== this.seq) return; // superseded by another selection or media change\n",
        "    if (seq !== this.seq) return false; // superseded by another selection or media change\n",
        "select stale return",
    )
    s = replace_once(
        s,
        """    const track = (useStore.getState().captionTracks ?? []).find((t) => t.lang === lang);
    this.rolling = track?.kind === 'auto' || track?.kind === 'translated';
    if (!track) {
      useStore.getState().setCaptionLang(null);
      if (!quiet) useStore.getState().setStatus('That subtitle language is not available here.', true);
      return;
    }
""",
        """    const tracks = useStore.getState().captionTracks ?? [];
    const family = langFamily(lang);
    const track =
      tracks.find((t) => t.lang === lang) ??
      tracks.find((t) => langFamily(t.lang) === family) ??
      (family === 'fa' ? tracks.find((t) => /persian|farsi|فارسی/i.test(t.name)) : undefined) ??
      (family === 'en' ? tracks.find((t) => /english/i.test(t.name)) : undefined);
    if (track) useStore.getState().setCaptionLang(track.lang);
    this.rolling = track?.kind === 'auto' || track?.kind === 'translated';
    if (!track) {
      useStore.getState().setCaptionLang(null);
      if (!quiet) useStore.getState().setStatus('That subtitle language is not available here.', true);
      return false;
    }
""",
        "language alias match",
    )
    s = replace_once(
        s,
        "    if (seq !== this.seq) return;\n    if (!cues) {\n",
        "    if (seq !== this.seq) return false;\n    if (!cues) {\n",
        "select cue stale return",
    )
    s = replace_once(
        s,
        """      if (!quiet) {
        useStore.getState().setStatus('Subtitles could not be loaded for this video.', true);
      }
      return;
    }
    this.cues = cues;
""",
        """      if (!quiet) {
        useStore.getState().setStatus('Subtitles could not be loaded for this video.', true);
      }
      return false;
    }
    this.cues = cues;
""",
        "select cue failure return",
    )
    s = replace_once(
        s,
        """    this.cues = cues;
    localStorage.setItem(PREF_KEY, lang);
    if (!quiet) useStore.getState().setStatus('');
    this.start();
  }
""",
        """    this.cues = cues;
    localStorage.setItem(PREF_KEY, track.lang);
    if (!quiet) useStore.getState().setStatus('');
    this.start();
    return true;
  }
""",
        "select success return",
    )
    write(path, s)
    print("   frontend: sticky language fallback added")


def patch_setup(root: Path) -> None:
    path = root / "setup.sh"
    if not path.exists():
        return
    s = path.read_text(encoding="utf-8")
    s = replace_once(
        s,
        'python3 voice-chat-patch.py "$SRC_DIR"\n',
        'python3 voice-chat-patch.py "$SRC_DIR"\n\n'
        'echo "==> اعمال پچ استخراج ناهمزمان زیرنویس (فایلهای بزرگ)"\n'
        'python3 subs-async-patch.py "$SRC_DIR"\n',
        "setup subs-async call",
    )
    write(path, s)
    print("   setup.sh: subs-async patch step added")


def patch_readme(root: Path) -> None:
    path = root / "README.fa.md"
    if not path.exists():
        return
    s = path.read_text(encoding="utf-8")
    s, n = re.subn(
        r"^- اولین انتخاب هر زبان باید کل فایل را بخواند.*$",
        "- اولین انتخاب هر زبان باید کل فایل را بخواند (ممکن است چند دقیقه طول بکشد)؛ فایل با ۱۶ درخواست Range موازی دانلود میشود، استخراج در پسزمینه انجام میشود و وضعیت آن در نوار وضعیت نشان داده میشود. نتیجه در `/tmp/watchsync-subs` کش میشود و بار بعد فوری است.",
        s,
        count=1,
        flags=re.M,
    )
    write(path, s)
    print("   README.fa.md: background subtitle note updated")


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("usage: subs-async-patch.py <path/to/src>")
    root = Path(sys.argv[1])
    patch_main(root / "backend/src/main.rs")
    patch_captions(root / "frontend/src/lib/captions.ts")
    patch_captions_lang(root / "frontend/src/lib/captions.ts")
    patch_setup(root.parent)
    patch_readme(root.parent)


if __name__ == "__main__":
    main()
