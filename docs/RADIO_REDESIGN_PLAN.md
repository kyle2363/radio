# Checkpoint 4.2 — Radio mode redesign plan

Date: November 7, 2026 (revision 1). Builds on checkpoint 4.1 ([CONNECTED_TUNING_PLAN.md](CONNECTED_TUNING_PLAN.md)), phone-accepted and merged into `main` November 7, 2026.
Status: **phone-accepted November 11, 2026 (user reported it works). Implemented on `android-4.2-radio-redesign` (branched from `main` at `422a4bf`); fully verified and merged into `main` November 11, 2026 (`f676e83`).**

Designs:

- Original redesign (5 screens): Radio off air, Radio on air, Radio Now Playing, Tune sheet, mode separation. Supplied by the user as `Radio mode redesign.html`.
- Missing states and fixes (16 screens): "Radio mode redesign - missing states". Accepted by the user on November 7, 2026.

## 1. Goal

Make Radio feel like a station rather than a list of suggestions, and make it obvious which mode the phone is in. Radio gets a dark station surface with an ON AIR marker on every screen. Normal playback keeps today's light surface, shuffle and full queue editing, and never shows Radio cards.

Decisions (November 7, 2026):

- **Station surface follows the palette.** It uses the palette's dark background: Ocean Blue `#1E293B` (`OceanNight`) and Deep Teal `#0D2426` (`TealNight`). Radio screens stay dark in Light, Dark and System appearance. The ON AIR orange (`#FB923C` dot, `#FDBA74` text) is shared by both palettes.
- **One vocabulary: "Desktop".** "Server AI", "Up next options", "Connected Radio" and the Tune "Server" section become "Desktop", "Desktop picks" and "Desktop picks". Test tags stay unchanged.
- **Exploration presets.** Familiar = 0.10, Balanced = 0.30 (today's default), Adventurous = 0.70. Any other slider value shows the nearest preset plus the percentage, for example "Balanced · 42%".
- **Desktop pick counts keep the 4.1 contract.** "Picks per song 5 / 6 / 7 / 8" plus "Added to the queue Auto / 2 / 3 / 4", with a line spelling out the split. The original "Options per song 3 / 5 / 7 / Auto" is dropped: 7 options cannot be expressed (the maximum is 6). No backend change.
- **Energy keeps "Off" as the default** (unset, as in 4.1).
- **End, not Stop.** End opens a sheet with two choices:
  - **Finish what's queued:** today's `stopRadio()`.
  - **Stop now:** pause, end Radio, and keep the remaining songs as a normal queue.
- **Not for me = dislike and skip,** with an Undo snackbar.
- **Leaving Radio asks first,** only when a Library, Search or Playlist tap would replace the queue (`playFrom`). Choices: play and leave, play next in Radio instead, or cancel. Add to queue and Play next never ask.
- **New mix replaces only songs Radio added.** Songs the listener added stay, and the current song is untouched.

### Out of scope

- Backend or wire changes. Everything uses the 4.1 contract.
- Room migrations. New station state goes in SharedPreferences.
- Lock-screen or notification styling, lyrics, statistics, speech and crossfade.
- Desktop UI changes.

## 2. Screens

| Screen | Source design | Main changes from today |
| --- | --- | --- |
| Radio tab, off air | Original 1 + first run, access lost, blocked states | Station card with Pick for me / Start from a song; mood chips and exploration presets on the tab itself; first-run starting-songs card; access lost, scanning, no eligible songs, and "Tuning in…" states |
| Start from a song | Missing states | Full-height sheet with search; the queue-replacement warning sits in the sheet footer (replaces the separate confirm dialog) |
| Radio tab, on air | Original 2 + vibe locked | Station card (song, progress, starting song, Vibe lock / New mix / End); Coming up (3) with a reason per song; desktop "asking" line; one "Add to the station" list that merges local suggestions and desktop options, tagged by source |
| End station | Missing states | Two-choice sheet as described in §1 |
| Full queue (Radio) | Missing states | Station surface; reason tag per row ("Added by you", "Similar sound", "Desktop", "Vibe match", "Your taste"); shuffle hidden; Add songs, Save as playlist |
| Now Playing, Radio | Original 3 + menu, Not for me, error | Station surface; header pill "ON AIR · mood"; transport row: Not for me, Prev, Play/Pause, Next, Vibe lock; NEXT row opens the queue; Desktop picks carousel; overflow menu (Sleep timer, Replay, skip reason, Show queue, Tune, Minimal view, Why this song?, End station…); sleep and vibe chips; file-unavailable alert; journal Retry |
| Leave Radio? | Missing states | Dialog when `playFrom` would end Radio |
| Tune sheet | Original 4, revised | Mood; exploration with preset label; Desktop picks switch and status; picks / added to queue / energy; "More desktop options" opens Variety, AI ranking, Taste pockets, last picks used, Use desktop defaults |
| Desktop picks states | Missing states | Not paired, not allowed, didn't answer, desktop too old |
| Why this song? | Missing states | Reason for the current pick in words (no percentages), station details (today's "Recommendation details"), starting songs Edit/Clear |
| Mini-player | Original 2 and 5 | Radio: station surface, ON AIR dot, "On air · mood" or "On air · Vibe locked", Pause and Skip. Normal: unchanged |
| Settings → Server | — | Keeps status and Check permission; the on/off switch moves to Tune (one stored value, shown in both places) |

## 3. Design

### 3.1 Station state (new, SharedPreferences `radio_station`)

| Field | Purpose |
| --- | --- |
| `seedLocalId`, `seedTitle` | "Station started from …"; null for Pick for me ("Station picked for you") |
| `origins` | Map of queued song id → origin (`similar`, `taste`, `explore`, `wildcard`, `vibe`, `desktop`, `user`), at most 100 entries; pruned to the current play order |
| `playOrder`, `currentId` | Guard so a restored snapshot only reuses state belonging to the same queue (implemented as an exact match of play order and current song; the in-memory `queueRevision` resets on restart, so it cannot be the guard) |

- `serverAiIds` becomes the `desktop` origin, so `ConnectedUi.serverAiIds` is derived from `origins`.
- Origins are written in `RadioRepository.committed()` from each pick's `slot`/`reason`. Songs from `addToQueue` become `user`.
- **Restoration.** Today `radioActive` is not in the snapshot, so Radio is off after process death. 4.2 restores the station state, and Radio stays on, only when the snapshot's `queueRevision` and `currentId` match. Otherwise the restored queue is a normal queue. Either way it restores paused, as today.

### 3.2 Playback controller (`LocalPlaybackController`, `PlaybackController`)

- `replaceRadioUpcoming(expected, songs)`: removes upcoming songs whose origin is not `user`, then appends `songs`. Fenced like `appendRadio`. It never touches the current item, so no seek and no new attempt.
- `endRadio(stopNow: Boolean)`:
  - `stopNow = false` is today's `stopRadio()`.
  - `stopNow = true` pauses and sets `radioActive = false`, and keeps the queue.
- `notForMe()`: records the dislike through the journal, then calls `next()`. It records a skip only if the song had actually started. Undo removes the dislike; it does not seek back.
- `playFrom` is unchanged. The confirmation lives in the UI.

### 3.3 Radio repository

- `newMix()`: refresh, then hand the batch to the service, which calls `replaceRadioUpcoming`. While the batch is pending, Refresh / New mix are disabled.
- `explorationPreset(value)`: a pure function mapping a value to a label and nearest preset (JVM tested).
- Today's suggestions list feeds "Add to the station". Desktop options (`ConnectedPolicy.visibleOptions`) are merged in, tagged `Desktop · <slot>`, and the merged list is deduplicated by song id.

### 3.4 UI structure

- New `ui/radio/` package: `StationCard`, `ComingUp`, `AddToStation`, `EndStationSheet`, `LeaveRadioDialog`, `StartFromSongSheet`, `WhyThisSongSheet`, `DesktopPicksSection`, `StationMiniPlayer`.
- `RadioContent.kt` and the Now Playing branch of `RadioApp.kt` keep their entry points and delegate to these.
- **Station colours.** A `StationColors` holder (base, panel, tile, muted, progress, onAir) per palette goes in `ui/theme`. Muted text and progress fill must keep 4.5:1 contrast on the base colour.
- Existing test tags (`start-radio`, `choose-radio-song`, `tune-radio`, `vibe-lock`, `dislike-song`, `up-next-options`, `connected-*`, `radio-mood-*`, `radio-exploration`) stay on the equivalent controls.

## 4. Work order (Red/Green TDD)

| Step | Work | Proof |
| --- | --- | --- |
| 1 | `explorationPreset`, `StationColors`, origin mapping from picks | JVM: boundaries 0.0/0.2/0.5/1.0; 0.30 → Balanced; every slot maps to an origin; contrast ≥ 4.5:1 for both palettes |
| 2 | Station state store + restore guard | JVM: matching revision restores Radio; mismatched → normal queue; origins pruned to play order |
| 3 | `replaceRadioUpcoming`, `endRadio`, `notForMe` | Instrumented: user songs survive New mix; current song keeps position and attempt; Stop now pauses and keeps queue; Not for me dislikes, skips and Undo restores feedback |
| 4 | Off-air tab, first run, blocked states, Start from a song sheet | Compose: Pick for me disabled while scanning/access lost; queue warning only with a non-empty queue |
| 5 | On-air tab, Coming up, Add to the station, End sheet, mini-player | Compose: reasons render per origin; merged list deduplicates; End choices call the right controller method |
| 6 | Now Playing redesign, overflow menu, snackbar, error states | Compose: every action reachable from the menu; Normal mode shows no Radio cards |
| 7 | Leave Radio dialog on `playFrom` paths | Compose: Library/Search/Playlist taps ask only while Radio is on; Add to queue never asks |
| 8 | Tune sheet revision, More desktop options, connection states, Settings switch move | Compose: four connection states; controls disabled without the 4.1 capability; one stored on/off value |
| 9 | Full verification + APK + phone acceptance | §5 |

## 5. Verification and acceptance

Verification on November 7, 2026 (API 37 emulator):

- `testDebugUnitTest`: 137 passed (includes the new `StationPolicyTest`).
- `lintDebug`: no errors; warnings only (style `UseKtx`, mostly on pre-existing lines).
- `connectedDebugAndroidTest`: full run 196 tests, 192 passed. The 4 failures were test-side (an option now inside "More desktop options", the removed off-air preview list, and two row text checks that needed merged semantics); after fixing them the affected and related classes passed 32/32. New classes: `RadioStationTest` (engine: origins, New mix, End, restore), `RadioRedesignUiTest`, `RadioNotForMeUiTest`.
- Completed November 11, 2026: user phone acceptance and full instrumented rerun (200/200 passed). JVM: 138 passed; lint: zero errors, 54 warnings; debug APK built.

Automated: Android `testDebugUnitTest`, `connectedDebugAndroidTest`, `lintDebug`. Backend suite only if a backend file changes (none planned). Fixtures stay in `.test-runtime/android-fixtures/`.

Phone acceptance:

1. Off air, the Radio tab shows the station card, mood chips and exploration presets. The default reads "Balanced".
2. Start from a song with a queue already playing. The sheet warns about replacing it, and the station starts from that song.
3. On air, every Radio screen and the mini-player show the dark station surface with the ON AIR dot. Switching palette changes the station colour.
4. Coming up shows a reason per song, and Desktop songs are tagged.
5. Add a song with Play next, then tap New mix. Your song stays and the Radio songs change; the current song keeps playing.
6. End → Finish what's queued: the queue plays out and nothing new is added. End → Stop now: playback pauses and the queue becomes a normal, shuffleable queue.
7. Not for me skips the song; Undo removes the dislike.
8. With Radio on, tap a song in Library. The Leave Radio dialog appears, and "Play next in Radio instead" keeps the station.
9. Force-stop the app mid-station and reopen. Radio restores paused and still on air, with the same reasons.
10. Revoke folder access. The Radio tab shows "Radio can't reach your music", and nothing plays.
11. Desktop picks: unpaired, not allowed, and desktop offline each show their state in Tune, while Radio keeps playing locally.
12. Normal playback never shows Radio cards, the dark surface, or Not for me / Vibe lock.

### Implementation notes (November 7, 2026)

- Pure rules: `recommendation/StationPolicy.kt` (`ExplorationPreset`, `StationOrigin`, `StationRecord`); colours: `ui/theme/StationColors.kt` and `StationTheme.kt`; store: `playback/StationStore.kt`.
- Engine: `LocalPlaybackController` keeps origins and the starting song, adds `replaceRadioUpcoming`, `endRadio`, `station()` and `restoreStation()`; the service saves the station with every checkpoint and handles New mix through `onNewMix`.
- UI: `ui/StationUi.kt` holds the new composables; `RadioContent.kt`, `RadioApp.kt`, `ConnectedRadioUi.kt` and `IntegratedQueue.kt` use them.
- Not for me lives in `RadioApp` (journal dislike, then `next()`, then an Undo snackbar); no controller method was needed.
- "Pick for me" with an existing queue keeps the "Start a new Radio queue?" dialog; Start from a song shows the warning inside its sheet.
- Settings → Server keeps its own switch (same stored value as Tune), so existing settings tests still apply.
- Local songs have no artist tag, so station rows show the folder where the design showed an artist.

### Revision 2 (November 7, 2026, after first review)

- **Desktop first.** With Desktop picks on (and not refused by the desktop), a new station starts with one song. Refill waits for the desktop's answer and queues only its similar picks; local Radio no longer tops up the room. Local picks are used only when the request fails, returns nothing usable, or is still pending 15 s before the current song ends (`ConnectedPolicy.desktopFirstWaitMs`), so music never runs dry. With Desktop picks off or refused, Radio behaves as before.
- **Desktop picks card.** Each pick is its own tile: song, then folder, then slot and reason.
- **Now Playing.** Wider padlock icon; smaller top-bar title and bar height; a song title that would need more than two lines becomes one scrolling line (`SongTitle`, `basicMarquee`).

## 6. Risks

- **UI churn breaks existing tests.** Keep test tags; update finders rather than deleting coverage.
- **Origin map drift.** Origins must follow queue edits (remove, reorder, clear). Pruning to the play order on every publish keeps it bounded.
- **Restoring Radio after process death is new behaviour.** The revision guard must fail closed to a normal queue.
- **Dark station surface in Light appearance** may feel abrupt. Check on the phone; the fallback is to apply the station surface only to the station card and Now Playing.

## 7. Open questions

- Whether "Add to the station" should show desktop options at all when the Now Playing carousel already does. The plan merges them; revisit after phone use.
- Whether "Why this song?" should also be reachable from a long-press on Coming up rows.

Rollback: revert the branch. No schema, wire or backend change is involved. The new SharedPreferences keys are ignored by older builds.
