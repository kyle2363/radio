# Checkpoint 13 — connected talk plan

Date: November 19, 2026 (revision 1). Builds on checkpoint 4 connected recommendations ([CONNECTED_RECOMMENDATIONS_PLAN.md](CONNECTED_RECOMMENDATIONS_PLAN.md)), 4.1 tuning ([CONNECTED_TUNING_PLAN.md](CONNECTED_TUNING_PLAN.md)) and 9A–9C feels ([CHECKPOINT_8_PLAN.md](CHECKPOINT_8_PLAN.md)). Replaces the speech rows (5A/5B) of [MOBILE_CONNECTION_PLAN.md](MOBILE_CONNECTION_PLAN.md) §9; checkpoint 5 became lyrics.
Status: **13A, 13B, 13C show shifts and 13D are merged into `main`. The rest of 13C (feel-aware Desktop picks, the "Guests change the feel" control, guest feel picks and `slot_bias`, talk stats, desktop metadata-gaps view) was finished November 27, 2026 on `finish-open-items` (§12). All of it awaits a phone test.** Offline speech is a separate, later decision.

## 1. Goal

Bring the desktop talk show to the phone's connected Radio, sounding as close to the desktop as possible. The desktop stays the source of truth for **what is said and how it sounds**: scripts, personas, voices, segment logic and audio rendering. Tuning any of those on the desktop reaches the phone with no phone release. The phone decides **how much talk it wants** and tells the server what is happening so the show can react.

Decisions (November 19, 2026):

- **Radio mode only**, and only while connected Radio is active. Library, playlist and queue playback never get talk.
- **Both kinds of speech:** short DJ announcements (mood change, skip streak, Vibe lock, wildcard, recovery, periodic intro) and talk segments (caller, DJ monologue, guest takeover intro/outro).
- **The phone has its own show.** Its own song counter, cooldowns and guest takeover; it never continues or disturbs the desktop's show.
- **Separate phone switch.** Talk on the phone is off by default and is not tied to the desktop's `talk_segments_enabled`.
- **Phone tuning with desktop defaults.** Frequency, segment types and guest set length can be set on the phone; anything left unset uses the desktop's current value.
- **Guest feel/mood changes**, with a phone setting for how often guests may do it: None, Rarely, Normal, Often.
- **Shifts happen immediately.** A caller or guest mood/feel change applies when the clip starts and replaces the upcoming Radio picks. A guest's change reverts when the guest set ends.
- **Early requests.** The phone sends the turn as soon as the current song starts, so the server has the whole song to generate.
- **No drift.** The phone reports every clip as played, skipped or missed, and the server's show only advances on those reports.
- **Late clips are thrown away**, never played after a later song.
- **Complete clips play offline.** A fully downloaded, verified clip still plays if the connection drops.
- **Compressed audio** via ffmpeg on the server, loudness-matched to the phone's music, with a phone Quieter / Normal / Louder setting.
- **Talk shows wherever a song title would:** Now Playing, mini-player, notification, lock screen, widget. The lyrics sheet shows the transcript.
- **Talk stats** on the phone.
- **Works on Wi-Fi and mobile data**; no network setting.

### Out of scope

- **DJ effects** (guest-set audio effects on songs). The phone plays its own files. The wire leaves room for them later (§4.4).
- Offline speech generation, pre-generated speech packs and on-device TTS.
- Sharing one show between desktop and phone, or fair GPU scheduling between them. Both are not expected to run at once; the server serves requests in arrival order.
- Syncing talk stats to the desktop.
- Changing the desktop's own talk behaviour or settings.

## 2. How a talk turn works

```mermaid
sequenceDiagram
    participant P as Phone (connected Radio)
    participant S as Server talk service
    P->>S: Song A starts → POST /contexts/{id}/talk (turn: after A, before B, extras)
    S-->>P: job pending (or "no talk this turn")
    S->>S: decide segment → LLM script → TTS → concat → loudnorm → AAC
    P->>S: GET /talk/jobs/{job} (poll with backoff)
    S-->>P: ready + metadata + resource id/sha256/length/expiry
    P->>S: GET /talk/resources/{id} → private cache, verify
    P->>P: insert speech item between A and B
    P->>S: POST /talk/jobs/{job}/outcome (played | skipped | missed | discarded)
```

