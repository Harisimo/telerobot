/* B5 TEMPORARY TEST TOOL (manager only; hidden from normal users).
 *
 * Option B fallback: no debug-mode signal exists in the WebXR UI, so the
 * temporary "TEST: Stutter" General-tab toggle was stripped from
 * websocket-panel.js (byte-identical to B4) while the manager-side tool in
 * websocket-manager.js is preserved for later re-exposure.
 *
 * Deterministic no-browser coverage for the manager tool: 5 s countdown,
 * then repeated ~1 s raw controller-socket drops with reconnects through
 * the normal connect() path. Uses the REAL websocket-manager.js plus the
 * REAL (B4, stutter-free) websocket-panel.js, with the same vm + FakeSocket
 * + controllable-timer pattern as the existing B5/B4 JS harnesses. The tool
 * is driven via window.webSocketManager.toggleStutterTest() /
 * isStutterTestActive() directly — never via a panel button. No real
 * timers, no network, no hardware.
 */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

/* ---------- fake transport ---------- */
let closeCount = 0;
class FakeSocket {
  constructor(url) {
    FakeSocket.instances.push(this);
    this.url = url;
    this.readyState = FakeSocket.OPEN;
    this.sent = [];
    this.closed = false;
    this.onopen = null;
    this.onclose = null;
    this.onerror = null;
    this.onmessage = null;
  }
  send(message) { this.sent.push(JSON.parse(message)); }
  close() { this.closed = true; closeCount += 1; }
}
FakeSocket.OPEN = 1;
FakeSocket.instances = [];
const lastSocket = () => FakeSocket.instances.at(-1);
const allSent = () => FakeSocket.instances.flatMap((socket) => socket.sent);
const framePayloads = (messages) => messages.filter(
  (message) => message && typeof message.sequence === 'number' && message.left && message.right);

/* ---------- fake DOM ---------- */
class ClassList {
  constructor() { this.values = new Set(); }
  add(value) { this.values.add(value); }
  remove(value) { this.values.delete(value); }
  contains(value) { return this.values.has(value); }
}
class Element {
  constructor(tag) {
    this.tagName = tag;
    this.children = [];
    this.parentNode = null;
    this.attributes = {};
    this.components = {};
    this.listeners = new Map();
    this.classList = new ClassList();
  }
  setAttribute(name, value) {
    this.attributes[name] = value;
    if (name === 'class') {
      for (const item of String(value).split(/\s+/).filter(Boolean)) this.classList.add(item);
    }
    if (name === 'vr-button') {
      this.components['vr-button'] = {
        setText: (text) => { this.attributes.buttonText = text; },
        setColor: (color) => { this.attributes.buttonColor = color; },
        setDisabled: (disabled) => { this.attributes.buttonDisabled = disabled; },
      };
    }
  }
  getAttribute(name) { return this.attributes[name]; }
  appendChild(child) { child.parentNode = this; this.children.push(child); return child; }
  removeChild(child) {
    this.children = this.children.filter((item) => item !== child);
    child.parentNode = null;
  }
  addEventListener(name, callback) {
    const callbacks = this.listeners.get(name) || [];
    callbacks.push(callback);
    this.listeners.set(name, callbacks);
  }
  removeEventListener(name, callback) {
    const callbacks = this.listeners.get(name) || [];
    this.listeners.set(name, callbacks.filter((item) => item !== callback));
  }
  emit(name, detail = {}) {
    for (const callback of [...(this.listeners.get(name) || [])]) {
      callback.call(this, { type: name, detail });
    }
  }
}

