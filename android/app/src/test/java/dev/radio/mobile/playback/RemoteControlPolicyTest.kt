package dev.radio.mobile.playback

import org.junit.Assert.*
import org.junit.Test

class RemoteControlPolicyTest {
    @Test fun silencedByAnotherAppIsNotPlaying() {
        assertTrue(RemoteControlPolicy.audible(playWhenReady = true, ended = false, silenced = false))
        assertFalse("another app holds focus for a moment", RemoteControlPolicy.audible(playWhenReady = true, ended = false, silenced = true))
        assertFalse(RemoteControlPolicy.audible(playWhenReady = true, ended = true, silenced = false))
        assertFalse(RemoteControlPolicy.audible(playWhenReady = false, ended = false, silenced = false))
    }

    @Test fun widgetButtonSaysWhatItShows() {
        assertEquals(PlayerWidget.ACTION_PAUSE, RemoteControlPolicy.toggleAction(playing = true))
        assertEquals(PlayerWidget.ACTION_PLAY, RemoteControlPolicy.toggleAction(playing = false))
    }

    @Test fun resumingWhileSilencedAsksForFocusAgain() {
        assertTrue(RemoteControlPolicy.mustReclaimFocus(playWhenReady = true, silenced = true))
        assertFalse(RemoteControlPolicy.mustReclaimFocus(playWhenReady = false, silenced = false))
        assertFalse(RemoteControlPolicy.mustReclaimFocus(playWhenReady = true, silenced = false))
    }

    @Test fun retriesFocusRefusedRightAfterARemotePlay() {
        assertTrue(RemoteControlPolicy.retryRefusedFocus(focusLoss = true, sinceRemotePlayMs = 5, retries = 0))
        assertTrue(RemoteControlPolicy.retryRefusedFocus(focusLoss = true, sinceRemotePlayMs = 5, retries = RemoteControlPolicy.MAX_FOCUS_RETRIES - 1))
    }

    @Test fun neverFightsAnotherAppForFocus() {
        assertFalse("a real loss later is respected",
            RemoteControlPolicy.retryRefusedFocus(focusLoss = true, sinceRemotePlayMs = RemoteControlPolicy.REFUSAL_WINDOW_MS + 1, retries = 0))
        assertFalse("gives up after the last retry",
            RemoteControlPolicy.retryRefusedFocus(focusLoss = true, sinceRemotePlayMs = 5, retries = RemoteControlPolicy.MAX_FOCUS_RETRIES))
        assertFalse("only focus refusals", RemoteControlPolicy.retryRefusedFocus(focusLoss = false, sinceRemotePlayMs = 5, retries = 0))
        assertFalse("no remote play", RemoteControlPolicy.retryRefusedFocus(focusLoss = true, sinceRemotePlayMs = -1, retries = 0))
    }
}
