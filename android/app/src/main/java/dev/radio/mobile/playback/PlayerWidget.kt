package dev.radio.mobile.playback

import android.app.PendingIntent
import android.appwidget.AppWidgetManager
import android.appwidget.AppWidgetProvider
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.util.Log
import android.util.SizeF
import android.view.View
import android.widget.RemoteViews
import androidx.core.content.ContextCompat
import androidx.core.graphics.ColorUtils
import androidx.media3.session.MediaController
import androidx.media3.session.SessionToken
import dev.radio.mobile.MainActivity
import dev.radio.mobile.R

/** What the home-screen widget shows. */
data class WidgetState(val title: String? = null, val subtitle: String? = null, val playing: Boolean = false, val talk: Boolean = false)

/**
 * Home-screen player: the current song with Previous, Play/Pause and Next. Tapping the song opens the player.
 *
 * Play starts the playback service directly as a foreground service, the way a headphone Play does: that wakes a
 * frozen app, keeps the service alive while it restores the saved queue, and lets it take audio focus. Pause, Next and
 * Previous only matter while the service is running, so they talk to its media session like the lock screen does.
 */
class PlayerWidget : AppWidgetProvider() {
    override fun onUpdate(context: Context, manager: AppWidgetManager, ids: IntArray) {
        manager.updateAppWidget(ids, views(context, saved(context)))
    }

    override fun onReceive(context: Context, intent: Intent) {
        val action = intent.action
        if (action !in COMMANDS) { super.onReceive(context, intent); return }
        // Widgets drawn before this version still send Toggle until their next redraw.
        val command = if (action == ACTION_TOGGLE) RemoteControlPolicy.toggleAction(last(context).playing) else action!!
        if (command == ACTION_PLAY) { play(context); return }
        val pending = goAsync()
        send(context, command, widget = true) { pending.finish() }
    }