const componentDefinitions = {};
const windowListeners = new Map();
const statuses = [];
const dispatchedTypes = [];
const window = {
  panelsLocked: true,
  _panelElements: [],
  location: { origin: 'http://localhost' },
  addEventListener: (name, callback) => {
    const callbacks = windowListeners.get(name) || [];
    callbacks.push(callback);
    windowListeners.set(name, callbacks);
  },
  removeEventListener: (name, callback) => {
    const callbacks = windowListeners.get(name) || [];
    windowListeners.set(name, callbacks.filter((item) => item !== callback));
  },
  dispatchEvent: (event) => {
    dispatchedTypes.push(event.type);
    for (const callback of windowListeners.get(event.type) || []) callback(event);
    return true;
  },
  localStorage: { getItem: () => null, setItem: () => {} },
  CustomEvent: class CustomEvent {
    constructor(type, options = {}) { this.type = type; this.detail = options.detail; }
  },
};
window.addEventListener('telerobot-stutter-test-status',
  (event) => statuses.push(String(event.detail)));
const document = {
  createElement: (tag) => new Element(tag),
  querySelector: () => new Element('a-entity'),
  querySelectorAll: () => [],
};

/* Controllable timers: every delay is captured so the spec timings are asserted. */
const pendingTimers = new Map();
let nextTimerId = 1;
const context = vm.createContext({
  AFRAME: { registerComponent: (name, definition) => { componentDefinitions[name] = definition; } },
  window,
  document,
  URL,
  // Browsers expose CustomEvent as a bare global; mirror that here so the
  // manager's window.dispatchEvent(new CustomEvent(...)) style resolves.
  CustomEvent: window.CustomEvent,
  WebSocket: FakeSocket,
  console,
  setTimeout: (fn, ms) => {
    const id = nextTimerId++;
    pendingTimers.set(id, { fn, ms });
    return id;
  },
  clearTimeout: (id) => { pendingTimers.delete(id); },
  setInterval: () => 0,
  clearInterval: () => {},
});
vm.runInContext(fs.readFileSync('src/telerobot/web_ui/js/websocket-manager.js', 'utf8'), context);
vm.runInContext(fs.readFileSync('src/telerobot/web_ui/js/components/websocket-panel.js', 'utf8'), context);

const manager = window.webSocketManager;
assert.ok(manager, 'real manager singleton is installed');
assert.equal(typeof manager.toggleStutterTest, 'function', 'toggleStutterTest exists');
assert.equal(typeof manager.isStutterTestActive, 'function', 'isStutterTestActive exists');

const definition = componentDefinitions['websocket-panel'];
assert.ok(definition, 'websocket-panel component is registered');
const root = new Element('a-entity');
const panel = Object.assign(Object.create(definition), {
  el: root,
  data: { width: 0.86, height: 0.92, position: { x: -1.35, y: 1.5, z: -1.5 } },
});
definition.init.call(panel);
// Flush the init-time deferred lock timer; the stutter tool owns no timers yet.
for (const [id, timer] of [...pendingTimers]) { pendingTimers.delete(id); timer.fn(); }
assert.equal(pendingTimers.size, 0, 'no timers pending after init');

/* Connect() invocation spy (counts calls, delegates to the real path). */
let connectCalls = 0;
const realConnect = manager.connect.bind(manager);
manager.connect = (...args) => { connectCalls += 1; return realConnect(...args); };

/* ---------- timer helpers ---------- */
function pendingIds() { return [...pendingTimers.keys()]; }
function fireId(id) {
  const timer = pendingTimers.get(id);
  assert.ok(timer, 'expected timer is pending');
  pendingTimers.delete(id);
  timer.fn();
}
function newestId(exclude = new Set()) {
  const ids = pendingIds().filter((id) => !exclude.has(id));
  assert.ok(ids.length > 0, 'a timer is pending');
  return ids[ids.length - 1];
}
function drainAll(exclude = new Set()) {
  let guard = 0;
  while (pendingIds().some((id) => !exclude.has(id))) {
    assert.ok(guard++ < 200, 'timer drain terminates');
    for (const id of pendingIds()) {
      if (!exclude.has(id)) fireId(id);
    }
  }
}
async function connectFresh() {
  const promise = manager.connect();
  lastSocket().onopen();
  assert.equal(await promise, true);
}
/* The hidden tool is driven via the manager API directly (no panel button). */
function toggleStutter() {
  manager.toggleStutterTest();
}

