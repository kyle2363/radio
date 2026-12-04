package dev.radio.mobile.playback

/**
 * Rules for controls outside the app: the home-screen widget, the Quick Settings tile and headphones.
 *
 * Another app can silence us for a moment (Instagram's videos take focus this way): the player still means to play,
 * but nothing is heard, so the widget shows Play and a tap takes the sound back. Android 16+ also refuses audio focus
 * to an app that is a few milliseconds short of being a foreground service, which is exactly the moment a remote
 * Play wakes the service; a refusal right after a remote Play is retried, a loss later never is.
 */
object RemoteControlPolicy {
    /** A focus loss this soon after a remote Play is the system refusing it, not another app taking over. */
    const val REFUSAL_WINDOW_MS = 1_000L
    /** Long enough for the service to become a foreground service and gain the right to take focus. */
    const val RETRY_DELAY_MS = 800L
    const val MAX_FOCUS_RETRIES = 2

    fun audible(playWhenReady: Boolean, ended: Boolean, silenced: Boolean) = playWhenReady && !ended && !silenced

    /** The widget's main button sends exactly what it shows, so a stale widget can never pause when Play was pressed. */
    fun toggleAction(playing: Boolean) = if (playing) PlayerWidget.ACTION_PAUSE else PlayerWidget.ACTION_PLAY

    /** Media3 treats Play as done while silenced; the player has to pause and play again to ask for focus. */
    fun mustReclaimFocus(playWhenReady: Boolean, silenced: Boolean) = playWhenReady && silenced

    fun retryRefusedFocus(focusLoss: Boolean, sinceRemotePlayMs: Long, retries: Int) =
        focusLoss && sinceRemotePlayMs in 0..REFUSAL_WINDOW_MS && retries < MAX_FOCUS_RETRIES
}
