package dev.radio.mobile.playback

import android.app.PendingIntent
import android.content.Intent
import android.os.Binder
import android.os.Bundle
import android.os.IBinder
import androidx.media3.common.Player
import androidx.media3.session.CommandButton
import androidx.media3.session.MediaSession
import androidx.media3.session.MediaSessionService
import androidx.media3.session.SessionCommand
import androidx.media3.session.SessionResult
import com.google.common.util.concurrent.Futures
import com.google.common.util.concurrent.ListenableFuture
import dev.radio.mobile.MainActivity
import dev.radio.mobile.data.LibraryRepository
import dev.radio.mobile.data.JournalIdentity
import dev.radio.mobile.recommendation.RadioBatch
import dev.radio.mobile.recommendation.StationOrigin
import kotlinx.coroutines.*
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.flow.map
import kotlinx.coroutines.flow.distinctUntilChanged
import kotlinx.coroutines.flow.combine
import kotlinx.coroutines.flow.collectLatest

/** Owns the only production player, independent of activity and Compose lifetimes. */
@androidx.annotation.OptIn(androidx.media3.common.util.UnstableApi::class)
class RadioPlaybackService : MediaSessionService() {
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Main.immediate)
    private lateinit var engine: LocalPlaybackController
    private lateinit var talk: TalkCoordinator
    private lateinit var slowed: SlowedCoordinator
    private lateinit var clientController: InitializingPlaybackController
    private var initialized = false
    private var session: MediaSession? = null
    private lateinit var prefs: PlaybackPrefs
    // Leave previous/play-pause/next in Android's standard transport slots. Shuffle and
    // repeat use overflow custom-action slots (plain icons in the expanded system controls).
    private val shuffleCommand = SessionCommand(ACTION_TOGGLE_SHUFFLE, Bundle.EMPTY)
    private val repeatCommand = SessionCommand(ACTION_CYCLE_REPEAT, Bundle.EMPTY)
    private val likeCommand = SessionCommand(ACTION_TOGGLE_LIKE, Bundle.EMPTY)
    private val notForMeCommand = SessionCommand(ACTION_NOT_FOR_ME, Bundle.EMPTY)
    /** A headset or Bluetooth Play that started the service before the session existed; it plays once restoration ends. */
    private var pendingMediaPlay = false
    private lateinit var library: LibraryRepository

    // In-process binding avoids serializing the entire local catalog over controller IPC.
    // The service is non-exported; Android's media session supplies system/earbud controls.
    inner class LocalBinder : Binder() {
        val controller: PlaybackController get() = clientController
        val preview: PreviewController get() = previewController
    }
    // Feel-sprint clips: a separate bare player with no journal, snapshot or Radio listeners (never plays).
    private lateinit var previewController: ServicePreviewController
    private val binder = LocalBinder()

    override fun onCreate() {
        super.onCreate()
        val library = repositoryFactory(this)
        this.library = library
        val attemptIdentities = mutableMapOf<String, JournalIdentity>()
        prefs = PlaybackPrefs(this)
        val stations = StationStore(this)
        engine = LocalPlaybackController(this, onCheckpoint = { if (initialized) { library.playbackSnapshots.save(it); stations.save(engine.station()) } },
            onQueueCleared = { if (initialized) { library.playbackSnapshots.clear(); stations.clear() } },
            onAttemptFinished = { _, attempt, kind, listened, duration, reason ->
                attemptIdentities.remove(attempt)?.let { library.journal.finished(it, attempt, kind, listened, duration, reason, engine.effectOf(attempt)) }
            }, onExplicitReplay = { song, attempt ->
                val identity = library.journal.identity(song)
                attemptIdentities.clear()
                attemptIdentities[attempt] = identity
                library.journal.replay(song, attempt, identity)
            }) { song, attempt, position ->
            attemptIdentities.keys.retainAll(setOf(attempt))
            val identity = attemptIdentities.getOrPut(attempt) { library.journal.identity(song) }
            library.journal.started(song, attempt, position, identity, engine.startContext, engine.effectOf(attempt))
            library.radio.actualStart(attempt)
            // Prefetch one connected option set for this song. Playback never waits on it.
            library.radio.songStarted(song, engine.state.value)
            // Slowed Radio decides first, so this song's talk turn can carry the guest's line.
            slowed.songStarted(song)
            // Connected talk asks for this gap's clip now, so the desktop has the whole song to make it.
            talk.songStarted(song)
        }
        talk = TalkCoordinator(engine, library.radio, library.journal, getSharedPreferences("radio_talk", MODE_PRIVATE), scope) { library.db.talk().save(it) }
        slowed = SlowedCoordinator(engine, library.radio, scope)
        talk.slowed = slowed
        library.radio.slowedBank.inUse = { file -> engine.state.value.talk?.let { it.mediaId.removePrefix(dev.radio.mobile.recommendation.TalkPolicy.MEDIA_PREFIX) == "slowed-" + file.nameWithoutExtension } == true }
        engine.onUserNewMix = { slowed.userNewMix() }
        var radioRequest: Job? = null
        var radioStartToken = 0L
        fun beginStation(seedLocalId: String?, station: dev.radio.mobile.recommendation.SeedSpec?) {
            radioRequest?.cancel()
            val token = ++radioStartToken
            val expected=engine.state.value
            library.radio.updatePlayback(expected)
            // Visible "tuning in" while the first batch is chosen; only the latest request may clear it.
            engine.setRadioStarting(true)
            radioRequest=scope.launch {
                var fence=expected
                var started=false
                try {
                    // Choosing can come back empty when its inputs moved meanwhile (a journal write landed). Try again with
                    // fresh state. A batch that was chosen but then fenced (Stop, a sleep expiry, a new queue, a profile
                    // sync) is never retried: the listener or the system changed course.
                    for(attempt in 0 until START_ATTEMPTS) {
                        val batch=withContext(Dispatchers.IO){library.radio.startRecommendations(seedLocalId,station)}
                        if(batch!=null) {
                            beforeRadioStartCommit()
                            library.radio.accept(batch) {
                                if(batch.suggestions.isNotEmpty() && engine.state.value.queueRevision==fence.queueRevision && engine.state.value.currentId==fence.currentId) {
                                    val seedTitle=seedLocalId?.let{id->batch.token.library.songs.firstOrNull{it.id==id}?.title}
                                    engine.beginRadio(batch.suggestions.map{it.song},origins(batch),seedLocalId,seedTitle)
                                    started=engine.state.value.radioActive
                                    if(started && engine.state.value.error==null)
                                        library.radio.committed(batch,engine.state.value.playOrder.toSet())
                                }
                            }
                        }
                        if(started || batch!=null || token!=radioStartToken) break
                        val now=engine.state.value
                        if(now.queueRevision!=fence.queueRevision) break
                        fence=now
                        library.radio.updatePlayback(now)
                        delay(250)
                    }
                    if(!started && token==radioStartToken && engine.state.value.queueRevision==fence.queueRevision)
                        engine.notify("Couldn't start Radio. Try again in a moment.")
                } finally {
                    if (token == radioStartToken) engine.setRadioStarting(false)
                }
            }
        }
        engine.onRadioStart = { seedLocalId -> beginStation(seedLocalId, null) }
        // A song station plays its song first; a playlist station opens on the songs closest to the whole playlist.
        engine.onStationStart = { station ->
            beginStation(if (station.kind == dev.radio.mobile.recommendation.SeedSpec.Kind.Song) station.localIds.first() else null, station)
        }
        scope.launch {
            combine(combine(
                engine.state.map{listOf(it.currentId,it.playOrder,it.radioActive,it.queueRevision,it.playWhenReady,it.sleepTimer.active)}.distinctUntilChanged(),
                library.journal.state.map{listOf(it.pendingWrites,it.feedbackLoaded,it.history.firstOrNull()?.eventId)}.distinctUntilChanged(),
                library.radio.state.map{listOf(it.mood,it.exploration,it.vibeLocalId)}.distinctUntilChanged(),
                dev.radio.mobile.data.JournalIdentityProvider.mappings,
                dev.radio.mobile.portable.PortableSyncChanges.changes
            ){_,_,_,_,_->Unit}, library.radio.connectedSignal){_,_->Unit}.collectLatest {
                val expected=engine.state.value
                library.radio.updatePlayback(expected)
                val current=expected.playOrder.indexOf(expected.currentId)
                val upcoming=expected.playOrder.drop(current+1).toSet()
                if(initialized && expected.radioActive && expected.playWhenReady && !expected.sleepTimer.active && current>=0 && upcoming.size<=2){
                    // A connected answer for this song is still coming and music remains: wait for it. Its own
                    // 75 s deadline ends the wait (the signal re-runs this block), then offline refills as in 2B.
                    // With nothing upcoming the queue would run dry, so offline refills immediately.
                    val desktopFirst=library.radio.desktopFirst
                    if(dev.radio.mobile.recommendation.ConnectedPolicy.shouldWait(library.radio.connected.status.value.pendingAnchor,expected.currentId,upcoming.size,desktopFirst)) {
                        if(upcoming.isNotEmpty())return@collectLatest
                        // Desktop first with nothing queued: keep waiting for the answer (it re-runs this block), but leave
                        // enough of the current song for a local pick to join if the desktop is slow.
                        val now=engine.state.value
                        delay(dev.radio.mobile.recommendation.ConnectedPolicy.desktopFirstWaitMs(now.durationMs,now.positionMs))
                    }
                    // The state change that made this song current arrives just before its actual-start callback marks the
                    // request pending. Give that start a short, bounded moment; the pending signal cancels this delay.
                    if((upcoming.isNotEmpty() || desktopFirst) && library.radio.awaitingConnectedStart(expected.currentId))delay(connectedStartGraceMs)
                    val batch=withContext(Dispatchers.IO){library.radio.refill(upcoming+setOfNotNull(expected.currentId),dev.radio.mobile.recommendation.ConnectedPolicy.REFILL_BOUND-upcoming.size,expected.playOrder.lastOrNull())}
                    if(batch!=null)beforeRadioRefillCommit()
                    if(batch!=null)library.radio.accept(batch) {
                        if(engine.state.value.playWhenReady && engine.appendRadio(expected,batch.suggestions.map{it.song},origins(batch))) {
                            val actual=engine.state.value
                            val accepted=actual.playOrder.drop(actual.playOrder.indexOf(actual.currentId)+1).filter{it !in upcoming}.toSet()
                            library.radio.committed(batch,accepted)
                        }
                    }
                }
            }
        }
        var mixRequest: Job? = null
        // New mix: a fresh batch for the room Radio's own upcoming songs occupy. Songs the listener added stay.
        engine.onNewMix = {
            mixRequest?.cancel()
            val expected=engine.state.value
            // While a talk clip plays, the song it introduces stays and only what follows is replaced.
            val anchor=engine.radioAnchorId()
            val current=expected.playOrder.indexOf(anchor)
            if(expected.radioActive && current>=0) mixRequest=scope.launch {
                val upcoming=expected.playOrder.drop(current+1)
                val kept=upcoming.count{expected.origins[it]==StationOrigin.User}
                val room=(dev.radio.mobile.recommendation.ConnectedPolicy.REFILL_BOUND-kept).coerceAtLeast(0)
                if(room==0)return@launch
                library.radio.updatePlayback(expected)
                val batch=withContext(Dispatchers.IO){library.radio.refill(upcoming.toSet()+setOfNotNull(expected.currentId,anchor),room,anchor)} ?: return@launch
                library.radio.accept(batch) {
                    if(engine.replaceRadioUpcoming(expected,batch.suggestions.map{it.song},origins(batch))) {
                        val actual=engine.state.value
                        library.radio.committed(batch,actual.playOrder.drop(actual.playOrder.indexOf(engine.radioAnchorId())+1).filter{it !in upcoming}.toSet())
                    }
                }
            }
        }
        // Checkpoint 11: Play always does something. With nothing queued, a saved bookmark resumes (it only
        // exists if restoration hasn't consumed it yet); otherwise Radio starts from the whole library.
        engine.onEmptyPlay = {
            scope.launch {
                val saved = runCatching { library.playbackSnapshots.load() }.getOrNull()
                val catalog = library.state.value
                if (saved != null && engine.state.value.queue.isEmpty()) {
                    engine.restorePaused(saved, catalog.songs, catalog.accessLost)
                    if (engine.state.value.queue.isNotEmpty()) { engine.toggle(); return@launch }
                }
                if (engine.state.value.queue.isEmpty()) engine.startRadio(null)
            }
        }
        // Repeat is a preference, not queue content: apply it before the session exists so the
        // system controls never show a stale icon after a restart.
        engine.setRepeat(prefs.repeat)
        clientController = InitializingPlaybackController(engine)
        previewController = ServicePreviewController(this, mainPlaying = { engine.state.value.playWhenReady },
            pauseMain = { clientController.pause() },
            resumeMain = { if (!clientController.state.value.playWhenReady) clientController.toggle() })
        // Speed, skip silence, crossfade and the equaliser, edited on the Settings screens.
        val audioSettings = AudioSettingsStore.get(this)
        audioSettings.publishEqualizer(engine.describeEffects())
        scope.launch { audioSettings.settings.collect { engine.applyAudio(it) } }
        scope.launch { library.loudness.state.map { it.profile }.distinctUntilChanged().collect { engine.updateNormalization(it) } }
        scope.launch {
            try {
                val saved = library.playbackSnapshots.load()
                val catalog = library.state.first { !it.loading && !it.scanning }
                engine.updateNormalization(library.loudness.state.first { it.loaded }.profile)
                if (saved != null) { engine.restorePaused(saved, catalog.songs, catalog.accessLost); engine.restoreStation(stations.load()) }
            } catch (cancelled: CancellationException) { throw cancelled }
            catch (error: Exception) {
                android.util.Log.w("RadioPlayback", "Couldn't restore playback bookmark", error)
                engine.restorationFailed("Couldn't restore the previous session. Choose a song from your library.")
            }
            initialized = true
            createMediaSession()
            clientController.initialized()
            if (pendingMediaPlay) playFromMediaButton()
            library.state.collect { state ->
                if (!state.loading && !state.scanning) engine.reconcileLibrary(state.songs, state.accessLost)
            }
        }
        library.checkAccess()
    }

    private fun origins(batch: RadioBatch) = batch.suggestions.associate { it.song.id to StationOrigin.of(it.pick) }

    private fun createMediaSession() {
        val activity = PendingIntent.getActivity(this, 0,
            Intent(this, MainActivity::class.java).setAction(MainActivity.ACTION_NOW_PLAYING)
                .addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)
        session = MediaSession.Builder(this, engine.sessionPlayer).setSessionActivity(activity)
            .setBitmapLoader(PlaybackArtwork.loader(this))
            .setMediaButtonPreferences(mediaButtons(clientController.state.value.shuffled, clientController.state.value.repeat, clientController.state.value.radioActive, liked()))
            .setCallback(object : MediaSession.Callback {
                override fun onConnect(session: MediaSession, controller: MediaSession.ControllerInfo): MediaSession.ConnectionResult {
                    // System controls can operate the existing queue, not replace it with URIs
                    // or alter repeat/speed policies outside the app's current feature set.
                    val commands = MediaSession.ConnectionResult.DEFAULT_PLAYER_COMMANDS.buildUpon()
                        .remove(Player.COMMAND_SET_MEDIA_ITEM).remove(Player.COMMAND_CHANGE_MEDIA_ITEMS)
                        .remove(Player.COMMAND_SET_REPEAT_MODE).remove(Player.COMMAND_SET_SPEED_AND_PITCH).build()
                    return MediaSession.ConnectionResult.AcceptedResultBuilder()
                        .setAvailableSessionCommands(MediaSession.ConnectionResult.DEFAULT_SESSION_COMMANDS
                            .buildUpon().add(shuffleCommand).add(repeatCommand).add(likeCommand).add(notForMeCommand).build())
                        .setAvailablePlayerCommands(commands).build()
                }

                override fun onPlayerCommandRequest(session: MediaSession, controller: MediaSession.ControllerInfo, playerCommand: Int): Int {
                    // Tells the journal whether the next transport command came from the home-screen widget or another system control.
                    engine.commandOrigin = if (controller.connectionHints.getBoolean(PlayerWidget.HINT_WIDGET)) PlayTrigger.WIDGET else PlayTrigger.MEDIA_BUTTON
                    return super.onPlayerCommandRequest(session, controller, playerCommand)
                }

                override fun onCustomCommand(session: MediaSession, controller: MediaSession.ControllerInfo,
                    customCommand: SessionCommand, args: Bundle): ListenableFuture<SessionResult> {
                    when (customCommand.customAction) {
                        ACTION_TOGGLE_SHUFFLE -> clientController.shuffle(!clientController.state.value.shuffled)
                        ACTION_CYCLE_REPEAT -> clientController.setRepeat(clientController.state.value.repeat.next())
                        ACTION_TOGGLE_LIKE -> {
                            val song = engine.state.value.current
                            val journal = library.journal.state.value
                            if (song != null && journal.feedbackLoaded) library.journal.setFavorite(song, journal.feedback[song.id]?.favorite != true)
                        }
                        // Lock screen / notification "Not for me" on air: the same as the app's button, dislike and skip.
                        ACTION_NOT_FOR_ME -> {
                            val state = clientController.state.value
                            val song = state.current
                            if (song != null && state.radioActive && state.talk?.current != true && state.canNext && library.journal.state.value.feedbackLoaded) {
                                engine.commandOrigin = PlayTrigger.MEDIA_BUTTON
                                library.journal.setDisliked(song, true)
                                clientController.next()
                            }
                        }
                        else -> return super.onCustomCommand(session, controller, customCommand, args)
                    }
                    return Futures.immediateFuture(SessionResult(SessionResult.RESULT_SUCCESS))
                }
            }).build().also { addSession(it) }
        // Keep both system buttons aligned with the same shared state the app uses, and
        // remember repeat so it survives the next restart.
        scope.launch {
            clientController.state.map { it.repeat }.distinctUntilChanged().collect { prefs.repeat = it }
        }
        // Untracked listening stays alive while music plays and ends itself after idling or its time limit.
        scope.launch {
            clientController.state.map { it.playWhenReady && !it.ended }.distinctUntilChanged().collect { library.untracked.touch(it) }
        }
        scope.launch {
            while (true) { kotlinx.coroutines.delay(60_000); library.untracked.touch(clientController.state.value.let { it.playWhenReady && !it.ended }) }
        }
        // The home-screen widget follows the song and play state; it starts after restoration so it never flashes empty.
        scope.launch {
            clientController.state.map { state ->
                // Silenced by another app counts as not playing, so the button offers Play and a tap takes the sound back.
                val playing = RemoteControlPolicy.audible(state.playWhenReady, state.ended, state.silenced)
                // A talk clip shows wherever a song title would (widget and QS tile included).
                state.talk?.takeIf { it.current }?.let { WidgetState(it.info.title, it.info.artist, playing, talk = true) }
                    ?: state.current?.let { WidgetState(it.title, it.artist.ifBlank { state.source.ifBlank { "Local music" } }, playing) } ?: WidgetState()
            }.distinctUntilChanged().collect { widget = it; PlayerWidget.update(this@RadioPlaybackService, it) }
        }
        scope.launch {
            combine(clientController.state.map { listOf(it.shuffled, it.repeat, it.radioActive, it.currentId) }.distinctUntilChanged(),
                library.journal.state.map { it.feedback }.distinctUntilChanged()) { _, _ -> Unit }.collect {
                val state = clientController.state.value
                session?.setMediaButtonPreferences(mediaButtons(state.shuffled, state.repeat, state.radioActive, liked()))
            }
        }
    }

    private var widget = WidgetState()

    private fun liked(): Boolean = engine.state.value.currentId?.let { library.journal.state.value.feedback[it]?.favorite } == true

    // Stock Android shows two custom buttons beside the transport. On air, shuffle and repeat don't apply, so Like
    // takes the first slot; otherwise Like follows them and appears where the system shows more buttons.
    // On air, Not for me sits beside Like, as in the app.
    private fun mediaButtons(shuffled: Boolean, repeat: RepeatMode, radio: Boolean, liked: Boolean) =
        if (radio) listOf(likeButton(liked), notForMeButton()) else listOf(shuffleButton(shuffled), repeatButton(repeat), likeButton(liked))

    private fun notForMeButton() = CommandButton.Builder(CommandButton.ICON_BLOCK)
        .setDisplayName("Not for me")
        .setSessionCommand(notForMeCommand)
        .setSlots(CommandButton.SLOT_OVERFLOW)
        .build()

    /**
     * A Play from headphones, a car or a Bluetooth remote while the app wasn't running. Media3's button receiver starts
     * this service before restoration has made the session, and Media3 would otherwise stop the service again. Remember
     * the press, then play once the session exists: the saved song resumes, or Radio starts (see onEmptyPlay). Opening
     * the app never takes this path, so it never starts music by itself.
     */
    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        // Play from the home-screen widget or Quick Settings tile, started as a foreground service (see PlayerWidget.play).
        if (intent?.action == PlayerWidget.ACTION_PLAY) {
            pendingOrigin = PlayTrigger.WIDGET
            if (session == null) pendingMediaPlay = true else playFromMediaButton()
            super.onStartCommand(intent, flags, startId)
            return START_NOT_STICKY
        }
        if (session == null && intent?.action == Intent.ACTION_MEDIA_BUTTON) {
            pendingOrigin = PlayTrigger.MEDIA_BUTTON
            pendingMediaPlay = true
            return START_NOT_STICKY
        }
        return super.onStartCommand(intent, flags, startId)
    }

    /** Who pressed the Play that [onStartCommand] is holding or playing: the widget/tile or a headset. */
    private var pendingOrigin = PlayTrigger.MEDIA_BUTTON

    private fun playFromMediaButton() {
        pendingMediaPlay = false
        engine.commandOrigin = pendingOrigin
        // Through the session player, so a refused audio focus is retried (see LocalPlaybackController).
        engine.sessionPlayer.play()
        // If nothing could play (no library, no songs), don't leave a started service waiting to become foreground.
        scope.launch { delay(8_000); if (!clientController.state.value.playWhenReady && foregroundServiceType == 0) stopSelf() }
    }

    private fun likeButton(liked: Boolean) = CommandButton.Builder(if (liked) CommandButton.ICON_HEART_FILLED else CommandButton.ICON_HEART_UNFILLED)
        .setDisplayName(if (liked) "Unlike" else "Like")
        .setSessionCommand(likeCommand)
        .setSlots(CommandButton.SLOT_OVERFLOW)
        .build()

    // SystemUI doesn't support BACK_SECONDARY/FORWARD_SECONDARY: Media3 drops those
    // buttons when publishing the framework session. OVERFLOW keeps these separate from
    // native transport; Android owns their placement and background styling.
    private fun shuffleButton(shuffled: Boolean) = CommandButton.Builder(
        if (shuffled) CommandButton.ICON_SHUFFLE_ON else CommandButton.ICON_SHUFFLE_OFF)
        .setDisplayName("Shuffle")
        .setSessionCommand(shuffleCommand)
        .setSlots(CommandButton.SLOT_OVERFLOW)
        .build()

    private fun repeatButton(repeat: RepeatMode) = CommandButton.Builder(
        when (repeat) {
            RepeatMode.OFF -> CommandButton.ICON_REPEAT_OFF
            RepeatMode.ALL -> CommandButton.ICON_REPEAT_ALL
            RepeatMode.ONE -> CommandButton.ICON_REPEAT_ONE
        })
        .setDisplayName("Repeat")
        .setSessionCommand(repeatCommand)
        .setSlots(CommandButton.SLOT_OVERFLOW)
        .build()

    private fun RepeatMode.next() = when (this) {
        RepeatMode.OFF -> RepeatMode.ALL
        RepeatMode.ALL -> RepeatMode.ONE
        RepeatMode.ONE -> RepeatMode.OFF
    }

    override fun onBind(intent: Intent?): IBinder? {
        val mediaBinder = super.onBind(intent)
        return if (intent?.action == ACTION_LOCAL_BIND) binder else mediaBinder
    }

    override fun onGetSession(controllerInfo: MediaSession.ControllerInfo): MediaSession? = session

    // MediaSessionService keeps ongoing playback after task removal, stops idle playback,
    // and handles the media notification/foreground lifetime without a second notification.
    override fun onDestroy() {
        scope.cancel()
        previewController.close()
        if (initialized) PlayerWidget.update(this, widget.copy(playing = false))
        session?.release()
        session = null
        engine.close()
        super.onDestroy()
    }

    companion object {
        const val ACTION_LOCAL_BIND = "dev.radio.mobile.BIND_PLAYBACK"
        const val ACTION_TOGGLE_SHUFFLE = "dev.radio.mobile.TOGGLE_SHUFFLE"
        const val ACTION_CYCLE_REPEAT = "dev.radio.mobile.CYCLE_REPEAT"
        const val ACTION_TOGGLE_LIKE = "dev.radio.mobile.TOGGLE_LIKE"
        const val ACTION_NOT_FOR_ME = "dev.radio.mobile.NOT_FOR_ME"
        // Dependency seam lets service instrumentation use an in-memory catalog and journal.
        internal var repositoryFactory: (android.content.Context) -> LibraryRepository = LibraryRepository::get
        internal var beforeRadioStartCommit: suspend () -> Unit = {}
        internal var beforeRadioRefillCommit: suspend () -> Unit = {}
        internal var connectedStartGraceMs = 3000L
        private const val START_ATTEMPTS = 3
    }
}
