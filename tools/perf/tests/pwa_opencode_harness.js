/* The OpenCode activity logic, exercised outside a browser.
 *
 * The block below is lifted verbatim out of index.html (between the
 * OC-LOGIC markers) and the OC-DOM block is lifted too, so what runs
 * here is exactly what the phone runs. The only thing this file adds
 * is a very small DOM shim: enough for the sheet to render into and
 * for the tests to read back what it wrote.
 *
 * Everything it prints is a JSON object the Python test asserts on.
 */
'use strict';
const fs = require('fs');
const vm = require('vm');

/* ------------------------------------------------------------------ */
/* A DOM small enough to read and complete enough to render into.      */
/* ------------------------------------------------------------------ */
class El {
  constructor(tag) {
    this.tagName = String(tag || 'div').toUpperCase();
    this.children = [];
    this.attrs = {};
    this._text = '';
    this.hidden = false;
    this.listeners = {};
    this.classes = new Set();
    const self = this;
    this.classList = {
      add: (...c) => c.forEach(x => self.classes.add(x)),
      remove: (...c) => c.forEach(x => self.classes.delete(x)),
      contains: c => self.classes.has(c),
      toggle: (c, force) => {
        const on = force === undefined ? !self.classes.has(c) : !!force;
        if (on) self.classes.add(c); else self.classes.delete(c);
        return on;
      },
    };
  }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k] === undefined ? null : this.attrs[k]; }
  removeAttribute(k) { delete this.attrs[k]; }
  append(...nodes) { this.children.push(...nodes); }
  appendChild(node) { this.children.push(node); return node; }
  addEventListener(name, fn) { (this.listeners[name] = this.listeners[name] || []).push(fn); }
  removeEventListener() {}
  focus() {}
  blur() {}
  set textContent(v) { this._text = v === undefined || v === null ? '' : String(v); this.children = []; }
  get textContent() {
    if (this.children.length) return this.children.map(c => c.textContent || '').join('');
    return this._text;
  }
  set innerHTML(v) { this._text = v === undefined || v === null ? '' : String(v); this.children = []; }
  get innerHTML() { return this._text; }
  get value() { return this._value || ''; }
  set value(v) { this._value = v; }
  // Put the element back to how it started, without replacing it.
  // The panel code captured `ocOverlay` and `ocPanel` when it loaded,
  // so the test must never swap those objects out from under it.
  reset() {
    this.children = [];
    this.attrs = {};
    this._text = '';
    this.hidden = false;
    this.listeners = {};
    this.classes.clear();
  }
  // What the test reads: the text of this node and of its children.
  dump() {
    return {
      tag: this.tagName,
      text: this.textContent,
      attrs: Object.assign({}, this.attrs),
      classes: Array.from(this.classes),
      hidden: this.hidden,
      children: this.children.map(c => (c && c.dump ? c.dump() : { tag: String(c), text: String(c) })),
    };
  }
}

const registry = new Map();
const OC_IDS = ['ocOverlay', 'ocPanel', 'ocHero', 'ocBadge', 'ocBadgeIcon', 'ocBadgeTxt',
  'ocLink', 'ocLinkTxt', 'ocProject', 'ocMeta', 'ocAsk', 'ocAskIcon', 'ocAskTitle',
  'ocAskSub', 'ocList', 'ocEmpty', 'ocEmptyTitle', 'ocEmptySub', 'ocBtn', 'ocClose'];

function makeRegistry() {
  // The same element objects every time, only reset. The panel code
  // holds `ocOv` and `ocSheet` by reference from the moment it loads.
  for (const id of OC_IDS) {
    let el = registry.get(id);
    if (!el) {
      el = new El('div');
      el.id = id;
      registry.set(id, el);
    } else {
      el.reset();
    }
  }
}

const documentShim = {
  getElementById(id) {
    if (!registry.has(id)) {
      const el = new El('div');
      el.id = id;
      registry.set(id, el);
    }
    return registry.get(id);
  },
  createElement(tag) { return new El(tag); },
  createElementNS(ns, tag) { return new El(tag); },
  addEventListener() {},
  removeEventListener() {},
  body: new El('body'),
};