1. **Song A starts** (an actual start, as defined today). The phone sends a turn describing A, the planned next song B and the context extras (§3.3).
2. **The server decides** using the phone's show state: maybe nothing, maybe an announcement, maybe a talk segment. "Nothing" returns at once.
3. **Generation** runs in the background using the existing announcer, persona and voice code unchanged.
4. **Download and verify** into a bounded private cache. Only then is the clip eligible.
5. **Insert** a speech item into the Media3 timeline right after A, once ready and while A has at least the insertion margin left (default 3 s).
6. **Missed:** if it is not ready by then, or B changes (skip, queue edit, mood change, refill), the job is cancelled and reported `missed` or `discarded`. Music never waits.
7. **Outcome:** when the clip finishes or is skipped, the phone reports it. The server's show state moves only now (§5).

One turn per song gap. If A is skipped before the clip is ready, the turn is discarded and a new turn starts with the next song.

## 3. Phone side

### 3.1 Settings

A **Talk** section in Radio → Tune, next to the Server section from 4.1. Stored in SharedPreferences and sent with each turn.

| Setting | Values | Default |
| --- | --- | --- |
| Talk | On / Off | Off |
| How often | Desktop default, or every 2–10 songs | Desktop default (`talk_frequency`) |
| Callers / Monologues / Guests | Desktop default / On / Off, each | Desktop default |
| Songs per guest set | Desktop default, or 2–8 | Desktop default (`talk_guest_songs_per_set`) |
| Guests change the feel | None / Rarely / Normal / Often | Normal |
| Talk volume | Quieter / Normal / Louder | Normal |
| — | "Use desktop defaults" button | Clears every override except On/Off |

Talk only shows these controls when the server advertises talk (§4.1). When talk is on but unavailable (old server, TTS disabled, disconnected), the Talk section shows the reason in one line and music continues.

### 3.2 Speech in playback

A new internal **speech item** type in the Media3 timeline, separate from songs. The content-URI guard is not relaxed: speech items may only point at the app's private talk cache, and system controllers cannot create them.

| Concern | Speech item behaviour |
| --- | --- |
| Journal / history | Never a song start, completion, skip or replay. Recorded only in talk stats (§3.5). |
| Feedback | Like/dislike disabled while talk plays. |
| Normalization | Song normalization skipped; talk volume gain applied instead (§4.3). |
| Skip | Ends the clip and goes to the next song; reported `skipped` with heard seconds. |
| Previous | Goes back to the song before the clip; the clip is not replayed. |
| Seek | Allowed inside the clip. |
| Queue view | Shown as a talk row (persona names, type), removable like a song. Removing it reports `discarded`. |
| Snapshot / restore | Never bookmarked. Restoration lands paused on the next song and never replays talk. |
| Display | Title e.g. "Mike on the line", artist "DJ · Talk", segment-type art placeholder, everywhere a song title shows: Now Playing, mini-player, notification, lock screen, widget, QS tile label. |
| Lyrics sheet | Shows the transcript: speaker name + line, from the job metadata. |
| Sleep timer, timed | Fades whatever is playing, talk included. |
| Sleep timer, stop at end of song | If a clip is queued after the last song, the song ends without a fade, the clip plays, and the clip fades out over its last 10 s (or its whole length if shorter). |
| Process death | The clip is gone; the turn is reported `missed` on next connect if the job is still open, otherwise it expires. |

### 3.3 Context extras sent with each turn

Already in the connected context: mood, exploration, Vibe lock song, recent outcomes, recent plays, tuning. Added for talk:

