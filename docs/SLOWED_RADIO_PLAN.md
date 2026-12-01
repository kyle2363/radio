# Slowed Radio — guest speed/pitch effects on the phone (Checkpoint 14, planned)

Status: **implemented on branch `slowed-radio` November 27, 2026 (14A–14D); emulator-verified, awaiting phone test.** See §14 for what differs from the plan. Builds on connected talk 13A–13D (`docs/CONNECTED_TALK_PLAN.md`), which is merged into `main`. Open questions are in §12.

## 1. Goal

One designated guest (the **effects guest**) can slow the phone's Radio down — slower, lower and with reverb — for a whole guest set, then bring it back to normal. It works connected and offline. The listener always hears the guest say so: **no voice, no effect.** Speech is only ever generated on the desktop, so voice quality stays high; the phone never runs TTS.

## 2. Decisions

| Topic | Decision |
|---|---|
| Voice rule | An effect starts only after a verified opener clip of the effects guest has started playing. No opener → no effect. |
| Voice source | Live desktop clip first; otherwise a stored line from the phone's **line bank** (desktop-voiced, generic, downloaded while connected). |
| Processing | On the phone, applied to the phone's own files. The desktop never renders effected songs for the phone. |
| Presets | Three tape-style presets (§4): **Really slow**, **Slowed**, **Lo-fi**. |
| Length | The whole set, then revert. Set length range is a setting, 4–10 songs (default 4–8). Automatic sets bias low (mostly 4–6); manual runs sit at the top of the range. |
| Talk | Requires Talk to be on. Talk off → no Slowed, no button. |
| Other guests | Wait until a Slowed set or run ends before any takeover. |
| Closing | Live closer → stored closer → silent revert. |
| Skipping the opener | The effect still applies; the closer still plays at the end. |
| Where | Radio only: plain Radio always allowed, feel stations by per-feel toggle. Never Library, playlists, queue or search playback. |
| Feel gate | A per-feel "Allow Slowed" toggle on the phone (default off) plus a master on/off. |
| Guests | `guest_chill` (re-voiced to **The Midnight Confidant**) and one new effects guest voiced by **deep radio voice** (§10); no other guest. |
| Frequency | Its own setting: Off / Rarely / Normal / Often. Plus a manual **Slowed run** (§7). |
| Custom speed | The effect multiplies the listener's speed setting (§4.2). |
| Pause | Pausing keeps the effect; resuming continues it. Leaving Radio stops it immediately, silently. |
| Learning | Skips during an effect do not count toward taste learning; starts, completions and likes do. |
| Display | A simple **"Slowed"** chip on the in-app Now Playing screen only. Not on the mini player, lock screen, notification or widget. |

## 3. How a set runs

```
song ends ─► opener clip (normal speed, no reverb) ─► song 1 (effect) ─► … ─► song N (effect)
                                                                              │
                                     normal-speed songs ◄─ revert ◄─ closer clip (normal speed)
```

1. The phone decides to start an effect set (auto chance §6, or manual §7) at a song boundary in Radio, with the current feel allowed.
2. It picks a preset allowed for that feel, then gets an opener: asks the desktop for a live one if reachable (short timeout, same 3 s insertion margin as talk), otherwise draws from the bank. Nothing available → abandon silently, no effect.
3. The opener plays as a speech item. Once it **starts**, the set is committed (skipping it does not cancel).
4. Every Radio song in the set plays with the effect. Speech items inside the set (other talk, announcements) play at normal speed without reverb.
5. After the last song: closer (live → bank → none), then revert. The revert happens at the closer's start, or at the next song boundary if there is no closer.

## 4. Audio

### 4.1 Presets (tape style)

Speed and pitch move together, like slowing a tape. With equal speed and pitch, Media3's Sonic processor only resamples — no time-stretch artifacts.

| Preset | Speed = pitch | ≈ semitones | Reverb room / damping / wet | Notes |
|---|---|---|---|---|
| Really slow | 0.75 | −5.0 | 0.60 / 0.45 / 0.22 | Heavy, roomy |
| Slowed | 0.85 | −2.8 | 0.40 / 0.50 / 0.12 | Matches desktop Slowed + Reverb |
| Lo-fi | 0.90 | −1.8 | 0.55 / 0.60 / 0.20 | Desktop Night Lo-Fi was −1.0; tape style is cleaner |

