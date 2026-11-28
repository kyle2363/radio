import test from 'node:test';
import assert from 'node:assert/strict';
import { createStation, libraryTracks, playFrom, notForMe, setSlowed, slowedRate, moodOf, toggleLike, nextTrack } from '../model.mjs';
import { resumeAudio } from '../audio.mjs';

test('library lists every track, searches title and artist, and sorts', () => {
  assert.equal(libraryTracks().length, 24);
  assert.deepEqual(libraryTracks('mira').map(t => t.artist), ['Mira Sol', 'Mira Sol', 'Mira Sol', 'Mira Sol']);
  const byLength = libraryTracks('', 'duration');
  assert.ok(byLength[0].duration <= byLength.at(-1).duration);
});

test('playing from the library snapshots the list as the queue', () => {
  const list = libraryTracks('', 'artist');
  const station = playFrom(createStation(), list, list[3].id);
  assert.equal(station.currentId, list[3].id);
  assert.deepEqual(station.queue.map(t => t.id), list.map(t => t.id));
  assert.equal(nextTrack(station).currentId, list[4].id);
  assert.equal(playFrom(station, list, 'missing'), station);
});

test('not for me dislikes, unlikes and advances', () => {
  const liked = toggleLike(createStation());
  const after = notForMe(liked);
  assert.deepEqual(after.dislikedIds, ['glass-tide']);
  assert.deepEqual(after.likedIds, []);
  assert.equal(after.currentId, 'slow-orbit');
});

test('slowed presets change the playback rate and back to normal', () => {
  const slowed = setSlowed(createStation(), 'slowed');
  assert.equal(slowedRate(slowed), .85);
  assert.equal(slowedRate(setSlowed(slowed, null)), 1);
  assert.equal(moodOf('soft-machines'), 'focus');
});

test('audio only counts as started once the context is running', async () => {
  assert.equal((await resumeAudio(null, undefined)).ok, false);
  class Blocked { state = 'suspended'; async resume() {} }
  assert.equal((await resumeAudio(null, Blocked)).ok, false);
  class Throws { async resume() { throw new Error('no'); } }
  assert.equal((await resumeAudio(null, Throws)).ok, false);
  class Running { state = 'suspended'; async resume() { this.state = 'running'; } }
  const started = await resumeAudio(null, Running);
  assert.equal(started.ok, true);
  assert.equal((await resumeAudio(started.audio, undefined)).ok, true);
});
