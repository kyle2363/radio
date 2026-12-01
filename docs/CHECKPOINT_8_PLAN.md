# Checkpoints 8–11 — stats, personal feel, polish, daily use

Status: 8A and 8B phone-accepted November 17, 2026. 8C, 9D–9E, 10 and 11 are merged into `main` (see the "as built" notes below); 8C, 10 and 11 await a phone test and 9D–9E a desktop check. Checkpoint 12 (performance) was dropped November 18, 2026 as not needed; its shipped 12.1–12.2 work (baseline profile, v12 indices) stays. This picks up from
`docs/CHECKPOINT_7_PLAN.md`: 7A playlist sync and 7C sync on open stay there,
and the 7B listening stats work moves here as checkpoint 8.

Each checkpoint (and each lettered part) lands with its own tests and a phone
check list. A passing build is not approval for the next one.

| Checkpoint | Theme | Schema | Depends on |
|---|---|---|---|
| 8A | Record where each play came from | Room v12 | Before 8B, as soon as possible |
| 8B | Stats screen and core charts | none | 8A |
| 8C | Fun stats: Wrapped, milestones, taste map | none | 8B |
| 9A–9E | Personal feel and ranking (grows the desktop energy calibration) | Room v13, desktop additive | 9A–9C phone-accepted November 18, 2026 on `android-9-feel`; 9D–9E implemented on `desktop-9d-9e` |
| 10 | Animation and visual polish | none | — |
| 11 | Day-to-day improvements | none | — |

## 0. Before starting

- Phone-test 7A playlist sync and run `connectedDebugAndroidTest` on a device.
- Commit the uncommitted crossfade, widget, sound/EQ, Artists view and smart
  lists work as its own reviewed change. Crossfade is still listed as deferred
  in `CHECKPOINT_7_PLAN.md`; update that.
- Merge checkpoint 6 into `main`.

### Not doing (decided November 17, 2026)

Mood river chart, generated art for songs without art, haptics, lyrics
auto-scroll/fade, the "Play next" vs "Add to queue" undo snackbar, and
headset/Bluetooth auto-resume.

---

## 8A — Record where each play came from (Room v12)

### Why first

Stats can only show data that was recorded. Every day without this part is
history that can never be filled in afterwards.

### What the journal records today

Each play already produces rows in `local_listening_events`:

| Field | Meaning |
|---|---|
| `kind` | `song_started`, `song_completed`, `song_skipped`, `attempt_stopped`, `song_replayed`, `favorite_changed`, `dislike_changed`, … |
| `occurredAt` | UTC time in milliseconds |
| `listenedMs` | Audible time actually heard (pauses excluded, speed-adjusted) |
| `completion` | Fraction of the song heard (0–1) — also gives the skip point |
| `terminationReason` | `natural_end`, `explicit_navigation`, `late_navigation`, `paused_navigation`, `decoder_error`, … |
| skip `reason` (payload) | `too_intense`, `too_slow`, `too_samey`, `wrong_mood`, `just_skip` |
| `provenance` | Local or synced |

Missing: *where the play came from*. The controller keeps the queue source as a
display label (`source = "Radio"`) but it is never saved.

### New data: `local_play_context` (local only, one row per attempt)

A separate table keyed by `attemptId`, so the synced event format, the server
and existing sync tests do not change. **Never synced.** Written once, when the
attempt audibly starts (`onAudibleStart`).

| Column | Values | What it unlocks |
|---|---|---|
| `attemptId` (PK), `localId` | — | Join to the journal |
| `sourceKind` | `radio`, `playlist`, `smart_list`, `folder`, `artist`, `all_songs`, `search`, `queue_edit`, `restore` | "Where your listening comes from", Radio share, playlist usage |
| `sourceId` | Playlist/folder/smart list ID or artist name; null otherwise | Most-played playlists and folders |
| `stationOrigin` | `StationOrigin` name for Radio plays (`Start`, `Similar`, `Taste`, …) | Which Radio picks you actually finish; tune Radio from evidence |
| `trigger` | `tap` (you chose it), `auto_advance`, `crossfade`, `next`, `previous`, `media_button` (notification, lock screen, headset, car), `widget` | Separates "chosen" from "it was just next"; a chosen song is a stronger taste signal and feeds 9's suggestions |