const toasts = [];
const haptics = [];
const timers = new Map();
let timerSeq = 0;

const sandbox = {
  console,
  document: documentShim,
  window: { addEventListener() {}, removeEventListener() {}, matchMedia: () => ({ matches: false }) },
  navigator: { vibrate() {} },
  localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  performance: { now: () => 0 },
  location: { protocol: 'https:', hostname: 'pc.local', search: '', href: 'https://pc.local/' },
  setTimeout(fn, ms) { const id = ++timerSeq; timers.set(id, { fn, ms }); return id; },
  clearTimeout(id) { timers.delete(id); },
  setInterval() { return 0; },
  clearInterval() {},
  requestAnimationFrame() { return 0; },
  cancelAnimationFrame() {},
  toast(msg, ms) { toasts.push({ msg, ms }); },
  haptic() { haptics.push(true); },
  $: id => documentShim.getElementById(id),
  wsState: 'live',
  started: true,
  uiOpen: 0,
  S: { showOc: false },
  Date,
  Math,
  JSON,
  Set,
  Map,
  Array,
  Object,
  String,
  Number,
  Boolean,
  isFinite,
  Infinity,
  NaN,
  undefined,
};
sandbox.globalThis = sandbox;
vm.createContext(sandbox);

/* ------------------------------------------------------------------ */
/* Load the real code                                                  */
/* ------------------------------------------------------------------ */
const logic = fs.readFileSync(process.argv[2], 'utf8');
const dom = fs.readFileSync(process.argv[3], 'utf8');
const src = logic + '\n' + dom + '\n;globalThis.__OC = OC; globalThis.__ocRender = ocRender;' +
  ';globalThis.__ocApplyFrame = ocApplyFrame; globalThis.__ocSyncConn = ocSyncConn;' +
  ';globalThis.__ocMarkBtn = ocMarkBtn; globalThis.__ocOpenPanel = openOcPanel;' +
  ';globalThis.__ocClosePanel = closeOcPanel; globalThis.__OC_MAX = OC_MAX_EVENTS;' +
  ';globalThis.__OC_STALE = OC_STALE_MS; globalThis.__OC_CHANNEL = OC_CHANNEL;';
vm.runInContext(src, sandbox, { filename: 'zynk-pwa-oc.js' });

const OC = sandbox.__OC;
const out = {};

/* ------------------------------------------------------------------ */
/* 1. Validation: what the phone accepts and what it drops             */
/* ------------------------------------------------------------------ */
function frame(kind, extra) {
  return Object.assign({ source: 'opencode', kind: kind, at: 1700000000000 }, extra || {});
}
out.accepted = {};
for (const k of ['running', 'waiting', 'done', 'interrupted', 'error', 'project']) {
  OC.clear();
  out.accepted[k] = !!OC.apply(frame(k, { session: 'ses_1', project: 'Zynk' }));
}
out.rejected = {
  notAnObject: OC.apply(null),
  array: OC.apply([]),
  string: OC.apply('nope'),
  number: OC.apply(7),
  wrongSource: OC.apply({ source: 'other', kind: 'running', at: 1 }),
  missingSource: OC.apply({ kind: 'running', at: 1 }),
  unknownKind: OC.apply(frame('session.reasoning.delta')),
  missingKind: OC.apply({ source: 'opencode', at: 1 }),
  kindNotString: OC.apply({ source: 'opencode', kind: 42, at: 1 }),
  missingAt: OC.apply({ source: 'opencode', kind: 'running' }),
  atNotNumber: OC.apply({ source: 'opencode', kind: 'running', at: 'yesterday' }),
  atNaN: OC.apply({ source: 'opencode', kind: 'running', at: NaN }),
  atZero: OC.apply({ source: 'opencode', kind: 'running', at: 0 }),
  atNegative: OC.apply({ source: 'opencode', kind: 'running', at: -5 }),
};
out.rejectedAllNull = Object.keys(out.rejected).every(k => out.rejected[k] === null);

