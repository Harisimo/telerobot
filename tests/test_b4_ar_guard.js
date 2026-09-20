/* Real WebSocket-manager AR fallback guard with a fake connected socket. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const listeners = new Map();
const sent = [];
let closed = false;
let autoConnectCalls = 0;
const window = {
  location: { origin: 'http://localhost' },
  addEventListener: (name, callback) => {
    const callbacks = listeners.get(name) || [];
    callbacks.push(callback);
    listeners.set(name, callbacks);
  },
  dispatchEvent: (event) => {
    for (const callback of listeners.get(event.type) || []) callback(event);
    return true;
  },
};
const context = vm.createContext({
  window,
  URL,
  WebSocket: { OPEN: 1 },
  console,
  setTimeout,
  clearTimeout,
  setInterval,
  clearInterval,
});
vm.runInContext(fs.readFileSync('src/telerobot/web_ui/js/websocket-manager.js', 'utf8'), context);

const manager = window.webSocketManager;
manager.toggleConnection = () => {
  autoConnectCalls += 1;
  return Promise.resolve(true);
};
manager.connectionStatus = 'connected';
manager.socket = {
  readyState: 1,
  send: (message) => sent.push(JSON.parse(message)),
  close: () => { closed = true; },
};
manager.controllerData.left = { enabled: true, trigger: 0.0 };
manager.controllerData.right = { enabled: true, trigger: 0.0 };
for (const callback of listeners.get('telerobot-ar-unsupported') || []) callback();

assert.equal(manager.controllerInputSuppressed, true);
assert.equal(sent[0].left.enabled, false);
assert.equal(sent[0].right.enabled, false);
assert.equal(sent[0].left.trigger, 0.5);
assert.equal(sent[1].type, 'disconnect');
assert.equal(closed, true);

// The same neutral/rearm boundary is used when an active immersive session
// ends through exit-vr/session loss.
sent.length = 0;
closed = false;
manager.connectionStatus = 'connected';
manager.socket = {
  readyState: 1,
  send: (message) => sent.push(JSON.parse(message)),
  close: () => { closed = true; },
};
for (const callback of listeners.get('telerobot-ar-session-lost') || []) callback();
assert.equal(sent[0].left.enabled, false);
assert.equal(sent[1].type, 'disconnect');
assert.equal(closed, true);

// A missing session during enter-vr is a normal browser/A-Frame timing
// window, not proof that immersive AR is unsupported. Unsupported AR is
// reported only from the actual enterAR user-request failure.
let passthroughDefinition;
const sceneListeners = new Map();
let exited = false;
let unsupported = 0;
let sessionLost = 0;
const passthroughContext = vm.createContext({
  AFRAME: { registerComponent: (_name, definition) => { passthroughDefinition = definition; } },
  document: { querySelector: () => ({ setAttribute: () => {} }) },
  window: { ...window, dispatchEvent: (event) => {
    if (event.type === 'telerobot-ar-unsupported') unsupported += 1;
    if (event.type === 'telerobot-ar-session-lost') sessionLost += 1;
    for (const callback of listeners.get(event.type) || []) callback(event);
    return true;
  } },
  CustomEvent: class CustomEvent { constructor(type) { this.type = type; } },
});
vm.runInContext(fs.readFileSync('src/telerobot/web_ui/js/components/passthrough-manager.js', 'utf8'), passthroughContext);
const scene = {
  renderer: { xr: { getSession: () => null } },
  addEventListener: (name, callback) => sceneListeners.set(name, callback),
  exitVR: () => { exited = true; },
  enterAR: () => { throw new Error('AR unavailable'); },
};
const passthrough = {
  el: { sceneEl: scene },
  setPassthrough: passthroughDefinition.setPassthrough,
  updateVisibility: passthroughDefinition.updateVisibility,
};
passthroughDefinition.init.call(passthrough);
sceneListeners.get('enter-vr')();
assert.equal(passthrough.arSupported, true);
assert.equal(exited, false);
assert.equal(autoConnectCalls, 0, 'AR entry does not auto-connect the control socket');
assert.throws(() => scene.enterAR(), /AR unavailable/);
assert.equal(passthrough.arSupported, false);
assert.equal(unsupported, 1);

// Accepted immersive AR must force passthrough on; there is no virtual-only
// user mode or panel toggle that can disable the camera background.
const acceptedSceneListeners = new Map();
const acceptedScene = {
  renderer: { xr: { getSession: () => ({ mode: 'immersive-ar' }) } },
  addEventListener: (name, callback) => acceptedSceneListeners.set(name, callback),
  exitVR: () => { throw new Error('accepted AR should not exit'); },
  enterAR: () => true,
};
const acceptedPassthrough = {
  el: { sceneEl: acceptedScene },
  setPassthrough: passthroughDefinition.setPassthrough,
  updateVisibility: passthroughDefinition.updateVisibility,
};
passthroughDefinition.init.call(acceptedPassthrough);
acceptedPassthrough.passthroughEnabled = false;
acceptedSceneListeners.get('enter-vr')();
assert.equal(acceptedPassthrough.arSupported, true);
assert.equal(acceptedPassthrough.passthroughEnabled, true);
assert.equal(acceptedScene.enterAR(), true);
acceptedSceneListeners.get('exit-vr')();
assert.equal(sessionLost, 1);
acceptedSceneListeners.get('enter-vr')();
assert.equal(autoConnectCalls, 0, 'AR re-entry remains disconnected until explicit Connect');

// A real Promise rejection from enterAR is reported, while preserving the
// rejection for A-Frame's own caller/error UI.
const rejectedSceneListeners = new Map();
const rejectedScene = {
  addEventListener: (name, callback) => rejectedSceneListeners.set(name, callback),
  enterAR: () => Promise.reject(new Error('requestSession denied')),
};
const rejectedPassthrough = {
  el: { sceneEl: rejectedScene },
  setPassthrough: passthroughDefinition.setPassthrough,
  updateVisibility: passthroughDefinition.updateVisibility,
};
passthroughDefinition.init.call(rejectedPassthrough);
rejectedScene.enterAR().then(
  () => assert.fail('AR rejection should remain rejected'),
  (error) => {
    assert.match(error.message, /requestSession denied/);
    assert.equal(rejectedPassthrough.arSupported, false);
    assert.equal(unsupported, 2);
  }
);

const panelSource = fs.readFileSync('src/telerobot/web_ui/js/components/websocket-panel.js', 'utf8');
assert.equal(panelSource.includes('passthroughButton'), false);
assert.equal(panelSource.includes('onPassthroughButtonAction'), false);
assert.equal(panelSource.includes('togglePassthrough'), false);
assert.equal(panelSource.includes("text('Teleoperation'"), false,
  'Teleoperation top title removed: no title entity is created');
assert.equal(panelSource.includes("_makeButton('Control'"), true);
assert.equal(panelSource.includes("_makeButton('General'"), true);
assert.equal(panelSource.includes("this.controlGroup?.setAttribute('visible'"), true);
assert.equal(panelSource.includes("this.generalGroup?.setAttribute('visible'"), true);
assert.equal(panelSource.includes("value', 'WebSocket'"), false);
assert.equal(panelSource.includes("value', 'Safety'"), false);
assert.equal(panelSource.includes("value', 'Display'"), false);
for (const label of ['Workspace', 'Trigger', 'Smooth', 'Grip Speed', 'Joint', 'EE']) {
  assert.ok(panelSource.includes(label), `missing Control setting ${label}`);
}
console.log('B4 AR guard behavioral check passed');