### Considered and dropped (November 17, 2026)

Output route, volume and volume-ups, seeks and rewind points, pauses, app
visibility, lyrics opened, time zone, shuffle/repeat, sleep timer, crossfade
and normalization state. Location, weather, activity and device names were
never in scope. Consequence: stats use the phone's **current** time zone for
local days and hours, which is only wrong for plays made while travelling.

### Indices (also in v12)

`local_listening_events(kind, occurredAt)` and `(localId, kind)`. Today the
journal is only indexed on `(attemptId, kind)`, so every stats query would scan
the whole table.

### Storage: how much space and how fast it grows

Measured by building the real table layouts in SQLite with 20 000 simulated
plays (realistic UUIDs and event payloads), November 17, 2026:

| What | Per play | Per year at 40 plays/day (~2.5 h) | Per year at 100 plays/day |
|---|---|---|---|
| **Today**: journal + outbox (2 events per play, each payload stored twice) | ~2.5 KB | ~36 MB | ~91 MB |
| 8A indices | ~0.17 KB | ~2.5 MB | ~6 MB |
| 8A context table | ~0.16 KB | ~2.3 MB | ~6 MB |
| **8A total added** | **~0.33 KB (+13%)** | **~5 MB** | **~12 MB** |

Growth is linear with plays and nothing is ever pruned today. 8A itself is
small. The bigger existing cost is that every synced event's full JSON payload
stays in `local_event_outbox` after it is acknowledged (compaction was part of the dropped checkpoint 12).
Desktop events downloaded by sync (`portable_remote_events`) add a similar
amount per desktop play.

### Rules and tests

- Explicit `MIGRATION_11_12`, exported schema, migration test replays v1–v12
  and keeps library, playlists, history and bookmark.
- Old plays have no context row. Source-based charts say "since <8A date>".
- Restoring, preparing, seeking and crossfade pre-roll still never create a
  start (existing rule); a context row exists only for audible starts.
- JVM tests: trigger classification (tap vs auto-advance vs crossfade vs media
  button vs widget). Instrumented: context row written with the start; process
  loss leaves no orphan row.

Phone checks: play from Radio, a playlist and search; skip with the
notification; let a song auto-advance; check the rows (debug export) match.

---

## 8B — Stats screen and core charts

A **Stats** page in **Settings** (decided November 17, 2026) plus a **song
detail** page reachable from any song. Read-only, computed on the phone, no network. Synced remote events count
when present and are labelled "includes desktop".

### Definitions (used everywhere, so numbers agree)

| Term | Definition |
|---|---|
| Play | A `song_started` event (an audible start, never a prepare/restore) |
| Listening time | Sum of `listenedMs` |
| Full listen | Completion ≥ 0.9 or `natural_end` |
| Skip | `song_skipped` (late navigation near the end counts as a full listen, as today) |
| Skip rate | Skips ÷ plays that finished |
| Local day/hour | `occurredAt` in the phone's current time zone |
| Session | Plays separated by less than 30 minutes of silence |
| Streak | Consecutive local days with at least one play of 30 s or more |
| Period | This week / this month / this year / all time, with "previous period" for comparison |

### Screens

1. **Overview** — listening time, plays, distinct songs, full-listen rate, skip
   rate for the chosen period, each with a change vs the previous period.
2. **Listening calendar (heatmap)** — a year grid, one square per day, shaded
   by minutes. Tap a day for its top songs and sessions.
3. **Clock of your day** — a 24-hour radial chart of listening by hour, split
   weekday/weekend, with a label: Early bird, Commuter, Night owl, All-day.
4. **Top lists** — songs, artists, folders and playlists by plays or time.
5. **Streaks** — current and longest streak, plus the longest session.
6. **Where it comes from** (8A) — share of listening by source (Radio,
   playlists, folders, search) and chosen vs auto-advanced.