/* ------------------------------------------------------------------ */
/* 2. Duplicates                                                       */
/* ------------------------------------------------------------------ */
OC.clear();
const one = frame('running', { session: 'ses_a', project: 'Zynk' });
out.firstApply = !!OC.apply(one);
out.duplicateApply = OC.apply(one);
out.duplicateRejected = out.duplicateApply === null;
out.eventCountAfterDuplicate = OC.events().length;

/* ------------------------------------------------------------------ */
/* 3. Out-of-order arrival                                             */
/* ------------------------------------------------------------------ */
OC.clear();
OC.apply(frame('running', { at: 3000, session: 'ses_c' }));
OC.apply(frame('running', { at: 1000, session: 'ses_a' }));
OC.apply(frame('running', { at: 2000, session: 'ses_b' }));
out.order = OC.events().map(e => e.session);
out.currentSession = OC.current() ? OC.current().session : null;

/* ------------------------------------------------------------------ */
/* 4. Bounded history                                                  */
/* ------------------------------------------------------------------ */
OC.clear();
for (let i = 0; i < 60; i++) OC.apply(frame('running', { at: 1000 + i, session: 'ses_' + i }));
out.boundedCount = OC.events().length;
out.boundedMax = sandbox.__OC_MAX;
out.boundedNewest = OC.events()[0].session;
out.boundedOldest = OC.events()[OC.events().length - 1].session;

/* ------------------------------------------------------------------ */
/* 5. The pending permission / form request                            */
/* ------------------------------------------------------------------ */
OC.clear();
out.askBefore = OC.ask();
OC.apply(frame('waiting', { at: 1000, detail: 'permission', session: 'ses_p' }));
out.askAfterPermission = OC.ask() ? OC.ask().type : null;
OC.apply(frame('running', { at: 2000, session: 'ses_p' }));
out.askAfterReply = OC.ask();
OC.clear();
OC.apply(frame('waiting', { at: 1000, detail: 'form', session: 'ses_f' }));
out.askAfterForm = OC.ask() ? OC.ask().type : null;
OC.apply(frame('running', { at: 2000, session: 'ses_f' }));
out.askAfterFormReply = OC.ask();
// A plain idle session must not raise, and must not clear, a request.
OC.clear();
OC.apply(frame('waiting', { at: 1000, detail: 'permission' }));
OC.apply(frame('waiting', { at: 1500, session: 'ses_p' }));
out.askSurvivesIdle = OC.ask() ? OC.ask().type : null;
// A stale "running" must not clear a newer request.
OC.clear();
OC.apply(frame('waiting', { at: 5000, detail: 'permission' }));
OC.apply(frame('running', { at: 1000 }));
out.askSurvivesOldRunning = OC.ask() ? OC.ask().type : null;

/* ------------------------------------------------------------------ */
/* 6. Stale / fresh                                                    */
/* ------------------------------------------------------------------ */
OC.clear();
out.staleNoEvents = OC.isStale(1000);
OC.apply(frame('running', { at: 1000 }));
out.staleFresh = OC.isStale(1000 + 1000);
out.staleOld = OC.isStale(1000 + sandbox.__OC_STALE + 1);
OC.markUnverified();
out.staleUnverified = OC.isStale(1000 + 1000);
OC.apply(frame('running', { at: 1000 + 2000 }));
out.staleAfterFreshEvent = OC.isStale(1000 + 2000);

/* An outage marks the feed unverified; the connection coming back
   clears that again, so the panel does not stay stale forever. */
OC.clear();
OC.apply(frame('running', { at: 1000 }));
OC.markUnverified();
out.staleDuringOutage = OC.isStale(1000 + 1000);
OC.markVerified();
out.staleAfterReconnect = OC.isStale(1000 + 1000);

