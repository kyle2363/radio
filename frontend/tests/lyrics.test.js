import test from 'node:test';
import assert from 'node:assert/strict';
import { buildLyricsLines, loadLyricsTiming } from '../src/content/lyrics.js';

test('missing lyrics stay renderable while timing is loading', () => {
  const lines = buildLyricsLines(null, null);
  assert.equal(lines.length, 0);
  assert.deepEqual(lines.map(line => line.text), []);
  assert.deepEqual(buildLyricsLines(undefined, 7), []);
});

test('plain and timed lyrics preserve line and timing information', () => {
  assert.deepEqual(buildLyricsLines(null, 'first\n\nlast').map(line => line.text), ['first', '', 'last']);
  const timed = [{ text: 'first', start_ms: 10, end_ms: 20, words: [] }];
  assert.deepEqual(buildLyricsLines(timed, null), timed);
});

function deferred() {
  let resolve, reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

test('a late timing response from a skipped song never replaces the current song', async () => {
  const requests = {};
  const fetchTiming = (id) => (requests[id] = deferred()).promise;
  const updates = [];
  const cancelA = loadLyricsTiming(fetchTiming, 'a', state => updates.push(['a', state]));
  cancelA();
  const cancelB = loadLyricsTiming(fetchTiming, 'b', state => updates.push(['b', state]));
  requests.b.resolve({ lines: [{ text: 'b line', start_ms: 1, end_ms: 2, words: [] }] });
  await requests.b.promise;
  requests.a.resolve({ lines: [{ text: 'a line', start_ms: 1, end_ms: 2, words: [] }] });
  await new Promise(r => setTimeout(r, 0));
  assert.deepEqual(updates.map(([id, s]) => [id, s.loading, s.lines?.[0]?.text ?? null]),
    [['a', true, null], ['b', true, null], ['b', false, 'b line']]);
  cancelB();
});

test('a late failure from a skipped song does not clear the current lyrics', async () => {
  const requests = {};
  const fetchTiming = (id) => (requests[id] = deferred()).promise;
  const updates = [];
  loadLyricsTiming(fetchTiming, 'a', state => updates.push(['a', state]))();
  loadLyricsTiming(fetchTiming, 'b', state => updates.push(['b', state]));
  requests.b.resolve({ lines: [] });
  requests.a.reject(new Error('late'));
  await new Promise(r => setTimeout(r, 0));
  assert.deepEqual(updates.filter(([id]) => id === 'a').length, 1);
  assert.deepEqual(updates.at(-1), ['b', { lines: null, loading: false }]);
});