7. **Radio report** (8A) — how often Radio picks are finished vs skipped, by
   `stationOrigin`. Directly useful for tuning Radio.

### Song detail page

Opened from any song row's menu and from Now Playing:

- Plays, listening time, full-listen rate, first heard, last heard
- A small sparkline of plays per week
- **Skip map**: where in the song you skip (from `completion`), as a strip over
  the duration
- Where it comes from (8A) and time of day you play it
- Your feels for the song once 9 exists, with their history
- Similar songs from catalog vectors (when matched)

### New smart list: Forgotten gems

Songs with strong past signals (liked, or ≥3 full listens with a high
full-listen rate) not played in 60+ days, oldest first. Also offered as a Radio
seed: "Start Radio from forgotten gems".

### Implementation notes

- Aggregate in SQL (grouped by local day/hour), not by loading every event into
  Kotlin. A `StatsRepository` returns small summary objects; the UI only draws.
- Charts drawn with Compose `Canvas` in the checkpoint 6 mood palette. No chart
  library dependency.
- Cache the yearly heatmap per day; recompute today's square only.
- Tests: golden fixture journal with known answers (plays, streaks, sessions,
  skip rates); 50 000-event timing test.

Phone checks: numbers match a few known plays; a day you remember shows up in
the calendar; the screen opens in under a second with full history.

---

## 8C — Fun stats

- **Wrapped cards (weekly, monthly, yearly)** — swipeable full-screen cards:
  total time, top song, top artist, longest streak, "the song you couldn't
  skip", biggest grower (song whose full-listen rate rose most), new
  discoveries, your listening clock label, and (after 9) your top feel. Each
  card can be shared as an image through the Android share sheet (rendered
  locally; nothing uploaded).
- **Milestones** — small one-time notices in the app (not system
  notifications): 1 000th play, 100 hours, a 30-day streak, every song in a
  folder heard, first song played 100 times. Stored as "already shown" flags in
  SharedPreferences.
- **Taste map** — a 2D projection of catalog embeddings (PCA, computed once
  per catalog revision and cached). Every matched song is a dot; songs you play
  glow brighter; tap a dot to play it or start Radio there. After 9, colour
  dots by feel. Unmatched songs are listed as "not on the map".
- **Extra measures** shown on cards and in Overview:
  - *Discovery rate* — share of plays that were a song's first-ever play
  - *Library coverage* — percent of the library ever played
  - *Variety score* — how spread your listening is across artists
    (normalised entropy: 0 = one artist on repeat, 100 = perfectly even)
  - *Loyalty* — share of listening from your top 20 songs
  - *Comeback* — songs back in rotation after 90+ days away

Phone checks: Wrapped for the last week looks right; share image opens in a
messaging app; milestones appear once and never repeat.

8C as built (November 18, 2026, `android-10-11`): `data/FunStats.kt` (measures, Wrapped picks, milestones, `TasteMap`
PCA by power iteration; unit-tested in `FunStatsTest`) and `ui/FunStatsUi.kt`. Wrapped covers This week/month/year
(the Stats periods, so numbers agree) as a full-screen pager; each card shares as a PNG through a cache-only
`FileProvider`. Measures show in a "Your listening style" card; milestones list in Stats and announce once as an in-app
snackbar (`milestones_shown` in `radio_shell`). The taste map uses text-space catalog vectors for matched songs, cached
per catalog revision in the app cache; dots are coloured by each song's strongest personal feel; tap to play or start
Radio there.

---

## 9 — Personal feel and ranking

### The problem

Radio's mood comes from audio analysis: each song gets an energy and valence,
and moods (`chill`, `energetic`, `melancholy`, …) are ranges and cluster
centroids on top. That describes **how a song sounds**, not **how it feels to
you**. A bright, fast song can be your sad song.

### What already exists on the desktop (unfinished)

