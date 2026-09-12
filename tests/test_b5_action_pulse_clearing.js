/* B5 defense-in-depth: a pending action pulse must never survive a
 * continuity-loss / rearm boundary on the client.
 *
 * Uses the REAL websocket-manager.js with the same vm + fake-DOM pattern as
 * tests/test_b4_*.js. No browser, no hardware.
 */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

/* ---------- fake transport ---------- */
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
  close() { this.closed = true; }
}
FakeSocket.OPEN = 1;
FakeSocket.instances = [];
const lastSocket = () => FakeSocket.instances.at(-1);
const framePayloads = (socket) => socket.sent.filter(
  (message) => message && typeof message.sequence === 'number' && message.left && message.right);

/* ---------- fake window/document ---------- */
const windowListeners = new Map();
const window = {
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
    for (const callback of windowListeners.get(event.type) || []) callback(event);
    return true;
  },
  localStorage: { getItem: () => null, setItem: () => {} },
  CustomEvent: class CustomEvent {
    constructor(type, options = {}) { this.type = type; this.detail = options.detail; }
  },
};

const document = {
  createElement: () => ({}),
  querySelector: () => null,
  querySelectorAll: () => [],
};

/* Controllable timers: action pulses expire only when fired explicitly. */
const pendingTimers = new Map();
let nextTimerId = 1;

const context = vm.createContext({
  window,
  document,
  URL,
  WebSocket: FakeSocket,
  console,
  setTimeout: (fn) => { const id = nextTimerId++; pendingTimers.set(id, fn); return id; },
  clearTimeout: (id) => { pendingTimers.delete(id); },
  setInterval: () => 0,
  clearInterval: () => {},
});
function fireTimers() {
  for (const [id, fn] of [...pendingTimers]) {
    pendingTimers.delete(id);
    fn();
  }
}

vm.runInContext(fs.readFileSync('src/telerobot/web_ui/js/websocket-manager.js', 'utf8'), context);

const manager = window.webSocketManager;
assert.ok(manager, 'real manager singleton is installed');
assert.equal(typeof manager.clearPendingAction, 'function', 'clearPendingAction exists');

async function connectFresh() {
  const promise = manager.connect();
  lastSocket().onopen();
  assert.equal(await promise, true);
}

