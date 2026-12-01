import { MOODS, SLOWED_PRESETS, currentTrack, libraryTracks, moodOf } from './model.mjs';

/*
 * Phone preview: an illustrative take on the Android app (Radio, Library, Settings, mini-player
 * and Now Playing sheet) driven by the same demo station as the desktop view.
 */
const MOOD_COLORS = { neutral: '#64748b', chill: '#0ea5a4', energetic: '#f97316', focus: '#8b5cf6', melancholy: '#3b82f6', discovery: '#22c55e' };
const MOOD_NAMES = { neutral: 'Neutral', chill: 'Chill', energetic: 'Energy', focus: 'Focus', melancholy: 'Melancholy', discovery: 'Discovery' };
const ICONS = {
  radio: '<path d="M4 10h16v10H4z"/><path d="m7 10 10-6"/><circle cx="9" cy="15" r="2"/><path d="M14 14h3M14 17h3"/>',
  library: '<path d="M4 5v14M9 5v14"/><path d="m14 5 5 13"/>',
  settings: '<circle cx="12" cy="12" r="3"/><path d="M12 2v3M12 19v3M4.2 4.2l2.1 2.1M17.7 17.7l2.1 2.1M2 12h3M19 12h3M4.2 19.8l2.1-2.1M17.7 6.3l2.1-2.1"/>',
  play: '<path d="m7 4 13 8-13 8z" fill="currentColor"/>', pause: '<path d="M8 5v14M16 5v14"/>',
  next: '<path d="M5 5v14l11-7z" fill="currentColor"/><path d="M19 5v14"/>', replay: '<path d="M3 12a9 9 0 1 0 2.64-6.36L3 8"/><path d="M3 3v5h5"/>',
  heart: '<path d="M20.8 8.7c0 4.4-8.8 10.1-8.8 10.1S3.2 13.1 3.2 8.7A4.7 4.7 0 0 1 12 6.2a4.7 4.7 0 0 1 8.8 2.5Z"/>',
  down: '<path d="m6 9 6 6 6-6"/>', queue: '<path d="M4 6h12M4 12h12M4 18h8"/><path d="m17 15 4 3-4 3z" fill="currentColor"/>',
  lock: '<rect x="4" y="10" width="16" height="11" rx="2"/><path d="M8 10V7a4 4 0 0 1 8 0v3"/>', search: '<circle cx="11" cy="11" r="7"/><path d="m20 20-4-4"/>',
  thumbDown: '<path d="M10 15v4a3 3 0 0 0 3 3l4-9V2H6.7a2 2 0 0 0-2 1.7l-1.4 9A2 2 0 0 0 5.3 15z"/>', stop: '<rect x="6" y="6" width="12" height="12" rx="2"/>',
  mix: '<path d="M16 3h5v5M4 20 21 3M21 16v5h-5M15 15l6 6M4 4l5 5"/>', slow: '<path d="M12 6v6l4 2"/><circle cx="12" cy="12" r="9"/>',
};
const icon = (name, label = '') => `<svg viewBox="0 0 24 24" ${label ? `role="img" aria-label="${label}"` : 'aria-hidden="true"'}>${ICONS[name]}</svg>`;
const esc = text => String(text).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const fmt = seconds => `${Math.floor(seconds / 60)}:${String(Math.floor(seconds % 60)).padStart(2, '0')}`;
const load = (key, fallback) => { try { return localStorage.getItem(key) || fallback; } catch { return fallback; } };
const save = (key, value) => { try { localStorage.setItem(key, value); } catch { /* private mode */ } };