| Piece | Where | State |
|---|---|---|
| Energy Calibration panel: rate songs **Hot / Warm / Mellow / Cold** (0.875 / 0.625 / 0.375 / 0.125), with example "anchor" songs per bucket | `frontend/src/components/CalibrationPanel.jsx`, `BucketAnchor.jsx`, in Settings | Works; one sample of 20 songs, one per cluster |
| `user_energy`, `user_energy_count`, `user_energy_updated_at` on `songs` | `backend/db/database.py` (`set_user_energy`) | Stored as a **running mean**: never forgets, can't be reviewed |
| Effective energy = 70% audio + 30% you | `song_effective_energy` (`engine/recommendation_service.py`), `get_effective_energy*`, `engine/constellations.py` | Used by desktop Radio |
| Sync | `energy_changed` profile event; `user_energy` in the portable catalog; phone `SharedRadioProfile` and `OfflineRecommender` read it | Phone **receives** it but has no way to set it |
| Admin rating page | `/api/admin/rate-songs` → `data/test_fixtures/energy_ratings.json` | Test-fixture helper, not a user feature |

Gaps: one axis only, absolute buckets only (no comparisons), old ratings never
fade, nothing on the phone, no ranking.

### Decisions (November 17, 2026)

| Question | Decision |
|---|---|
| Relation to desktop calibration | **Grow it.** Energy becomes the first, built-in feel; buckets and comparisons both feed `user_energy`, so existing Radio on both sides improves immediately |
| Vocabulary | **Starter feels you can edit**: rename, recolour, delete, add |
| Radio | **Alongside moods**: "Your feels" stations next to the audio mood buttons, which stay as the fallback |
| Sync | **Both ways**: rate or compare on either device; both Radios use it |
| Suggestions | **Your choice in Settings**: Off / On the song page / After a session (card with 3–5 suggestions). Default: on the song page |
| Ageing | **Recent counts more** (half weight after 6 months), full history kept, plus a **Review old feels** screen |
| Ways to rank | **This-or-that pairs**, **bucket rating**, and **pick a feel, then pick songs** (see "Tagging many songs" below), plus a quick tag from Now Playing |
| Pairing | **Smart pairs**: mostly uncertain pairs among songs you play, some random |

### Model

Two kinds of feel:

- **Scale feels** — every song has a position from low to high. *Energy* is the
  built-in scale feel (cannot be deleted; its value is `user_energy`). More
  scales can be added later (e.g. happy ↔ sad).
- **Tag feels** — a song is in or out (starters below). Songs in a tag are
  also ranked: "how much is this Wind down".

### Starter feels

Chosen from your eight plus suggestions drawn from the library itself (1 910
MP3s: mostly melodic EDM, future bass and NCS releases, synth-pop, indie and
sad-pop; the desktop's most common emotion tags are *melancholic, anthemic,
introspective, nostalgic, euphoric, ethereal, dreamy, longing, hopeful,
romantic, heartbreak, cathartic, bittersweet*). First run shows the whole list
with ticks so you keep only the ones you want; all stay editable.

Each starter has a **cold-start hint** (the desktop's existing LLM
`emotional_tags`/`genre_tags` and audio energy) so its first sprint deck is
sensible before you have tagged anything. Hints only order candidates; they
never tag a song for you.

| Feel | What it means | Cold-start hint |
|---|---|---|
| Hype | Pump-up, turn it up | high energy; *euphoric, explosive, energetic*; hardstyle, dubstep, electro-house |
| Wind down | Calm, end of the day | low energy; *dreamy, intimate*; ambient, lo-fi, downtempo |
| Sad-good | Hurts in a good way | *melancholic, bittersweet, cathartic* |
| Nostalgic | Tied to a time or memory | *nostalgic*; older first-heard dates |
| Focus | Work without distraction | few vocals; ambient, chillstep, lo-fi |
| Drive | Road and commute | *driving*; mid–high energy; synth-pop, progressive house |
| Main character | Walking like you're in a film | *cinematic, empowering, confident* |
| Late night | After midnight | *atmospheric, ethereal, introspective*; your late-night plays |
| **Butterflies** | Love song: crush, new love, being in love | *romantic, passionate, devotional* |
| **Heartache** | The other love song: breakups, missing someone | *heartbreak, longing, yearning, regretful* |
| **Euphoria** | The build and the drop | *euphoric, anthemic, soaring*; future bass, progressive house |
| **Floating** | Dreamy and weightless | *ethereal, dreamy*; chillstep, dream-pop |
| **Epic** | Boss-fight, cinematic, huge | *epic, dramatic, intense*; cinematic electronic |
| **Second wind** | Pick-me-up when you're low | *hopeful, uplifting, resilient, determined* |