    companion object {
        private const val TAG = "PlayerWidget"
        private const val PREFS = "player_widget"
        const val HINT_WIDGET = "dev.radio.mobile.widget.CONTROLLER"
        /** Sent to [RadioPlaybackService] itself (see [play]). */
        const val ACTION_PLAY = "dev.radio.mobile.widget.PLAY"
        const val ACTION_PAUSE = "dev.radio.mobile.widget.PAUSE"
        const val ACTION_NEXT = "dev.radio.mobile.widget.NEXT"
        const val ACTION_PREVIOUS = "dev.radio.mobile.widget.PREVIOUS"
        /** Older widgets' single button; read as whatever the widget showed. */
        private const val ACTION_TOGGLE = "dev.radio.mobile.widget.TOGGLE"
        private val COMMANDS = setOf(ACTION_TOGGLE, ACTION_PAUSE, ACTION_NEXT, ACTION_PREVIOUS)

        private fun playIntent(context: Context) = Intent(context, RadioPlaybackService::class.java).setAction(ACTION_PLAY)

        /**
         * Play from the widget or the Quick Settings tile: starts the playback service as a foreground service. If
         * Android refuses that from here, falls back to the media session (which only works while the service runs).
         */
        fun play(context: Context) {
            try { ContextCompat.startForegroundService(context, playIntent(context)) }
            catch (refused: IllegalStateException) {
                Log.w(TAG, "Couldn't start playback directly; trying the media session", refused)
                send(context, ACTION_PLAY, widget = true)
            }
        }

        /**
         * Sends one transport command through the media session, the same way the lock screen does. Used by the
         * widget and the Quick Settings tile. A command that can't reach a running session is dropped rather than
         * retried: a retry would only land later, all at once, when something else finally starts the service.
         */
        fun send(context: Context, action: String, widget: Boolean = false, onDone: () -> Unit = {}) {
            val finished = java.util.concurrent.atomic.AtomicBoolean(false)
            val done = { if (finished.compareAndSet(false, true)) onDone() }
            val app = context.applicationContext
            val main = Handler(Looper.getMainLooper())
            val timeout = Runnable { done() }
            main.postDelayed(timeout, 9_000)
            val future = MediaController.Builder(app, SessionToken(app, ComponentName(app, RadioPlaybackService::class.java)))
                .setConnectionHints(Bundle().apply { putBoolean(HINT_WIDGET, widget) }).buildAsync()
            future.addListener({
                val controller = try { future.get() } catch (error: Exception) { null }
                if (controller == null) { Log.w(TAG, "Playback isn't running; dropped $action"); main.removeCallbacks(timeout); done(); return@addListener }
                when (action) {
                    ACTION_PLAY -> controller.play()
                    ACTION_PAUSE -> controller.pause()
                    ACTION_NEXT -> controller.seekToNext()
                    ACTION_PREVIOUS -> controller.seekToPrevious()
                }
                // Give the command a moment to reach the session before letting go.
                main.postDelayed({ controller.release(); main.removeCallbacks(timeout); done() }, 400)
            }, ContextCompat.getMainExecutor(app))
        }

        /** The last song and play state, for the Quick Settings tile. */
        fun last(context: Context): WidgetState {
            val prefs = context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
            return WidgetState(prefs.getString("title", null), prefs.getString("subtitle", null), prefs.getBoolean("playing", false), prefs.getBoolean("talk", false))
        }

        /** Called by the playback service whenever the song or play state changes. Cheap when no widget is placed. */
        fun update(context: Context, state: WidgetState) {
            context.getSharedPreferences(PREFS, Context.MODE_PRIVATE).edit()
                .putString("title", state.title).putString("subtitle", state.subtitle)
                .putBoolean("playing", state.playing).putBoolean("talk", state.talk).apply()
            val manager = AppWidgetManager.getInstance(context) ?: return
            val ids = manager.getAppWidgetIds(ComponentName(context, PlayerWidget::class.java))
            if (ids.isNotEmpty()) manager.updateAppWidget(ids, views(context, state))
            PlaybackTile.refresh(context)
        }

        /** Redraws placed widgets with the current song, e.g. after the palette or appearance changes in the app. */
        fun refresh(context: Context) {
            val manager = AppWidgetManager.getInstance(context) ?: return
            val ids = manager.getAppWidgetIds(ComponentName(context, PlayerWidget::class.java))
            if (ids.isNotEmpty()) manager.updateAppWidget(ids, views(context, last(context)))
        }

        /** Colours from the app's palette and appearance; with "Phone" both sets are given and the launcher picks. */
        private fun RemoteViews.applyTheme(context: Context) {
            val shell = context.getSharedPreferences("radio_shell", Context.MODE_PRIVATE)
            val palette = shell.getString("palette", "Ocean")
            val (dayDark, nightDark) = WidgetPalette.modes(shell.getString("appearance", "System"))
            val day = WidgetPalette.colors(palette, dayDark)
            val night = WidgetPalette.colors(palette, nightDark)
            fun tint(view: Int, method: String, pick: (WidgetColors) -> Int) =
                setColorStateList(view, method, android.content.res.ColorStateList.valueOf(pick(day)), android.content.res.ColorStateList.valueOf(pick(night)))
            tint(R.id.widget_root, "setBackgroundTintList") { it.background }
            tint(R.id.widget_toggle, "setBackgroundTintList") { it.accent }
            tint(R.id.widget_toggle, "setImageTintList") { it.onAccent }
            tint(R.id.widget_previous, "setImageTintList") { it.title }
            tint(R.id.widget_next, "setImageTintList") { it.title }
            for (button in listOf(R.id.widget_previous, R.id.widget_next)) {
                tint(button, "setBackgroundTintList") { ColorUtils.blendARGB(it.background, it.accent, .12f) }
            }
            setColorInt(R.id.widget_title, "setTextColor", day.title, night.title)
            setColorInt(R.id.widget_subtitle, "setTextColor", day.subtitle, night.subtitle)
        }

        // After a restart nothing is playing, whatever was saved.
        private fun saved(context: Context) = last(context).copy(playing = false)

        internal fun views(context: Context, state: WidgetState) = RemoteViews(mapOf(
            SizeF(180f, 50f) to views(context, state, showPrevious = false, showNext = false),
            SizeF(225f, 50f) to views(context, state, showPrevious = false, showNext = true),
            SizeF(280f, 50f) to views(context, state, showPrevious = true, showNext = true),
        ))

        private fun views(context: Context, state: WidgetState, showPrevious: Boolean, showNext: Boolean) = RemoteViews(context.packageName, R.layout.widget_player).apply {
            applyTheme(context)
            val hasSong = state.title != null
            setImageViewResource(R.id.widget_artwork, PlaybackArtwork.drawable(state.talk))
            setTextViewText(R.id.widget_title, state.title ?: context.getString(R.string.widget_start_radio))
            setTextViewText(R.id.widget_subtitle, state.subtitle ?: context.getString(R.string.widget_empty_hint))
            setViewVisibility(R.id.widget_previous, if (showPrevious && hasSong) View.VISIBLE else View.GONE)
            setViewVisibility(R.id.widget_next, if (showNext && hasSong) View.VISIBLE else View.GONE)
            setImageViewResource(R.id.widget_toggle, if (state.playing) R.drawable.ic_widget_pause else R.drawable.ic_widget_play)
            setContentDescription(R.id.widget_toggle, when {
                state.playing -> context.getString(R.string.widget_pause)
                state.title != null -> context.getString(R.string.widget_resume, state.title)
                else -> context.getString(R.string.widget_start_radio)
            })
            val open = PendingIntent.getActivity(context, 0, Intent(context, MainActivity::class.java).setAction(MainActivity.ACTION_NOW_PLAYING)
                .addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP), PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)
            setOnClickPendingIntent(R.id.widget_open, open)
            val flags = PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT
            fun broadcast(code: Int, action: String) = PendingIntent.getBroadcast(context, code, Intent(context, PlayerWidget::class.java).setAction(action), flags)
            setOnClickPendingIntent(R.id.widget_toggle,
                if (RemoteControlPolicy.toggleAction(state.playing) == ACTION_PLAY) PendingIntent.getForegroundService(context, 4, playIntent(context), flags)
                else broadcast(1, ACTION_PAUSE))
            setOnClickPendingIntent(R.id.widget_next, broadcast(2, ACTION_NEXT))
            setOnClickPendingIntent(R.id.widget_previous, broadcast(3, ACTION_PREVIOUS))
        }
    }
}
