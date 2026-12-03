#!/usr/bin/env python3
"""Add embedded ("چسبیده") subtitle support to WatchSync (idempotent).

Direct MKV/MP4 files are remuxed to HLS by the server-side ffmpeg proxy, which
maps only video and audio — any subtitle stream muxed into the container is
dropped before it reaches the browser. This patch exposes those streams through
the existing caption UI:

* backend: ffprobe lists text subtitle streams in a direct media file and
  ffmpeg converts a chosen stream to WebVTT on demand (cached on disk).
* frontend: captions are no longer YouTube-only; a direct file with an
  embedded track auto-selects it (Persian, then English, then the first), and
  cue timing is mapped back to *content* time so a seek-respawn stays in sync.
* nginx: subtitle extraction gets a long read timeout (ffmpeg reads the whole
  source to collect every cue).

Run after cloning the upstream source and before building the images.
"""

import sys
from pathlib import Path

MARKER = "WATCHSYNC_EMBEDDED_SUBS_PATCH"

ROUTE_OLD = '        .route("/api/subtitles/track", get(subtitles_track))\n'
ROUTE_NEW = (
    '        .route("/api/subtitles/track", get(subtitles_track))\n'
    '        .route("/api/subtitles/embedded", get(subtitles_embedded))\n'
)

LIST_ANCHOR = """    let url = q.url.trim();
    if !valid_forward_url(url) {
        return (StatusCode::BAD_REQUEST, Json(json!({ "error": "Invalid URL" }))).into_response();
    }

    let endpoint = format!("{base}/subtitles/list");
"""

LIST_NEW = """    let url = q.url.trim();
    if !valid_forward_url(url) {
        return (StatusCode::BAD_REQUEST, Json(json!({ "error": "Invalid URL" }))).into_response();
    }

    // Direct media files (MKV/MP4/...) carry their subtitles inside the
    // container. yt-dlp cannot extract those, so inspect the file ourselves.
    if is_embedded_probe_url(url) {
        if let Ok(tracks) = probe_embedded_subtitles(&state, url).await {
            return (StatusCode::OK, Json(json!({ "tracks": tracks }))).into_response();
        }
    }

    let endpoint = format!("{base}/subtitles/list");
"""

