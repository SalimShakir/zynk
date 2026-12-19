/* The Now Playing card's live progress / seek block, exercised outside a
 * browser. The block from `/* Now Playing card:` up to the next section is
 * lifted verbatim from index.html and run in a VM against a tiny DOM shim,
 * so the tests drive the real ticker, scrub and seek code.
 *
 * Prints one JSON object the Python test asserts on.
 */
'use strict';
const fs = require('fs');
const vm = require('vm');

class El {
  constructor(id, classes) {
    this.id = id || '';
    this.classes = new Set(classes || []);
    this.attrs = {};
    this.hidden = false;
    this.children = [];
    this.listeners = {};
    this.textContent = '';
    this.captured = new Set();
    this.rect = { left: 0, top: 0, width: 0, height: 0, right: 0, bottom: 0 };
    this._style = {};
    const self = this;
    this.classList = {
      add: c => self.classes.add(c),
      remove: c => self.classes.delete(c),
      contains: c => self.classes.has(c),
      toggle: (c, on) => {
        if (on === undefined) on = !self.classes.has(c);
        if (on) self.classes.add(c); else self.classes.delete(c);
        return on;
      },
    };
    this.style = {
      setProperty(k, v) { self._style[k] = String(v); },
      getPropertyValue(k) { return self._style[k] || ''; },
      backgroundImage: '',
    };
  }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; }
  addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); }
  emit(type, ev) {
    ev = ev || {};
    if (!ev.preventDefault) ev.preventDefault = () => { ev.defaultPrevented = true; };
    if (!ev.stopPropagation) ev.stopPropagation = () => { ev.stopped = true; };
    for (const fn of (this.listeners[type] || []).slice()) fn(ev);
    return ev;
  }
  appendChild(ch) { this.children.push(ch); return ch; }
  getBoundingClientRect() { return this.rect; }
  setPointerCapture(id) { this.captured.add(id); }
  releasePointerCapture(id) { this.captured.delete(id); }
  hasPointerCapture(id) { return this.captured.has(id); }
}

const map = new Map();
const card = new El('npCard', ['np-card', 'noart']);
const artEl = new El('npArt');
const ambient = new El('npAmbient');
const titleEl = new El('npTitle');
const subEl = new El('npSub');
const prog = new El('npProg');
const bar = new El('npBar');
bar.rect = { left: 100, top: 0, width: 200, height: 4, right: 300, bottom: 4 };
const posEl = new El('npPos');
const remEl = new El('npRem');
const useEl = new El('npPlayUse');
useEl.setAttribute('href', '#i-play');
[['npCard', card], ['npArt', artEl], ['npAmbient', ambient], ['npTitle', titleEl],
 ['npSub', subEl], ['npProg', prog], ['npBar', bar], ['npPos', posEl], ['npRem', remEl],
].forEach(([id, el]) => map.set(id, el));

const documentShim = {
  createElement: tag => new El(tag),
  querySelector: sel => (sel === '#sysMediaGrid .sys-play use' ? useEl : null),
};

let nowMs = 0;
const perf = { now: () => nowMs };
const windowShim = { performance: perf };

const frames = [];
let haptics = 0;
const toasts = [];

let rafSeq = 0;
const rafs = new Map();
const sandbox = {
  console,
  document: documentShim,
  window: windowShim,
  performance: perf,
  requestAnimationFrame(fn) { const id = ++rafSeq; rafs.set(id, fn); return id; },
  cancelAnimationFrame(id) { rafs.delete(id); },
  clamp: (v, a, b) => Math.min(b, Math.max(a, v)),
  wsState: 'live',
  sysOpen: true,
  send(o) { frames.push(Object.assign({}, o)); return true; },
  haptic() { haptics++; },
  toast(msg) { toasts.push(String(msg)); },
  $: id => map.get(id) || null,
};
sandbox.globalThis = sandbox;
vm.createContext(sandbox);

const src = fs.readFileSync(process.argv[2], 'utf8');
const wrapped = src + `
;globalThis.__np = {
  apply: sysApplyMedia,
  start: npStartTicker,
  stop: npStopTicker,
  state: () => ({ npActive, npPlaying, npDur, npPosBase, npStamp, npDragging,
                  npDragPid, npDragPos, npSeekHoldUntil, npSeekTarget, npTickRaf }),
};`;
vm.runInContext(wrapped, sandbox);
const NP = sandbox.__np;