async function main() {
  /* t1: connect() starts with no pending pulse; handshake is action-free. */
  await connectFresh();
  assert.equal(manager.currentAction, 'none');
  assert.equal(manager.actionLocked, false);
  let handshake = framePayloads(lastSocket()).at(-1);
  assert.ok(handshake, 'connect sends a neutral handshake frame');
  assert.equal(handshake.action, 'none');

  /* t2: triggerAction starts a pulse; AR session loss clears it and the
   * rearm handshake carries action 'none'. */
  const pulse = manager.triggerAction('reset', 500);
  assert.equal(manager.currentAction, 'reset');
  assert.equal(manager.actionLocked, true);
  manager.handleArSessionLoss();
  assert.equal(manager.currentAction, 'none', 'AR loss clears the pending pulse');
  assert.equal(manager.actionLocked, false, 'AR loss releases the action lock');
  // handleArSessionLoss disconnects; the neutral frame sent before the
  // disconnect marker must already be action-free.
  handshake = framePayloads(lastSocket()).at(-1);
  assert.ok(handshake, 'AR loss sends a neutral rearm frame');
  assert.equal(handshake.action, 'none', 'rearm frame carries no stale pulse');
  assert.equal(manager.isConnected, false);
  // A cleared pulse settles promptly with the cleared marker so awaiters
  // (e.g. the Reset button path) re-enable via finally instead of hanging.
  const cleared = await pulse;
  // NOTE: the marker object is created inside the vm realm, so compare by
  // property (cross-realm deepStrictEqual checks prototypes and would fail).
  assert.equal(cleared && cleared.cleared, true, 'cleared pulse settles with marker');
  // The cleared pulse timer must never fire later.
  fireTimers();
  assert.equal(manager.currentAction, 'none');

  /* t3: reconnect handshake is action-free even with a pulse pending. */
  await connectFresh();
  assert.equal(manager.currentAction, 'none');
  handshake = framePayloads(lastSocket()).at(-1);
  assert.equal(handshake.action, 'none');

  /* t4: controller_rearm_required clears a live pulse on the open socket. */
  const pulse2 = manager.triggerAction('stop_episode', 500);
  assert.equal(manager.currentAction, 'stop_episode');
  lastSocket().onmessage({ data: JSON.stringify({ type: 'controller_rearm_required' }) });
  assert.equal(manager.currentAction, 'none', 'rearm notice clears the pending pulse');
  assert.equal(manager.actionLocked, false);
  handshake = framePayloads(lastSocket()).at(-1);
  assert.equal(handshake.action, 'none', 'rearm-notice handshake is action-free');
  const cleared2 = await pulse2;
  assert.equal(cleared2 && cleared2.cleared, true, 'rearm-cleared pulse settles with marker');
  // Resolution must not trigger .catch() side effects attached by
  // fire-and-forget callers (websocket-panel / dataset-panel / controller-axes).
  let catchFired = false;
  pulse2.catch(() => { catchFired = true; });
  await Promise.resolve();
  assert.equal(catchFired, false, 'cleared resolution leaves .catch() handlers silent');
  fireTimers();
  assert.equal(manager.currentAction, 'none');

  /* t5: intentional disconnect clears a live pulse. */
  const pulse3 = manager.triggerAction('reset', 500);
  assert.equal(manager.currentAction, 'reset');
  manager.disconnect();
  assert.equal(manager.currentAction, 'none', 'disconnect clears the pending pulse');
  assert.equal(manager.actionLocked, false);
  const cleared3 = await pulse3;
  assert.equal(cleared3 && cleared3.cleared, true, 'disconnect-cleared pulse settles with marker');
  fireTimers();
  assert.equal(manager.currentAction, 'none');

  /* t6: a fresh deliberate pulse after connect still works, then expires. */
  await connectFresh();
  let resolved = false;
  let rawValue = 'sentinel';
  const fresh = manager.triggerAction('reset', 500).then((value) => { resolved = true; rawValue = value; });
  assert.equal(manager.currentAction, 'reset', 'fresh deliberate pulse appears');
  assert.equal(manager.actionLocked, true);
  manager.sendControllerData();
  const live = framePayloads(lastSocket()).at(-1);
  assert.equal(live.action, 'reset', 'live pulse is still transmitted pre-expiry');
  fireTimers();
  await fresh;
  assert.equal(resolved, true);
  assert.equal(rawValue, undefined, 'normal pulse resolves bare (timer path unchanged)');
  assert.equal(manager.currentAction, 'none', 'pulse auto-expires');
  assert.equal(manager.actionLocked, false);
  manager.sendControllerData();
  assert.equal(framePayloads(lastSocket()).at(-1).action, 'none');

  /* t7 (B5 audit D1-1): unexpected onclose with a live pulse clears it and
   * the subsequent reconnect handshake carries action 'none'. */
  if (!manager.isConnected) await connectFresh();
  const closePulse = manager.triggerAction('reset', 500);
  assert.equal(manager.currentAction, 'reset');
  assert.equal(manager.actionLocked, true);
  lastSocket().onclose({ code: 1006 });
  assert.equal(manager.currentAction, 'none', 'unexpected close clears the live pulse');
  assert.equal(manager.actionLocked, false, 'unexpected close releases the action lock');
  assert.equal(manager.isConnected, false);
  const closeCleared = await closePulse;
  assert.equal(closeCleared && closeCleared.cleared, true, 'close-cleared pulse settles with marker');
  fireTimers();
  assert.equal(manager.currentAction, 'none');
  await connectFresh();
  handshake = framePayloads(lastSocket()).at(-1);
  assert.ok(handshake, 'reconnect after unexpected close sends a handshake');
  assert.equal(handshake.action, 'none', 'post-close reconnect handshake is action-free');

  /* t8 (B5 audit D1-2): onerror with a live pulse clears it; reconnect is action-free. */
  const errorPulse = manager.triggerAction('reset', 500);
  assert.equal(manager.currentAction, 'reset');
  lastSocket().onerror(new Error('boom'));
  assert.equal(manager.currentAction, 'none', 'socket error clears the live pulse');
  assert.equal(manager.actionLocked, false, 'socket error releases the action lock');
  const errorCleared = await errorPulse;
  assert.equal(errorCleared && errorCleared.cleared, true, 'error-cleared pulse settles with marker');
  fireTimers();
  assert.equal(manager.currentAction, 'none');
  // onerror flips status to DISCONNECTED (socket object retained); a fresh
  // connect must still handshake action-free.
  await connectFresh();
  handshake = framePayloads(lastSocket()).at(-1);
  assert.ok(handshake, 'reconnect after error sends a handshake');
  assert.equal(handshake.action, 'none', 'post-error reconnect handshake is action-free');

  /* t9 (B5 audit D1-3): owner===false on the OPEN socket clears a live pulse;
   * owner===true then resumes with action 'none'. */
  if (!manager.isConnected) await connectFresh();
  const ownerSocket = lastSocket();
  assert.equal(ownerSocket.readyState, FakeSocket.OPEN);
  const ownerPulse = manager.triggerAction('reset', 500);
  assert.equal(manager.currentAction, 'reset');
  ownerSocket.onmessage({ data: JSON.stringify({ type: 'controller_state', owner: false }) });
  assert.equal(manager.currentAction, 'none', 'owner===false clears the live pulse');
  assert.equal(manager.actionLocked, false, 'owner===false releases the action lock');
  assert.equal(lastSocket(), ownerSocket, 'ownership loss keeps the same open socket');
  assert.equal(ownerSocket.readyState, FakeSocket.OPEN);
  const ownerCleared = await ownerPulse;
  assert.equal(ownerCleared && ownerCleared.cleared, true, 'ownership-cleared pulse settles with marker');
  ownerSocket.onmessage({ data: JSON.stringify({ type: 'controller_state', owner: true }) });
  assert.equal(manager.isConnected, true);
  manager.sendControllerData();
  assert.equal(framePayloads(ownerSocket).at(-1).action, 'none', 'post-regain frame carries no stale pulse');
  fireTimers();
  assert.equal(manager.currentAction, 'none');

  /* t10: clear-after-natural-expiry is idempotent (timer-first order). */
  if (!manager.isConnected) await connectFresh();
  let timerFirstValue = 'sentinel';
  const timerFirst = manager.triggerAction('reset', 500).then((value) => { timerFirstValue = value; });
  fireTimers();
  await timerFirst;
  assert.equal(timerFirstValue, undefined, 'natural expiry resolves bare (no cleared marker)');
  assert.equal(manager.currentAction, 'none');
  assert.equal(manager.actionLocked, false);
  // A later clear must resolve nothing and leave neutral state untouched:
  // no pending timer/resolve exists, so there is no second settlement.
  assert.equal(manager._pendingActionTimer, null);
  assert.equal(manager._pendingActionResolve, null);
  manager.clearPendingAction();
  assert.equal(manager.currentAction, 'none', 'post-expiry clear keeps action neutral');
  assert.equal(manager.actionLocked, false, 'post-expiry clear keeps lock released');
  assert.equal(timerFirstValue, undefined, 'no second settlement after post-expiry clear');
  fireTimers();
  assert.equal(manager.currentAction, 'none');

  /* t11: panel Reset-button await path settles promptly under mid-await clear.
   * Asserted at the manager-promise level (the same promise the panel awaits
   * inside its try/finally): a try/finally around triggerAction('reset', 2000)
   * with a clear at ~0.2s (real timer; harness pulse timers are controllable
   * and would otherwise never expire) settles with {cleared:true} well before
   * the 2000ms pulse, so the finally re-enable runs promptly. */
  if (!manager.isConnected) await connectFresh();
  let panelSettledValue = null;
  let panelFinallyRan = false;
  const panelStart = Date.now();
  const panelPath = (async () => {
    try {
      panelSettledValue = await manager.triggerAction('reset', 2000);
    } finally {
      panelFinallyRan = true;
    }
  })();
  // Real-timer mid-await clear (outer Node timers; vm pulse timers are manual).
  await new Promise((resolve) => setTimeout(() => {
    manager.clearPendingAction();
    resolve();
  }, 200));
  await panelPath;
  const panelElapsed = Date.now() - panelStart;
  assert.equal(panelSettledValue && panelSettledValue.cleared, true, 'mid-await clear settles the Reset await with marker');
  assert.equal(panelFinallyRan, true, 'panel try/finally re-enable runs after mid-await clear');
  assert.ok(panelElapsed < 1500, `Reset await settles promptly (${panelElapsed}ms < 1500ms, not the full 2000ms)`);
  assert.equal(manager.currentAction, 'none');
  assert.equal(manager.actionLocked, false);
  fireTimers();
  assert.equal(manager.currentAction, 'none');

  console.log('B5 action-pulse clearing check passed');
}

main().then(
  () => {},
  (error) => { console.error(error); process.exit(1); },
);