HELPERS = r'''
// WATCHSYNC_EMBEDDED_SUBS_PATCH ------------------------------------------
// Direct media files keep their subtitle streams inside the container. The
// HLS proxy deliberately maps only video/audio, so expose text subtitle
// streams through the existing caption UI instead of re-encoding the video.

/// File extensions worth probing with ffprobe. HLS is excluded: probing a live
/// playlist can block, and its subtitle tracks already come from the resolver.
fn is_embedded_probe_url(raw: &str) -> bool {
    let lower = raw.to_ascii_lowercase();
    let path = lower.split(['?', '#']).next().unwrap_or(lower.as_str());
    [".mkv", ".mp4", ".m4v", ".mov", ".webm", ".avi", ".ts"]
        .iter()
        .any(|ext| path.ends_with(ext))
}

fn subtitle_lang_ok(lang: &str) -> bool {
    !lang.is_empty()
        && lang.len() <= 32
        && lang
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_')
}

/// List text subtitle streams in a direct media URL. Bitmap subtitles (PGS,
/// DVD, DVB) are skipped: they cannot be represented as WebVTT without OCR.
async fn probe_embedded_subtitles(
    state: &SharedState,
    url: &str,
) -> Result<Vec<serde_json::Value>, String> {
    if !state.config.allow_private_urls && !crate::media::is_public_target(url).await {
        return Err("URL host is not allowed".to_string());
    }
    let output = tokio::time::timeout(
        Duration::from_secs(20),
        tokio::process::Command::new("ffprobe")
            .args([
                "-v",
                "error",
                "-select_streams",
                "s",
                "-show_entries",
                "stream=index,codec_name:stream_tags=language,title",
                "-of",
                "json",
                url,
            ])
            .output(),
    )
    .await
    .map_err(|_| "ffprobe timed out".to_string())?
    .map_err(|e| format!("ffprobe failed: {e}"))?;

    if !output.status.success() {
        return Err(String::from_utf8_lossy(&output.stderr).trim().to_string());
    }

    let parsed: serde_json::Value =
        serde_json::from_slice(&output.stdout).map_err(|e| format!("bad ffprobe output: {e}"))?;
    let streams = parsed["streams"].as_array().cloned().unwrap_or_default();
    let mut tracks = Vec::new();
    let mut used_langs = std::collections::HashSet::new();

    for (n, stream) in streams.iter().enumerate() {
        let codec = stream["codec_name"].as_str().unwrap_or("");
        if matches!(
            codec,
            "hdmv_pgs_subtitle" | "dvd_subtitle" | "dvb_subtitle" | "xsub"
        ) {
            continue;
        }
        let Some(index) = stream["index"].as_u64() else {
            continue;
        };
        let tags = &stream["tags"];
        let raw_lang = tags["language"].as_str().unwrap_or("und").trim();
        let base_lang = if subtitle_lang_ok(raw_lang) {
            raw_lang
        } else {
            "und"
        };
        let mut lang = base_lang.to_string();
        if !used_langs.insert(lang.clone()) {
            lang = format!("{base_lang}-{index}");
            used_langs.insert(lang.clone());
        }
        let title = tags["title"].as_str().unwrap_or("").trim();
        let name = if title.is_empty() {
            if base_lang == "und" {
                format!("Subtitle {}", n + 1)
            } else {
                base_lang.to_string()
            }
        } else {
            title.to_string()
        };

        let mut ser = url::form_urlencoded::Serializer::new(String::new());
        ser.append_pair("url", url);
        ser.append_pair("stream", &index.to_string());
        tracks.push(json!({
            "lang": lang,
            "name": name,
            "kind": "embedded",
            "url": format!("/api/subtitles/embedded?{}", ser.finish()),
        }));
    }

    Ok(tracks)
}

/// Extraction reads the whole remote file (subtitle samples are interleaved),
/// so cache the resulting WebVTT. Keyed by source URL + stream index; a repeat
/// selection is then instant instead of another full download.
fn subs_cache_path(url: &str, stream: u32) -> std::path::PathBuf {
    use std::hash::{Hash, Hasher};
    let mut h = std::collections::hash_map::DefaultHasher::new();
    url.hash(&mut h);
    stream.hash(&mut h);
    std::env::temp_dir()
        .join("watchsync-subs")
        .join(format!("{:016x}.vtt", h.finish()))
}

#[derive(Deserialize)]
struct EmbeddedTrackQuery {
    url: String,
    stream: u32,
}

/// Convert one embedded subtitle stream to WebVTT with ffmpeg. The browser
/// fetches this through the app, so the source URL (and any signed tokens in
/// it) never has to be exposed to the viewer.
async fn subtitles_embedded(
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
    if let Ok(body) = tokio::fs::read(&cache_path).await {
        if !body.is_empty() {
            return (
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
                .into_response();
        }
    }

    let output = tokio::time::timeout(
        Duration::from_secs(300),
        tokio::process::Command::new("ffmpeg")
            .args([
                "-nostdin",
                "-v",
                "error",
                "-protocol_whitelist",
                "file,crypto,data,http,https,tcp,tls,httpproxy",
                "-i",
                url,
                "-map",
                &format!("0:{}", q.stream),
                "-c:s",
                "webvtt",
                "-f",
                "webvtt",
                "-",
            ])
            .output(),
    )
    .await;

    match output {
        Ok(Ok(out)) if out.status.success() => {
            if let Some(dir) = cache_path.parent() {
                if tokio::fs::create_dir_all(dir).await.is_ok() {
                    let _ = tokio::fs::write(&cache_path, &out.stdout).await;
                }
            }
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
                out.stdout,
            )
                .into_response()
        }
        Ok(Ok(out)) => (
            StatusCode::BAD_GATEWAY,
            Json(json!({
                "error": "Subtitle extraction failed",
                "detail": String::from_utf8_lossy(&out.stderr).trim(),
            })),
        )
            .into_response(),
        Ok(Err(e)) => (
            StatusCode::BAD_GATEWAY,
            Json(json!({ "error": format!("ffmpeg failed: {e}") })),
        )
            .into_response(),
        Err(_) => (
            StatusCode::GATEWAY_TIMEOUT,
            Json(json!({ "error": "Subtitle extraction timed out" })),
        )
            .into_response(),
    }
}

'''

TRACK_ANCHOR = """#[derive(Deserialize)]
struct SubtitlesTrackQuery {
"""

# Frontend replacements -----------------------------------------------------

TYPES_OLD = "  kind: 'manual' | 'auto' | 'translated';\n"
TYPES_NEW = "  kind: 'manual' | 'auto' | 'translated' | 'embedded';\n"

CAPTIONS_OLD = "    const src = media && media.kind === 'youtube' && !media.is_live ? media.source : null;\n"
CAPTIONS_NEW = "    const src = media && !media.is_live ? media.source : null;\n"

ROLLING_OLD = "    this.rolling = track?.kind !== 'manual';\n"
ROLLING_NEW = "    this.rolling = track?.kind === 'auto' || track?.kind === 'translated';\n"