The desktop already has an unused `songs.user_tags` field (editable through the
song update API); 9D decides whether to show feels there or retire it.

Each (feel, song) has a **score** (0–1) and a **confidence** computed from:

1. **Bucket ratings** — absolute: Hot/Warm/Mellow/Cold for Energy; for tags,
   "In / Not" (and optionally "Very").
2. **Comparisons** — "A is more *X* than B". Scored with a Bradley–Terry model
   (the maths behind Elo), which turns many small pairwise wins into one
   ordered ranking even if no song has been compared with every other.
3. **Recency weighting** — each rating and comparison weighs less as it ages
   (half weight after 6 months). A song's feel can drift.
4. **Neighbours** — songs with no ratings borrow a low-confidence score from
   their nearest catalog-embedding neighbours that *are* rated. Never shown as
   "your rating"; used only by Radio and the tag picker.

For Energy, whenever the computed score changes meaningfully, the device emits
the existing `energy_changed` event with the new value. Desktop and phone
recommenders keep working unchanged (still the 70/30 blend, which can be
revisited once confidence exists).

### Tagging many songs (the "pick a feel, then songs" problem)

Scrolling thousands of songs is not workable, so the picker narrows first:

1. **Feel sprint (main path).** Pick a feel → a deck of candidates, one at a
   time: **Yes / No / Skip**, with a short preview. Candidates are ranked by:
   closeness to songs already in the feel (embeddings), being played in the
   same sessions as members, matching audio mood for a cold start (e.g. *Wind
   down* starts from low-energy songs), plus some random ones. "No" is saved
   too and makes the next deck sharper. 20 cards ≈ 3–5 minutes.
2. **Bulk add, then prune.** Long-press multi-select in any list, or add a
   whole playlist, folder or artist to a feel; then run a sprint over just
   those songs to remove the misfits.
3. **Filtered picker.** Search, artist/folder filters, "played in the last 30
   days", "not in any feel yet".
4. **While listening.** A feel chip on Now Playing: two taps to tag the current
   song.

### This-or-that

Pick a feel, get rounds of 10 pairs: "Which is more *Wind down*?". Options:
left, right, **can't decide**, and **doesn't fit** (removes it from the feel).
Pairs are chosen where the ranking is least certain (close scores, few
comparisons), favouring songs you play, with ~20% random. Each feel shows a
"ranking settled" percentage, so you can see when more rounds stop mattering.

### Ageing and review

- Song page shows feel history: "Hype since March · Wind down since October".
- **Review old feels**: per feel, songs whose rating hasn't been confirmed in 6+
  months, with Keep / Remove / Re-rank. Nothing is ever hard-deleted from
  history.

### Data and sync

- **Events, not state.** New immutable journal kinds in the existing outbox and
  `/events` exchange (like 7A playlists):
  - `feel_defined` — feel UUID, name, colour, scale/tag, archived (last writer
    wins)
  - `feel_rated` — feel, song, value 0–1 (bucket or In/Not); append-only
  - `feel_compared` — feel, winner, loser, or `tie`; append-only
  Comparisons and ratings are **append-only** (all count, with recency
  weighting), unlike today's last-writer-wins registers. Capabilities advertise
  `feel_schema: 1`; older apps ignore feel events.
- **Android Room v13**: `local_feels` (definitions) and a rebuildable
  `local_song_feel_state` cache (feel, song, score, confidence, member,
  updated). The cache can always be recomputed from the journal.
- **Desktop**: additive tables after a verified backup. Existing
  `user_energy` values migrate as one rating each, weighted by
  `user_energy_count`, dated `user_energy_updated_at`.
