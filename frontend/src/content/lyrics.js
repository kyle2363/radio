/** Rendering always receives an array, including the timing-fetch interval. */
export function buildLyricsLines(timedLines, lyrics) {
  if (Array.isArray(timedLines)) return timedLines;
  if (typeof lyrics !== 'string' || !lyrics) return [];
  return lyrics.split('\n').map(text => ({ text, start_ms: 0, end_ms: 0, words: [] }));
}

/**
 * Fetch one song's timing and report {lines, loading} through update. Starts by clearing the previous song's
 * lines. The returned cancel stops every later update, so a skipped song's late response or failure is ignored.
 */
export function loadLyricsTiming(fetchTiming, songId, update) {
  let current = true;
  update({ lines: null, loading: true });
  let request;
  try { request = Promise.resolve(fetchTiming(songId)); } catch (error) { request = Promise.reject(error); }
  request.then(
      data => { if (current) update({ lines: data?.lines?.length > 0 ? data.lines : null, loading: false }); },
      () => { if (current) update({ lines: null, loading: false }); },
    );
  return () => { current = false; };
}
