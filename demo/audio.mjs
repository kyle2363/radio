/**
 * Get a running AudioContext. Returns { audio, ok, reason }; playback only counts as started
 * when ok is true, so the timer never advances in silence.
 */
export async function resumeAudio(existing, Ctx) {
  if (!existing && !Ctx) return { audio: null, ok: false, reason: 'Synthesized audio is not supported in this browser.' };
  let audio = existing;
  try {
    audio = audio || new Ctx();
    await audio.resume();
  } catch {
    return { audio, ok: false, reason: 'The browser blocked audio. Click Play again to start it.' };
  }
  if (audio.state && audio.state !== 'running') return { audio, ok: false, reason: 'The browser blocked audio. Click Play again to start it.' };
  return { audio, ok: true, reason: null };
}