/* Serialize every constructed panel element for the hidden-tool scan. */
function serializeTree(element, out) {
  out.push(JSON.stringify({
    tag: element.tagName,
    attributes: element.attributes,
    classes: [...element.classList.values],
  }));
  for (const child of element.children) serializeTree(child, out);
  return out;
}

async function main() {
  /* t1: normal users cannot see the tool — the REAL panel exposes no
   * stutter element, label, or class anywhere in its constructed tree. */
  assert.equal(panel.stutterTestButton, undefined, 'panel exposes no stutter button field');
  assert.equal(panel.stutterTestStatusText, undefined, 'panel exposes no stutter status field');
  const serialized = serializeTree(root, []).join('\n');
  assert.ok(!serialized.includes('Stutter'),
    'no TEST: Stutter text anywhere in the constructed panel');
  assert.ok(!serialized.includes('stutter-test-toggle'),
    'no stutter-test-toggle class anywhere in the constructed panel');
  assert.ok(!serialized.includes('stutter-test-temporary'),
    'no stutter-test-temporary class anywhere in the constructed panel');
  assert.ok(!serialized.includes('STUTTER-TEST-TOOL'),
    'no tool marker anywhere in the constructed panel');

  /* t2: tooling is preserved in the manager, absent from the panel source. */
  const managerSource = fs.readFileSync('src/telerobot/web_ui/js/websocket-manager.js', 'utf8');
  assert.ok(managerSource.includes('STUTTER-TEST-TOOL'),
    'manager source still carries the STUTTER-TEST-TOOL marker');
  assert.ok(managerSource.includes('// STUTTER-TEST-TOOL:end'),
    'manager source still has the removable end marker');
  const panelSource = fs.readFileSync(
    'src/telerobot/web_ui/js/components/websocket-panel.js', 'utf8');
  assert.ok(!panelSource.includes('STUTTER-TEST-TOOL'),
    'panel source carries no STUTTER-TEST-TOOL marker');
  assert.ok(!/stutter/i.test(panelSource),
    'panel source is grep-free for stutter references');

  /* t3: toggle while disconnected is a no-op with a clear status. */
  assert.equal(manager.isConnected, false);
  const closesBeforeNoop = closeCount;
  toggleStutter();
  assert.equal(closeCount, closesBeforeNoop, 'disconnected toggle closes nothing');
  assert.equal(statuses.at(-1), 'Stutter test: not connected');
  assert.equal(manager.isStutterTestActive(), false, 'toggle stays idle');
  assert.equal(manager._stutterPhase, 'idle');
  assert.equal(pendingTimers.size, 0, 'no timers armed while idle');

  /* t4: toggle ON -> exactly 5 one-second countdown ticks -> real close, no
   * disconnect marker, then connect() ~1000 ms later. */
  await connectFresh();
  assert.equal(manager.controllerInputSuppressed, false);
  const connectsBeforeT4 = connectCalls;
  const closesBeforeT4 = closeCount;
  const sentBeforeT4 = allSent().length;
  toggleStutter();
  assert.equal(manager.isStutterTestActive(), true);
  assert.ok(statuses.at(-1).includes('starts in 5'), 'countdown opens at 5');
  const tickValues = [];
  for (let tick = 0; tick < 5; tick++) {
    const id = newestId();
    assert.equal(pendingTimers.get(id).ms, 1000, `countdown tick ${tick + 1} is 1 s apart`);
    fireId(id);
    const match = /starts in (\d)/.exec(statuses.at(-1) || '');
    if (match && tick < 4) tickValues.push(Number(match[1]));
  }
  assert.deepEqual(tickValues, [4, 3, 2, 1], 'exactly the 5,4,3,2,1 countdown is emitted');
  assert.equal(closeCount, closesBeforeT4 + 1, 'exactly one real socket.close()');
  assert.ok(statuses.at(-1).includes('Simulated outage'), 'drop status is emitted');
  assert.ok(!allSent().slice(sentBeforeT4).some((message) => message.type === 'disconnect'),
    'the tool path never sends the intentional {type:"disconnect"} marker');
  assert.equal(manager.controllerInputSuppressed, false,
    'the raw close path never suppresses controller input');
  const dropWaitId = newestId();
  assert.equal(pendingTimers.get(dropWaitId).ms, 1000, 'reconnect follows ~1000 ms after the close');
  lastSocket().onclose({ code: 1006 }); // browser abnormal-close event for the raw close
  fireId(dropWaitId);
  assert.equal(connectCalls, connectsBeforeT4 + 1, 'connect() is invoked after the drop wait');
  assert.ok(statuses.at(-1).includes('Reconnecting'), 'reconnect status is emitted when the attempt begins');

  /* t5: a live action pulse is cleared BEFORE the close (never rides the loss). */
  lastSocket().onopen(); // stutter reconnect opens; handshake is action-free
  assert.equal(framePayloads(lastSocket().sent).at(-1).action, 'none');
  fireId(newestId()); // connected poll -> between cycles
  assert.equal(manager._stutterPhase, 'between');
  assert.ok(statuses.at(-1).includes('connected interval'), 'connected-interval status is emitted');
  toggleStutter(); // between-cycle stop is immediate and safe
  assert.equal(manager.isStutterTestActive(), false);
  const pulse = manager.triggerAction('reset', 5000);
  assert.equal(manager.currentAction, 'reset');
  const pulseTimer = manager._pendingActionTimer;
  const watched = lastSocket();
  const actionsAtClose = [];
  const originalClose = watched.close.bind(watched);
  watched.close = () => { actionsAtClose.push(manager.currentAction); originalClose(); };
  const closesBeforeT5 = closeCount;
  toggleStutter();
  for (let tick = 0; tick < 5; tick++) fireId(newestId(new Set([pulseTimer])));
  assert.ok(!pendingTimers.has(pulseTimer), 'the live pulse timer is cleared before the close');
  assert.equal(manager.currentAction, 'none', 'pulse cleared before the close');
  assert.equal(closeCount, closesBeforeT5 + 1);
  assert.deepEqual(actionsAtClose, ['none'], 'currentAction is none at socket.close() time');
  assert.equal((await pulse).cleared, true, 'cleared pulse settles with the marker');
  watched.close = originalClose;
  lastSocket().onclose({ code: 1006 });
  fireId(newestId()); // drop wait -> reconnect
  lastSocket().onopen();
  fireId(newestId()); // poll -> between
  toggleStutter();
  assert.equal(manager.isStutterTestActive(), false, 'cleanup stop returns to idle');

  /* t6: no action-carrying FramePacket originates from the tool across a cycle. */
  const sentBeforeT6 = allSent().length;
  toggleStutter();
  for (let tick = 0; tick < 5; tick++) fireId(newestId());
  lastSocket().onclose({ code: 1006 });
  const reconnectWait = newestId();
  assert.equal(pendingTimers.get(reconnectWait).ms, 1000);
  fireId(reconnectWait);
  lastSocket().onopen();
  const pollWait = newestId();
  assert.equal(pendingTimers.get(pollWait).ms, 250, 'reconnect wait polls every ~250 ms');
  fireId(pollWait);
  assert.equal(manager.isConnected, true);
  const idleWait = newestId();
  assert.equal(pendingTimers.get(idleWait).ms, 2000, 'cycles are spaced ~2 s apart');
  const cycleMessages = allSent().slice(sentBeforeT6);
  for (const frame of framePayloads(cycleMessages)) {
    assert.equal(frame.action, 'none', 'every tool-cycle frame carries action none');
  }
  assert.ok(!cycleMessages.some((message) => message.type === 'disconnect'),
    'no disconnect marker anywhere in the cycle');

  /* t7a: toggle during countdown cancels with zero closes. */
  toggleStutter(); // between-cycle toggle stops the loop opened in t6
  assert.equal(manager.isStutterTestActive(), false);
  const closesBeforeT7a = closeCount;
  toggleStutter();
  fireId(newestId());
  fireId(newestId());
  toggleStutter(); // countdown cancel
  assert.equal(statuses.at(-1), 'Stutter test: stopped');
  drainAll();
  assert.equal(closeCount, closesBeforeT7a, 'cancelled countdown closes nothing');
  assert.equal(manager.isStutterTestActive(), false);
  assert.equal(manager._stutterPhase, 'idle');

  /* t7b: mid-cycle toggle still completes the pending reconnect, then stops. */
  const connectsBeforeT7b = connectCalls;
  const closesBeforeT7b = closeCount;
  toggleStutter();
  for (let tick = 0; tick < 5; tick++) fireId(newestId());
  assert.equal(closeCount, closesBeforeT7b + 1, 'the cycle close already happened');
  toggleStutter(); // mid-cycle: stop after the current cycle completes safely
  assert.equal(manager.isStutterTestActive(), true, 'loop stays alive through the safe finish');
  lastSocket().onclose({ code: 1006 });
  fireId(newestId()); // drop wait is NOT cancelled: reconnect still runs
  assert.equal(connectCalls, connectsBeforeT7b + 1, 'exactly one reconnect attempt');
  lastSocket().onopen();
  fireId(newestId()); // poll sees connected -> loop stops, no further cycles
  assert.equal(manager.isStutterTestActive(), false, 'loop stops after the safe reconnect');
  assert.equal(statuses.at(-1), 'Stutter test: stopped');
  drainAll();
  assert.equal(closeCount, closesBeforeT7b + 1, 'no further cycles after the mid-cycle stop');
  assert.equal(connectCalls, connectsBeforeT7b + 1, 'no further reconnects after the stop');
  assert.equal(manager.isConnected, true, 'the safe finish leaves the client connected');

  /* t8+t9: one full cycle emits no AR/passthrough events and touches no
   * recording/runtime settings beyond the normal connect-time behavior. */
  dispatchedTypes.length = 0;
  const sentBeforeT8 = allSent().length;
  toggleStutter();
  for (let tick = 0; tick < 5; tick++) fireId(newestId());
  lastSocket().onclose({ code: 1006 });
  fireId(newestId());
  lastSocket().onopen();
  fireId(newestId());
  assert.ok(!dispatchedTypes.includes('telerobot-ar-session-lost'),
    'the tool never reports AR session loss');
  assert.ok(!dispatchedTypes.includes('telerobot-ar-unsupported'),
    'the tool never reports AR unsupported');
  assert.ok(dispatchedTypes.every((type) => type === 'telerobot-stutter-test-status'),
    'the tool dispatches only its own status event');
  const toolMessages = allSent().slice(sentBeforeT8);
  const toolTypes = new Set(toolMessages
    .filter((message) => message.type !== undefined)
    .map((message) => message.type));
  assert.ok(!toolTypes.has('disconnect'), 'no disconnect marker from the tool');
  assert.ok(!toolTypes.has('runtime_settings'), 'no runtime settings from the tool');
  assert.ok(!toolMessages.some((message) => message.type === 'get_dataset_state'
    && framePayloads([message]).length > 0), 'no malformed dataset/frame hybrids');
  // Connect-time only: the manager's poll start plus the panel's existing
  // connected-resync each send one; nothing else in the tool path polls.
  assert.ok(toolMessages.filter((message) => message.type === 'get_dataset_state').length <= 2,
    'at most the connect-time dataset-state requests');
  assert.equal(framePayloads(toolMessages).length, 1, 'exactly the connect-time handshake frame');
  assert.equal(framePayloads(toolMessages)[0].action, 'none');
  toggleStutter();
  assert.equal(manager.isStutterTestActive(), false);

  /* t10: failed reconnect stops the loop permanently, safely disconnected. */
  const connectsBeforeT10 = connectCalls;
  const closesBeforeT10 = closeCount;
  toggleStutter();
  for (let tick = 0; tick < 5; tick++) fireId(newestId());
  assert.equal(closeCount, closesBeforeT10 + 1);
  lastSocket().onclose({ code: 1006 });
  fireId(newestId());
  assert.equal(connectCalls, connectsBeforeT10 + 1, 'exactly one reconnect attempt');
  const failing = lastSocket();
  failing.onerror(new Error('no route')); // socket fails without ever opening
  for (let poll = 0; poll < 12; poll++) fireId(newestId()); // 12 x 250 ms = 3 s cap
  assert.ok(statuses.at(-1).includes('reconnect failed'),
    'failure status names the reconnect failure');
  assert.equal(manager.isStutterTestActive(), false, 'loop stops permanently');
  assert.equal(manager.isConnected, false, 'client remains safely disconnected');
  assert.equal(pendingTimers.size, 0, 'no timers remain armed after the fail-stop');
  drainAll();
  assert.equal(connectCalls, connectsBeforeT10 + 1, 'no retry after the fail-stop');
  assert.equal(closeCount, closesBeforeT10 + 1, 'no further drops after the fail-stop');

  /* t11: two full cycles occur while active; stop works; the normal
   * connect/disconnect flow is untouched. */
  await connectFresh();
  const connectsBeforeT11 = connectCalls;
  const closesBeforeT11 = closeCount;
  // Record the pending-action state at EVERY socket.close() across both cycles.
  const closeActionStates = [];
  const protoClose = FakeSocket.prototype.close;
  FakeSocket.prototype.close = function () {
    closeActionStates.push({ action: manager.currentAction, timer: manager._pendingActionTimer });
    return protoClose.call(this);
  };
  const pulse11a = manager.triggerAction('reset', 30000);
  const pulseTimer11a = manager._pendingActionTimer;
  assert.equal(manager.currentAction, 'reset', 'first-cycle pulse is live before the countdown');
  toggleStutter();
  for (let tick = 0; tick < 5; tick++) fireId(newestId(new Set([pulseTimer11a]))); // countdown -> cycle 1
  assert.ok(!pendingTimers.has(pulseTimer11a), 'cycle 1 close clears the live pulse timer');
  assert.equal((await pulse11a).cleared, true, 'cycle 1 pulse settles with the marker');
  let pulse11b = null;
  let pulseTimer11b = null;
  for (let cycle = 0; cycle < 2; cycle++) {
    if (cycle > 0) {
      fireId(newestId(new Set([pulseTimer11b]))); // between-cycle idle (2 s) -> cycle 2 drop
      assert.ok(!pendingTimers.has(pulseTimer11b), 'cycle 2 close clears the live pulse timer');
    }
    assert.equal(closeCount, closesBeforeT11 + cycle + 1, `cycle ${cycle + 1} drops once`);
    lastSocket().onclose({ code: 1006 });
    fireId(newestId());
    lastSocket().onopen();
    fireId(newestId());
    assert.equal(manager.isConnected, true, `cycle ${cycle + 1} reconnects`);
    if (cycle === 0) {
      pulse11b = manager.triggerAction('reset', 30000);
      pulseTimer11b = manager._pendingActionTimer;
      assert.equal(manager.currentAction, 'reset', 'second-cycle pulse is live before the next drop');
    }
  }
  FakeSocket.prototype.close = protoClose;
  assert.equal(closeActionStates.length, 2, 'both cycles recorded a close');
  assert.deepEqual(closeActionStates.map((state) => state.action), ['none', 'none'],
    'currentAction is none at every socket.close()');
  for (const state of closeActionStates) {
    assert.equal(state.timer, null, 'no live pulse timer survives at close time');
  }
  assert.equal((await pulse11b).cleared, true, 'cycle 2 pulse settles with the marker');
  assert.equal(connectCalls, connectsBeforeT11 + 2, 'two cycles make two reconnects');
  toggleStutter();
  assert.equal(manager.isStutterTestActive(), false, 'stop works after repeated cycles');
  drainAll();
  assert.equal(closeCount, closesBeforeT11 + 2, 'no third drop after stop');
  manager.disconnect(); // EXISTING flow untouched: intentional marker still sent
  assert.ok(lastSocket().sent.some((message) => message.type === 'disconnect'),
    'manual disconnect still sends the intentional marker');
  await connectFresh(); // ...and the normal handshake still rearms action-free
  assert.equal(framePayloads(lastSocket().sent).at(-1).action, 'none');

  /* t12: a server controller_rearm_required notice arriving mid-cycle is
   * handled by the PRODUCTION neutral-handshake path (no tool branch): the
   * live pulse is cleared, an action-free neutral frame is sent with the
   * sequence namespace preserved, and the socket stays connected. Starts a
   * fresh stutter countdown first so the notice lands inside an active tool
   * cycle. (B7 has no controller-axes funnel event; the B8-only
   * telerobot-controller-rearm-required dispatch assertion is omitted.) */
  toggleStutter();
  assert.equal(manager.isStutterTestActive(), true, 'stutter active when the rearm notice lands');
  const rearmPulse = manager.triggerAction('reset', 30000);
  assert.equal(manager.currentAction, 'reset', 'rearm-cycle pulse is live before the notice');
  const sentBeforeRearm = allSent().length;
  const seqBeforeRearm = manager.controllerSequence;
  lastSocket().onmessage({ data: JSON.stringify({ type: 'controller_rearm_required' }) });
  assert.equal(manager.currentAction, 'none', 'rearm notice clears the live pulse');
  assert.equal((await rearmPulse).cleared, true, 'rearm-cleared pulse settles with the marker');
  const rearmFrames = framePayloads(allSent().slice(sentBeforeRearm));
  assert.ok(rearmFrames.length >= 1, 'rearm notice sends a neutral handshake frame');
  for (const frame of rearmFrames) {
    assert.equal(frame.action, 'none', 'rearm handshake frame carries action none');
  }
  assert.equal(manager.isConnected, true, 'rearm notice keeps the socket connected');
  assert.ok(manager.controllerSequence >= seqBeforeRearm, 'rearm notice preserves the sequence namespace');
  fireId(newestId()); // countdown tick proceeds normally after the notice
  toggleStutter(); // stop the loop opened for t12
  drainAll();
  assert.equal(manager.isStutterTestActive(), false, 't12 cleanup stop returns to idle');
  assert.equal(manager.isConnected, true, 't12 cleanup leaves the client connected');

  /* Manager + panel teardown paths are unaffected by the hidden tool. */
  const statusListenersBefore = (windowListeners.get('telerobot-stutter-test-status') || []).length;
  assert.ok(statusListenersBefore > 0, 'harness status listener is registered');
  panel.remove(); // B4 panel teardown runs cleanly with no stutter wiring
  assert.equal(panel.stutterTestButton, undefined, 'remove() exposes no stutter button');
  assert.equal((windowListeners.get('telerobot-stutter-test-status') || []).length,
    statusListenersBefore, 'panel remove() leaves the status listener set untouched');
  const probe = () => {};
  manager.addConnectionChangeListener(probe);
  manager.removeConnectionChangeListener(probe);
  manager.disconnect();
  await connectFresh();
  assert.equal(manager.isConnected, true, 'connect/disconnect flow works after teardown');

  console.log('B5 stutter toggle check passed');
}

main().then(
  () => {},
  (error) => { console.error(error); process.exit(1); },
);
