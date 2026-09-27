/* E1.3 Fix 2: the manager omits undefined speed keys (partial-packet rule).
 *
 * Plain node test: loads the REAL src/telerobot/web_ui/js/websocket-manager.js
 * in a Node vm with a FakeSocket and asserts the runtime_settings payload
 * shape for the E1.3 pre-hydration gate:
 *  - undefined gripper/wrist speeds are OMITTED (never defaulted to Normal),
 *    so a pre-hydration send cannot clobber persisted speeds;
 *  - defined speeds ride normally;
 *  - the untouched base fields keep their exact previous shape.
 *
 * Run: node tests/test_e1_speed_settings_packet.js
 */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const sent = [];
class FakeSocket {
  constructor(url) {
    this.url = url;
    this.readyState = FakeSocket.OPEN;
  }
  send(message) { sent.push(JSON.parse(message)); }
  close() {}
}
FakeSocket.OPEN = 1;

const window = {
  location: { origin: 'http://localhost' },
  addEventListener: () => {},
  removeEventListener: () => {},
  dispatchEvent: () => true,
};
const context = vm.createContext({
  window,
  URL,
  WebSocket: FakeSocket,
  console,
  setTimeout: () => 0,
  clearTimeout: () => {},
  setInterval: () => 0,
  clearInterval: () => {},
  CustomEvent: class CustomEvent {
    constructor(type, options = {}) { this.type = type; this.detail = options.detail; }
  },
});
vm.runInContext(fs.readFileSync('src/telerobot/web_ui/js/websocket-manager.js', 'utf8'), context,
  { filename: 'websocket-manager.js' });

const manager = window.webSocketManager;
assert.ok(manager && typeof manager.sendRuntimeSettings === 'function',
  'real manager singleton is installed');
manager.socket = new FakeSocket('ws://localhost:8080');
manager.connectionStatus = 'connected';
assert.equal(manager.isConnected, true, 'harness socket reads connected');

function main() {
  // Pre-hydration shape: both speeds undefined => both keys omitted, base
  // fields byte-identical to before.
  sent.length = 0;
  assert.equal(manager.sendRuntimeSettings(
    '1:1 (Normal)', 'Press Trigger to Open', 'Balanced',
    undefined, {}, 'Off', undefined, undefined, undefined), true, 'pre-hydration send succeeds');
  assert.equal(sent.length, 1, 'exactly one packet sent');
  const pre = sent.at(-1);
  assert.equal(pre.type, 'runtime_settings', 'packet type unchanged');
  assert.equal(pre.workspace_scale, '1:1 (Normal)', 'base field unchanged');
  assert.equal(pre.gripper_trigger_mode, 'Press Trigger to Open', 'base field unchanged');
  assert.equal(pre.motion_smoothing, 'Balanced', 'base field unchanged');
  assert.equal(pre.natural_wrist_arc, 'Off', 'base field unchanged');
  assert.ok(!('gripper_speed_mode' in pre), 'undefined gripper speed is omitted (never Normal)');
  assert.ok(!('wrist_roll_speed_mode' in pre), 'undefined wrist speed is omitted (never Normal)');
  assert.ok(!JSON.stringify(pre).includes('gripper_speed_mode'), 'no gripper speed key anywhere');
  assert.ok(!JSON.stringify(pre).includes('wrist_roll_speed_mode'), 'no wrist speed key anywhere');

  // One-sided gate: a defined gripper speed rides while wrist stays omitted.
  assert.equal(manager.sendRuntimeSettings(
    '1:1 (Normal)', 'Press Trigger to Open', 'Balanced',
    'Fast', {}, 'Off', undefined, undefined, undefined), true, 'one-sided send succeeds');
  const half = sent.at(-1);
  assert.equal(half.gripper_speed_mode, 'Fast', 'defined gripper speed rides');
  assert.ok(!('wrist_roll_speed_mode' in half), 'undefined wrist speed stays omitted');

  // Defined speeds ride normally (post-hydration shape).
  assert.equal(manager.sendRuntimeSettings(
    '2:1 (Delicate)', 'Press Trigger to Close', 'Smooth',
    'Slow', {}, 'On', undefined, undefined, 'Fast'), true, 'full send succeeds');
  const full = sent.at(-1);
  assert.equal(full.gripper_speed_mode, 'Slow', 'gripper speed rides');
  assert.equal(full.wrist_roll_speed_mode, 'Fast', 'wrist speed rides');
  assert.equal(full.workspace_scale, '2:1 (Delicate)', 'base field rides');
  assert.equal(full.natural_wrist_arc, 'On', 'arc rides');

  console.log('E1 speed settings packet checks passed');
}

try {
  main();
} catch (error) {
  console.error('E1 speed settings packet: FAILED');
  throw error;
}