Preset choice is weighted: **Slowed 50%, Lo-fi 30%, Really slow 20%** (renormalized over the presets allowed in Tune). Both guests use all three. "Surprise me" uses the same weights.

Preset values live in one shared table (desktop seed rows / portable contract) so desktop and phone agree on names and numbers.

### 4.2 Combining with the listener's speed

The listener's speed keeps pitch; the effect is tape style. Applied together:

`speed = userSpeed × effect`, `pitch = effect`

Example: user 1.10 + Slowed 0.85 → speed 0.935, pitch 0.85. When `userSpeed ≠ 1`, Sonic has to time-stretch for the user part, so quality is the same as today's speed setting. (Decided: multiply.)

### 4.3 Reverb and limiter

- New `SlowedAudioProcessor` (Freeverb, the same algorithm as the desktop's pedalboard/JUCE reverb, plus a −1 dBFS limiter), added beside `NormalizationAudioProcessor` on both the real player and the crossfade tail.
- Bypassed (zero cost) when no effect is active. On revert, the reverb tail is allowed to ring out over at most ~1 s instead of cutting.
- Normalization runs first (attenuation only), then reverb, then limiter, so reverb cannot clip.
- Speed/pitch go through `PlaybackParameters`; the controller already applies them to the player and tail. Speech items switch to 1.0/1.0 and reverb bypass at their boundaries.
- Crossfade between an effected song and the next uses each player's own parameters; the effect never bleeds into a speech item.

### 4.4 Quality check against the desktop

A JVM test renders a short fixture through the phone chain and compares it with a desktop render of the same fixture with the same preset (checked into `.test-runtime/android-fixtures/`): duration ratio, pitch (spectral peak) and reverb decay (RT60 estimate) within tolerances. Expected result: Slowed and Really slow match or beat the desktop (single resample vs. stretch + pitch shift); Lo-fi differs by design (−1.8 vs −1.0 semitones).

## 5. The line bank

Desktop-voiced, generic lines stored on the phone so effects work offline.

| Kind | Per preset | Shared | Total per guest |
|---|---|---|---|
| Opener (auto set) | 12 | — | 36 |
| Opener (manual run) | 8 | — | 24 |
| Mid-set ("still slowed") | — | 10 | 10 |
| Closer | 10 | 12 generic ("back to normal") | 42 |
| **Total** | | | **112** |

- Clips are the existing talk format (AAC `audio/mp4`, ~5–10 s, ~60–120 KB). ~11–13 MB per guest; **cap 30 MB** for the two guests, enforced by the phone.
- Lines must not name songs, artists, times of day or dates.
- Stored in `noBackupFilesDir/slowed_lines`, separate from `TalkCache` (which is cleared at service start and expires clips after 2 hours). Bank lines do not expire.
- Each line is verified (hash, length, MIME) like talk resources. Only files inside the bank dir can become speech items.
- **Variety:** never repeat any of the last 4 lines of the same kind; prefer least-recently-played.
- **Refresh:** while the desktop is reachable and the phone is idle on Wi-Fi/USB, the desktop generates replacements in the background (LLM text → effects guest voice), and the phone swaps out up to 20% of the most-played lines per day. The desktop generates sequentially (ingest rule: no parallel LLM calls).
- **First fill:** the bank is downloaded on first enable; until at least 2 openers and 2 closers per allowed preset exist, offline auto sets do not start (connected sets still can, with live lines).

### 5.1 Pre-rendering and sync

Two kinds of clip, two paths:

| | Bank lines (offline) | Live lines (connected) |
|---|---|---|
| Content | Generic; no songs, times or dates | Can name the last or next song |
| Made | Ahead of time, in the background | On request, during a talk turn |
| Stored on desktop | `data/slowed_lines/` + `slowed_lines` table (survives restart; not the TTS cache, which is cleared at startup) | Existing talk resources, 2 h expiry |
| Stored on phone | `noBackupFilesDir/slowed_lines` + `index.json`, no expiry | Existing `TalkCache` |
| Transfer | Manifest diff + per-line download | Existing talk turn + `/talk/resources/{id}` |

**Desktop pre-rendering (bank).**

1. A `SlowedLineWorker` keeps each guest at its target counts (§5) per kind and preset. It runs only when idle: no talk turn generating, ingest not running, TTS not busy. Strictly one job at a time.
2. One LLM call produces a batch of candidate lines (bank prompt, §13). Each line is checked: word count, a slowed/normal-speed cue is present, no library artist or title, no time/day/date words, not too similar to existing lines (opening words + simple similarity). Rejected lines are dropped; up to 3 batches per gap.
3. Each accepted line is spoken with the guest's voice and speed (`speech_direction.prepare_line`, same as guest intros), then converted with the existing `render_clip` (AAC `audio/mp4`, ≤ 2 MB). The row stores id, guest, kind, preset, text, sha256, bytes, duration, created, retired.
4. The manifest gets a new **revision** whenever lines are added or retired.

**Phone sync (bank).**

1. When the desktop is reachable (app open sync, Radio start, Tune → Slowed opened, or after a talk turn) and the master toggle is on, the phone calls `GET /api/portable/v1/talk/slowed-lines?since=<revision>` (device token).
2. The reply lists added lines (metadata, no audio) and retired ids.
3. The phone downloads missing lines one at a time from `GET …/slowed-lines/{id}`, verifies sha256/length/MIME, writes to a temp file and renames it in. On metered data it downloads at most 5 MB per sync; Wi-Fi/USB has no per-sync limit. The 30 MB cap always applies.
4. Retired lines are deleted unless one is the current or next speech item.
5. The phone reports play counts per line id with the next sync (`POST …/slowed-lines/plays`). The desktop retires up to 20% of a guest's most-played lines per day and the worker makes replacements.
6. Unpairing or switching desktops clears the bank.

**Live lines.** The phone decides to start an automatic set at the **start** of the song before the boundary and asks for the opener in that song's talk turn (`effects: {preset, songs, trigger: "auto"}`), so the desktop has the whole song to write and voice it. If it isn't verified in the cache 3 s before the boundary, the bank is used. Mid-set and closing lines are requested the same way one song ahead. A **manual** run starts right away, so its opener almost always comes from the bank; if the desktop is reachable when Radio starts, it pre-renders one live manual opener per allowed preset (held in the talk cache, 2 h) so a manual run can start with a fresh one.

## 6. Automatic sets

- Setting: **How often** — Off / Rarely / Normal / Often. Always rarer than a normal guest takeover: the per-boundary chance is 20% / 35% / 55% of the current guest takeover rate on the phone (lowered December 1, 2026; desktop seed rows `slowed_chance_*`), with a cooldown of at least 15 songs between sets.
- Eligible boundary: Talk on, Radio active, master toggle on, plain Radio or an allowed feel, no set already running, no other guest set in progress, opener available.
- Set length: drawn from the **Slowed length** range setting (min 4, max adjustable 4–10, default 4–8), biased low: roughly 70% in min..min+2 (4–6 by default), 30% across the rest.
- While a set runs, other guests' takeovers wait; regular talk (callers, monologues, announcements) continues at normal speed.
- In sets of 6+ songs the guest may drop one mid-set line (live or bank) around the middle, about half the time.
- **Connected:** the phone's policy decides; it asks the desktop to start a guest set for the effects guest with `effects: {preset, songs}` (the field reserved in `CONNECTED_TALK_PLAN.md` §4.4). The desktop writes and voices a live opener and closer and counts it in the phone's show (cooldowns, recent personas). If the turn is late or fails, the phone uses the bank.
- **Offline:** the phone runs the set itself from the bank. It does not touch the desktop's show state; nothing is reported later.
- An effects set does not apply a mood/feel shift (separate from guest shifts in 13C).
- **Song picks during a set:** the library has no reliable "slow/chill" signal, so picks during any Slowed set or run come only from feels with "Allow Slowed" on. In a feel station, that feel; in plain Radio, the union of allowed feels' members (offline recommender, scored as usual within that pool). If the pool has too few unplayed songs for the set, the set is shortened to fit (minimum 4) or not started. With Desktop picks on, refill during the set falls back to the phone's recommender with this pool (as feel stations do today).
- A Slowed set counts as that guest's takeover for persona cooldowns.

## 7. Manual Slowed run

A listener-started run.

- **Start:** a "Slow it down" action on the station card (Talk on, Radio, master on, plain Radio or allowed feel). Picks a preset (Really slow / Slowed / Lo-fi / Surprise me).
- **When:** right away — the current song fades out (~2 s), the opener plays, then the next Radio song starts with the effect. The interrupted song is not restarted and the fade-out is not recorded as a skip.
- **Length:** a fixed number drawn from the Slowed length range, biased high (with the default range, mostly 8–10; capped at the range's max).
- **During an automatic set:** "Slow it down" replaces it — the new preset applies and the length starts over. No closer for the replaced set.
- **Mid-run lines:** about every 3–4 songs, sometimes (≈50%), the guest drops a "still slowed" line.
- **Requires a voice:** the action is disabled with "No Slowed lines yet" if neither a live nor a stored manual opener is available.
- **Ends:** run length reached, "Back to normal" action, End/New mix, leaving Radio (silent), switching to a feel that doesn't allow it. Closer rules as in §3.
- **During a run:** automatic sets and other guests' takeovers wait; other talk continues at normal speed.
- **Process death:** not restored (like the sleep timer); Radio comes back normal.

## 8. Settings and UI

- **Radio → Tune → Slowed:** master on/off (default off, needs Talk on), How often, Slowed length (max 4–10, default 8), which presets are allowed, and bank status ("224 lines stored · updated today").
- **Feel detail (`FeelsUi`):** "Allow Slowed" toggle per feel, default off. Plain Radio is always allowed. Stored phone-locally in `radio_shell` SharedPreferences as a set of feel ids (no Room migration; not synced, since feels sync across devices but this is a phone listening preference).
- **Now Playing:** a "Slowed" chip while an effect is active, in the app only. The mini player, lock screen, notification, widget and Quick Settings tile show nothing.
- Speech items keep their existing display (talk titles/transcript).

## 9. Learning and history

- Journal events during an effect carry `effect: "<preset>"`.
- **Skips** with `effect` set are ignored by the offline recommender's skip penalties and skip streak, and by connected tuning.
- Events still sync; the portable event gains an optional `effect` field so the desktop taste model ignores those skips too (older servers ignore unknown fields — their skips will still count until the desktop is updated).
- Starts, completions and likes count as normal (§12 Q6).

## 10. Desktop work

- Seed rows: `slowed_guests` (`guest_chill` plus the new guest), preset table, `slowed_chance_*`, bank sizes.
- Effects guests: `guest_chill` switches its OmniVoice voice from The Moonlit Whisper to **The Midnight Confidant** (this changes chill's voice everywhere, including its normal desktop takeovers; Piper fallback unchanged). A new guest persona uses **deep radio voice** (name and personality still to pick). Voice samples: `.test-runtime/slowed-voice-samples/`. Opener, mid-set and closer prompt templates for auto sets, manual runs and generic closers.
- Takeover hold: while the phone reports a Slowed set/run, the desktop does not pick another guest takeover for that phone context.
- `effects` on mobile talk turns: generate live opener/closer, record the set in the phone's show context.
- Bank routes on the portable API: list (id, kind, preset, guest, hash, length, created) and download, authenticated per device like talk resources; background generation queue with a per-guest target.
- Desktop playback is unchanged; the desktop's existing DJ effects stay as they are.

## 11. Increments

| Part | Deliverable |
|---|---|
| 14A — phone audio | `SlowedAudioProcessor` (Freeverb + limiter), preset table, speed/pitch combination, speech-item bypass, crossfade rules, "Slowed" chip, desktop-comparison test |
| 14B — desktop voice | Effects guest(s), prompts, `effects` on talk turns, bank generation and routes, pytest |
| 14C — phone policy | Settings, per-feel toggle, bank store/refresh/variety, auto sets connected + offline, closer fallbacks, pause/leave rules, skip exclusion + portable `effect` field |
| 14D — manual run | Station card actions, run lifecycle, suppression of auto sets |

### Verification

- **JVM:** preset maths (incl. user speed), set lifecycle (opener skipped, closer missing, pause, leave Radio, feel switched mid-set), voice rule (no opener → no effect), bank variety/cap/verification, skip exclusion, chip visibility policy, quality comparison.
- **Pytest:** effects turns, bank list/download auth, hash/length, generation queue, generic-line constraints, `effect` field ignored by taste model.
- **Instrumented:** effect applied/removed on the real Media3 timeline, speech items at 1.0, crossfade into/out of a set.
- **Phone test list:** airplane mode set from bank end to end; connected set with live lines; skip the opener; pause mid-set and resume; leave Radio mid-set; disallowed feel never gets a set; custom speed + Slowed; Bluetooth and screen-off; chip only in the app; reverb sounds like the desktop.

## 12. Open questions

Decided November 27: plain Radio allowed; multiply speeds; manual runs start right away with occasional mid-run lines; `guest_chill` + one new guest; Talk required; completions count; other guests wait; length 4–10 (default 4–8), auto biased 4–6, manual at the top, auto rarer than a normal guest.

Decided November 27 (second round): manual runs are a fixed length biased to 8–10; the interrupted song is skipped to the next; both guests use all presets weighted Slowed > Lo-fi > Really slow; manual replaces a running auto set with a fresh length; a set counts as the guest's takeover; picks during a set come only from Slowed-enabled feels.

Decided November 27 (third round): `guest_chill` re-voiced to The Midnight Confidant; new guest **The Undertow** (deep radio voice), Slowed sets only, never a normal takeover; bank/live sync design (§5.1) and prompts (§13) approved.

Still open:

1. Preset values may be tuned after listening to the samples (`.test-runtime/slowed-samples/`); the current values in §4.1 stand until then.

## 13. Guests and prompts (approved November 27)

### 13.1 Guests

- **DJ Moonlight** (`guest_chill`): personality unchanged; OmniVoice voice → The Midnight Confidant; `speed_base` 0.87.
- **The Undertow** (`guest_undertow`, new): voice deep radio voice; `speed_base` 0.82; `slot_bias` `{"energy_range": (0.0, 0.5)}`; only appears for Slowed sets (never a normal takeover).

Personality:

> You are The Undertow, a guest DJ with a deep, hypnotic voice who slows the station down. You speak slowly, in short sentences, with room between them. You describe slowing music as sinking, drifting, going under, letting the current take you. You are calm and a little mysterious, never creepy or menacing. You use few words; every line feels like a late-night murmur close to the mic.

### 13.2 Preset descriptions given to the LLM

| Preset | Description |
|---|---|
| Slowed | "a little slower and lower, with a soft echo" |
| Lo-fi | "just a touch slower, warm and hazy" |
| Really slow | "way down, deep and heavy, with lots of space and echo" |

### 13.3 Bank prompt (one call → a batch of generic lines)

```
You are {guest_name}, a guest DJ on a personal radio station.
Your personality: {guest_personality}

Write {count} different short spoken lines for this moment of your slowed set:
{moment}

The effect: {preset_description}

Rules:
- Each line is {min_words}-{max_words} words
- {cue_rule}
- Never name a song, artist, album, time of day, day, date, weather, season or place; these lines are replayed at any time
- Never mention phones, apps, recordings, settings or being an AI
- Every line opens differently; vary rhythm and imagery
- Do not reuse these openings: {existing_openings}
- Plain spoken words only: no quotes, labels, emojis, stage directions or sound effects
Return JSON only: {"lines": ["...", "..."]}
```

| Kind | `{moment}` | Words | `{cue_rule}` |
|---|---|---|---|
| Auto opener | You're taking over for a few songs and slowing every one of them down. | 18–35 | Make it unmistakable that the music is about to slow down |
| Manual opener | The listener just asked for it: the song is fading out and you're slowing the station down for a while. Acknowledge that they asked. | 15–30 | Same |
| Mid-set | You're partway through your slowed set; remind the listener it's still slowed. Keep it very short. | 6–15 | Say the music is still slowed |
| Closer (per preset) | Your slowed set is over; songs go back to normal speed and you hand back to the station. | 12–28 | Make it clear the music is back to normal speed now |
| Generic closer | Same as closer, without describing the effect. | 10–22 | Same |

### 13.4 Live opener (connected)

```
You are {guest_name}, a guest DJ taking over for the next {songs} songs, and you are slowing every one of them down.
Your personality: {guest_personality}

Context:
- Time of day: {greeting}
- Last song that just played: {last_song}
- First song of your slowed set: {next_song}
- The effect: {preset_description}
- Why now: {trigger}

Write an 8-14 second spoken intro (20-35 words).

Rules:
- Make it unmistakable that the music is about to slow down
- You may name the last song or the next song, at most one of them
- Avoid repeating recent openings: {recent_openings}
- Invent no facts about songs or artists
- Sound like yourself, slow and unhurried
- No quotes, no labels, no stage directions; just the spoken words
```

`{trigger}`: "the listener asked for it" (manual) or "you felt the station needed it" (auto).

### 13.5 Live mid-set line

```
You are {guest_name}, partway through your slowed set.
Your personality: {guest_personality}

Context:
- Song that just played (slowed): {last_song}
- Songs left in your set: {songs_left}
- The effect: {preset_description}

Write a 3-5 second line (8-15 words) reminding the listener the music is still slowed.
- You may mention the song that just played
- No quotes, no labels, no stage directions; just the spoken words
```

### 13.6 Live closer

```
You are {guest_name}, ending your slowed set and handing the show back.
Your personality: {guest_personality}

Context:
- Songs you just played slowed: {played_songs}
- Main DJ: {dj_name}
- The effect: {preset_description}

Write a 6-12 second spoken handoff (15-30 words).
- Make it clear the music is going back to normal speed now
- You may mention one track from your set
- Feel like a natural ending, not a formal sign-off
- No quotes, no labels, no stage directions; just the spoken words
```

All live lines go through the same checks as bank lines except the song-name rule (§5.1 step 2), with one retry; a failed check falls back to the bank.

## 14. Implementation notes (November 27, 2026)

Built as planned, with these differences:

- **Bank list is a POST.** `POST /api/portable/v1/talk/slowed-lines` with `{"protocol_version": 1, "since": <revision>}`, because the mobile gateway accepts no query strings on connected routes. Line download (`GET …/slowed-lines/{id}`) and play reports (`POST …/slowed-lines/plays`) are as planned. The list response limit is 256 KB.
- **`effect` needs a capability.** The desktop's sync validation *rejects* unknown event fields, so older desktops would refuse a whole upload. Capabilities now carry `event_effects: true`, and the phone strips `effect` from uploads to desktops without it. Skips with `effect` are not projected into desktop taste (`play_events`/`skip_feedback`); the attempt is still recorded.
- **Bank generation starts on demand.** The desktop's `SlowedLineWorker` wakes when a phone first asks for the bank, then keeps targets filled while idle. It takes the connected-talk generation lock non-blockingly, so it never speaks over a turn.
- **Reverb runs before the tape slow-down** (Media3's Sonic is last in the sink chain). The delay lines are shortened by the rate, so the slowed room matches the desktop's. Measured against pedalboard renders: duration and pitch match; the phone's tails are 8–23% longer, within the test's 30% tolerance.
- **Speed switches per stream.** The processor sees each stream's timeline item at its first buffer and reports it, so speed/pitch change a few milliseconds into the new item and reverb exactly at it.
- **Manual live openers are not pre-rendered.** Manual runs open from the bank (opener_manual, then opener_auto). The "fresh live manual opener when Radio starts" item in §5.1 is still open.
- **Desktop `slowed_chance_*` seed rows are informational.** The phone uses its own 25/50/75% factors of the guest takeover rate (≈ 1 / talk frequency / 3).
- **Fixtures:** `scripts/generate_slowed_fixtures.py` writes the comparison renders and a desktop-encoded `line.m4a` into `.test-runtime/android-fixtures/slowed/` (needs ffmpeg).