- Rules in `backend/portable/feel.py`, mirrored in Kotlin, sharing a golden
  parity fixture (`backend/tests/fixtures/feel_golden.json`), same pattern as
  `portable_golden.json` and `playlist_golden.json`.

### Feel stations in Radio

"Your feels" row next to the mood buttons on both devices. A feel station
scores songs by: your members by rank → neighbours by similarity × confidence →
audio mood fallback. Normal Radio rules (recency, dislikes, Vibe lock) apply.

### Parts

| Part | Delivers |
|---|---|
| 9A | Shared rules (`feel.py` + Kotlin), golden fixture, server events and capabilities, desktop migration of `user_energy` |
| 9B | Phone: feels list (starters, edit), Now Playing chip, Energy bucket rating with anchors, bulk add, feel sprint |
| 9C | Phone: this-or-that rounds, rankings, "settled" %, feel stations in Radio |

9A (`06d5dd1`, `fa98445`), 9B (`de6905e`) and 9C (`92c8227`) were phone-accepted together November 18, 2026. Known gaps carried forward: feel stations ignore a starter's energy hint; the on-air card and pill name the selected feel.

| 9D | Desktop: grow `CalibrationPanel` into a Feels panel (buckets, sprint, pairs), feel stations in desktop Radio |
| 9E | Suggestions (setting: Off / Song page / After session), Review old feels, feel history on the song page |

9D–9E as built (November 18, 2026, `desktop-9d-9e`, desktop only):

- The server authors `feel_defined` / `feel_rated` / `feel_compared` events as device `server` in the shared ledger
  (`backend/feel_service.py`, routes in `backend/feels_api.py`), so phones receive desktop edits on the next sync.
  Starter ids reproduce Android's `UUID.nameUUIDFromBytes("radio-feel:<key>")`.
- Library → **Feels** tab replaces Calibration: feel cards with members and settled %, starter feels, create,
  rename/recolour/archive, Energy buckets (now `feel_rated` events; `songs.user_energy` follows the computed score),
  sprint (Yes/No/Skip), this-or-that (this one / can't decide / doesn't fit), ranking and Review (Keep/Remove/Re-rank).
- **Feel stations**: a "Your feels" row under the mood buttons. The active station (`feel_station` setting) restricts
  desktop retrieval through `allowed_ids` to members by rank plus leaning neighbours; recency, dislikes and Vibe lock
  still apply. An empty or failing station falls back to the whole library.
- **Suggestions** (`feel_suggestions`: off / song_page / after_session; default song_page) need a rated neighbour with
  cosine ≥ 0.75 and a borrowed score ≥ 0.6. **Review** lists members not confirmed for 182.5 days.
- **Song page**: the row menu's "Edit tags" became "Feels & notes" with feel history ("Hype since March 2026") and
  suggestion chips. Decision: `songs.user_tags` is retired from the UI; stored values are kept and still saved.
- Gaps: no desktop previews in sprint/this-or-that (titles only, no audio clip); no bulk add from playlists/folders on
  desktop; the station row loads once per app start.

### Previews (decided November 17, 2026)

Opening a feel sprint or this-or-that **pauses the main music**; leaving the
screen **resumes it** exactly where it was (only if it was playing before).

- Previews play a ~15 s clip starting around 35% into the song (tap the
  scrubber to move). In this-or-that, tapping a side plays that song's clip.
- The playback service owns preview audio, so there is still one owner of
  audio focus and the notification keeps showing the paused main song. The main
  queue, position, shuffle and bookmark are never changed.
- Previews are **never plays**: no journal start, no history, no Radio
  learning, no context row. Tests assert this.
- Process loss or a phone call during a preview leaves the main music paused,
  like any other interruption; it never auto-resumes later.

### Still open

- None. Starter feel colours were settled as light tints from the checkpoint 6 mood palette family
  (`FeelCatalog.starters` on the phone, `feel_service.STARTERS` on the desktop).

---

## 10 — Animation and visual polish