/* ------------------------------------------------------------------ */
/* 7. Words and icons                                                  */
/* ------------------------------------------------------------------ */
out.labels = {
  running: OC.label({ kind: 'running' }),
  waitingIdle: OC.label({ kind: 'waiting' }),
  waitingPermission: OC.label({ kind: 'waiting', detail: 'permission' }),
  waitingForm: OC.label({ kind: 'waiting', detail: 'form' }),
  done: OC.label({ kind: 'done' }),
  interrupted: OC.label({ kind: 'interrupted' }),
  error: OC.label({ kind: 'error' }),
  project: OC.label({ kind: 'project' }),
  none: OC.label(null),
};
out.icons = {
  running: OC.icon({ kind: 'running' }),
  waitingIdle: OC.icon({ kind: 'waiting' }),
  waitingPermission: OC.icon({ kind: 'waiting', detail: 'permission' }),
  waitingForm: OC.icon({ kind: 'waiting', detail: 'form' }),
  done: OC.icon({ kind: 'done' }),
  interrupted: OC.icon({ kind: 'interrupted' }),
  error: OC.icon({ kind: 'error' }),
  project: OC.icon({ kind: 'project' }),
  none: OC.icon(null),
};
out.subjects = {
  permission: OC.subject({ kind: 'waiting', detail: 'permission' }),
  form: OC.subject({ kind: 'waiting', detail: 'form' }),
  error: OC.subject({ kind: 'error', detail: 'ProviderAuthError' }),
  projectAndSession: OC.subject({ kind: 'running', project: 'Zynk', session: 'ses_1' }),
  nothing: OC.subject({ kind: 'running' }),
};

/* ------------------------------------------------------------------ */
/* 8. Nothing sensitive survives                                       */
/* ------------------------------------------------------------------ */
OC.clear();
OC.apply(frame('running', {
  at: 1000,
  project: 'C:\\Users\\space\\Projects\\Secret',
  session: 'ses abc/../../etc/passwd',
  detail: 'token sk-live-abcdef is invalid',
}));
const stored = OC.events()[0];
out.sanitised = {
  project: stored.project,
  session: stored.session,
  detail: stored.detail,
};
out.sanitisedHasSlash = /[/\\]/.test(stored.project + stored.session);
out.sanitisedHasSpace = / /.test(stored.project + stored.session + stored.detail);
out.sanitisedHasSecret = JSON.stringify(stored).indexOf('Secret') >= 0 ||
  JSON.stringify(stored).indexOf('sk-live') >= 0;

/* A legitimate project survives untouched. */
OC.clear();
OC.apply(frame('running', { at: 1000, project: 'Zynk', session: 'ses_abc' }));
const good = OC.events()[0];
out.legitimate = { project: good.project, session: good.session };

/* A value that is too long is refused whole, not truncated into
   something that looks like a real name. */
OC.clear();
OC.apply(frame('running', { at: 1000, project: 'A'.repeat(300) }));
out.tooLongDropped = OC.events()[0].project === '';

/* ------------------------------------------------------------------ */
/* 9. The project shown is the newest one                              */
/* ------------------------------------------------------------------ */
OC.clear();
OC.apply(frame('running', { at: 1000, project: 'Alpha' }));
OC.apply(frame('project', { at: 2000, project: 'Beta' }));
out.project = OC.project();
out.currentAfterProjectOnly = OC.current() ? OC.current().kind : null;

/* ------------------------------------------------------------------ */
/* 10. Rendering: the sheet draws what the frame said                  */
/* ------------------------------------------------------------------ */
/* The phone only draws while the sheet is open, so the tests open it.
   The timestamps are "now", otherwise the feed would already be stale
   by the time it is drawn. */
const NOW = Date.now();

// Close whatever is open, wipe the elements, then optionally open.
function resetPanel(open) {
  sandbox.__ocClosePanel();
  makeRegistry();
  if (open) sandbox.__ocOpenPanel();
}

/* The shipped default is off: no panel opens until Settings enables it. */
resetPanel(false);
sandbox.S.showOc = false;
const uiDefaultBefore = sandbox.uiOpen;
sandbox.__ocOpenPanel();
out.defaultOff = {
  uiDelta: sandbox.uiOpen - uiDefaultBefore,
  overlayShown: registry.get('ocOverlay').classes.has('show'),
  sheetOpen: registry.get('ocPanel').classes.has('open'),
};
sandbox.S.showOc = true;