function flushRaf() {
  const pending = Array.from(rafs.values());
  rafs.clear();
  for (const fn of pending) fn(nowMs);
}

function snap() {
  const s = NP.state();
  return {
    pos: posEl.textContent,
    rem: remEl.textContent,
    prog: prog.style.getPropertyValue('--prog'),
    now: bar.getAttribute('aria-valuenow'),
    max: bar.getAttribute('aria-valuemax'),
    text: bar.getAttribute('aria-valuetext'),
    disabled: bar.getAttribute('aria-disabled'),
    seekable: bar.classes.has('seekable'),
    seeking: bar.classes.has('seeking'),
    title: titleEl.textContent,
    sub: subEl.textContent,
    playing: card.classes.has('playing'),
    icon: useEl.getAttribute('href'),
    raf: rafs.size,
    captured: Array.from(bar.captured),
    frames: frames.slice(),
    haptics,
    toasts: toasts.slice(),
    state: {
      active: s.npActive, playing: s.npPlaying, dur: s.npDur, base: s.npPosBase,
      dragging: s.npDragging, dragPid: s.npDragPid, dragPos: s.npDragPos,
      tickRaf: s.npTickRaf,
    },
  };
}

function resetLogs() {
  frames.length = 0;
  haptics = 0;
  toasts.length = 0;
}

const out = {};

/* 1. A live track paints and the local ticker advances it between polls. */
nowMs = 0;
NP.apply({ title: 'Song', artist: 'Artist', app: 'Spotify', playing: true, pos: 30, dur: 120 });
out.playStart = snap();
nowMs = 2500; flushRaf();
out.play2500 = snap();
nowMs = 12500; flushRaf();
out.play12500 = snap();

/* 2. Pausing stops the ticker and leaves the position where it is. */
nowMs = 20000;
NP.apply({ title: 'Song', artist: 'Artist', app: 'Spotify', playing: false, pos: 40, dur: 120 });
out.paused = snap();
nowMs = 30000; flushRaf();
out.pausedAfter = snap();

/* 3. Resuming restarts the ticker. */
NP.apply({ title: 'Song', artist: 'Artist', app: 'Spotify', playing: true, pos: 40, dur: 120 });
nowMs = 31000; flushRaf();
out.resumed = snap();

/* 4. Reaching the end clamps to the duration and stops the ticker. */
nowMs = 32000;
NP.apply({ title: 'Song', artist: 'Artist', app: 'Spotify', playing: true, pos: 119.5, dur: 120 });
out.nearEnd = snap();
nowMs = 33000; flushRaf();
out.atEnd = snap();

/* 5. Dragging previews locally, commits one seek on release, resumes, and
 *    ignores a stale poll within the seek hold window. */
resetLogs(); nowMs = 40000;
NP.apply({ title: 'Drag', artist: 'A', app: 'B', playing: true, pos: 10, dur: 100 });
out.dragReady = snap();
bar.emit('pointerdown', { pointerId: 7, pointerType: 'touch', isPrimary: true, clientX: 150 });
out.dragStart = snap();
nowMs = 43000; flushRaf();
out.dragHeld = snap();
bar.emit('pointermove', { pointerId: 7, clientX: 250 });
out.dragMove = snap();
bar.emit('pointerup', { pointerId: 7 });
out.seekCommit = snap();
nowMs = 44000; flushRaf();
out.afterSeekTick = snap();
NP.apply({ title: 'Drag', artist: 'A', app: 'B', playing: true, pos: 5, dur: 100 });
out.stalePoll = snap();
nowMs = 46000;
NP.apply({ title: 'Drag', artist: 'A', app: 'B', playing: true, pos: 20, dur: 100 });
out.postHoldPoll = snap();

