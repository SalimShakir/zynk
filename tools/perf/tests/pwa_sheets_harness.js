/* Behaviour harness for the sheet drag-to-dismiss recognizer.
 *
 * The real `sheetSpring` / `sheetStopMotion` / `sheetOpen` helpers and the
 * real `makeSheetDragger` are lifted out of index.html and run against a
 * tiny DOM shim with a controllable clock, requestAnimationFrame queue and
 * orientation media query. Prints one JSON object for the Python test.
 */
'use strict';
const fs = require('fs');
const vm = require('vm');

const html = fs.readFileSync(process.argv[2], 'utf8').replace(/\r\n/g, '\n');
function between(startMarker, endMarker) {
  const a = html.indexOf(startMarker);
  const b = html.indexOf(endMarker, a + startMarker.length);
  if (a < 0 || b < 0) throw new Error('missing ' + startMarker);
  return html.slice(a, b);
}
const helpers = between('const reducedMotion = window.matchMedia', '/* ===== OC-DOM-END ===== */');
const dragSrc = between('function makeSheetDragger(', "makeSheetDragger('ocPanel'");

class El {
  constructor(tag, classes, parent) {
    this.tagName = String(tag).toUpperCase();
    this.classes = new Set(classes || []);
    this.parentElement = parent || null;
    this.children = [];
    this.style = {};
    this.listeners = {};
    this.captured = new Set();
    this.rectWidth = 360;
    this.rectHeight = 600;
    const self = this;
    this.classList = {
      add: (...c) => c.forEach(x => self.classes.add(x)),
      remove: (...c) => c.forEach(x => self.classes.delete(x)),
      contains: c => self.classes.has(c),
      toggle: (c, on) => { const v = on === undefined ? !self.classes.has(c) : !!on; if (v) self.classes.add(c); else self.classes.delete(c); return v; },
    };
  }
  append(child) { child.parentElement = this; this.children.push(child); return child; }
  contains(node) { let n = node; while (n) { if (n === this) return true; n = n.parentElement; } return false; }
  matches(sel) {
    return String(sel).split(',').map(s => s.trim()).some(s => {
      if (s.charAt(0) === '.') return this.classes.has(s.slice(1));
      return this.tagName.toLowerCase() === s.toLowerCase();
    });
  }
  closest(sel) { let n = this; while (n) { if (n.matches(sel)) return n; n = n.parentElement; } return null; }
  addEventListener(name, fn) { (this.listeners[name] = this.listeners[name] || []).push(fn); }
  emit(name, ev) { (this.listeners[name] || []).forEach(fn => fn(ev)); }
  setPointerCapture(id) { this.captured.add(id); }
  hasPointerCapture(id) { return this.captured.has(id); }
  releasePointerCapture(id) { this.captured.delete(id); }
  getBoundingClientRect() { return { left: 0, top: 0, width: this.rectWidth, height: this.rectHeight }; }
}

let now = 1000;
const raf = new Map();
let rafSeq = 0;
const landQuery = { matches: false, listeners: [], addEventListener(n, fn) { if (n === 'change') this.listeners.push(fn); } };
const reducedQuery = { matches: false, addEventListener() {} };
const registry = new Map();
const sandbox = {
  console,
  performance: { now: () => now },
  requestAnimationFrame(fn) { const id = ++rafSeq; raf.set(id, fn); return id; },
  cancelAnimationFrame(id) { raf.delete(id); },
  window: {
    matchMedia(q) {
      if (q.indexOf('orientation: landscape') >= 0) return landQuery;
      if (q.indexOf('prefers-reduced-motion') >= 0) return reducedQuery;
      return { matches: false, addEventListener() {} };
    },
    innerWidth: 390,
    innerHeight: 844,
    addEventListener() {},
  },
  document: { addEventListener() {}, getElementById: id => registry.get(id) || null },
  $: id => registry.get(id) || null,
  paused: false,
  started: true,
  Math, Date, String, Number, Boolean, Array, Object, isFinite, NaN, Infinity,
};
sandbox.globalThis = sandbox;
vm.createContext(sandbox);
vm.runInContext(helpers + '\n' + dragSrc +
  '\nglobalThis.__makeSheetDragger = makeSheetDragger;', sandbox);