resetPanel(true);
OC.clear();
toasts.length = 0;
sandbox.wsState = 'live';
sandbox.__ocApplyFrame({ t: 'feat', k: 'dev.activity', n: 1, v: frame('running', { at: NOW, project: 'Zynk', session: 'ses_abc' }) });
sandbox.__ocSyncConn();
out.render = {
  badge: registry.get('ocBadgeTxt').textContent,
  badgeIcon: registry.get('ocBadgeIcon').getAttribute('href'),
  heroKind: registry.get('ocHero').getAttribute('data-oc'),
  project: registry.get('ocProject').textContent,
  meta: registry.get('ocMeta').textContent,
  rows: registry.get('ocList').children.length,
  rowText: registry.get('ocList').children.map(c => c.textContent),
  emptyHidden: registry.get('ocEmpty').hidden,
  askHidden: registry.get('ocAsk').hidden,
  btnLive: registry.get('ocBtn').classes.has('live'),
  btnWarn: registry.get('ocBtn').classes.has('warn'),
  link: registry.get('ocLinkTxt').textContent,
};
out.toastsAfterActivity = toasts.slice();

// A frame on another channel is ignored completely.
const before = OC.events().length;
sandbox.__ocApplyFrame({ t: 'feat', k: 'some.other.channel', n: 2, v: frame('running', { at: NOW + 1 }) });
out.otherChannelIgnored = OC.events().length === before;

// A malformed frame changes nothing.
sandbox.__ocApplyFrame({ t: 'feat', k: 'dev.activity', n: 3, v: { garbage: true } });
out.malformedIgnored = OC.events().length === before;

// The same event twice is the same event, whatever the frame number says.
sandbox.__ocApplyFrame({ t: 'feat', k: 'dev.activity', n: 4, v: frame('running', { at: NOW, project: 'Zynk', session: 'ses_abc' }) });
out.duplicateContentIgnored = OC.events().length === before;

// The frame number does not decide what an event is: a repeated number
// carrying something new is still a new event.
sandbox.__ocApplyFrame({ t: 'feat', k: 'dev.activity', n: 1, v: frame('running', { at: NOW + 2, project: 'Zynk', session: 'ses_def' }) });
out.repeatedVersionAccepted = OC.events().length === before + 1;

/* Permission request -> a toast while the panel is closed, and the
   attention card when it is open. */
resetPanel(false);
OC.clear();
toasts.length = 0;
sandbox.wsState = 'live';
sandbox.__ocApplyFrame({ t: 'feat', k: 'dev.activity', n: 10, v: frame('waiting', { at: NOW, detail: 'permission', project: 'Zynk', session: 'ses_p' }) });
out.toastOnClosedPanel = { count: toasts.length, msg: toasts[0] ? toasts[0].msg : '' };
out.toastIsInformational = toasts.every(t => /waiting for (permission|a form)/i.test(t.msg));

// Now open it: the card is drawn.
sandbox.__ocOpenPanel();
sandbox.__ocSyncConn();
out.renderPermission = {
  askHidden: registry.get('ocAsk').hidden,
  askTitle: registry.get('ocAskTitle').textContent,
  askIcon: registry.get('ocAskIcon').getAttribute('href'),
  badge: registry.get('ocBadgeTxt').textContent,
  btnWarn: registry.get('ocBtn').classes.has('warn'),
};

/* Disconnected: the card is dimmed and the connection chip says so. */
resetPanel(true);
OC.clear();
sandbox.wsState = 'off';
sandbox.__ocApplyFrame({ t: 'feat', k: 'dev.activity', n: 20, v: frame('running', { at: NOW, project: 'Zynk', session: 'ses_x' }) });
OC.markUnverified();          // exactly what the socket's onclose does
sandbox.__ocSyncConn();
out.renderOffline = {
  link: registry.get('ocLinkTxt').textContent,
  stale: registry.get('ocHero').classes.has('stale'),
};

/* Reconnecting. */
sandbox.wsState = 'connecting';
sandbox.__ocSyncConn();
out.renderReconnecting = { link: registry.get('ocLinkTxt').textContent };