export function mountPhone(root, api) {
  const ui = { tab: 'radio', onAir: true, sheet: false, sheetQueue: false, slowMenu: false, query: '', sort: 'title', palette: load('demo-phone-palette', 'ocean'),
    theme: load('demo-phone-theme', 'dark'), normalize: false, sleepUntil: 0, sleepTimer: null, lastKey: '' };
  root.innerHTML = `
    <div class="phone" data-palette="${ui.palette}" data-theme="${ui.theme}">
      <div class="p-status" aria-hidden="true"><span>9:41</span><span class="p-status-icons"><i></i><i></i><i></i></span></div>
      <div class="p-screen">
        <header class="p-top"><h2 id="p-title">Radio</h2></header>
        <div class="p-search" hidden><label class="sr-only" for="p-query">Search your library</label>${icon('search')}<input id="p-query" type="search" placeholder="Search songs and artists" autocomplete="off"></div>
        <div class="p-body" id="p-body" role="tabpanel" aria-labelledby="p-tab-radio"></div>
        <div class="p-mini">
          <button class="p-mini-open" type="button" data-act="open-sheet" aria-label="Open Now Playing"><span class="p-mini-art"></span><span class="p-mini-copy"><span class="p-mini-title"></span><span class="p-mini-artist"></span></span></button>
          <button class="p-mini-play p-icon" type="button" data-act="toggle"></button>
          <span class="p-mini-progress" aria-hidden="true"><span></span></span>
        </div>
        <nav class="p-nav" role="tablist" aria-label="Phone sections">
          ${['radio', 'library', 'settings'].map(tab => `<button type="button" role="tab" id="p-tab-${tab}" data-tab="${tab}" aria-selected="${tab === 'radio'}">${icon(tab)}<span>${tab[0].toUpperCase() + tab.slice(1)}</span></button>`).join('')}
        </nav>
      </div>
      <section class="p-sheet" role="dialog" aria-modal="true" aria-label="Now Playing" hidden>
        <div class="p-sheet-backdrop"></div>
        <div class="p-sheet-inner">
          <div class="p-sheet-head"><button type="button" class="p-icon" data-act="close-sheet" aria-label="Close Now Playing">${icon('down')}</button><span class="p-sheet-label">Now Playing</span><button type="button" class="p-icon" data-act="sheet-queue" aria-label="Show queue" aria-pressed="false">${icon('queue')}</button></div>
          <div class="p-sheet-content"></div>
          <div class="p-sheet-seek"><input type="range" min="0" value="0" step="1" aria-label="Seek"><div><span class="p-el">0:00</span><span class="p-du">0:00</span></div></div>
          <div class="p-sheet-controls"></div>
        </div>
      </section>
    </div>`;
  const $ = selector => root.querySelector(selector);
  const phone = $('.phone'), body = $('#p-body'), sheet = $('.p-sheet'), query = $('#p-query'), seek = $('.p-sheet-seek input');

  function radioPanel(state, playing) {
    const track = currentTrack(state); const index = state.queue.findIndex(t => t.id === state.currentId);
    const upcoming = [...state.queue.slice(index + 1), ...state.queue.slice(0, index)].slice(0, 3);
    const slowed = SLOWED_PRESETS.find(p => p.id === state.slowed);
    if (!ui.onAir) return `
      <article class="p-station">
        <div class="p-station-caption">OFF AIR</div>
        <div class="p-station-song">Start a station</div>
        <p>Radio picks from your music and keeps the queue going as it plays.</p>
        <button type="button" class="p-btn p-btn-wide" data-act="start-station">${icon('play')}Pick for me</button>
      </article>`;
    return `
      <article class="p-station" style="--mood:${MOOD_COLORS[state.mood]}">
        <div class="p-station-top"><span class="p-air-pill">On air</span><span class="p-station-dot"></span>${MOOD_NAMES[state.mood]} station</div>
        <button type="button" class="p-current" data-act="open-sheet">
          <span class="p-music-tile" aria-hidden="true">♫</span>
          <span><span class="p-station-song">${esc(track.title)}</span><span class="p-station-artist">Local music · <span class="p-station-clock"></span> / ${fmt(track.duration)}</span></span>
        </button>
        <div class="p-station-progress" aria-hidden="true"><span></span></div>
        <div class="p-station-caption">Station picked for you</div>
        <div class="p-station-actions">
          <button type="button" class="p-btn" data-act="vibe" aria-pressed="${state.vibeLocked}">${icon('lock')}${state.vibeLocked ? 'Release' : 'Vibe lock'}</button>
          <button type="button" class="p-btn" data-act="new-mix">${icon('mix')}New mix</button>
          <button type="button" class="p-btn" data-act="end">${icon('stop')}End</button>
        </div>
        ${slowed ? `<div class="p-slowed-run"><div><strong>${slowed.label} set</strong><span>${slowed.note}</span></div><button type="button" class="p-btn" data-act="back-to-normal">Back to normal</button></div>`
          : `<div class="p-slow"><button type="button" class="p-btn p-btn-wide" data-act="slow-menu" aria-expanded="${ui.slowMenu}">${icon('slow')}Slow it down</button>
            ${ui.slowMenu ? `<div class="p-menu" role="menu">${SLOWED_PRESETS.map(p => `<button type="button" role="menuitem" data-slow="${p.id}">${p.label}</button>`).join('')}<button type="button" role="menuitem" data-slow="surprise">Surprise me</button></div>` : ''}</div>`}
      </article>
      <div class="p-section-label">Mood</div>
      <div class="p-moods" role="group" aria-label="Station mood">${MOODS.map(mood => `<button type="button" class="p-mood" data-mood="${mood}" aria-pressed="${state.mood === mood}" style="--mood:${MOOD_COLORS[mood]}" ${state.vibeLocked && state.mood !== mood ? 'disabled' : ''}><span></span>${MOOD_NAMES[mood]}</button>`).join('')}</div>
      <button type="button" class="p-btn p-btn-wide" data-act="not-for-me">${icon('thumbDown')}Not for me</button>
      <div class="p-section-label">Up next</div>
      <ol class="p-list">${upcoming.map(t => rowHtml(t, false)).join('')}</ol>
      <p class="p-foot">${playing ? 'Playing on this phone, no server needed.' : 'Paused. Radio plays your own music offline.'}</p>`;
  }
  function rowHtml(t, current) {
    return `<li><button type="button" class="p-row${current ? ' current' : ''}" data-play="${t.id}"><span class="p-row-art" style="background:${t.color}"></span><span class="p-row-copy"><span>${esc(t.title)}</span><span>${esc(t.artist)} · ${fmt(t.duration)}</span></span><span class="p-row-mood" style="--mood:${MOOD_COLORS[moodOf(t.id)]}"></span></button></li>`;
  }
  function libraryPanel(state) {
    const list = libraryTracks(ui.query, ui.sort);
    return `
      <div class="p-sorts" role="group" aria-label="Sort">${[['title', 'Title'], ['artist', 'Artist'], ['duration', 'Length']].map(([id, label]) => `<button type="button" class="p-chip" data-sort="${id}" aria-pressed="${ui.sort === id}">${label}</button>`).join('')}</div>
      <p class="p-count">${list.length} song${list.length === 1 ? '' : 's'}${ui.query ? ` matching “${esc(ui.query)}”` : ' · your music folder'}</p>
      <ol class="p-list">${list.map(t => rowHtml(t, t.id === state.currentId)).join('') || '<li class="p-empty">No songs match.</li>'}</ol>`;
  }
  function settingsPanel() {
    const left = ui.sleepUntil ? Math.max(1, Math.ceil((ui.sleepUntil - Date.now()) / 60000)) : 0;
    return `
      <div class="p-section-label">Appearance</div>
      <div class="p-card">
        <div class="p-set"><span>Palette</span><div class="p-seg" role="group" aria-label="Palette">${[['ocean', 'Ocean Blue'], ['teal', 'Deep Teal']].map(([id, l]) => `<button type="button" data-palette="${id}" aria-pressed="${ui.palette === id}">${l}</button>`).join('')}</div></div>
        <div class="p-set"><span>Theme</span><div class="p-seg" role="group" aria-label="Theme">${[['light', 'Light'], ['dark', 'Dark']].map(([id, l]) => `<button type="button" data-theme="${id}" aria-pressed="${ui.theme === id}">${l}</button>`).join('')}</div></div>
      </div>
      <div class="p-section-label">Playback</div>
      <div class="p-card">
        <label class="p-set p-switch"><span><strong>Volume normalization</strong><small>Turns loud songs down toward −14 LUFS. Never boosts.</small></span><input type="checkbox" data-act="normalize" ${ui.normalize ? 'checked' : ''}></label>
        <div class="p-set p-col"><span><strong>Sleep timer</strong><small>${left ? `Stops in ${left} min` : 'Off'}</small></span><div class="p-sorts">${[15, 30, 45, 60].map(m => `<button type="button" class="p-chip" data-sleep="${m}">${m} min</button>`).join('')}${left ? '<button type="button" class="p-chip" data-sleep="0">Cancel</button>' : ''}</div></div>
      </div>
      <div class="p-section-label">Desktop</div>
      <div class="p-card"><div class="p-set p-col"><span><strong>Not paired</strong><small>Pair over USB to match songs, sync likes and playlists, and hear desktop voices. Playback never needs the desktop.</small></span></div></div>`;
  }
  function sheetContent(state, playing) {
    const track = currentTrack(state); const liked = state.likedIds.includes(track.id);
    const slowed = SLOWED_PRESETS.find(p => p.id === state.slowed);
    $('.p-sheet-backdrop').style.setProperty('--mood', MOOD_COLORS[state.mood]);
    $('.p-sheet-backdrop').style.setProperty('--art', track.color);
    $('[data-act="sheet-queue"]').setAttribute('aria-pressed', String(ui.sheetQueue));
    const index = state.queue.findIndex(t => t.id === state.currentId);
    $('.p-sheet-content').innerHTML = ui.sheetQueue
      ? `<div class="p-section-label">Queue</div><ol class="p-list">${[...state.queue.slice(index), ...state.queue.slice(0, index)].map((t, i) => rowHtml(t, i === 0)).join('')}</ol>`
      : `<div class="p-art" style="--art:${track.color};--mood:${MOOD_COLORS[state.mood]}"></div><div class="p-sheet-title">${esc(track.title)}</div><div class="p-sheet-artist">${esc(track.artist)}</div>${slowed ? `<span class="p-chip p-chip-slow">${slowed.label}</span>` : ''}`;
    $('.p-sheet-controls').innerHTML = `
      <button type="button" class="p-icon" data-act="not-for-me" aria-label="Not for me">${icon('thumbDown')}</button>
      <button type="button" class="p-icon" data-act="replay" aria-label="Replay">${icon('replay')}</button>
      <button type="button" class="p-icon p-play" data-act="toggle" aria-label="${playing ? 'Pause' : 'Play'}">${icon(playing ? 'pause' : 'play')}</button>
      <button type="button" class="p-icon" data-act="next" aria-label="Next">${icon('next')}</button>
      <button type="button" class="p-icon p-like" data-act="like" aria-pressed="${liked}" aria-label="${liked ? 'Unlike' : 'Like'}">${icon('heart')}</button>`;
  }

  function render() {
    const { state, position, playing } = api.get(); const track = currentTrack(state);
    phone.dataset.palette = ui.palette; phone.dataset.theme = ui.theme;
    phone.style.setProperty('--mood', MOOD_COLORS[state.mood]);
    // Panels re-render only when what they show changes, so focus and the search caret survive the clock.
    const key = JSON.stringify([ui.tab, ui.onAir, ui.slowMenu, ui.query, ui.sort, ui.palette, ui.theme, ui.normalize, ui.sleepUntil, playing, state, ui.tab === 'settings' && Math.floor(Date.now() / 60000)]);
    if (key !== ui.lastKey) {
      ui.lastKey = key;
      const focusedAct = root.ownerDocument.activeElement?.closest?.('#p-body [data-act],#p-body [data-mood],#p-body [data-sort],#p-body [data-play],#p-body [data-palette],#p-body [data-theme],#p-body [data-sleep],#p-body [data-slow]');
      const focusSelector = focusedAct ? ['data-act', 'data-mood', 'data-sort', 'data-play', 'data-palette', 'data-theme', 'data-sleep', 'data-slow'].map(a => focusedAct.hasAttribute(a) ? `[${a}="${focusedAct.getAttribute(a)}"]` : '').join('') : null;
      body.innerHTML = ui.tab === 'radio' ? radioPanel(state, playing) : ui.tab === 'library' ? libraryPanel(state) : settingsPanel();
      if (focusSelector) body.querySelector(focusSelector)?.focus();
      $('#p-title').textContent = { radio: 'Radio', library: 'Library', settings: 'Settings' }[ui.tab];
      $('.p-search').hidden = ui.tab !== 'library';
      body.setAttribute('aria-labelledby', `p-tab-${ui.tab}`);
      root.querySelectorAll('[data-tab]').forEach(tab => { tab.setAttribute('aria-selected', String(tab.dataset.tab === ui.tab)); tab.tabIndex = tab.dataset.tab === ui.tab ? 0 : -1; });
      $('.p-mini-title').textContent = track.title; $('.p-mini-artist').textContent = ui.onAir ? 'On air · ' + (state.vibeLocked ? 'Vibe locked' : MOOD_NAMES[state.mood]) : track.artist;
      $('.p-mini-art').style.background = track.color;
      $('.p-mini-play').innerHTML = icon(playing ? 'pause' : 'play'); $('.p-mini-play').setAttribute('aria-label', playing ? 'Pause' : 'Play');
      if (!sheet.hidden) sheetContent(state, playing);
    }
    if (ui.tab === 'radio' && ui.onAir) {
      $('.p-station-clock').textContent = fmt(position);
      $('.p-station-progress span').style.width = `${Math.min(100, position / track.duration * 100)}%`;
    }
    $('.p-mini-progress span').style.width = `${Math.min(100, position / track.duration * 100)}%`;
    seek.max = track.duration; if (root.ownerDocument.activeElement !== seek) seek.value = position;
    seek.setAttribute('aria-valuetext', `${fmt(position)} of ${fmt(track.duration)}`);
    seek.style.setProperty('--fill', `${Math.min(100, position / track.duration * 100)}%`);
    $('.p-el').textContent = fmt(position); $('.p-du').textContent = fmt(track.duration);
  }

  function openSheet(open) {
    sheet.hidden = !open; ui.sheet = open; ui.lastKey = '';
    render();
    (open ? $('[data-act="close-sheet"]') : $('.p-mini-open'))?.focus();
  }
  function setSleep(minutes) {
    clearTimeout(ui.sleepTimer); ui.sleepUntil = minutes ? Date.now() + minutes * 60000 : 0;
    if (minutes) ui.sleepTimer = setTimeout(() => { ui.sleepUntil = 0; api.play(false); api.notify('Sleep timer ended. Playback paused.'); }, minutes * 60000);
    api.notify(minutes ? `Sleep timer set for ${minutes} minutes.` : 'Sleep timer cancelled.');
    render();
  }

  root.addEventListener('click', event => {
    const target = event.target.closest('button,[data-act],input'); if (!target || !root.contains(target)) return;
    const { act, tab, mood, play, sort, palette, theme, sleep, slow } = target.dataset;
    if (act === 'toggle') { api.play(!api.get().playing); return; }
    if (act === 'open-sheet') return openSheet(true);
    if (act === 'close-sheet') return openSheet(false);
    if (act === 'sheet-queue') { ui.sheetQueue = !ui.sheetQueue; ui.lastKey = ''; return render(); }
    if (act === 'start-station') { ui.onAir = true; api.newMix(); api.play(true); return; }
    if (act === 'end') { ui.onAir = false; ui.slowMenu = false; api.play(false); api.notify('Station ended. Your queue stays put.'); return; }
    if (act === 'new-mix') return api.newMix();
    if (act === 'not-for-me') return api.notForMe();
    if (act === 'replay') return api.replay();
    if (act === 'next') return api.next();
    if (act === 'like') return api.like();
    if (act === 'vibe') return api.vibe();
    if (act === 'slow-menu') { ui.slowMenu = !ui.slowMenu; render(); body.querySelector('[data-slow]')?.focus(); return; }
    if (act === 'back-to-normal') return api.slow(null);
    if (act === 'normalize') { ui.normalize = target.checked; api.notify(ui.normalize ? 'Normalization on (preview).' : 'Normalization off.'); return render(); }
    if (slow) { ui.slowMenu = false; return api.slow(slow === 'surprise' ? SLOWED_PRESETS[Math.floor(Math.random() * SLOWED_PRESETS.length)].id : slow); }
    if (tab) { ui.tab = tab; ui.slowMenu = false; render(); return; }
    if (mood) return api.setMood(mood);
    if (play) {
      const list = ui.tab === 'library' && sheet.hidden ? libraryTracks(ui.query, ui.sort) : api.get().state.queue;
      return api.playFrom(list, play);
    }
    if (sort) { ui.sort = sort; return render(); }
    if (palette) { ui.palette = palette; save('demo-phone-palette', palette); return render(); }
    if (theme) { ui.theme = theme; save('demo-phone-theme', theme); return render(); }
    if (sleep !== undefined) return setSleep(Number(sleep));
  });
  root.addEventListener('keydown', event => {
    if (event.key === 'Escape' && !sheet.hidden) { openSheet(false); return; }
    if (event.key === 'Escape' && ui.slowMenu) { ui.slowMenu = false; render(); body.querySelector('[data-act="slow-menu"]')?.focus(); return; }
    const tab = event.target.closest?.('[role="tab"]');
    if (tab && (event.key === 'ArrowRight' || event.key === 'ArrowLeft')) {
      const tabs = [...root.querySelectorAll('[role="tab"]')]; const next = tabs[(tabs.indexOf(tab) + (event.key === 'ArrowRight' ? 1 : tabs.length - 1)) % tabs.length];
      ui.tab = next.dataset.tab; render(); next.focus();
    }
  });
  query.addEventListener('input', () => { ui.query = query.value; render(); });
  seek.addEventListener('input', () => api.seek(Number(seek.value)));
  return { render };
}