const makeSheetDragger = sandbox.__makeSheetDragger;

function ev(type, target, x, y) {
  return { type, target, pointerId: 1, pointerType: 'touch', clientX: x || 0, clientY: y || 0, button: 0, isPrimary: true };
}
function runFrames() {
  let guard = 0;
  while (raf.size && guard++ < 400) {
    now += 16;
    const callbacks = Array.from(raf.values());
    raf.clear();
    callbacks.forEach(fn => fn(now));
  }
  return guard;
}
function resetEl(el) {
  el.style = {};
  el.__sheetMotion = null;
  el.captured.clear();
  el.classes = new Set(['sheet', 'open']);
}

const out = {};
const settings = new El('aside', ['sheet', 'open']);
registry.set('settings', settings);
const head = settings.append(new El('div', ['sheet-h']));
const title = head.append(new El('h2'));
const closeBtn = head.append(new El('button', ['ibtn']));
const scroll = settings.append(new El('div', ['scroll']));
const slider = scroll.append(new El('input'));
let dismissed = 0;
makeSheetDragger('settings', null, () => { dismissed++; settings.classList.remove('open'); });

/* 1. Sliders and scroll regions never start a panel drag. */
settings.emit('pointerdown', ev('pointerdown', slider, 100, 100));
settings.emit('pointermove', ev('pointermove', slider, 100, 190));
settings.emit('pointerup', ev('pointerup', slider, 100, 190));
out.sliderNoDrag = !settings.style.translate && !settings.classList.contains('sheet--dragging') &&
  !settings.hasPointerCapture(1) && dismissed === 0;
settings.emit('pointerdown', ev('pointerdown', scroll, 100, 100));
settings.emit('pointermove', ev('pointermove', scroll, 100, 190));
settings.emit('pointerup', ev('pointerup', scroll, 100, 190));
out.scrollNoDrag = !settings.style.translate && dismissed === 0;
settings.emit('pointerdown', ev('pointerdown', closeBtn, 100, 20));
settings.emit('pointermove', ev('pointermove', closeBtn, 100, 120));
out.buttonNoDrag = !settings.style.translate && dismissed === 0;

/* 2. Small slow drags follow the finger then spring back (no dismissal). */
resetEl(settings); dismissed = 0; raf.clear(); now = 2000;
settings.emit('pointerdown', ev('pointerdown', title, 100, 200));
settings.emit('pointermove', ev('pointermove', title, 100, 230));
out.followsFinger = settings.style.translate === '0.00px 30.00px' &&
  settings.classList.contains('sheet--dragging');
settings.emit('pointerup', ev('pointerup', title, 100, 230));
out.snapBackAnimates = !!settings.style.translate;
runFrames();
out.snapBackCleared = !settings.style.translate && !settings.classList.contains('sheet--dragging') && dismissed === 0;

/* 3. A fast flick dismisses with a full off-screen animation, then closes. */
resetEl(settings); dismissed = 0; raf.clear(); now = 3000;
settings.emit('pointerdown', ev('pointerdown', title, 100, 100));
now = 3020; settings.emit('pointermove', ev('pointermove', title, 100, 150));
now = 3040; settings.emit('pointermove', ev('pointermove', title, 100, 200));
settings.emit('pointerup', ev('pointerup', title, 100, 200));
out.dismissAnimating = dismissed === 0 && !!settings.style.translate && !!settings.style.opacity;
const dismissFrames = runFrames();
out.dismissedAfterAnimation = dismissed === 1 && !settings.style.translate && !settings.style.opacity &&
  !settings.classList.contains('sheet--dragging') && !settings.classes.has('open');
out.dismissUsesFrames = dismissFrames > 1;

/* 4. Pointer cancellation springs back and never dismisses. */
resetEl(settings); dismissed = 0; raf.clear(); now = 4000;
settings.emit('pointerdown', ev('pointerdown', title, 100, 100));
settings.emit('pointermove', ev('pointermove', title, 100, 300));
out.cancelHadMoved = settings.style.translate === '0.00px 200.00px';
settings.emit('pointercancel', ev('pointercancel', title, 100, 300));
runFrames();
out.cancelSnapsBack = dismissed === 0 && !settings.style.translate &&
  !settings.classList.contains('sheet--dragging');

