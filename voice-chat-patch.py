#!/usr/bin/env python3
"""Add live WebRTC voice chat to WatchSync.

Signalling rides the existing /ws channel; audio itself goes peer-to-peer
(mesh). The server only relays SDP/ICE JSON and keeps a presence set.
Idempotent: safe to re-run after setup.sh / a fresh upstream clone.
"""

import re
import sys
from pathlib import Path


def replace_once(text: str, old: str, new: str, label: str) -> str:
    # Check `new` first: several anchors are prefixes of their replacement.
    if new in text:
        return text
    if old not in text:
        raise SystemExit(f"{label}: anchor not found")
    return text.replace(old, new, 1)


def write(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")


# ---------------------------------------------------------------- backend ---

def patch_protocol(path: Path) -> None:
    s = path.read_text(encoding="utf-8")
    client_new = """    /// Live voice chat (mesh): join / leave / mute + WebRTC signalling.
    VoiceJoin,
    VoiceLeave,
    VoiceMute {
        muted: bool,
    },
    /// `to` is a stable client_id. `kind` is offer|answer|ice; `data` is JSON.
    VoiceSignal {
        to: String,
        kind: String,
        data: String,
    },
    SyncRequest,
"""
    s = replace_once(s, "    SyncRequest,\n", client_new, "protocol ClientMsg")

    server_new = """    /// Presence update for the room's voice mesh. `peers` is the full list of
    /// participants (used by a joiner to establish its side of the mesh).
    VoiceState {
        client_id: String,
        active: bool,
        muted: bool,
        #[serde(default)]
        peers: Vec<String>,
    },
    /// Signalling relayed only to the addressed client.
    VoiceSignal {
        from: String,
        kind: String,
        data: String,
    },
    /// Response to an explicit `sync_request`.
    SyncSnapshot {
"""
    if "    VoiceState {\n" in s:
        # Already installed: only refresh the serde attribute (older revisions
        # skipped empty peer lists, which made `peers` undefined in the browser).
        s = s.replace(
            '        #[serde(default, skip_serializing_if = "Vec::is_empty")]\n'
            "        peers: Vec<String>,\n",
            "        #[serde(default)]\n        peers: Vec<String>,\n",
        )
    else:
        s = replace_once(
            s,
            "    /// Response to an explicit `sync_request`.\n    SyncSnapshot {\n",
            server_new,
            "protocol ServerMsg",
        )
    write(path, s)
    print("   protocol: voice message types added")


def patch_state(path: Path) -> None:
    s = path.read_text(encoding="utf-8")
    s = replace_once(
        s,
        "    /// Live WebSocket connections, keyed by connection id.\n"
        "    pub connections: HashMap<String, ConnHandle>,\n",
        "    /// Live WebSocket connections, keyed by connection id.\n"
        "    pub connections: HashMap<String, ConnHandle>,\n"
        "    /// client_ids currently in the voice mesh, and their mute flags.\n"
        "    pub voice_users: HashSet<String>,\n"
        "    pub voice_muted: HashSet<String>,\n",
        "state Room fields",
    )
    s = replace_once(
        s,
        "            connections: HashMap::new(),\n            next_seq: 0,\n",
        "            connections: HashMap::new(),\n"
        "            voice_users: HashSet::new(),\n"
        "            voice_muted: HashSet::new(),\n"
        "            next_seq: 0,\n",
        "state Room init",
    )
    methods = """    // ---- live voice chat (presence only; audio is peer-to-peer) ----------

    /// Join the voice mesh. Returns true if this was a new participant.
    pub fn voice_join(&mut self, client_id: &str) -> bool {
        self.voice_muted.remove(client_id);
        self.voice_users.insert(client_id.to_string())
    }

    pub fn voice_leave(&mut self, client_id: &str) -> bool {
        self.voice_muted.remove(client_id);
        self.voice_users.remove(client_id)
    }

    pub fn voice_set_muted(&mut self, client_id: &str, muted: bool) -> bool {
        if !self.voice_users.contains(client_id) {
            return false;
        }
        if muted {
            self.voice_muted.insert(client_id.to_string());
        } else {
            self.voice_muted.remove(client_id);
        }
        true
    }

    pub fn voice_is_muted(&self, client_id: &str) -> bool {
        self.voice_muted.contains(client_id)
    }

    /// Sorted so every client sees the same peer order (stable offer policy).
    pub fn voice_peers(&self) -> Vec<String> {
        let mut ids: Vec<String> = self.voice_users.iter().cloned().collect();
        ids.sort();
        ids
    }

    pub fn set_buffering(&mut self, client_id: &str, buffering: bool) -> BufferOutcome {
"""
    s = replace_once(
        s,
        "    pub fn set_buffering(&mut self, client_id: &str, buffering: bool) -> BufferOutcome {\n",
        methods,
        "state voice methods",
    )
    s = replace_once(
        s,
        "    pub fn remove_user(&mut self, client_id: &str) {\n        self.users.remove(client_id);\n",
        "    pub fn remove_user(&mut self, client_id: &str) {\n"
        "        self.users.remove(client_id);\n"
        "        self.voice_users.remove(client_id);\n"
        "        self.voice_muted.remove(client_id);\n",
        "state remove_user",
    )
    write(path, s)
    print("   state: voice presence tracked")


def patch_ws(path: Path) -> None:
    s = path.read_text(encoding="utf-8")
    s = replace_once(
        s,
        "            ClientMsg::SyncRequest => self.on_sync_request().await,\n",
        "            ClientMsg::VoiceJoin => self.on_voice_join().await,\n"
        "            ClientMsg::VoiceLeave => self.on_voice_leave().await,\n"
        "            ClientMsg::VoiceMute { muted } => self.on_voice_mute(muted).await,\n"
        "            ClientMsg::VoiceSignal { to, kind, data } => {\n"
        "                self.on_voice_signal(to, kind, data).await\n"
        "            }\n"
        "            ClientMsg::SyncRequest => self.on_sync_request().await,\n",
        "ws handle match",
    )

    handlers = """    // ---- live voice chat --------------------------------------------------

    async fn on_voice_join(&mut self) {
        let (Some(room_id), Some(client_id)) = (self.room_id.clone(), self.client_id.clone()) else {
            return;
        };
        let mut rooms = self.state.rooms.write().await;
        let Some(room) = rooms.get_mut(&room_id) else { return };
        room.voice_join(&client_id);
        let msg = voice_state_msg(room, &client_id);
        room.broadcast(&msg);
    }

    async fn on_voice_leave(&mut self) {
        let (Some(room_id), Some(client_id)) = (self.room_id.clone(), self.client_id.clone()) else {
            return;
        };
        let mut rooms = self.state.rooms.write().await;
        let Some(room) = rooms.get_mut(&room_id) else { return };
        room.voice_leave(&client_id);
        let msg = voice_state_msg(room, &client_id);
        room.broadcast(&msg);
    }

    async fn on_voice_mute(&mut self, muted: bool) {
        let (Some(room_id), Some(client_id)) = (self.room_id.clone(), self.client_id.clone()) else {
            return;
        };
        let mut rooms = self.state.rooms.write().await;
        let Some(room) = rooms.get_mut(&room_id) else { return };
        if !room.voice_set_muted(&client_id, muted) {
            return;
        }
        let msg = voice_state_msg(room, &client_id);
        room.broadcast(&msg);
    }

    /// Relay one SDP/ICE blob to a single peer in the same room. Both ends must
    /// be in the voice mesh; the origin is always our own seat id, never a
    /// client-supplied `from`.
    async fn on_voice_signal(&mut self, to: String, kind: String, data: String) {
        if !matches!(kind.as_str(), "offer" | "answer" | "ice")
            || data.is_empty()
            || data.len() > 32_000
        {
            return;
        }
        let (Some(room_id), Some(client_id)) = (self.room_id.clone(), self.client_id.clone()) else {
            return;
        };
        let Some(to) = sanitize_client_id(&to) else { return };
        let rooms = self.state.rooms.read().await;
        let Some(room) = rooms.get(&room_id) else { return };
        if !room.voice_users.contains(&client_id) || !room.voice_users.contains(&to) {
            return;
        }
        let Some(user) = room.users.get(&to) else { return };
        if user.disconnected || user.client_id == client_id {
            return;
        }
        let Some(handle) = room.connections.get(&user.conn_id) else { return };
        let _ = handle.out.try_send(Message::Text(
            ServerMsg::VoiceSignal { from: client_id, kind, data }.to_json(),
        ));
    }

    async fn on_sync_request(&mut self) {
"""
    s = replace_once(
        s,
        "    async fn on_sync_request(&mut self) {\n",
        handlers,
        "ws voice handlers",
    )

    # Leaving the seat must also leave the voice mesh.
    s = replace_once(
        s,
        "        room.mark_disconnected(&client_id);\n"
        "        room.broadcast_state(None); // others immediately see the seat grey out\n",
        "        room.mark_disconnected(&client_id);\n"
        "        if room.voice_leave(&client_id) {\n"
        "            let msg = voice_state_msg(room, &client_id);\n"
        "            room.broadcast(&msg);\n"
        "        }\n"
        "        room.broadcast_state(None); // others immediately see the seat grey out\n",
        "ws cleanup voice",
    )
    s = replace_once(
        s,
        "        room.remove_user(&target);\n        let word = if ban { \"banned\" } else { \"removed\" };\n",
        "        room.remove_user(&target);\n"
        "        if room.voice_leave(&target) {\n"
        "            let msg = voice_state_msg(room, &target);\n"
        "            room.broadcast(&msg);\n"
        "        }\n"
        "        let word = if ban { \"banned\" } else { \"removed\" };\n",
        "ws moderate voice",
    )
    s = replace_once(
        s,
        "        room.remove_user(&client_id);\n        room.system_message(format!(\"{nick} left\"), history_limit);\n",
        "        room.remove_user(&client_id);\n"
        "        if room.voice_leave(&client_id) {\n"
        "            let msg = voice_state_msg(room, &client_id);\n"
        "            room.broadcast(&msg);\n"
        "        }\n"
        "        room.system_message(format!(\"{nick} left\"), history_limit);\n",
        "ws leave voice",
    )

    helper = """fn voice_state_msg(room: &crate::state::Room, client_id: &str) -> ServerMsg {
    ServerMsg::VoiceState {
        client_id: client_id.to_string(),
        active: room.voice_users.contains(client_id),
        muted: room.voice_is_muted(client_id),
        peers: room.voice_peers(),
    }
}

fn err(msg: &str) -> ServerMsg {
"""
    s = replace_once(s, "fn err(msg: &str) -> ServerMsg {\n", helper, "ws voice state helper")
    write(path, s)
    print("   ws: voice signalling relayed")


def patch_main(path: Path) -> None:
    s = path.read_text(encoding="utf-8")
    s = replace_once(
        s,
        '        .route("/api/subtitles", get(subtitles_list))\n',
        '        .route("/api/subtitles", get(subtitles_list))\n'
        '        .route("/api/voice/config", get(voice_config))\n',
        "main voice route",
    )
    handler = """/// ICE servers for the room's peer-to-peer voice chat. STUN is always
/// available; a TURN relay can be configured through env vars without a rebuild.
async fn voice_config() -> impl IntoResponse {
    let env = std::env::var;
    let mut ice_servers = vec![json!({
        "urls": ["stun:stun.l.google.com:19302", "stun:stun1.l.google.com:19302"]
    })];
    let url = env("VOICE_TURN_URL").unwrap_or_default();
    if !url.trim().is_empty() {
        ice_servers.push(json!({
            "urls": url.trim(),
            "username": env("VOICE_TURN_USERNAME").unwrap_or_default(),
            "credential": env("VOICE_TURN_CREDENTIAL").unwrap_or_default(),
        }));
    }
    Json(json!({ "iceServers": ice_servers }))
}

#[derive(Deserialize)]
struct SubtitlesListQuery {
"""
    s = replace_once(
        s,
        "#[derive(Deserialize)]\nstruct SubtitlesListQuery {\n",
        handler,
        "main voice config handler",
    )
    write(path, s)
    print("   main: /api/voice/config added")


# --------------------------------------------------------------- frontend ---

def patch_types(path: Path) -> None:
    s = path.read_text(encoding="utf-8")
    s = replace_once(
        s,
        "  | { type: 'sync_snapshot'; snapshot: Snapshot };\n",
        "  | { type: 'sync_snapshot'; snapshot: Snapshot }\n"
        "  | { type: 'voice_state'; client_id: string; active: boolean; muted: boolean; peers: string[] }\n"
        "  | { type: 'voice_signal'; from: string; kind: 'offer' | 'answer' | 'ice'; data: string };\n",
        "types ServerMsg",
    )
    s = replace_once(
        s,
        "  | { type: 'sync_request' }\n",
        "  | { type: 'voice_join' }\n"
        "  | { type: 'voice_leave' }\n"
        "  | { type: 'voice_mute'; muted: boolean }\n"
        "  | { type: 'voice_signal'; to: string; kind: 'offer' | 'answer' | 'ice'; data: string }\n"
        "  | { type: 'sync_request' }\n",
        "types ClientMsg",
    )
    write(path, s)
    print("   types: voice wire types added")


def patch_store(path: Path) -> None:
    s = path.read_text(encoding="utf-8")
    s = replace_once(
        s,
        "  /** Browser blocked unmuted autoplay; video is playing muted until the viewer\n",
        "  /** Live voice chat: only populated while the mic is joined. Peers holds\n"
        "   *  the other participants' client ids (self is excluded). */\n"
        "  voiceActive: boolean;\n"
        "  voiceMuted: boolean;\n"
        "  voicePeers: string[];\n\n"
        "  /** Browser blocked unmuted autoplay; video is playing muted until the viewer\n",
        "store fields",
    )
    s = replace_once(
        s,
        "  setAutoplayBlocked: (b: boolean) => void;\n",
        "  setVoice: (v: { active?: boolean; muted?: boolean; peers?: string[] }) => void;\n"
        "  setAutoplayBlocked: (b: boolean) => void;\n",
        "store action type",
    )
    s = replace_once(
        s,
        "  autoplayBlocked: false,\n  mediaWarning: null,\n  status: { text: '', warn: false },\n  toast: null,\n",
        "  voiceActive: false,\n  voiceMuted: false,\n  voicePeers: [],\n\n"
        "  autoplayBlocked: false,\n  mediaWarning: null,\n  status: { text: '', warn: false },\n  toast: null,\n",
        "store defaults",
    )
    s = replace_once(
        s,
        "  setAutoplayBlocked: (autoplayBlocked) => set({ autoplayBlocked }),\n",
        "  setVoice: (v) =>\n"
        "    set((s) => ({\n"
        "      voiceActive: v.active ?? s.voiceActive,\n"
        "      voiceMuted: v.muted ?? s.voiceMuted,\n"
        "      voicePeers: v.peers ?? s.voicePeers,\n"
        "    })),\n"
        "  setAutoplayBlocked: (autoplayBlocked) => set({ autoplayBlocked }),\n",
        "store action",
    )
    s = replace_once(
        s,
        "      autoplayBlocked: false,\n      mediaWarning: null,\n      status: { text: '', warn: false },\n    }),\n",
        "      voiceActive: false,\n      voiceMuted: false,\n      voicePeers: [],\n"
        "      autoplayBlocked: false,\n      mediaWarning: null,\n      status: { text: '', warn: false },\n    }),\n",
        "store reset",
    )
    write(path, s)
    print("   store: voice UI state added")


VOICE_TS = r'''// Live room voice chat. Signalling is relayed by the WatchSync WebSocket;
// audio itself travels peer-to-peer via WebRTC (mesh, one PC per other speaker).
// Nothing is recorded or uploaded to the server.

import { useStore } from '../store';
import type { ClientMsg } from '../types';

type SignalKind = 'offer' | 'answer' | 'ice';
type VoiceState = { client_id: string; active: boolean; muted: boolean; peers: string[] };
type VoiceSignal = { from: string; kind: SignalKind; data: string };

const STUN: RTCIceServer[] = [
  { urls: ['stun:stun.l.google.com:19302', 'stun:stun1.l.google.com:19302'] },
];

export class VoiceChat {
  private active = false;
  private muted = false;
  /** Hold Space while muted to talk (push-to-talk), without changing the mute flag. */
  private ptt = false;
  private stream: MediaStream | null = null;
  private pcs = new Map<string, RTCPeerConnection>();
  private audios = new Map<string, HTMLAudioElement>();
  private makingOffer = new Set<string>();
  private pendingIce = new Map<string, RTCIceCandidateInit[]>();
  private ice: RTCIceServer[] = STUN;

  private readonly send: (msg: ClientMsg) => boolean;
  private readonly selfId: () => string;

  constructor(send: (msg: ClientMsg) => boolean, selfId: () => string) {
    this.send = send;
    this.selfId = selfId;
  }

  private publish() {
    useStore.getState().setVoice({
      active: this.active,
      muted: this.muted,
      peers: [...this.pcs.keys()],
    });
  }

  private toast(text: string, warn = false) {
    if (warn) useStore.getState().setStatus(text, true);
    else useStore.getState().showToast(text);
  }

  async toggle() {
    if (this.active) this.leave(true);
    else await this.join();
  }

  async join() {
    if (this.active) return;
    if (!navigator.mediaDevices?.getUserMedia) {
      this.toast('Voice chat needs HTTPS and a browser with WebRTC', true);
      return;
    }
    try {
      this.stream = await navigator.mediaDevices.getUserMedia({
        audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
      });
    } catch {
      this.toast('Microphone permission was denied', true);
      return;
    }
    try {
      const res = await fetch('/api/voice/config');
      if (res.ok) {
        const cfg = (await res.json()) as { iceServers?: RTCIceServer[] };
        if (Array.isArray(cfg.iceServers) && cfg.iceServers.length) this.ice = cfg.iceServers;
      }
    } catch {
      // Keep the public STUN default; voice still works on most networks.
    }
    this.active = true;
    this.muted = false;
    this.ptt = false;
    this.applyMic();
    window.addEventListener('keydown', this.onKeyDown);
    window.addEventListener('keyup', this.onKeyUp);
    this.publish();
    if (!this.send({ type: 'voice_join' })) this.toast('Not connected — voice not started', true);
  }

  leave(notify: boolean) {
    if (!this.active && !this.stream) return;
    if (notify) this.send({ type: 'voice_leave' });
    this.active = false;
    for (const id of [...this.pcs.keys()]) this.closePeer(id);
    for (const audio of this.audios.values()) {
      audio.pause();
      audio.srcObject = null;
      audio.remove();
    }
    this.audios.clear();
    this.stream?.getTracks().forEach((t) => t.stop());
    this.stream = null;
    window.removeEventListener('keydown', this.onKeyDown);
    window.removeEventListener('keyup', this.onKeyUp);
    this.publish();
  }

  /** Used when the WebSocket dies: stop local media, no point signalling. */
  shutdownLocal() {
    this.leave(false);
  }

  toggleMute() {
    if (!this.active) return;
    this.muted = !this.muted;
    this.ptt = false;
    this.applyMic();
    this.send({ type: 'voice_mute', muted: this.muted });
    this.publish();
  }

  private applyMic() {
    const enabled = !this.muted || this.ptt;
    this.stream?.getAudioTracks().forEach((t) => (t.enabled = enabled));
  }

  private readonly onKeyDown = (e: KeyboardEvent) => {
    if (!this.active || e.code !== 'Space' || e.repeat) return;
    const el = e.target as HTMLElement | null;
    const tag = el?.tagName?.toLowerCase();
    if (tag === 'input' || tag === 'textarea' || tag === 'button' || tag === 'a' || el?.isContentEditable) return;
    e.preventDefault();
    this.ptt = true;
    this.applyMic();
  };

  private readonly onKeyUp = (e: KeyboardEvent) => {
    if (e.code !== 'Space') return;
    this.ptt = false;
    this.applyMic();
  };

  /** Server presence update: create/close peers. The lexicographically smaller
   *  client_id always sends the offer, so simultaneous joins cannot glare. */
  onState(msg: VoiceState) {
    const ids = new Set((msg.peers ?? []).filter((id) => id !== msg.client_id));
    if (msg.active) ids.add(msg.client_id);
    for (const id of [...this.pcs.keys()]) if (!ids.has(id)) this.closePeer(id);
    if (!this.active) return;
    const me = this.selfId();
    for (const id of ids) {
      if (id === me) continue;
      this.ensurePeer(id, me < id);
    }
    this.publish();
  }

  async onSignal(msg: VoiceSignal) {
    if (!this.active || !this.stream || msg.from === this.selfId()) return;
    let pc = this.pcs.get(msg.from);
    if (!pc) {
      this.ensurePeer(msg.from, this.selfId() < msg.from);
      pc = this.pcs.get(msg.from);
    }
    if (!pc) return;
    try {
      if (msg.kind === 'ice') {
        const candidate = JSON.parse(msg.data) as RTCIceCandidateInit;
        if (!pc.remoteDescription) {
          const q = this.pendingIce.get(msg.from) ?? [];
          q.push(candidate);
          this.pendingIce.set(msg.from, q);
        } else {
          await pc.addIceCandidate(candidate);
        }
        return;
      }
      const desc = JSON.parse(msg.data) as RTCSessionDescriptionInit;
      if (msg.kind === 'offer') {
        if (this.makingOffer.has(msg.from)) return;
        await pc.setRemoteDescription(desc);
        const queued = this.pendingIce.get(msg.from) ?? [];
        this.pendingIce.delete(msg.from);
        for (const c of queued) await pc.addIceCandidate(c);
        const answer = await pc.createAnswer();
        await pc.setLocalDescription(answer);
        this.send({
          type: 'voice_signal',
          to: msg.from,
          kind: 'answer',
          data: JSON.stringify(pc.localDescription),
        });
      } else {
        await pc.setRemoteDescription(desc);
        const queued = this.pendingIce.get(msg.from) ?? [];
        this.pendingIce.delete(msg.from);
        for (const c of queued) await pc.addIceCandidate(c);
      }
    } catch {
      // Stale/duplicate signals are harmless in a mesh; ignore them.
    }
  }

  private ensurePeer(id: string, initiator: boolean) {
    if (!this.active || !this.stream || this.pcs.has(id)) return;
    const pc = new RTCPeerConnection({ iceServers: this.ice });
    this.pcs.set(id, pc);

    pc.onicecandidate = (e) => {
      if (e.candidate) {
        this.send({
          type: 'voice_signal',
          to: id,
          kind: 'ice',
          data: JSON.stringify(e.candidate.toJSON()),
        });
      }
    };
    pc.ontrack = (e) => {
      if (e.streams[0]) this.attachAudio(id, e.streams[0]);
    };
    pc.onnegotiationneeded = async () => {
      if (!initiator || this.makingOffer.has(id) || pc.signalingState !== 'stable') return;
      this.makingOffer.add(id);
      try {
        const offer = await pc.createOffer();
        await pc.setLocalDescription(offer);
        this.send({
          type: 'voice_signal',
          to: id,
          kind: 'offer',
          data: JSON.stringify(pc.localDescription),
        });
      } catch {
        /* peer went away mid-negotiation */
      } finally {
        this.makingOffer.delete(id);
      }
    };
    pc.onconnectionstatechange = () => {
      if (pc.connectionState === 'failed' && typeof pc.restartIce === 'function') {
        try {
          pc.restartIce();
        } catch {
          /* ignore */
        }
      }
    };
    this.stream.getTracks().forEach((track) => pc.addTrack(track, this.stream!));
    this.publish();
  }

  private attachAudio(id: string, stream: MediaStream) {
    let audio = this.audios.get(id);
    if (!audio) {
      audio = document.createElement('audio');
      audio.autoplay = true;
      audio.setAttribute('playsinline', '');
      audio.style.display = 'none';
      document.body.appendChild(audio);
      this.audios.set(id, audio);
    }
    audio.srcObject = stream;
    void audio.play().catch(() => {
      /* autoplay may need a click; the mic button was one */
    });
  }

  private closePeer(id: string) {
    const pc = this.pcs.get(id);
    if (pc) {
      pc.ontrack = null;
      pc.onicecandidate = null;
      pc.onnegotiationneeded = null;
      pc.onconnectionstatechange = null;
      pc.close();
    }
    this.pcs.delete(id);
    this.pendingIce.delete(id);
    this.makingOffer.delete(id);
    const audio = this.audios.get(id);
    if (audio) {
      audio.pause();
      audio.srcObject = null;
      audio.remove();
    }
    this.audios.delete(id);
    this.publish();
  }
}
'''


def patch_voice_file(root: Path) -> None:
    path = root / "frontend/src/lib/voice.ts"
    # This file is wholly owned by this patch, so refreshing it is safe (and
    # fixes older revisions that used TS parameter properties, which the
    # project's `erasableSyntaxOnly` setting rejects).
    write(path, VOICE_TS)
    print("   voice.ts written")


def patch_client(path: Path) -> None:
    s = path.read_text(encoding="utf-8")
    s = replace_once(
        s,
        "import { captions } from './lib/captions';\n",
        "import { captions } from './lib/captions';\nimport { VoiceChat } from './lib/voice';\n",
        "client voice import",
    )
    s = replace_once(
        s,
        "  clientId = ensureClientId();\n  private socket: Socket | null = null;\n",
        "  clientId = ensureClientId();\n"
        "  /** Live room voice chat (WebRTC mesh over the same signaling socket). */\n"
        "  readonly voice = new VoiceChat(\n"
        "    (msg) => !!this.socket?.send(msg),\n"
        "    () => this.clientId,\n"
        "  );\n"
        "  private socket: Socket | null = null;\n",
        "client voice instance",
    )
    s = replace_once(
        s,
        "    socket.on('pong', (m) => this.onPong(m.client_time));\n",
        "    socket.on('voice_state', (m) => this.voice.onState(m));\n"
        "    socket.on('voice_signal', (m) => void this.voice.onSignal(m));\n"
        "    socket.on('pong', (m) => this.onPong(m.client_time));\n",
        "client voice handlers",
    )
    s = replace_once(
        s,
        "    this.socket?.close();\n    this.socket = null;\n",
        "    this.voice.shutdownLocal();\n    this.socket?.close();\n    this.socket = null;\n",
        "client voice cleanup",
    )
    s = replace_once(
        s,
        "export const client = new WatchSyncClient();\n",
        "export const client = new WatchSyncClient();\n\n"
        "/** Convenience export for toolbar components. */\n"
        "export const voice = client.voice;\n",
        "client voice export",
    )
    write(path, s)
    print("   client: voice controller wired")


def patch_topbar(path: Path) -> None:
    s = path.read_text(encoding="utf-8")
    s = replace_once(
        s,
        "import { client } from '../client';\n",
        "import { client, voice } from '../client';\n",
        "topbar voice import",
    )
    # Remove the earlier single-button revision, if present.
    old_button = (
        "        <button\n"
        "          className={`${iconBtn} ${\n"
        "            voiceActive ? 'border-accent bg-accent text-white' : ''\n"
        "          }`}\n"
        "          aria-label={voiceActive ? 'Leave voice chat' : 'Join voice chat'}\n"
        "          title={\n"
        "            voiceActive\n"
        "              ? `Voice chat · ${Math.max(0, voicePeers.length)} other speaker(s) · Space to talk while muted`\n"
        "              : 'Join voice chat (microphone)'\n"
        "          }\n"
        "          onClick={() => {\n"
        "            if (voiceActive) voice.toggleMute();\n"
        "            else void voice.toggle();\n"
        "          }}\n"
        "          onContextMenu={(e) => {\n"
        "            e.preventDefault();\n"
        "            if (voiceActive) void voice.toggle();\n"
        "          }}\n"
        "        >\n"
        "          {voiceActive ? (voiceMuted ? '🔇' : '🎙️') : '🎤'}\n"
        "        </button>\n"
    )
    s = s.replace(old_button, "", 1)
    s = re.sub(
        r"        /\* voice-chat-patch:start \*/.*?/\* voice-chat-patch:end \*/\n",
        "",
        s,
        flags=re.S,
    )
    buttons = """        {/* voice-chat-patch:start */}
        <button
          className={`${iconBtn} ${voiceActive ? 'border-accent bg-accent text-white' : ''}`}
          aria-label={voiceActive ? 'Leave voice chat' : 'Join voice chat'}
          title={
            voiceActive
              ? `Voice chat · ${Math.max(0, voicePeers.length)} other speaker(s) · click to leave`
              : 'Join voice chat (microphone)'
          }
          onClick={() => void voice.toggle()}
        >
          {voiceActive ? '🎙️' : '🎤'}
        </button>
        {voiceActive && (
          <button
            className={`${iconBtn} ${voiceMuted ? 'border-accent text-accent' : ''}`}
            aria-label={voiceMuted ? 'Unmute microphone' : 'Mute microphone'}
            title={voiceMuted ? 'Unmute microphone (or hold Space to talk)' : 'Mute microphone'}
            onClick={() => voice.toggleMute()}
          >
            {voiceMuted ? '🔇' : '🔊'}
          </button>
        )}
        {/* voice-chat-patch:end */}
"""
    s = replace_once(
        s,
        "        {showPip && (\n",
        buttons + "        {showPip && (\n",
        "topbar voice buttons",
    )
    s = replace_once(
        s,
        "  const registered = useStore((s) => s.registered);\n",
        "  const registered = useStore((s) => s.registered);\n"
        "  const voiceActive = useStore((s) => s.voiceActive);\n"
        "  const voiceMuted = useStore((s) => s.voiceMuted);\n"
        "  const voicePeers = useStore((s) => s.voicePeers);\n",
        "topbar voice state",
    )
    write(path, s)
    print("   TopBar: mic button added")


def patch_room(path: Path) -> None:
    s = path.read_text(encoding="utf-8")
    s = replace_once(
        s,
        "      if (e.key === ' ' && (tag === 'button' || tag === 'a' || tag === 'select')) return;\n",
        "      if (e.key === ' ' && (tag === 'button' || tag === 'a' || tag === 'select')) return;\n"
        "      // While voice chat is joined, Space is push-to-talk (handled by\n"
        "      // lib/voice.ts), not play/pause.\n"
        "      if (e.key === ' ' && useStore.getState().voiceActive) return;\n",
        "room space ptt",
    )
    s = replace_once(
        s,
        "  ['M', 'Mute'],\n",
        "  ['M', 'Mute video'],\n  ['Space (in voice)', 'Push to talk while muted'],\n",
        "room shortcut help",
    )
    write(path, s)
    print("   Room: Space reserved for push-to-talk in voice")


def patch_privacy(path: Path) -> None:
    s = path.read_text(encoding="utf-8")
    # The voice disclosure changes the notice, so refresh its "last updated" stamp.
    s = s.replace("22 نوامبر 2026", "27 نوامبر 2026")
    de = """      <P>
        <strong className="text-text">Sprachchat (optional):</strong> Wenn du das Mikrofon aktivierst, wird deine
        Stimme per WebRTC direkt an die anderen Teilnehmer des Raums übertragen (Peer-to-Peer). Der Server leitet nur
        Verbindungsdaten weiter; er zeichnet keine Tonspuren auf und speichert sie nicht. Die Mikrofonberechtigung
        verwaltet dein Browser und kann jederzeit widerrufen werden. Rechtsgrundlage: Art. 6 Abs. 1 lit. b DSGVO.
      </P>

      <H>5. Speicherung auf deinem Gerät</H>
"""
    en = """      <P>
        <strong className="text-text">Voice chat (optional):</strong> When you enable the microphone, your voice is
        sent directly to the other people in the room over WebRTC (peer-to-peer). The server only relays connection
        data; it never records or stores audio. Your browser manages the microphone permission and you can revoke it
        at any time. Legal basis: Art. 6(1)(b) GDPR.
      </P>

      <H>5. Data stored on your device</H>
"""
    s = replace_once(
        s,
        "      <H>5. Speicherung auf deinem Gerät</H>\n",
        de,
        "privacy de voice",
    )
    s = replace_once(
        s,
        "      <H>5. Data stored on your device</H>\n",
        en,
        "privacy en voice",
    )
    write(path, s)
    print("   Privacy: voice data disclosure added")


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("usage: voice-chat-patch.py <path/to/src>")
    root = Path(sys.argv[1])
    patch_protocol(root / "backend/src/protocol.rs")
    patch_state(root / "backend/src/state.rs")
    patch_ws(root / "backend/src/ws.rs")
    patch_main(root / "backend/src/main.rs")
    patch_types(root / "frontend/src/types.ts")
    patch_store(root / "frontend/src/store.ts")
    patch_voice_file(root)
    patch_client(root / "frontend/src/client.ts")
    patch_topbar(root / "frontend/src/components/TopBar.tsx")
    patch_room(root / "frontend/src/components/Room.tsx")
    patch_privacy(root / "frontend/src/components/Privacy.tsx")


if __name__ == "__main__":
    main()