/* The connection comes back: the stale marker is cleared, the feed is
   judged by time again. */
sandbox.wsState = 'live';
sandbox.__ocSyncConn();
out.renderReconnected = {
  link: registry.get('ocLinkTxt').textContent,
  stale: registry.get('ocHero').classes.has('stale'),
};

/* A feed that has gone quiet says so in words, not only by looking dim. */
resetPanel(true);
OC.clear();
sandbox.wsState = 'live';
sandbox.__ocApplyFrame({ t: 'feat', k: 'dev.activity', n: 30, v: frame('running', { at: NOW - 200000, project: 'Zynk', session: 'ses_q' }) });
out.renderQuiet = {
  meta: registry.get('ocMeta').textContent,
  stale: registry.get('ocHero').classes.has('stale'),
};

/* A fresh event makes it fresh again. */
sandbox.__ocApplyFrame({ t: 'feat', k: 'dev.activity', n: 31, v: frame('running', { at: Date.now(), project: 'Zynk', session: 'ses_q' }) });
out.renderFreshAgain = {
  meta: registry.get('ocMeta').textContent,
  stale: registry.get('ocHero').classes.has('stale'),
};

/* Empty state, no events at all. */
resetPanel(true);
OC.clear();
sandbox.wsState = 'live';
sandbox.__ocSyncConn();
out.renderEmpty = {
  emptyHidden: registry.get('ocEmpty').hidden,
  title: registry.get('ocEmptyTitle').textContent,
  rows: registry.get('ocList').children.length,
  badge: registry.get('ocBadgeTxt').textContent,
  meta: registry.get('ocMeta').textContent,
};

/* The panel opens and closes without leaking uiOpen. */
sandbox.__ocClosePanel();
const uiBefore = sandbox.uiOpen;
sandbox.__ocOpenPanel();
out.open = {
  uiDelta: sandbox.uiOpen - uiBefore,
  overlayShown: registry.get('ocOverlay').classes.has('show'),
  sheetOpen: registry.get('ocPanel').classes.has('open'),
  expanded: registry.get('ocBtn').getAttribute('aria-expanded'),
};
sandbox.__ocClosePanel();
out.close = {
  uiDelta: sandbox.uiOpen - uiBefore,
  overlayShown: registry.get('ocOverlay').classes.has('show'),
  expanded: registry.get('ocBtn').getAttribute('aria-expanded'),
};

/* Turning OpenCode off in settings blocks the panel and silences the
   waiting alerts, while frames still feed the state silently so turning
   it back on shows the latest activity. */
resetPanel(false);
OC.clear();
toasts.length = 0;
sandbox.wsState = 'live';
sandbox.S.showOc = false;
const uiDisabledBefore = sandbox.uiOpen;
sandbox.__ocOpenPanel();
out.disabledOpen = {
  uiDelta: sandbox.uiOpen - uiDisabledBefore,
  overlayShown: registry.get('ocOverlay').classes.has('show'),
  sheetOpen: registry.get('ocPanel').classes.has('open'),
};
sandbox.__ocApplyFrame({ t: 'feat', k: 'dev.activity', n: 40, v: frame('waiting', { at: NOW, detail: 'permission', project: 'Zynk', session: 'ses_t' }) });
sandbox.__ocSyncConn();
out.disabledAlerts = toasts.length;
out.disabledApplied = OC.current() ? OC.current().kind : null;
sandbox.S.showOc = true;
sandbox.__ocOpenPanel();
out.reenabled = {
  sheetOpen: registry.get('ocPanel').classes.has('open'),
  askHidden: registry.get('ocAsk').hidden,
  askTitle: registry.get('ocAskTitle').textContent,
};
sandbox.__ocClosePanel();

/* ------------------------------------------------------------------ */
/* 11. No polling: the only timer is a one-shot staleness marker      */
/* ------------------------------------------------------------------ */
out.timers = Array.from(timers.values()).map(t => t.ms);
out.timerCount = timers.size;

process.stdout.write(JSON.stringify(out, null, 2));