/* 6. pointercancel aborts without sending and restores the live position. */
resetLogs(); nowMs = 47000;
NP.apply({ title: 'Drag', artist: 'A', app: 'B', playing: true, pos: 30, dur: 100 });
nowMs = 48000;
bar.emit('pointerdown', { pointerId: 9, pointerType: 'touch', isPrimary: true, clientX: 200 });
out.cancelStart = snap();
bar.emit('pointermove', { pointerId: 9, clientX: 220 });
out.cancelMove = snap();
bar.emit('pointercancel', { pointerId: 9 });
out.cancelEnd = snap();

/* 7. Keyboard seeking steps by 5s / 15s and jumps to the ends. */
resetLogs(); nowMs = 60000;
NP.apply({ title: 'Keys', artist: 'A', app: 'B', playing: false, pos: 50, dur: 100 });
const keySeq = [];
for (const key of ['ArrowRight', 'ArrowLeft', 'PageUp', 'PageDown', 'Home', 'End', 'x']) {
  const before = frames.length;
  const ev = bar.emit('keydown', { key });
  keySeq.push({
    key,
    prevented: !!ev.defaultPrevented,
    sent: frames.length > before ? frames[frames.length - 1].v : null,
    pos: posEl.textContent,
    rem: remEl.textContent,
    prog: prog.style.getPropertyValue('--prog'),
    now: bar.getAttribute('aria-valuenow'),
  });
}
out.keys = keySeq;
out.keyTotals = { frames: frames.slice(), haptics, toasts: toasts.slice() };

/* 8. Offline: keyboard and pointerdown refuse; dropping offline mid-drag
 *    cancels the commit and repaints the live position. */
resetLogs(); nowMs = 62000;
NP.apply({ title: 'Keys', artist: 'A', app: 'B', playing: false, pos: 12, dur: 100 });
sandbox.wsState = 'off';
const koff = bar.emit('keydown', { key: 'ArrowRight' });
out.offlineKey = {
  prevented: !!koff.defaultPrevented, toasts: toasts.slice(),
  frames: frames.slice(), pos: posEl.textContent, raf: rafs.size,
};
const toastsBeforePointer = toasts.length;
bar.emit('pointerdown', { pointerId: 3, pointerType: 'touch', isPrimary: true, clientX: 200 });
const poff = snap();
out.offlinePointer = {
  lastToast: toasts[toasts.length - 1], newToasts: toasts.length - toastsBeforePointer,
  frames: poff.frames, seeking: poff.seeking, raf: poff.raf, state: poff.state,
};

sandbox.wsState = 'live'; resetLogs(); nowMs = 70000;
NP.apply({ title: 'Drop', artist: 'A', app: 'B', playing: true, pos: 20, dur: 100 });
nowMs = 71000;
bar.emit('pointerdown', { pointerId: 4, pointerType: 'touch', isPrimary: true, clientX: 200 });
bar.emit('pointermove', { pointerId: 4, clientX: 240 });
sandbox.wsState = 'off';
bar.emit('pointerup', { pointerId: 4 });
out.dropRelease = snap();

/* 9. The ticker only runs while the panel is open; open starts it, close stops. */
sandbox.wsState = 'live'; resetLogs(); nowMs = 80000;
sandbox.sysOpen = false;
NP.apply({ title: 'Panel', artist: 'A', app: 'B', playing: true, pos: 10, dur: 100 });
out.panelClosed = snap();
nowMs = 81000;
sandbox.sysOpen = true;
NP.start();
flushRaf();
out.panelOpened = snap();
NP.stop();
out.panelStopped = snap();
nowMs = 84000; flushRaf();
out.afterStopTime = snap();

/* 10. An inactive media snapshot resets the card and disables seeking. */
sandbox.sysOpen = true; nowMs = 90000;
NP.apply({ title: 'Panel', artist: 'A', app: 'B', playing: true, pos: 10, dur: 100 });
NP.apply({ active: false });
out.inactive = snap();

/* 11. Legacy position/duration field names and a stream with no timeline. */
nowMs = 100000;
NP.apply({ title: 'Legacy', artist: '', app: '', playing: false, position: 12.5, duration: 60 });
out.legacy = snap();
nowMs = 110000;
NP.apply({ title: 'Radio', artist: '', app: '', playing: true, position: 0, duration: 0 });
out.stream = snap();

process.stdout.write(JSON.stringify(out));