| Field | Source | Notes |
| --- | --- | --- |
| `feel` | Active feel station id and name, or null | Also lets guests pick a feel (§5.3) |
| `feels` | Up to 24 active feels (id, name) | Choices for guests; archived feels and Energy excluded |
| `skip_streak` | Current consecutive song skips | |
| `session_feedback` | Songs liked/disliked this Radio session (catalog id or filename title, liked/disliked) | Max 10, newest first |
| `next_song` | Catalog id, or `{title, source: "filename"}` for unmatched songs | Filename title uses the same label the Library shows |
| `milestones` | Stats milestones hit since the previous turn (8C ids + display text) | Each sent once |
| `next_song_history` | Local play count, days since last heard | Server turns these into "a favourite" / "haven't heard this in ages" hints using desktop-tunable thresholds |
| `local_time` | Phone local time and weekday | Used instead of the server clock for greetings |
| `session_minutes`, `session_songs` | Since the Radio session started | Matches the desktop's session context |
| `talk` | The settings from §3.1 that are not "desktop default" | Absent fields = desktop value |

### 3.4 Mood and feel shifts

Segments may carry a `shift` (§4.2). The phone applies it **when the clip starts playing**, never on download:

1. Set the mood and/or feel station as if the listener had chosen it.
2. Remove the unplayed Radio picks after the current item and refill from the new mood/feel (the existing connected refill path; manual queue additions stay).
3. For a guest shift, remember what the listener had before the guest set. When the guest **outro starts** (or the set ends without a played outro), restore it and refill again.
4. If the listener changes mood or feel themselves during a guest set, their choice wins and nothing is restored.
5. Caller shifts are not reverted.

A shift from a skipped clip still applies if the clip had started; a missed or discarded clip applies nothing.

### 3.5 Talk stats

New Room table `LocalTalkEvent` (schema v13 → v14, additive, exported schema committed): job id, segment type, personas, started at, seconds heard, clip length, outcome. Not synced.

Stats screen gets a **Talk** card: minutes of talk heard, segments by type, most-heard caller and guest, talk skip rate, feel changes guests made. Optional Wrapped card "Your radio friends" if the 8C card pipeline makes it cheap.

## 4. Wire (additive)

### 4.1 Capability

`GET /capabilities` adds:

```json
"connected_talk": { "available": true, "reason": null, "segment_types": ["caller", "dj_monologue", "guest_takeover"], "announcements": true, "max_clip_seconds": 180 }
```

`native_speech_generation` stays false (that name belongs to the old reference contract). `available: false` with a reason when TTS is disabled, no engine is loaded, or the chat LLM is unreachable. Unknown segment types are allowed in later servers; the phone only needs the display metadata.

### 4.2 Endpoints

All under `/api/portable/v1`, authenticated like connected recommendations, owning device and context only. Reuses the gateway's admission/deadline machinery from `mobile_recommendations.py`.

| Route | Purpose |
| --- | --- |
| `POST /contexts/{id}/talk` | Start a turn. Body: `turn_id` (phone-chosen, idempotent), `after_song`, `next_song`, extras (§3.3). Reply: `{ "job_id", "state": "pending" }` or `{ "state": "none" }`. A new turn for the same context cancels the previous open job. |
| `GET /talk/jobs/{job}` | `pending` / `ready` / `none` / `failed`. When ready: segment metadata + resource. |
| `GET /talk/resources/{rid}` (+ `HEAD`) | AAC bytes (≤ 2 MB). The gateway still refuses `Range`, so the phone downloads whole clips. |
| `POST /talk/jobs/{job}/outcome` | `played` / `skipped` (with `heard_s`) / `missed` / `discarded`. Idempotent. |

Ready metadata:

```json
{
  "kind": "talk", "segment_type": "caller",
  "title": "Mike on the line", "speakers": [{"id": "dj", "name": "DJ"}, {"id": "caller_mike", "name": "Mike"}],
  "transcript": [{"speaker": "dj", "text": "..."}, {"speaker": "caller_mike", "text": "..."}],
  "duration_ms": 41230,
  "shift": { "mood": "energetic", "feel": null, "restore_at_end": false },
  "guest_set": null,
  "resource": { "id": "...", "sha256": "...", "byte_length": 331264, "mime": "audio/mp4", "expires_at": 1795000000 }
}
```