/* 5. Landscape (and wide layout) dismisses rightward, not downward. */
resetEl(settings); dismissed = 0; raf.clear(); now = 5000;
landQuery.matches = true;
settings.rectWidth = 400; settings.rectHeight = 600;
settings.emit('pointerdown', ev('pointerdown', title, 50, 300));
settings.emit('pointermove', ev('pointermove', title, 160, 310));
out.landscapeFollowsX = settings.style.translate === '110.00px 0.00px';
settings.emit('pointerup', ev('pointerup', title, 160, 310));
runFrames();
out.landscapeSmallSnapsBack = dismissed === 0 && !settings.style.translate;
/* Perpendicular (portrait-style) drag in landscape is ignored. */
settings.emit('pointerdown', ev('pointerdown', title, 50, 300));
settings.emit('pointermove', ev('pointermove', title, 52, 380));
settings.emit('pointerup', ev('pointerup', title, 52, 380));
out.landscapeRejectsVertical = dismissed === 0 && !settings.style.translate;

/* 6. Rotation mid-drag cancels the gesture on the safe side (snaps back). */
resetEl(settings); dismissed = 0; raf.clear(); now = 6000;
landQuery.matches = false;
settings.emit('pointerdown', ev('pointerdown', title, 100, 100));
settings.emit('pointermove', ev('pointermove', title, 100, 200));
landQuery.matches = true;
landQuery.listeners.forEach(fn => fn({ matches: true }));
runFrames();
out.rotationCancelsDrag = dismissed === 0 && !settings.style.translate &&
  !settings.classList.contains('sheet--dragging');
landQuery.matches = false;

/* 7. Reduced motion: still tracks the finger, then snaps without rAF. */
resetEl(settings); dismissed = 0; raf.clear(); now = 7000;
reducedQuery.matches = true;
settings.emit('pointerdown', ev('pointerdown', title, 100, 100));
settings.emit('pointermove', ev('pointermove', title, 100, 220));
out.reducedMotionFollows = settings.style.translate === '0.00px 120.00px';
now = 7020; settings.emit('pointermove', ev('pointermove', title, 100, 320));
now = 7040;
settings.emit('pointerup', ev('pointerup', title, 100, 320));
out.reducedMotionNoAnim = dismissed === 1 && raf.size === 0 && !settings.style.translate;
reducedQuery.matches = false;

/* 8. Overlay-hosted panels behave the same (System/OpenCode pattern). */
const sysOverlay = new El('div', ['overlay']);
const sysSheet = sysOverlay.append(new El('aside', ['sheet', 'open']));
const sysHead = sysSheet.append(new El('div', ['sheet-h']));
const sysTitle = sysHead.append(new El('h2'));
registry.set('sysPanel', sysSheet);
registry.set('sysOverlay', sysOverlay);
let sysDismissed = 0;
makeSheetDragger('sysPanel', 'sysOverlay', () => { sysDismissed++; sysSheet.classList.remove('open'); });
now = 8000;
sysOverlay.emit('pointerdown', ev('pointerdown', sysTitle, 100, 100));
now = 8020; sysOverlay.emit('pointermove', ev('pointermove', sysTitle, 100, 160));
now = 8040; sysOverlay.emit('pointermove', ev('pointermove', sysTitle, 100, 220));
out.overlayFollows = sysSheet.style.translate === '0.00px 120.00px';
sysOverlay.emit('pointerup', ev('pointerup', sysTitle, 100, 220));
runFrames();
out.overlayDismisses = sysDismissed === 1 && !sysSheet.style.translate;

/* 9. Pointer capture loss without pointerup also cleans up. */
resetEl(settings); dismissed = 0; raf.clear(); now = 9000;
settings.emit('pointerdown', ev('pointerdown', title, 100, 100));
settings.emit('pointermove', ev('pointermove', title, 100, 260));
settings.emit('lostpointercapture', ev('lostpointercapture', title, 100, 260));
runFrames();
out.lostCaptureCleans = dismissed === 0 && !settings.style.translate &&
  !settings.classList.contains('sheet--dragging');

process.stdout.write(JSON.stringify(out, null, 2));