CAPTIONS_PREF_OLD = """    const pref = src ? localStorage.getItem(PREF_KEY) : null;
    if (pref) void this.select(pref, true);
  }
"""
CAPTIONS_PREF_NEW = """    const pref = src ? localStorage.getItem(PREF_KEY) : null;
    if (pref) void this.select(pref, true);
    else if (src && /\\.(mkv|mp4|m4v|mov|webm|avi|ts)(?:[?#]|$)/i.test(src)) {
      void this.autoSelect();
    }
  }

  /** Direct files usually carry one or two embedded tracks. Show one
   *  automatically (Persian, then English, then the first) so a soft-sub movie
   *  does not silently play without captions. */
  private async autoSelect() {
    const src = this.source;
    if (!src) return;
    await this.loadTracks();
    if (this.source !== src || useStore.getState().captionLang) return;
    const tracks = useStore.getState().captionTracks ?? [];
    const embedded = tracks.filter((t) => t.kind === 'embedded');
    if (embedded.length === 0) return;
    const pick =
      embedded.find(
        (t) => /^(fa|per|fas)\\b/i.test(t.lang) || /persian|farsi|فارسی/i.test(t.name),
      ) ??
      embedded.find((t) => /^en\\b/i.test(t.lang) || /english/i.test(t.name)) ??
      embedded[0];
    void this.select(pick.lang, false);
  }
"""

MENU_COMMENT_OLD = """/** CC button + language menu, floating over the player surface. Only rendered
 *  for (non-live) YouTube media — that's where the embed hides languages the
 *  watch page offers; other media plays through the HLS proxy without subs. */
"""
MENU_COMMENT_NEW = """/** CC button + language menu, floating over the player surface. Rendered for
 *  every non-live media: YouTube tracks come from the resolver, direct files
 *  expose their embedded text subtitle streams through the backend. */
"""

MENU_GUARD_OLD = "  if (!media || media.kind !== 'youtube' || media.is_live) return null;\n"
MENU_GUARD_NEW = "  if (!media || media.is_live) return null;\n"

MENU_HINT_OLD = "                  hint={t.kind === 'manual' ? undefined : 'auto'}\n"
MENU_HINT_NEW = "                  hint={t.kind === 'embedded' ? 'file' : t.kind === 'manual' ? undefined : 'auto'}\n"

# SyncEngine: expose content-time (stream time + proxy -ss offset) ----------

SYNC_ANCHOR = """  /** content time (server) → local player/stream time. */
  private toStreamTime(contentTime: number) {
"""
SYNC_NEW = """  /** Current playback position in *content* seconds (server timeline). */
  contentTime(): number | null {
    return this.player ? this.toContentTime(this.player.getTime()) : null;
  }

  /** content time (server) → local player/stream time. */
  private toStreamTime(contentTime: number) {
"""

CLIENT_METHOD_ANCHOR = """  /** Reconcile the mounted player with the room's current media + proxy stream.
"""
CLIENT_METHOD_NEW = """  /** Playback position in content seconds (adds the proxy's `-ss` offset),
   *  used by the caption overlay so cues stay aligned after a seek-respawn. */
  contentTime(): number | null {
    return this.sync?.contentTime() ?? null;
  }

  /** Reconcile the mounted player with the room's current media + proxy stream.
"""

TIME_SOURCE_OLD = """// The caption overlay reads playback time straight off whichever player is
// mounted (for YouTube the IFrame API keeps this fresh locally — no bridge
// round-trip per call).
captions.attachTimeSource(() => client.player?.getTime() ?? null);
"""
TIME_SOURCE_NEW = """// The caption overlay needs *content* time: the HLS proxy restarts ffmpeg at a
// seek offset, so raw player time is relative to that offset, not the film.
captions.attachTimeSource(() => client.contentTime());
"""

# nginx: long read timeout for embedded subtitle extraction -----------------

NGINX_ANCHOR = "    # JSON API \u2192 Rust server.\n"

# An exact match for the list endpoint is mandatory: the prefix location below
# ends in a slash, so nginx otherwise answers `/api/subtitles` with a 301 to
# `/api/subtitles/` (and rewrites the scheme to http). The browser follows it,
# the backend sees the wrong path, and the caption menu gets a 404.
NGINX_EXACT = """    # Exact match for the subtitle *list* endpoint (see the prefix location
    # below). Without it nginx 301-redirects /api/subtitles to /api/subtitles/.
    location = /api/subtitles {
        limit_req zone=api burst=20 nodelay;
        limit_conn conn 24;

        proxy_pass http://watchsync-server-int:3000;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;

        proxy_connect_timeout 5s;
        proxy_send_timeout 70s;
        proxy_read_timeout 70s;
    }

"""