- `kind` is `announcement` or `talk`. `segment_type` is display-only on the phone.
- `guest_set` on a guest intro: `{ "persona": "...", "songs": 4 }`; on an outro: `{ "ends": true }`.
- `shift.restore_at_end: true` marks a guest shift.
- Clips expire after 2 hours; expired clips are deleted from the phone cache and never played.

### 4.3 Audio

Server pipeline after the existing `_concatenate_wavs`: ffmpeg `loudnorm` to **−10 LUFS integrated, −1 dBTP**, then AAC-LC mono 64 kbps in MP4. Rendering hotter than the −14 LUFS music reference keeps the phone attenuate-only:

| Talk volume | Phone gain | Result |
| --- | --- | --- |
| Louder | 0 dB | −10 LUFS |
| Normal | −4 dB | −14 LUFS, matches normalized music |
| Quieter | −8 dB | −18 LUFS |

The gain is applied to speech items whether or not music normalization is on.

### 4.4 Room for DJ effects later

Song effects stay desktop-only. A later revision may add `effects: { preset, songs }` to `guest_set` and a phone-side processor; v1 phones ignore unknown fields in job metadata.

## 5. Server side

New `backend/mobile_talk.py` (service) and routes in `mobile_gateway.py`. It never touches the desktop queue, playback sessions or `play_events`.

### 5.1 Show state per phone context

Each mobile context owns a `new_talk_context()` and `new_announcement_context()` from `engine/session_context.py`, so segment selection, persona cooldowns, monologue/caller variety and guest takeover reuse the desktop code unchanged.

Settings resolve per turn: phone override if present, else the desktop `settings` value **read fresh**, so desktop tuning applies on the next turn. Personas, voices, prompts and engine choice always come from the desktop.

### 5.2 Drift rules

Generation is **provisional**. The talk context is snapshotted before a decision and committed or rolled back on the outcome:

| Outcome | Show state |
| --- | --- |
| `played` | Committed: counter reset, cooldowns/recent lists updated, guest set starts or ends. |
| `skipped` (clip started) | Committed, same as played. Shifts were already applied on the phone. |
| `missed` / `discarded` / no report before expiry | Rolled back to the snapshot. A missed guest intro does not start a takeover; a missed outro still ends the set. |