- **Mini-player → Now Playing shared-element transition.** Art, title and
  controls move into place instead of the screen cross-fading
  (`SharedTransitionLayout`).
- **Audio-reactive backdrop.** Drive the Animated backdrop from real loudness
  with a small RMS meter in the audio chain next to
  `NormalizationAudioProcessor` (no `RECORD_AUDIO` permission, unlike
  `Visualizer`). Foreground-only, like today; respects reduced motion.
- **Predictive back** on all screens and sheets, and **spring physics** for
  queue and playlist drag-to-reorder (`Reorder.kt`).
- **Station "tuning" animation** when Radio starts or makes a new mix: a short
  dial sweep and frequency number settling, then the first song.

Tests: semantics tests that the transition leaves one player surface;
reduced-motion setting disables backdrop and tuning animation.

Phone checks: open/close Now Playing repeatedly mid-song with no stutter;
backdrop stops when the screen is off; back gesture previews correctly.

---

## 11 — Day-to-day improvements

- **Play always does something.** When the queue is empty, play from the
  notification, widget, lock screen or headset resumes the bookmark, or starts
  Radio if there is none.
- **Swipe actions on song rows:** right = play next, left = add to queue, with
  a short confirmation chip (no undo snackbar, per the decision above).
- **Quick Settings tile:** play/pause, long-press opens the app; shows the
  current song.
- **App shortcuts** (long-press the launcher icon): Radio, Liked songs, Shuffle
  all, Resume.
- **Search upgrades:** recent searches, typo-tolerant matching on titles and
  filenames, and search inside cached lyrics.
- **Recently heard** — "what was that song?": the last 50 actual starts with
  time, one tap to play again.
- **Sleep timer extras:** "Finish this playlist/album", and an optional nudge
  to set a timer when you start playing after a chosen bedtime.

Phone checks: empty-queue play from a headset; Quick Settings tile from the lock screen; search finds a typo'd title.

10 and 11 as built (November 18, 2026, `android-10-11`). Dropped by decision: the bedtime sleep nudge and lyrics
search (lyrics aren't cached on the phone in practice).

- **Play always does something**: `LocalPlaybackController.onEmptyPlay` — a system/widget/tile/headset Play with nothing
  queued resumes an unconsumed bookmark, else starts Radio. The widget's Play now works with an empty queue. A headset
  press while the app process is dead was added in the November 25 polish: `RadioPlaybackService.onStartCommand` holds
  the media-button press until restoration has made the session, then plays (bookmark, else Radio).
- **Swipe rows** (`SwipeSongRow`): right = Play next, left = Add to queue, existing short confirmation; Library, Artists,
  Search and smart lists.
- **Quick Settings tile** (`PlaybackTile`), **launcher shortcuts** (`res/xml/shortcuts.xml`: Radio, Liked songs,
  Shuffle all, Resume), **search** (`music/SongSearch`: every word must match; one typo for 4+ letters, two for 8+,
  transpositions count once; plain matches first; 8 recent searches), **Recently heard** smart list (last 50 actual
  starts with times, repeats kept), **sleep "Finish <source>"** (`sleepAtQueueEnd`, hidden on air).
- **10**: shared-element mini-player → Now Playing (standard mode art and title; the on-air pill still cross-fades),
  audio-reactive Moving backdrop (`AudioLevel`, metered inside the main normalization processor only while the
  backdrop animates), predictive back preview on screens (`PredictiveBackHandler`; off with reduced motion), spring
  settle and neighbour placement for queue/playlist reorder, `TuningDial` on tuning-in and a short retune on New mix.

---

## Suggested order

1. Section 0 (7A phone test, commit current work, merge 6)
2. **8A** — start recording play sources now
3. 12.1–12.2 benchmark, baseline profile, indices (done; rest of 12 dropped)
4. **8B** stats screen
5. **9A–9C** feel and ranking on the phone (settle the preview question first)
6. **8C** fun stats, **10** polish, **11** daily use (any order)
7. **9D–9E** desktop Feels panel, suggestions, review
