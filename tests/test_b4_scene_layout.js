/* Schema-level scene composition check: teleop left, camera center, activity right.
 * Presentation-only pins: default spawn positions, symmetry, and clearance.
 * No component init is needed; the schema defaults are the spawn pose. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const componentDefinitions = {};
const context = vm.createContext({
  AFRAME: { registerComponent: (name, definition) => { componentDefinitions[name] = definition; } },
  window: {},
  document: {},
  console,
});
for (const file of [
  'src/telerobot/web_ui/js/components/websocket-panel.js',
  'src/telerobot/web_ui/js/components/terminal-panel.js',
  'src/telerobot/web_ui/js/components/video-panel.js',
]) {
  vm.runInContext(fs.readFileSync(file, 'utf8'), context);
}

const teleop = componentDefinitions['websocket-panel'];
const terminal = componentDefinitions['terminal-panel'];
const video = componentDefinitions['video-panel'];
assert.ok(teleop && terminal && video, 'all three panel components register');

// Camera: schema radius 2 at height 1.5 -> center (0, 1.5, -2), unchanged.
assert.equal(video.schema.radius.default, 2, 'camera radius stays 2');
assert.equal(video.schema.height.default, 1.5, 'camera height stays 1.5');
const camera = { x: 0, y: video.schema.height.default, z: -video.schema.radius.default };
assert.deepEqual(camera, { x: 0, y: 1.5, z: -2 }, 'camera center is (0, 1.5, -2)');

// Side panels sit left (teleop) / right (terminal) at camera height, half a
// metre in front of the camera plane.
const teleopPos = teleop.schema.position.default;
const terminalPos = terminal.schema.position.default;
assert.ok(teleopPos.x < 0, 'teleop spawns left of center');
assert.ok(terminalPos.x > 0, 'terminal spawns right of center');
assert.equal(teleopPos.y, camera.y, 'teleop shares the camera height');
assert.equal(terminalPos.y, camera.y, 'terminal shares the camera height');
assert.equal(teleopPos.z, -1.5, 'teleop depth unchanged');
assert.equal(terminalPos.z, -1.5, 'terminal depth unchanged');

// Exact left/right symmetry around the camera axis.
assert.equal(teleopPos.x, -terminalPos.x, 'side offsets are exactly symmetric');
assert.equal(Math.abs(teleopPos.z - camera.z), Math.abs(terminalPos.z - camera.z),
  'same |z offset| from the camera on both sides');
assert.equal(teleopPos.y, terminalPos.y, 'same height on both sides');
// Camera -> each side panel: sqrt(1.35^2 + 0.5^2) ~= 1.44 m both sides.
for (const [label, pos] of [['teleop', teleopPos], ['terminal', terminalPos]]) {
  const distance = Math.hypot(pos.x - camera.x, pos.z - camera.z);
  assert.ok(Math.abs(distance - 1.44) < 0.01, `${label} sits ~1.44 m from the camera center`);
}

// Clearance: side-panel inner edge clears the camera half-width by >= 0.1 m
// (0.86/2 teleop and 0.82/2 terminal vs 1.6/2 camera).
const cameraHalfWidth = video.schema.maxWidth.default / 2;
assert.equal(cameraHalfWidth, 0.8, 'camera maxWidth stays 1.6');
for (const [label, pos, sideWidth] of [
  ['teleop', teleopPos, teleop.schema.width.default],
  ['terminal', terminalPos, terminal.schema.width.default],
]) {
  const gap = Math.abs(pos.x) - sideWidth / 2 - cameraHalfWidth;
  assert.ok(gap >= 0.1, `${label} inner edge clears the camera (gap ${gap.toFixed(2)} m)`);
}

// Terminal dimensions are untouched by the spawn move.
assert.equal(terminal.schema.width.default, 0.82, 'terminal width unchanged');
assert.equal(terminal.schema.height.default, 0.8, 'terminal height unchanged');

// Delivery pins: every file changed during B4 ships with a fresh ?v= tag so
// a headset revalidating index.html (served no-cache) fetches the new
// bundle instead of running a stale cached copy.
const indexHtml = fs.readFileSync('src/telerobot/web_ui/index.html', 'utf8');
for (const tag of [
  'src="js/websocket-manager.js?v=13"',
  'src="js/components/controller-axes.js?v=10"',
  'src="js/components/vr-button.js?v=3"',
  'src="js/components/websocket-panel.js?v=13"',
  'src="js/components/terminal-panel.js?v=6"',
]) {
  assert.ok(indexHtml.includes(tag), `index.html ships fresh bundle ${tag}`);
}
for (const stale of [
  'websocket-manager.js?v=dataset-state-3"',
  'websocket-manager.js?v=12"',
  'vr-button.js?v=2"',
  'websocket-panel.js?v=12"',
  'websocket-panel.js?v=14"',
  'websocket-panel.js?v=15"',
  'websocket-panel.js?v=16"',
  'terminal-panel.js?v=4"',
]) {
  assert.ok(!indexHtml.includes(stale), `index.html no longer ships stale bundle ${stale}`);
}
assert.ok(indexHtml.includes('bump the ?v='), 'index.html documents the ?v bump rule');

// Init-path composition: instantiate the REAL teleop + terminal components
// through their real createPanel and assert the produced ROOT transforms
// compose with the video-panel schema center (0, 1.5, -2).
class FakeClassList {
  constructor() { this.values = new Set(); }
  add(value) { this.values.add(value); }
  remove(value) { this.values.delete(value); }
  contains(value) { return this.values.has(value); }
}
class FakeElement {
  constructor(tag) {
    this.tagName = tag;
    this.children = [];
    this.parentNode = null;
    this.attributes = {};
    this.components = {};
    this.listeners = new Map();
    this.classList = new FakeClassList();
  }
  setAttribute(name, value) {
    this.attributes[name] = value;
    if (name === 'class') {
      for (const item of String(value).split(/\s+/).filter(Boolean)) this.classList.add(item);
    }
  }
  getAttribute(name) { return this.attributes[name]; }
  appendChild(child) { child.parentNode = this; this.children.push(child); return child; }
  addEventListener(name, callback) {
    const callbacks = this.listeners.get(name) || [];
    callbacks.push(callback);
    this.listeners.set(name, callbacks);
  }
  emit(name, detail = {}) {
    for (const callback of [...(this.listeners.get(name) || [])]) callback.call(this, detail);
  }
}
const initWindow = {
  panelsLocked: true,
  _panelElements: [],
  addEventListener: () => {},
  removeEventListener: () => {},
  localStorage: { getItem: () => null, setItem: () => {} },
  setInterval: () => 0,
  clearInterval: () => {},
};
const initDocument = {
  createElement: (tag) => new FakeElement(tag),
  querySelectorAll: () => [],
};
const initContext = vm.createContext({
  AFRAME: { registerComponent: (name, definition) => { componentDefinitions[name] = definition; } },
  window: initWindow,
  document: initDocument,
  console,
  setTimeout: () => 0,
  clearTimeout: () => {},
  fetch: async () => ({ ok: false }),
});
vm.runInContext(fs.readFileSync('src/telerobot/web_ui/js/components/websocket-panel.js', 'utf8'), initContext);
vm.runInContext(fs.readFileSync('src/telerobot/web_ui/js/components/terminal-panel.js', 'utf8'), initContext);
function initPanel(name, data) {
  const definition = componentDefinitions[name];
  assert.ok(definition, `${name} registers for init-path composition`);
  const root = new FakeElement('a-entity');
  const instance = Object.assign(Object.create(definition), { el: root, data });
  definition.init.call(instance);
  return instance;
}
const teleopInstance = initPanel('websocket-panel', {
  width: 0.86, height: 0.92, position: { x: -1.35, y: 1.5, z: -1.5 },
});
const terminalInstance = initPanel('terminal-panel', {
  width: 0.82, height: 0.8, position: { x: 1.35, y: 1.5, z: -1.5 },
});
function rootPos(instance, label) {
  const parts = String(instance.panel.getAttribute('position')).split(' ').map(Number);
  assert.equal(parts.length, 3, `${label} root position parses`);
  return { x: parts[0], y: parts[1], z: parts[2] };
}
const teleopRoot = rootPos(teleopInstance, 'teleop init-path');
const terminalRoot = rootPos(terminalInstance, 'terminal init-path');
assert.ok(teleopRoot.x < 0, 'teleop init-path root spawns left of center');
assert.ok(terminalRoot.x > 0, 'terminal init-path root spawns right of center');
assert.equal(Math.abs(teleopRoot.x), 1.35, 'teleop init-path |x| is 1.35');
assert.equal(Math.abs(terminalRoot.x), 1.35, 'terminal init-path |x| is 1.35');
assert.equal(teleopRoot.x, -terminalRoot.x, 'init-path roots are exactly symmetric');
assert.equal(teleopRoot.y, camera.y, 'teleop init-path shares the camera height');
assert.equal(terminalRoot.y, camera.y, 'terminal init-path shares the camera height');
assert.equal(teleopRoot.z, -1.5, 'teleop init-path depth unchanged');
assert.equal(terminalRoot.z, -1.5, 'terminal init-path depth unchanged');
for (const [label, pos, sideWidth] of [
  ['teleop init-path', teleopRoot, 0.86],
  ['terminal init-path', terminalRoot, 0.82],
]) {
  const gap = Math.abs(pos.x) - sideWidth / 2 - cameraHalfWidth;
  assert.ok(gap >= 0.1, `${label} inner edge clears the camera (gap ${gap.toFixed(2)} m)`);
}

console.log('B4 scene layout check passed');