The song counter and guest `songs_remaining` advance only from actual song starts the phone reports (the turn's `after_song`), never from generation or rebuilds — the same rule the desktop follows (`increment` only from `on_song_started`). Turns are ordered by `turn_id`; a stale turn is rejected.

### 5.3 Guest and caller shifts

- **Callers** in `influences_queue` mode already produce `mood_shift`/`energy_direction`; these map to `shift.mood`.
- **Guests** may pick a mood or one of the phone's `feels`. The phone's "Guests change the feel" setting sets the chance a guest set makes a change: None 0, Rarely 0.2, Normal 0.5, Often 0.85 (desktop-tunable seed rows `talk_guest_shift_chance_*`). The guest prompt receives the feel names so the intro can mention the choice.
- A guest's persona `slot_bias` applies to the phone's connected recommendations during the set, through the context.

### 5.4 Song references

Catalog songs use catalog artist/title. Unmatched songs use the phone's filename title and the prompt is told the title may be rough. Songs with missing or empty artist/title (catalog or filename) are appended to `data/logs/talk_metadata_gaps.jsonl` (catalog id or filename title, field missing, first seen) for the listener to fix — see §8.

### 5.5 Announcements vs talk

At most one clip per song gap. Precedence follows the desktop's existing interaction between announcements and talk segments in `QueueManager`; confirm the exact rule during 13A and copy it rather than inventing a new one.

## 6. Parts

| Part | Delivers |
| --- | --- |
| 13A — server | `mobile_talk.py`, capability, four routes, per-context show state with commit/rollback, settings resolution, context extras, ffmpeg loudnorm + AAC, metadata-gap log, cancellation of superseded jobs. Pytest with a fake TTS/LLM. |
| 13B — phone playback | Speech item type, private cache with verification and expiry, turn scheduler with insertion margin, outcome reporting, display everywhere titles show, transcript in lyrics sheet, sleep-timer rules, Talk settings, unavailable states. |
| 13C — show effects and stats | Caller/guest shifts with refill and guest revert, "Guests change the feel" setting, `LocalTalkEvent` (Room v14) and the Talk stats card. |

Each part ends with an installable build, verification summary and a short phone test list. 13B needs 13A; 13C needs both.

## 7. Verification

**Backend (pytest, isolated data dir, fake engines):** settings resolution (override vs live desktop value), commit/rollback for every outcome, counter advances only on reported starts, stale and duplicate turns, guest set lifecycle including missed intro/outro, shift chances, ownership/auth, resource hash/length/expiry/range, superseded job cancellation, metadata-gap logging, no writes to `play_events`/`queue_history`.

**Android unit:** scheduler deadlines and insertion margin, turn supersession on skip/queue change, shift apply/revert rules including listener override, talk volume gain table, extras assembly (filename titles, milestones sent once, session feedback bounds).

**Android instrumented:** speech item never journaled or bookmarked, restore lands on the next song paused, skip/previous/seek on talk, normalization bypass, stop-at-end-of-song with a trailing clip, notification/widget metadata, migration v13 → v14 replaying all exported schemas.

**Phone test list (per part):** talk over Bluetooth and screen-off, caller and guest sets end to end, skip mid-clip, mood shift replaces upcoming songs, guest revert, turn talk off mid-clip, airplane mode with a clip already downloaded, mobile data, sleep timer stop-at-end with talk, desktop persona/voice edit shows up on the next turn with no phone change.

## 8. TODOs and open items

- **Missing metadata.** Desktop Settings → Talk → "Songs the DJ couldn't name" lists the open entries from `data/logs/talk_metadata_gaps.jsonl` (§12); review it after phone testing.
- **DJ effects on the phone** — later (§4.4).
- **Feel stations with connected Radio.** Done in §12: the feel is sent to the desktop recommender, with the phone's own picks as the fallback.
- **Announcement/talk precedence** — done: a talk segment suppresses the announcement for that gap, as `QueueManager` does (`test_talk_segment_suppresses_the_announcement`).
- **GPU contention** with simultaneous desktop talk is accepted as unhandled.
- **Insertion margin** of 3 s is a starting value; tune on the phone.

## 9. Implementation notes (13A + 13B, November 19, 2026)

**Server (`backend/mobile_talk.py`, routes in `mobile_gateway.py`).**

- Turn body adds `turn_seq` (monotonic integer) next to the idempotent `turn_id`. Stale turns (409 `stale_turn`) are ordered by `turn_seq`. Song references are `{"song_id"}` for catalog songs or `{"title","source":"filename"}`, with an optional `slot` (e.g. `wildcard`). `recent_songs` (up to 5) feeds the prompts' recent-song context.
- Show state per context: the talk and announcement namespaces' mutable fields are kept as a committed snapshot. Each turn commits the song start (counter +1, guest `songs_remaining` −1, skip tracker) right away, then generates against a copy. Played/skipped commits the copy; missed/discarded/superseded/expired leaves the committed state, except that a due guest outro still ends the set. A turn that produces no clip commits its decision immediately.
- Precedence copied from `QueueManager`: a talk segment suppresses the announcement; announcement triggers follow skip streak > mood change > wildcard > recovery > radio intro, with the desktop's `radio_intro_frequency` and `announcement_interval`.
- Prompts are unchanged. The phone's extras reach the LLM as a short "Listener context" block appended by a wrapper around the namespace's chat provider; the phone's local time replaces the server clock inside the namespaces. Favourite / long-absence hints use new seed rows `talk_favourite_play_count` (10) and `talk_long_absence_days` (60).
- Unmatched songs are described as "<title> (rough title from a filename)". Metadata gaps are appended once per (song, field) to `data/logs/talk_metadata_gaps.jsonl`.
- Audio: fade-in + `_concatenate_wavs`, then ffmpeg `loudnorm=I=-10:TP=-1:LRA=11`, AAC-LC mono 64 kbps MP4, capped at 180 s. ffmpeg comes from `PATH` or `RADIO_FFMPEG`; `connected_talk.available` is false with `ffmpeg_missing` when absent. A manual check measured −9.9 LUFS.
- Generation runs on one background worker (arrival order). Clips live in `data/mobile_talk/` and expire after 2 hours. `forget_device` drops shows, jobs and clips.
- Guest `slot_bias` on connected recommendations and guest feel/mood shifts remain 13C.

**Phone.**

- `recommendation/ConnectedTalk.kt`: settings, capability, metadata parsing, `TalkPolicy` (3 s margin, poll backoff, stop-fade), turn wire, verified private `TalkCache` (`noBackupFilesDir/talk_clips`, cleared at service start), `ConnectedTalkSource`.
- `playback/TalkCoordinator.kt` (service): one turn per actual Radio song start once Desktop picks has a context; outcomes are reported under the same lock as turns so they reach the server first; an unreported job id is kept in `radio_talk` prefs and reported `missed` after process death.
- `LocalPlaybackController`: speech items have media id `talk:<job>`, live only in the Media3 timeline (never in `queue`/`playOrder`), are never journaled or bookmarked, get the talk gain instead of song normalization, never crossfade, and leave the timeline as soon as playback moves past them. Insertion is refused with shuffle or repeat-one on.
- A queued clip is discarded when the next song changes, the queue is edited (play next, move), Radio stops, or Talk/Desktop picks is turned off.
- UI: Talk section under Desktop picks in Radio → Tune; talk Now Playing with a transcript sheet (instead of the lyrics sheet), talk mini-player, queue row, widget and QS tile titles; notification and lock screen come from the speech item's Media3 metadata.
- Not done in 13B: milestones in the turn extras (the wire and `MilestoneOutbox` exist; hooking 8C milestone detection is left), talk stats and shifts (13C).

## 10. Show realism and shifts (November 21, 2026)

- **Pauses between speakers.** `voice_manager._concatenate_wavs` inserts randomized silence between lines (`talk_pauses`), on top of each line's 0.25 s pad: 250–750 ms between ordinary replies (15% get an extra 400–800 ms "thinking" beat) and 600–1200 ms at the first and last boundaries, where the DJ hands to a caller and takes the mic back. Desktop talk uses the same join, so it gets the same pacing.
- **Lead-in.** Phone clips start with 300–900 ms of silence so the DJ doesn't jump in on the song's last note.
- **Guest shifts.** A guest intro carries `shift: {mood, feel: null, restore_at_end: true}` with the chance from `talk_guest_shift` (seed row, `normal`; phone override `guest_shift`): none 0, rarely 0.2, normal 0.5, often 0.85. The mood is the one nearest the guest persona's `slot_bias` energy/valence midpoint (`discovery` for wildcard/explore-only guests). No guest shift in `narrative_only` caller mode.
- **Phone (`TalkShiftPolicy`, `TalkCoordinator`).** When a clip with a shift starts playing, the phone switches the mood (and feel, when it names an active one) and replaces Radio's upcoming picks. While a clip plays, the song it introduces stays — the DJ already announced it — and only what follows is replaced; songs the listener added stay. A guest's change is remembered in `radio_talk` prefs and reverts when the outro starts, when the outro is missed or discarded, or when talk stops; if the listener picked a different mood or feel during the set, theirs wins and nothing is restored. Caller shifts are not reverted.
- **Not done then; finished in §12.** No instrumented test covers the shift on a device yet.

## 11. Talk without Desktop picks — 13D (November 22, 2026)

Decisions: talk and DJ announcements play in the phone's own Radio and feel stations with Desktop picks off; the desktop still writes and voices every clip, so it must be reachable. Library, playlists and the queue still get no talk. Shifts refill from the phone's recommender. No toast or notification when the desktop is unreachable; a subtle chip on the station card shows it.

- **Server.** No new route: the existing `POST /contexts` already accepts a minimal body (mood, exploration, empty `recent`) with no availability upload. A talk turn now counts as activity on its context (`MobileTalk.recommendations_owned(touch=True)`), so a talk-only context and its show don't idle out after 30 minutes between songs.
- **Phone, `ConnectedRadioSource.talkContext`.** Returns Desktop picks' context when there is one; otherwise creates the minimal context. Desktop picks later patches that same context, so the show carries on. Turning Desktop picks off keeps the desktop's talk capability. `reachable` follows every capability probe, recommendation call and talk turn.
- **Phone, `TalkCoordinator`.** Turns run whenever Talk is on and Radio (including a feel station) is active; Desktop picks off no longer stops talk. With Desktop picks on it waits up to 20 s for that context, then falls back to a talk-only one. Turning Talk on probes the desktop so Tune shows its controls.
- **Shifts.** `RadioRepository.refill` already uses the phone's recommender when no Desktop picks set is held, so caller and guest shifts and guest revert work unchanged.
- **UI.** Tune → Talk needs only pairing. A small `ServerChip` ("Desktop", green dot / "Desktop offline", dimmed) sits beside the station's start line while Desktop picks or Talk is on.
- **Verification.** Pytest `test_talk_turns_keep_a_talk_only_context_alive`; JVM tests for talk-only context creation, reuse, recreation after loss, Desktop picks patching it, permission/unreachable, capability kept when Desktop picks turns off, and the chip policy. Instrumented tests not run (no device).
- **Phone test list.** Desktop picks off + Talk on: talk in plain Radio and in a feel station; caller/guest mood shift replaces upcoming songs and the guest change reverts; chip green, then dims when the desktop is closed while music continues; turning Desktop picks on mid-session keeps the same show (no repeated intro); Library playback gets no talk.

## 12. Finishing 13C (November 27, 2026, `finish-open-items`)

- **Feel-aware Desktop picks.** The server advertises `connected_feels`; only then does the phone add `feel_id` to its context. `MobileRecommendations` narrows availability to the feel's desktop station songs and reports `applied.feel` = `on`, `unavailable` (unknown feel or no overlap, whole availability used) or `off`. The phone's held set carries the feel in its fence; a feel station refills from Desktop picks only when `ConnectedPolicy.servesFeel` (same feel, `applied.feel == "on"`), otherwise from its own recommender.
- **Guest slot bias.** `MobileTalk.guest_slot_bias` returns the committed guest set's persona `slot_bias` for the context; the gateway wires it into connected recommendations, so a guest set shapes Desktop picks the way it shapes desktop rebuilds.
- **Guest feel picks.** In a feel station, a guest's shift names another of the phone's feels, the one whose desktop songs' mean energy/valence is nearest the guest's lean (random when the guest has none); in plain Radio it stays a mood shift. The prompt is not told the feel yet.
- **Phone control.** Radio → Tune → Talk → "Guests change the feel": Desktop / None / Rarely / Normal / Often (`guest_shift` override; Desktop = the desktop's `talk_guest_shift`, Normal by default).
- **Talk stats.** Room v14 `local_talk_events` (migration `13→14`, exported schema), one row per clip that reached the player with outcome, heard time, the non-DJ voice and any change it made. Stats → **Talk** card (time, segments, skip rate, by type, most-heard caller and guest, guest changes) and a Wrapped **Your radio friends** card when talk was heard in the period. Not synced; never song history.
- **Desktop metadata gaps.** `GET /api/talk/metadata-gaps` (`mobile_talk.metadata_gaps`) lists catalog songs whose artist/title is still empty (fixed songs drop off) and phone-only filename titles. Desktop Settings → Talk shows them with inline artist/title fields that use the normal song metadata update (tags and file name change, as in the song editor).
- **Verification.** Pytest: feel narrowing/reporting, feel id validation, guest bias in slot allocation, guest feel choice, plain-Radio mood shift, committed guest bias, metadata gaps. JVM: feel sent only when advertised, applied feel parsing, feel in the fence, `servesFeel`, guest shift setting, `TalkStatsTest`. Instrumented: v13 migration case added.
- **Phone test list.** Feel station + Desktop picks: picks stay inside the feel (Server AI reasons) and fall back quietly for a feel the desktop lacks; a guest set in a feel station switches feel and reverts at the outro; guest control None stops changes; Stats shows a Talk card after a few clips; Wrapped shows Your radio friends.