NGINX_PREFIX = """    # Embedded subtitle extraction. ffmpeg has to read the whole source file
    # to collect every cue, so this can run for minutes; the /api/ default of
    # 70s would 504 halfway through. Same upstream, longer read timeout.
    location /api/subtitles/ {
        limit_req zone=api burst=20 nodelay;
        limit_conn conn 8;

        proxy_pass http://watchsync-server-int:3000;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;

        proxy_connect_timeout 5s;
        proxy_send_timeout 300s;
        proxy_read_timeout 300s;
    }

    # JSON API \u2192 Rust server.
"""


def replace_once(text: str, old: str, new: str, label: str) -> str:
    # Check `new` first: several anchors are prefixes/suffixes of their own
    # replacement (e.g. a method inserted *before* a comment), so checking
    # `old` first would append a second copy on every re-run.
    if new in text:
        return text
    if old not in text:
        raise SystemExit(f"{label} anchor not found")
    return text.replace(old, new, 1)


def patch_backend(path: Path) -> None:
    source = path.read_text(encoding="utf-8")
    if MARKER in source:
        print("   backend embedded-subtitle patch already applied")
        return
    source = replace_once(source, ROUTE_OLD, ROUTE_NEW, "backend route")
    source = replace_once(source, LIST_ANCHOR, LIST_NEW, "backend subtitles_list")
    source = replace_once(source, TRACK_ANCHOR, HELPERS + TRACK_ANCHOR, "backend track struct")
    path.write_text(source, encoding="utf-8")
    print("   backend embedded-subtitle patch applied")


def patch_frontend(root: Path) -> None:
    types_path = root / "src/types.ts"
    captions_path = root / "src/lib/captions.ts"
    menu_path = root / "src/components/CaptionsMenu.tsx"
    sync_path = root / "src/sync/SyncEngine.ts"
    client_path = root / "src/client.ts"

    types = types_path.read_text(encoding="utf-8")
    types = replace_once(types, TYPES_OLD, TYPES_NEW, "SubtitleTrack.kind")
    types_path.write_text(types, encoding="utf-8")

    captions = captions_path.read_text(encoding="utf-8")
    captions = replace_once(captions, CAPTIONS_OLD, CAPTIONS_NEW, "captions source gate")
    captions = replace_once(captions, ROLLING_OLD, ROLLING_NEW, "captions rolling flag")
    captions = replace_once(captions, CAPTIONS_PREF_OLD, CAPTIONS_PREF_NEW, "captions onMedia")
    captions_path.write_text(captions, encoding="utf-8")

    menu = menu_path.read_text(encoding="utf-8")
    menu = replace_once(menu, MENU_COMMENT_OLD, MENU_COMMENT_NEW, "CaptionsMenu comment")
    menu = replace_once(menu, MENU_GUARD_OLD, MENU_GUARD_NEW, "CaptionsMenu guard")
    menu = replace_once(menu, MENU_HINT_OLD, MENU_HINT_NEW, "CaptionsMenu hint")
    menu_path.write_text(menu, encoding="utf-8")

    sync = sync_path.read_text(encoding="utf-8")
    sync = replace_once(sync, SYNC_ANCHOR, SYNC_NEW, "SyncEngine contentTime")
    sync_path.write_text(sync, encoding="utf-8")

    client = client_path.read_text(encoding="utf-8")
    client = replace_once(client, CLIENT_METHOD_ANCHOR, CLIENT_METHOD_NEW, "Client contentTime")
    client = replace_once(client, TIME_SOURCE_OLD, TIME_SOURCE_NEW, "Client caption time source")
    client_path.write_text(client, encoding="utf-8")

    print("   frontend caption/sync patch applied")


def patch_nginx(path: Path) -> None:
    source = path.read_text(encoding="utf-8")
    if "location /api/subtitles/" not in source:
        source = replace_once(source, NGINX_ANCHOR, NGINX_EXACT + NGINX_PREFIX, "nginx /api/ marker")
        path.write_text(source, encoding="utf-8")
        print("   nginx subtitle timeout configured")
        return
    if "location = /api/subtitles" not in source:
        anchor = "    # Embedded subtitle extraction."
        source = replace_once(source, anchor, NGINX_EXACT + anchor, "nginx subtitle prefix")
        path.write_text(source, encoding="utf-8")
        print("   nginx exact /api/subtitles location added")
        return
    print("   nginx subtitle timeout already configured")


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("usage: subtitle-patch.py <path/to/src>")
    root = Path(sys.argv[1])
    patch_backend(root / "backend/src/main.rs")
    patch_frontend(root / "frontend")
    patch_nginx(root / "frontend/nginx.conf")


if __name__ == "__main__":
    main()
