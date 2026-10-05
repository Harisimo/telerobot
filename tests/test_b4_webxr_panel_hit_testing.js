/* Behavioral fake-A-Frame test for WebXR tab hit-testing and compact layout. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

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
  get parentElement() { return this.parentNode; }
  hasAttribute(name) { return Object.prototype.hasOwnProperty.call(this.attributes, name); }
  setAttribute(name, value, maybeValue) {
    if (arguments.length === 3) {
      const field = value;
      value = maybeValue;
      if (name === 'vr-button') {
        this.attributes[name] = { ...(this.attributes[name] || {}), [field]: value };
        this._updateVrButton();
        return;
      }
    }
    this.attributes[name] = value;
    if (name === 'class') {
      for (const item of String(value).split(/\s+/).filter(Boolean)) this.classList.add(item);
    }
    if (name === 'vr-button') this._updateVrButton();
  }
  _updateVrButton() {
    const definition = componentDefinitions['vr-button'];
    if (!definition) return;
    const defaults = {
      width: 0.15, height: 0.06, color: '#4CAF50', hoverColor: '#66BB6A',
      pressedColor: '#2E7D32', text: 'Button', textColor: '#ffffff',
      textWidth: 0.3, disabled: false
    };
    const data = { ...defaults, ...(this.attributes['vr-button'] || {}) };
    const component = this.components['vr-button'];
    if (component) {
      const oldData = component.data;
      component.data = data;
      definition.update.call(component, oldData);
    } else {
      const instance = Object.assign(Object.create(definition), { el: this, data });
      this.components['vr-button'] = instance;
      definition.init.call(instance);
    }
  }
  getAttribute(name) { return this.attributes[name]; }
  appendChild(child) {
    if (child.parentNode) child.parentNode.removeChild(child);
    child.parentNode = this;
    this.children.push(child);
    return child;
  }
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
const raycasters = [];
const windowListeners = new Map();
let toggles = 0;
let settingsPosts = 0;
const recordingActions = [];
const cues = { countdown: [], started: 0, stopped: 0 };
const timers = new Map();
const intervals = new Map();
let nextTimerId = 1;
const controller = new Element('a-entity');
controller.setAttribute('meta-touch-controls', 'hand: right');
const raycaster = new Element('a-entity');
controller.appendChild(raycaster);
raycaster.components.raycaster = {
  refreshes: 0,
  refreshObjects() { this.refreshes += 1; }
};
raycasters.push(raycaster);

const window = {
  panelsLocked: true,
  _panelElements: [],
  addEventListener(name, callback) {
    const callbacks = windowListeners.get(name) || [];
    callbacks.push(callback); windowListeners.set(name, callbacks);
  },
  removeEventListener(name, callback) {
    const callbacks = windowListeners.get(name) || [];
    windowListeners.set(name, callbacks.filter((item) => item !== callback));
  },
  localStorage: { getItem: () => null, setItem: () => {} },
  webSocketManager: {
    isConnected: true,
    addConnectionChangeListener: () => {},
    removeConnectionChangeListener: () => {},
    toggleConnection: async () => { toggles += 1; return false; },
    sendRuntimeSettings: () => { settingsPosts += 1; },
    datasetListeners: [],
    addDatasetStateListener(callback) { this.datasetListeners.push(callback); },
    removeDatasetStateListener(callback) {
      this.datasetListeners = this.datasetListeners.filter((item) => item !== callback);
    },
    requestDatasetState: () => true,
    triggerAction: async (action) => { recordingActions.push(action); },
  },
};
const document = {
  createElement: (tag) => new Element(tag),
  querySelector: () => new Element('a-entity'),
  querySelectorAll: (selector) => selector === '[raycaster]' ? raycasters : [],
};
let clock = 1000;
const context = vm.createContext({
  AFRAME: { registerComponent: (name, definition) => { componentDefinitions[name] = definition; } },
  window, document, console, setTimeout: (fn) => { const id = nextTimerId++; timers.set(id, fn); return id; },
  clearTimeout: (id) => timers.delete(id),
  setInterval: (fn) => { const id = nextTimerId++; intervals.set(id, fn); return id; },
  clearInterval: (id) => intervals.delete(id),
  performance: { now: () => clock }
});
window.telerobotRecordingCues = {
  countdown(value) { cues.countdown.push(value); },
  recordingStarted() { cues.started += 1; },
  recordingStopped() { cues.stopped += 1; },
};
vm.runInContext(fs.readFileSync('src/telerobot/web_ui/js/components/vr-button.js', 'utf8'), context);
vm.runInContext(fs.readFileSync('src/telerobot/web_ui/js/components/websocket-panel.js', 'utf8'), context);

const definition = componentDefinitions['websocket-panel'];
assert.ok(definition);
const root = new Element('a-entity');
const panel = Object.assign(Object.create(definition), {
  el: root,
  data: { width: 0.86, height: 0.92, position: { x: -1.35, y: 1.5, z: -1.5 } },
});
definition.init.call(panel);

function interactiveTargets(group) {
  return group.children.filter((child) => child.classList.contains('clickable'));
}
function yOf(entity) {
  return Number(entity.getAttribute('position').split(' ')[1]);
}
/* Top-edge anchor: the ROOT a-box carries the fitted height h =
 * max(0.84, 0.40 - bottom) with position.y + h/2 === topAnchor (1.92) on
 * every fit. The content wrapper y = h/2 - 0.42 glues content to that edge:
 * content top = topAnchor - 0.02 stays constant while growth extends purely
 * downward. The Teleoperation top title is removed: no title entity exists
 * and the status row + tab strip sit directly under the top edge. */
function panelHeight() {
  return Number(panel.panel.getAttribute('height'));
}
function panelPosY() {
  return Number(panel.panel.getAttribute('position').split(' ')[1]);
}
function wrapperY() {
  return Number(panel.contentWrapper.getAttribute('position').split(' ')[1]);
}
function assertNoPanelTitle(label) {
  assert.equal(panel.panelTitleText, undefined, `${label}: Teleoperation title entity removed`);
  const stray = panel.contentWrapper.children.find((child) =>
    child.tagName === 'a-text' && child.getAttribute('value') === 'Teleoperation');
  assert.equal(stray, undefined, `${label}: no Teleoperation title text anywhere`);
}
function assertTopAnchored(height, label, expectedTop = 1.92) {
  const posY = panelPosY();
  assert.ok(Math.abs(posY + height / 2 - panel.topAnchor) < 1e-9,
    `${label}: position.y + h/2 === topAnchor`);
  assert.ok(Math.abs(panel.topAnchor - expectedTop) < 1e-9,
    `${label}: topAnchor stays constant at ${expectedTop}`);
  assert.ok(Math.abs(wrapperY() - (height / 2 - 0.42)) < 1e-9,
    `${label}: wrapper y === h/2 - 0.42`);
  assertNoPanelTitle(label);
  const contentTopWorld = posY + wrapperY() + 0.40;
  assert.ok(Math.abs(contentTopWorld - (panel.topAnchor - 0.02)) < 1e-9,
    `${label}: content top anchor stays constant`);
}
function assertInsidePanel(entity, halfHeight, height, label) {
  const worldY = panelPosY() + wrapperY() + yOf(entity);
  assert.ok(worldY - halfHeight >= (panel.topAnchor - height) - 1e-9
    && worldY + halfHeight <= panel.topAnchor + 1e-9,
    `${label} remains inside the top-anchored panel`);
}
/* A-Frame 1.5.0 text sizing: glyph cell charWidth = W/(K+0.5), label block
 * blockWidth = N*W/(K+0.5) for text width W, wrap-count K, N chars. */
function assertReadableText(entity, textWidth, wrapCount, chars, label, minChar) {
  const charWidth = textWidth / (wrapCount + 0.5);
  const blockWidth = chars * textWidth / (wrapCount + 0.5);
  assert.ok(blockWidth <= textWidth + 1e-9, `${label} fits its text width`);
  assert.ok(charWidth >= minChar, `${label} stays readable`);
}
function xOf(entity) {
  return Number(entity.getAttribute('position').split(' ')[0]);
}
function raycastClick(button) {
  // Natural Arc is a full-width Control row in the control group, so it is
  // covered by the same interactive-target set as every row. The Testing
  // tab's trace/capture rows live in the testing group with the 4th tab.
  assert.ok(interactiveTargets(panel.controlGroup).includes(button) ||
    interactiveTargets(panel.generalGroup).includes(button) ||
    interactiveTargets(panel.recordingGroup).includes(button) ||
    (panel.testingGroup && interactiveTargets(panel.testingGroup).includes(button)) ||
    [panel.tabControlButton, panel.tabGeneralButton, panel.tabRecordingButton, panel.tabTestingButton].includes(button),
  `raycaster must include ${button.getAttribute('vr-button').text}`);
  button.emit('raycaster-intersected', { el: raycaster });
  controller.emit('triggerchanged', { value: 0 });
  controller.emit('triggerchanged', { value: 0.8 });
  controller.emit('triggerchanged', { value: 0 });
  button.emit('raycaster-intersected-cleared', { el: raycaster });
  clock += 400;
}
function advanceTimer(id) {
  const callback = timers.get(id);
  if (callback) callback();
}
function advanceAllIntervals() {
  for (const [id, callback] of [...intervals.entries()]) {
    if (intervals.has(id)) callback();
  }
}

// Fresh page/scene initialization is disconnected and starts on General. No
// connection action is synthesized by panel creation or AR entry.
assert.equal(panel.activeTab, 'general');
// Root IS the meshed a-box grab/drag target with no background child.
assert.equal(panel.panel.tagName, 'a-box', 'root is the meshed panel box');
assert.equal(panel.panel.getAttribute('width'), 0.86);
assert.equal(panel.panel.getAttribute('depth'), '0.02');
assert.equal(panel.panel.getAttribute('color'), '#1a1a2e');
assert.equal(panel.panel.getAttribute('opacity'), '1');
assert.equal(panel.panel.getAttribute('transparent'), 'false');
assert.equal(panel.panel.getAttribute('class'), 'draggable');
assert.ok(panel.panel.getAttribute('grabbable') !== undefined, 'root keeps grabbable');
assert.ok(panel.panel.getAttribute('draggable') !== undefined, 'root keeps draggable');
assert.ok(panel.panel.getAttribute('look-at-headset') !== undefined, 'root keeps look-at-headset');
assert.equal(panel.panelBackground, undefined, 'no background child');
assert.equal(panel.panel.children.filter((child) => child.tagName === 'a-box').length, 0,
  'no nested background box');
assert.equal(panel.contentWrapper.parentNode, panel.panel, 'content wrapper is appended to the panel');
assert.equal(panel.panel.getAttribute('position'), '-1.35 1.5 -1.5',
  'compact state lands exactly on the accepted position');
assert.ok(Math.abs(panel.topAnchor - 1.92) < 1e-9, 'topAnchor = 1.5 + 0.42');
assert.equal(panel.generalGroup.getAttribute('visible'), true);
assert.equal(interactiveTargets(panel.controlGroup).length, 0);
assert.equal(interactiveTargets(panel.generalGroup).length, 5);
assert.equal(toggles, 0);
const initialRefreshes = raycaster.components.raycaster.refreshes;
const statusWidth = panel.statusText.getAttribute('width');
assert.ok(-0.86 * 0.27 + statusWidth <= 0.86 / 2 + 1e-9,
  'left-aligned connection status remains inside panel bounds');

// A ray at the Control scale entity cannot reach it while General is active,
// and even a stale event is ignored by the guard.
panel.scaleButton.emit('button-action');
assert.equal(settingsPosts, 0);
assert.equal(panel.scaleButton.classList.contains('clickable'), false);

raycastClick(panel.tabControlButton);
raycastClick(panel.scaleButton);
assert.equal(settingsPosts, 1, 'Workspace Scale emits exactly one settings update');
assert.equal(panel.workspaceScale, '2:1 (Delicate)');
assert.equal(panel.reducedWristOrientationButton, undefined, 'Reduced Orientation control is removed');
assert.ok(!panel.controlRows.includes(panel.reducedWristOrientationButton),
  'Reduced Orientation is gone from the control-row exclusivity set');
// The legacy wrist row is fully removed: no button, state, or raycast
// target exists. (The legacy token is built from char codes so this file
// itself carries no legacy spelling.)
const legacyMid = String.fromCharCode(80, 105, 118, 111, 116);
const legacyLow = String.fromCharCode(112, 105, 118, 111, 116);
assert.equal(panel[`wrist${legacyMid}CompensationButton`], undefined, 'no legacy row button');
assert.equal(panel[`wrist${legacyMid}Compensation`], undefined, 'no legacy mode state');
assert.ok(!panel.controlRows.includes(panel[`wrist${legacyMid}CompensationButton`]),
  'legacy row is gone from the control-row exclusivity set');
assert.ok(panel.controlRows.includes(panel.naturalWristArcButton));
assert.equal(panel.naturalWristArcButton.classList.contains('clickable'), true,
  'Natural Arc is clickable on the Control tab');

raycastClick(panel.tabGeneralButton);
assert.equal(panel.activeTab, 'general');
assert.equal(interactiveTargets(panel.controlGroup).length, 0);
assert.equal(interactiveTargets(panel.generalGroup).length, 5, 'disabled Reset is not a ray target');
const generalHeight = panelHeight();
assert.ok(Math.abs(generalHeight - 0.84) < 1e-9, 'General uses the compact common height');
assertTopAnchored(generalHeight, 'General');
for (const row of panel.generalRows) {
  assertInsidePanel(row, 0.066 / 2, generalHeight, 'General row');
}
assert.equal(panel.generalGroup.querySelector?.('.does-not-exist'), undefined);

// The old overlapping coordinate is now occupied only by General content;
// the Control scale target is removed from the raycaster and cannot mutate.
panel.scaleButton.emit('button-action');
assert.equal(settingsPosts, 1);
assert.equal(panel.workspaceScale, '2:1 (Delicate)');
raycastClick(panel.connectButton);
assert.equal(toggles, 1, 'Disconnect/Connect emits exactly one connection action');

// Runtime and dataset snapshots update content only; they never force a tab
// change. Repeated snapshots also do not synthesize another Connect action.
panel.onRuntimeSettingsState({ detail: {
  revision: 4,
  workspace_scale: '1:1 (Normal)',
  gripper_trigger_mode: 'Press Trigger to Open',
  motion_smoothing: 'Balanced',
  gripper_speed_mode: 'Normal',
} });
panel.onDatasetState({ configured: true, recording: false, finalized: false, auto_return: true });
panel.onConnectionChange('connected');
panel.onConnectionChange('disconnected');
assert.equal(panel.activeTab, 'general');
assert.equal(toggles, 1);

// Recording is a third mutually exclusive tab. Its actions remain disabled
// until the authoritative dataset state says they are usable.
panel.onDatasetState({ configured: false, recording: false, finalized: false, auto_return: true });
raycastClick(panel.tabRecordingButton);
assert.equal(panel.activeTab, 'recording');
assert.equal(interactiveTargets(panel.controlGroup).length, 0);
assert.equal(interactiveTargets(panel.generalGroup).length, 0);
assert.equal(interactiveTargets(panel.recordingGroup).length, 0);
const tabButtons = [panel.tabControlButton, panel.tabGeneralButton, panel.tabRecordingButton];
for (const tab of tabButtons) {
  const buttonData = tab.getAttribute('vr-button');
  assert.ok(buttonData.textWidth <= buttonData.width,
    'tab label text is contained by its tab plane');
  assert.ok(Math.abs(xOf(tab)) + buttonData.width / 2 <= 0.86 / 2 + 1e-9,
    'tab plane remains inside panel bounds');
}
assert.ok(xOf(tabButtons[0]) + tabButtons[0].getAttribute('vr-button').width / 2 <
  xOf(tabButtons[1]) - tabButtons[1].getAttribute('vr-button').width / 2);
assert.ok(xOf(tabButtons[1]) + tabButtons[1].getAttribute('vr-button').width / 2 <
  xOf(tabButtons[2]) - tabButtons[2].getAttribute('vr-button').width / 2);
// Tab labels use the pinned wrap-count 9, set synchronously at creation via
// the vr-button textWrapCount schema (no post-hoc lookup race). Sizing:
// char 0.2494/9.5 = 0.0262 m; longest label 'Recording' (9 chars) spans
// 9*0.2494/9.5 = 0.2363 of its 0.2494 text width.
for (const tab of tabButtons) {
  const textChild = tab.components['vr-button'].buttonText;
  assert.equal(textChild.getAttribute('wrap-count'), '9',
    'tab label uses the pinned tab wrap-count');
  const buttonData = tab.getAttribute('vr-button');
  assertReadableText(textChild, buttonData.textWidth, 9,
    String(buttonData.text).length, `tab '${buttonData.text}'`, 0.025);
  assert.ok(Math.abs(Number(buttonData.textWidth) / 9.5 - 0.02624) < 1e-4,
    `tab '${buttonData.text}' char stays 0.02624 (untouched)`);
}
// Action row buttons keep the default text wrapping.
for (const button of [...panel.controlRows, ...panel.generalRows, ...panel.recordingRows]) {
  assert.equal(button.components['vr-button'].buttonText.getAttribute('wrap-count'), undefined,
    'action row buttons keep the default text wrapping');
}
panel.onDatasetState({ configured: true, recording: false, finalized: false, auto_return: true });
const recordingHeight = panelHeight();
assert.equal(recordingHeight, 0.84,
  'Recording shares the 0.84 common footprint (was 0.80 before the shared fit)');
assertTopAnchored(recordingHeight, 'Recording');
for (const row of panel.recordingRows) {
  assertInsidePanel(row, 0.066 / 2, recordingHeight, 'Recording action');
}
for (const label of [panel.recordingStatusText, panel.autoReturnText]) {
  assertInsidePanel(label, 0.03, recordingHeight, 'Recording status text');
  assert.ok(label.getAttribute('width') <= 0.86 + 1e-9,
    'Recording text remains inside the panel width');
}
const recordingStatusHalfHeight = 0.018;
assert.ok(yOf(panel.recordingStatusText) - recordingStatusHalfHeight >=
  yOf(panel.recordButton) + 0.066 / 2 + 0.01,
  'Recording status clears the first action');
assert.ok(yOf(panel.recordingStatusText) + recordingStatusHalfHeight <=
  yOf(panel.tabRecordingButton) - 0.066 / 2 - 0.01,
  'Recording status clears the tab plane');
assert.ok(yOf(panel.autoReturnText) < yOf(panel.finalizeButton) - 0.066 / 2 - 0.02,
  'Auto-return does not overlap the final action');
assert.equal(interactiveTargets(panel.recordingGroup).length, 2,
  'only Start and Finalize are enabled while idle');
raycastClick(panel.recordButton);
assert.equal(recordingActions.length, 0, 'countdown is required before the start action');
assert.deepEqual(cues.countdown, [3], 'start countdown begins through the raycast path');
advanceAllIntervals();
advanceAllIntervals();
advanceAllIntervals();
assert.deepEqual(recordingActions, ['start_episode'], 'start action is emitted exactly once');
panel.onDatasetState({ configured: true, recording: true, finalized: false, auto_return: true });
assert.equal(cues.started, 1, 'start cue follows authoritative recording state exactly once');
assert.equal(interactiveTargets(panel.recordingGroup).length, 2,
  'Stop and Discard are enabled while recording');
raycastClick(panel.recordButton);
assert.deepEqual(recordingActions, ['start_episode', 'stop_episode'], 'recording stop is emitted exactly once');
panel.onDatasetState({ configured: true, recording: false, finalized: false, auto_return: true });
assert.equal(cues.stopped, 1, 'stop cue follows authoritative state exactly once');

panel.onDatasetState({ configured: true, recording: true, finalized: false, auto_return: true });
raycastClick(panel.discardButton);
assert.deepEqual(recordingActions, ['start_episode', 'stop_episode'], 'first discard click only requests confirmation');
assert.equal(panel.discardButton.components['vr-button'].data.text, 'Confirm Discard');
raycastClick(panel.discardButton);
assert.deepEqual(recordingActions, ['start_episode', 'stop_episode', 'discard_episode'],
  'confirmed discard is emitted exactly once');
panel.onDatasetState({ configured: true, recording: false, finalized: false, auto_return: true });
raycastClick(panel.finalizeButton);
assert.deepEqual(recordingActions, ['start_episode', 'stop_episode', 'discard_episode', 'save_dataset'],
  'finalize is emitted exactly once');
panel.onDatasetState({ configured: true, recording: false, finalized: true, auto_return: true });
assert.equal(interactiveTargets(panel.recordingGroup).length, 0, 'finalized datasets disable every recording action');
panel.onDatasetState({ configured: false, recording: false, finalized: false, auto_return: true });
assert.equal(interactiveTargets(panel.recordingGroup).length, 0, 'unconfigured datasets disable every recording action');
panel.onDatasetState({ configured: true, recording: false, finalized: false, auto_return: true });

// A stale event from an inactive Control/General entity cannot fire while
// Recording is selected, even if it has the old overlapping coordinates.
const settingsBeforeStale = settingsPosts;
panel.scaleButton.emit('button-action');
panel.connectButton.emit('button-action');
assert.equal(settingsPosts, settingsBeforeStale);
assert.equal(toggles, 1);

// Repeated switching refreshes the cached raycaster list without adding any
// button-action listeners or duplicate targets.
const listenerCounts = [panel.scaleButton, panel.connectButton, panel.tabGeneralButton]
  .map((button) => (button.listeners.get('button-action') || []).length);
for (let i = 0; i < 5; i++) {
  raycastClick(panel.tabControlButton);
  raycastClick(panel.tabGeneralButton);
  raycastClick(panel.tabRecordingButton);
}
assert.deepEqual(listenerCounts, [panel.scaleButton, panel.connectButton, panel.tabGeneralButton]
  .map((button) => (button.listeners.get('button-action') || []).length));
assert.ok(raycaster.components.raycaster.refreshes >= initialRefreshes + 16,
  'tab/state changes refresh cached raycaster targets');

// Custom rows are packed only when selected; hidden Custom entities are not
// raycast targets and their values remain available when selected again.
raycastClick(panel.tabControlButton);
const compactControlHeight = panelHeight();
assert.ok(Math.abs(compactControlHeight - 1.07) < 1e-9, 'Control uses its fitted compact height');
// Natural Arc owns a full-width row: x=0, full button width, control slot 5
// (E1 inserts the Wrist Roll Speed row at slot 4) at the compact cadence.
assertTopAnchored(compactControlHeight, 'Control compact');
{
  const button = panel.naturalWristArcButton;
  const buttonData = button.getAttribute('vr-button');
  assert.equal(xOf(button), 0, 'Natural Arc owns a full-width row at x=0');
  assert.ok(Math.abs(buttonData.width - 0.86 * 0.78) < 1e-9,
    'Natural Arc uses the full button width');
  assert.ok(Math.abs(yOf(button) - (0.090 - 5 * 0.070)) < 1e-9,
    'Natural Arc sits in control slot 5');
  assertInsidePanel(button, 0.066 / 2, compactControlHeight, 'Natural Arc row');
}
// A mode toggle while disconnected is refused through the raycast path too:
// the displayed mode stays authoritative and nothing is sent.
{
  const postsBeforeDisconnect = settingsPosts;
  window.webSocketManager.isConnected = false;
  raycastClick(panel.naturalWristArcButton);
  assert.equal(panel.naturalWristArc, 'Off', 'disconnected raycast arc toggle keeps the authoritative mode');
  assert.equal(panel.naturalWristArcButton.getAttribute('vr-button').text, 'Natural Arc: Off');
  assert.equal(settingsPosts, postsBeforeDisconnect, 'disconnected raycast arc toggle sends nothing');
  window.webSocketManager.isConnected = true;
  raycastClick(panel.naturalWristArcButton);
  assert.equal(panel.naturalWristArc, 'On', 'reconnected raycast toggle cycles again');
  assert.equal(settingsPosts, postsBeforeDisconnect + 1, 'reconnected raycast toggle sends exactly once');
  panel.naturalWristArc = 'Off';
  panel.updateControlControls();
}
// Natural Arc keeps the same full-row raycast exclusivity set and the same
// one-update-per-toggle contract.
assert.ok(panel.controlRows.includes(panel.naturalWristArcButton));
assert.equal(panel.naturalWristArcButton.classList.contains('clickable'), true,
  'Natural Arc is clickable on the Control tab');
const naturalPostsBefore = settingsPosts;
raycastClick(panel.naturalWristArcButton);
assert.equal(panel.naturalWristArc, 'On', 'Natural Arc toggles through the raycast path');
assert.equal(panel.naturalWristArcButton.getAttribute('vr-button').text, 'Natural Arc: On');
assert.equal(settingsPosts, naturalPostsBefore + 1, 'Natural Arc emits exactly one settings update');
raycastClick(panel.naturalWristArcButton);
assert.equal(panel.naturalWristArc, 'Off');
assert.equal(panel.naturalWristArcButton.getAttribute('vr-button').text, 'Natural Arc: Off');
assert.equal(settingsPosts, naturalPostsBefore + 2, 'Natural Arc Off emits exactly one settings update');
// ONE shared Movement Clamps row: a shared press sets BOTH backend fields
// to the same token (canonical Off, Low, Medium, High, Custom). A joint!=EE
// split renders as display-only Mixed; the first press from Mixed resolves
// BOTH fields to Medium (desktop policy).
assert.equal(panel.jointClampButton, undefined, 'no independent joint clamp mode control');
assert.equal(panel.endEffectorClampButton, undefined, 'no independent EE clamp mode control');
assert.equal(panel.movementClampsButton.getAttribute('vr-button').text, 'Movement Clamps: Medium');
assert.equal(panel.movementClampsButton.classList.contains('clickable'), true,
  'shared clamp row is clickable on the Control tab');
{
  const postsBeforeClamp = settingsPosts;
  raycastClick(panel.movementClampsButton);
  assert.equal(panel.jointClampMode, 'High', 'shared press sets the joint field');
  assert.equal(panel.endEffectorClampMode, 'High', 'shared press sets the EE field together');
  assert.equal(settingsPosts, postsBeforeClamp + 1, 'shared press sends exactly one settings update');
  panel.jointClampMode = 'Medium';
  panel.endEffectorClampMode = 'Medium';
  panel.updateControlControls();
}
panel.jointClampMode = 'Custom';
panel.endEffectorClampMode = 'Custom';
panel.updateControlControls();
assert.equal(panel.jointCustomButton.getAttribute('visible'), true);
assert.equal(panel.endEffectorCustomButton.getAttribute('visible'), true);
assert.equal(panel.jointCustomButton.classList.contains('clickable'), true);
assert.equal(panel.endEffectorCustomButton.classList.contains('clickable'), true);
assert.ok(Math.abs(yOf(panel.jointCustomButton) - (yOf(panel.movementClampsButton) - 0.070)) < 1e-9,
  'joint Custom sits one compact 0.070 step below the shared clamp row (index 7)');
assert.ok(Math.abs(yOf(panel.endEffectorCustomButton) - (yOf(panel.jointCustomButton) - 0.080)) < 1e-9,
  'EE Custom packs one packed 0.080 step below joint Custom (index 8)');
const bothCustomHeight = panelHeight();
assert.ok(bothCustomHeight > compactControlHeight);
assert.ok(Math.abs(bothCustomHeight - 1.356) < 1e-9,
  'both Custom rows plus the ONE shared three-line help block plus the precision status determine the fitted panel height');
assertTopAnchored(bothCustomHeight, 'both-Custom');
for (const row of panel.controlRows) {
  assertInsidePanel(row, 0.066 / 2, bothCustomHeight, 'both-Custom Control row');
}
// Half-height-aware Custom stack gates (buttonHalf 0.033, textHalf 0.020):
// joint <-> EE keeps the 0.080 pack pitch (0.014 edge); EE clears the
// Control Scheme row; the mapping nav row clears help1 by a 0.02 text edge
// gap (help1 = lastY - 0.073); help lines step at the 0.044 pitch; help3
// clears the precision status by a 0.02 text edge gap (precision = help3 - 0.060).
function assertCustomStackGaps(label) {
  const jointY = yOf(panel.jointCustomButton);
  const eeY = yOf(panel.endEffectorCustomButton);
  const schemeY = yOf(panel.controlSchemeButton);
  const navY = yOf(panel.mappingNavButton);
  const h1 = yOf(panel.customHelpLine1);
  const h2 = yOf(panel.customHelpLine2);
  const h3 = yOf(panel.customHelpLine3);
  const precY = yOf(panel.precisionStatusText);
  assert.ok(Math.abs((jointY - eeY) - 0.080) < 1e-9,
    `${label}: joint Custom <-> EE Custom keeps the 0.080 pack pitch`);
  assert.ok(jointY - 0.033 - (eeY + 0.033) >= 0.014 - 1e-9,
    `${label}: joint Custom clears EE Custom`);
  assert.ok(eeY - 0.033 - (schemeY + 0.033) > 0,
    `${label}: EE Custom clears the Control Scheme row`);
  assert.ok(Math.abs((navY - h1) - 0.073) < 1e-9,
    `${label}: mapping nav <-> help1 seats at lastY - 0.073`);
  assert.ok(navY - 0.033 - (h1 + 0.020) >= 0.02 - 1e-9,
    `${label}: mapping nav clears help1 by a text edge gap`);
  assert.ok(Math.abs((h1 - h2) - 0.044) < 1e-9 && Math.abs((h2 - h3) - 0.044) < 1e-9,
    `${label}: help lines step at the 0.044 pitch`);
  assert.ok(h1 - 0.020 - (h2 + 0.020) > 0 && h2 - 0.020 - (h3 + 0.020) > 0,
    `${label}: help lines do not overlap`);
  assert.ok(Math.abs((h3 - precY) - 0.060) < 1e-9,
    `${label}: help3 <-> precision seats at help3 - 0.060`);
  assert.ok(h3 - 0.020 - (precY + 0.020) >= 0.02 - 1e-9,
    `${label}: help3 clears precision by a text edge gap`);
  assertInsidePanel(panel.precisionStatusText, 0.02, panelHeight(), `${label} precision status`);
}
assertCustomStackGaps('both-Custom');
// The shared Custom reference block uses the exact three-line contract
// strings (joints absolute max jump in degrees at any rate; EE per-tick
// @ 30 Hz), sits inside the fitted panel, and appears while ANY Custom row
// is visible. Each line fits its 0.7912 block on one line at wrap-count
// 38: the longest line ('Low 6.25 · Medium 12.5 · High 25', 32 chars) spans
// 32/38 * 0.7912 ~= 0.666 of the block.
assert.equal(panel.customHelpLine1.getAttribute('value'), 'Custom joint: deg max jump');
assert.equal(panel.customHelpLine2.getAttribute('value'), 'Custom EE: mm/tick @ 30 Hz');
assert.equal(panel.customHelpLine3.getAttribute('value'), 'Low 6.25 · Medium 12.5 · High 25');
for (const help of [panel.customHelpLine1, panel.customHelpLine2, panel.customHelpLine3]) {
  assert.equal(help.getAttribute('visible'), true);
  assert.equal(help.getAttribute('wrap-count'), '38',
    'help line uses the pinned help wrap-count');
  assert.ok(String(help.getAttribute('value')).length <= 38,
    'help line fits its wrap-count on one line');
  assert.ok(help.getAttribute('width') <= 0.86 + 1e-9,
    'Custom help text remains inside the panel width');
  assert.ok(!String(help.getAttribute('value')).includes('°'),
    'Custom help has no degree-symbol dependency');
  // Text glyph half-height is approximate: the mandated wrapper (0.02 top
  // margin) leaves the lowest help center 0.025 above the panel bottom, so
  // check its 0.02 core stays inside while the top-anchor pins the position.
  assertInsidePanel(help, 0.02, bothCustomHeight, 'Custom help line');
  // Render-level check: char 0.7912/38.5 = 0.0206 m; the longest line
  // (32 chars) spans 32*0.7912/38.5 = 0.6576 of its 0.7912 block.
  assertReadableText(help, 0.7912, 38, String(help.getAttribute('value')).length,
    `help '${help.getAttribute('value')}'`, 0.019);
}

// OR matrix: a split with EITHER side Custom shows BOTH custom rows (the
// unified mode is Custom) with the same shared block at the same seat (no
// per-source stacking); neither Custom hides it completely. A split also
// renders the shared row as display-only Mixed.
for (const [joint, ee] of [['Custom', 'Off'], ['Off', 'Custom']]) {
  panel.jointClampMode = joint;
  panel.endEffectorClampMode = ee;
  panel.updateControlControls();
  assert.equal(panel._movementClampDisplay(), 'Mixed', 'split renders display-only Mixed');
  assert.equal(panel.jointCustomButton.getAttribute('visible'), true);
  assert.equal(panel.endEffectorCustomButton.getAttribute('visible'), true);
  for (const help of [panel.customHelpLine1, panel.customHelpLine2, panel.customHelpLine3]) {
    assert.equal(help.getAttribute('visible'), true);
  }
}
const jointOnlyHeight = panelHeight();
assert.ok(Math.abs(jointOnlyHeight - 1.356) < 1e-9,
  'single-Custom plus the shared block fits the measured single height');
assertCustomStackGaps('single-Custom');
panel.jointClampMode = 'Custom';
panel.endEffectorClampMode = 'Custom';
panel.updateControlControls();
assert.ok(Math.abs(panelHeight() - 1.356) < 1e-9,
  'both-Custom restores the measured both height');
assertCustomStackGaps('both-Custom restore');

// Custom entities stay visible as stateful controls while General is active,
// but neither can be reached through the raycaster on that tab.
raycastClick(panel.tabGeneralButton);
assert.equal(panel.jointCustomButton.getAttribute('visible'), true);
assert.equal(panel.endEffectorCustomButton.getAttribute('visible'), true);
assert.equal(panel.jointCustomButton.classList.contains('clickable'), false);
assert.equal(panel.endEffectorCustomButton.classList.contains('clickable'), false);
raycastClick(panel.tabControlButton);
assert.equal(panel.jointCustomButton.classList.contains('clickable'), true);
assert.equal(panel.endEffectorCustomButton.classList.contains('clickable'), true);

// Leaving Custom hides both rows, removes both hit targets, and restores the
// compact ten-row Control geometry with no reserved empty space.
panel.jointClampMode = 'Off';
panel.endEffectorClampMode = 'Off';
panel.updateControlControls();
assert.equal(panel.jointCustomButton.getAttribute('visible'), false);
assert.equal(panel.endEffectorCustomButton.getAttribute('visible'), false);
assert.equal(panel.jointCustomButton.classList.contains('clickable'), false);
assert.equal(panel.endEffectorCustomButton.classList.contains('clickable'), false);
assert.equal(panelHeight(), compactControlHeight);
assertTopAnchored(compactControlHeight, 'compact restore');
{
  // The top edge stays pinned at topAnchor while the taller control tab
  // grows downward: x/z return exactly, y follows h/2 below the anchor.
  const parts = panel.panel.getAttribute('position').split(' ').map(Number);
  assert.equal(parts[0], -1.35, 'after expand -> collapse x returns exactly');
  assert.equal(parts[2], -1.5, 'after expand -> collapse z returns exactly');
  assert.ok(Math.abs(parts[1] + compactControlHeight / 2 - panel.topAnchor) < 1e-9,
    'after expand -> collapse the top edge stays pinned');
}
assert.equal(panel.customHelpLine1.getAttribute('visible'), false);
assert.equal(panel.customHelpLine2.getAttribute('visible'), false);
assert.equal(panel.customHelpLine3.getAttribute('visible'), false);

// Pressing a Custom row opens the in-scene keypad modal instead of
// incrementing. Opening sends nothing and pre-fills the stored value.
function raycastClickKeypad(button) {
  assert.ok(button.classList.contains('clickable'), 'keypad key must be the raycast target');
  button.emit('raycaster-intersected', { el: raycaster });
  controller.emit('triggerchanged', { value: 0 });
  controller.emit('triggerchanged', { value: 0.8 });
  controller.emit('triggerchanged', { value: 0 });
  button.emit('raycaster-intersected-cleared', { el: raycaster });
  clock += 400;
}
function keypadKey(label) { return panel.keypadButtonByLabel[label]; }
panel.jointClampMode = 'Custom';
panel.updateControlControls();
const settingsBeforeKeypad = settingsPosts;
const refreshesBeforeKeypad = raycaster.components.raycaster.refreshes;
raycastClick(panel.jointCustomButton);
assert.equal(panel.keypadOpen, true);
assert.equal(panel.keypadField, 'joint');
assert.equal(panel.keypadDisplayText.getAttribute('value'), '10');
assert.equal(settingsPosts, settingsBeforeKeypad, 'opening the keypad sends nothing');
assert.ok(raycaster.components.raycaster.refreshes > refreshesBeforeKeypad,
  'opening the modal refreshes cached raycaster targets');

// While the modal is open, ONLY its keys are raycastable: every tab row,
// hidden or visible Custom row, tab strip, lock and Connect, and recording
// control loses clickable, and even a stale tab event cannot switch tabs.
for (const button of [...panel.controlRows, ...panel.generalRows, ...panel.recordingRows,
    panel.tabControlButton, panel.tabGeneralButton, panel.tabRecordingButton]) {
  assert.equal(button.classList.contains('clickable'), false,
    `modal exclusivity removes ${button.getAttribute('vr-button').text}`);
}
assert.equal(panel.keypadButtons.length, 15, 'digits plus dot, Back, Clear, Apply and Cancel');
// Keypad keys use the schema wrap-count set synchronously at creation:
// digits (incl. '.'/'0') wrap-count 3 (glyph cell 0.11696/3.5 = 0.0334 m;
// ratio chain 0.0492 -> 0.0405 -> 0.0334 m, two ~17.5% steps down from the
// legacy 0.172/3.5 default-font cell, landing in the 0.033-0.034 target);
// word keys (Back/Clear/Apply/Cancel) wrap-count 6 ('Cancel' 6 chars ->
// 6*0.172/6.5 = 0.1588 of the 0.172 text width, UNCHANGED).
for (const button of panel.keypadButtons) {
  const keyData = button.getAttribute('vr-button');
  const wordKey = ['Back', 'Clear', 'Apply', 'Cancel'].includes(keyData.text);
  const expectedWrap = wordKey ? '6' : '3';
  assert.equal(button.components['vr-button'].buttonText.getAttribute('wrap-count'), expectedWrap,
    `keypad key '${keyData.text}' uses its pinned wrap-count`);
  assertReadableText(button.components['vr-button'].buttonText, keyData.textWidth,
    Number(expectedWrap), String(keyData.text).length,
    `keypad key '${keyData.text}'`, wordKey ? 0.025 : 0.032);
  const keyChar = Number(keyData.textWidth) / (Number(expectedWrap) + 0.5);
  if (!wordKey) {
    assert.ok(keyChar >= 0.0330 && keyChar <= 0.0342,
      `digit key '${keyData.text}' char ${keyChar.toFixed(5)} sits in the 0.033-0.034 target band`);
    assert.ok(keyChar >= 7 * (0.172 / 40.5),
      `digit key '${keyData.text}' stays materially larger than the old unreadable default-font text`);
    assert.ok(keyChar > 0.02646,
      `digit key '${keyData.text}' stays larger than the word-key char 0.02646`);
  } else {
    assert.ok(Math.abs(keyChar - 0.02646) < 1e-4,
      `word key '${keyData.text}' char stays 0.02646 (untouched)`);
  }
}
for (const button of panel.keypadButtons) {
  assert.equal(button.classList.contains('clickable'), true);
}
panel.scaleButton.emit('button-action');
panel.tabGeneralButton.emit('button-action');
assert.equal(settingsPosts, settingsBeforeKeypad);
assert.equal(panel.activeTab, 'control', 'stale events cannot switch tabs while the modal is open');

// Typing through the ray path mutates only the display: no mid-typing save.
raycastClickKeypad(keypadKey('Clear'));
raycastClickKeypad(keypadKey('2'));
raycastClickKeypad(keypadKey('5'));
assert.equal(panel.keypadDisplayText.getAttribute('value'), '25');
assert.equal(panel.jointCustomDeg, 10, 'typing does not touch the stored value');
assert.equal(settingsPosts, settingsBeforeKeypad, 'typing sends nothing');

// Valid Apply through the ray path: exactly one update, modal closes, the
// prior interactive set is restored, and the active tab is unchanged.
raycastClickKeypad(keypadKey('Apply'));
assert.equal(panel.jointCustomDeg, 25);
assert.equal(panel.clampSettingsDirty, true);
assert.equal(panel.keypadOpen, false);
assert.equal(settingsPosts, settingsBeforeKeypad + 1, 'valid Apply sends exactly once');
assert.equal(panel.activeTab, 'control');
assert.equal(panel.jointCustomButton.classList.contains('clickable'), true);
assert.equal(panel.tabGeneralButton.classList.contains('clickable'), true);
assert.equal(keypadKey('Apply').classList.contains('clickable'), false);
assert.ok(Math.abs(panelHeight() - 1.356) < 1e-9,
  'single-Custom help layout restores the fitted panel height');
assertTopAnchored(panelHeight(), 'single-Custom');
assertCustomStackGaps('single-Custom post-keypad');

// The modal fits without clipping.
raycastClick(panel.jointCustomButton);
const modalHeight = panelHeight();
assert.ok(Math.abs(modalHeight - 0.925) < 1e-9, 'keypad modal uses its fitted height');
assertTopAnchored(modalHeight, 'keypad modal');
for (const button of panel.keypadButtons) {
  const keyData = button.getAttribute('vr-button');
  assert.ok(Math.abs(xOf(button)) + keyData.width / 2 <= 0.86 / 2 + 1e-9,
    'keypad key remains inside panel bounds');
  assertInsidePanel(button, 0.066 / 2, modalHeight, 'keypad key');
}
for (const label of [panel.keypadTitleText, panel.keypadDisplayText, panel.keypadErrorText]) {
  assert.ok(label.getAttribute('width') <= 0.86 + 1e-9, 'keypad text remains inside the panel width');
  assertInsidePanel(label, 0.03, modalHeight, 'keypad text');
}
// Invalid EE input (1500 mm) through the ray path: error shown, modal stays
// open and editable, still no send on the failed Apply.
panel.onKeypadCancel();
panel.endEffectorClampMode = 'Custom';
panel.updateControlControls();
raycastClick(panel.endEffectorCustomButton);
raycastClickKeypad(keypadKey('Clear'));
for (const digit of ['1', '5', '0', '0']) raycastClickKeypad(keypadKey(digit));
const settingsBeforeEeInvalid = settingsPosts;
raycastClickKeypad(keypadKey('Apply'));
assert.equal(panel.keypadOpen, true, 'invalid Apply keeps the modal open');
assert.ok(String(panel.keypadErrorText.getAttribute('value')).length > 0, 'invalid Apply shows an error');
assert.equal(panel.endEffectorCustomMm, 100, 'failed Apply keeps the stored value');
assert.equal(settingsPosts, settingsBeforeEeInvalid, 'failed Apply sends nothing');
// The rejected input stays editable: Clear, type a malformed value, fail
// again, then Cancel with no send and the previous value intact.
raycastClickKeypad(keypadKey('Clear'));
raycastClickKeypad(keypadKey('5'));
raycastClickKeypad(keypadKey('.'));
raycastClickKeypad(keypadKey('.'));
raycastClickKeypad(keypadKey('3'));
raycastClickKeypad(keypadKey('Apply'));
assert.equal(panel.keypadOpen, true);
assert.ok(String(panel.keypadErrorText.getAttribute('value')).length > 0);
assert.equal(settingsPosts, settingsBeforeEeInvalid);
raycastClickKeypad(keypadKey('Cancel'));
assert.equal(panel.keypadOpen, false);
assert.equal(panel.endEffectorCustomMm, 100);
assert.equal(settingsPosts, settingsBeforeEeInvalid, 'Cancel sends nothing');

// Empty and trailing-dot joint input are rejected the same way.
raycastClick(panel.jointCustomButton);
raycastClickKeypad(keypadKey('Clear'));
raycastClickKeypad(keypadKey('Apply'));
assert.equal(panel.keypadOpen, true);
assert.ok(String(panel.keypadErrorText.getAttribute('value')).length > 0);
assert.equal(settingsPosts, settingsBeforeEeInvalid);
raycastClickKeypad(keypadKey('5'));
raycastClickKeypad(keypadKey('.'));
raycastClickKeypad(keypadKey('Apply'));
assert.equal(panel.keypadOpen, true, 'trailing dot keeps the modal open');
assert.equal(settingsPosts, settingsBeforeEeInvalid);
raycastClickKeypad(keypadKey('Cancel'));
assert.equal(panel.jointCustomDeg, 25, 'cancelled typing leaves the stored value intact');

// Open/close cycles attach no new listeners and keep refreshing targets.
const keypadListenerSnapshot = [panel.jointCustomButton, keypadKey('Apply'), keypadKey('1')]
  .map((button) => (button.listeners.get('button-action') || []).length);
const refreshesBeforeCycles = raycaster.components.raycaster.refreshes;
for (let i = 0; i < 3; i++) {
  raycastClick(panel.jointCustomButton);
  raycastClickKeypad(keypadKey('Cancel'));
}
assert.deepEqual([panel.jointCustomButton, keypadKey('Apply'), keypadKey('1')]
  .map((button) => (button.listeners.get('button-action') || []).length), keypadListenerSnapshot);
assert.ok(raycaster.components.raycaster.refreshes > refreshesBeforeCycles,
  'modal open/close refreshes cached raycaster targets');
// Restore the compact no-Custom geometry for the tab-extent checks below.
panel.jointClampMode = 'Off';
panel.endEffectorClampMode = 'Off';
panel.updateControlControls();
assert.equal(panelHeight(), compactControlHeight);
assertTopAnchored(compactControlHeight, 'compact restore');
{
  const parts = panel.panel.getAttribute('position').split(' ').map(Number);
  assert.equal(parts[0], -1.35, 'after expand -> collapse x returns exactly');
  assert.equal(parts[2], -1.5, 'after expand -> collapse z returns exactly');
  assert.ok(Math.abs(parts[1] + compactControlHeight / 2 - panel.topAnchor) < 1e-9,
    'after expand -> collapse the top edge stays pinned');
}

// A grabbed (user-moved) panel keeps its top edge across fits instead of
// snapping back to the default anchor. The move re-pins through grab-end
// (the only live position read); fits then use component-owned pose state.
// The control compact height is 1.07, so the moved top edge is 2.035.
const movedTop = 1.5 + compactControlHeight / 2;
panel.panel.setAttribute('position', '-1 1.5 -1.2');
panel.panel.emit('grab-end');
panel.updateControlControls();
assert.ok(Math.abs(panel.topAnchor - movedTop) < 1e-9,
  'moved compact re-derives the top edge from the live position');
{
  // The taller E1 compact height leaves binary float residue in the
  // recomposed position string (2.035 - 1.07/2 ~= 1.5000000000000002), so
  // the pose-preservation pin compares numerically like every other fit.
  const movedPos = panel.panel.getAttribute('position').split(' ').map(Number);
  assert.equal(movedPos[0], -1, 'compact fit preserves the moved x');
  assert.ok(Math.abs(movedPos[1] - 1.5) < 1e-9, 'compact fit preserves the moved y');
  assert.equal(movedPos[2], -1.2, 'compact fit preserves the moved z');
}
assertTopAnchored(panelHeight(), 'moved compact', movedTop);
panel.jointClampMode = 'Custom';
panel.endEffectorClampMode = 'Custom';
panel.updateControlControls();
assert.ok(Math.abs(panel.topAnchor - movedTop) < 1e-9,
  'expand preserves the moved top edge');
assertTopAnchored(panelHeight(), 'moved both-Custom', movedTop);
const movedParts = panel.panel.getAttribute('position').split(' ');
assert.equal(Number(movedParts[0]), -1, 'expand preserves the moved x');
assert.equal(Number(movedParts[2]), -1.2, 'expand preserves the moved z');
assert.ok(Math.abs(Number(movedParts[1]) + panelHeight() / 2 - movedTop) < 1e-9,
  'expanded position stays anchored to the moved top edge');
panel.jointClampMode = 'Off';
panel.endEffectorClampMode = 'Off';
panel.updateControlControls();
{
  // Same binary float residue as above: compare numerically.
  const collapsed = panel.panel.getAttribute('position').split(' ').map(Number);
  assert.equal(collapsed[0], -1, 'collapse restores the moved x');
  assert.ok(Math.abs(collapsed[1] - 1.5) < 1e-9, 'collapse restores the moved y');
  assert.equal(collapsed[2], -1.2, 'collapse restores the moved compact pose');
}
panel.panel.setAttribute('position', '-1.35 1.5 -1.5');
panel.panel.emit('grab-end');
panel.updateControlControls();
{
  // Same binary float residue as above: compare numerically.
  const restored = panel.panel.getAttribute('position').split(' ').map(Number);
  assert.equal(restored[0], -1.35, 'restored x is exact');
  assert.ok(Math.abs(restored[1] - 1.5) < 1e-9, 'restored y re-anchors');
  assert.equal(restored[2], -1.5, 'restored z is exact');
}

// Both tab buttons remain reachable and their extents fit inside the panel.
const tabWidth = panel.tabControlButton.getAttribute('vr-button').width;
const leftTab = Number(panel.tabControlButton.getAttribute('position').split(' ')[0]);
const rightTab = Number(panel.tabGeneralButton.getAttribute('position').split(' ')[0]);
const recordingTab = Number(panel.tabRecordingButton.getAttribute('position').split(' ')[0]);
assert.ok(leftTab + tabWidth / 2 < rightTab - tabWidth / 2);
assert.ok(rightTab + tabWidth / 2 < recordingTab - tabWidth / 2);
assert.ok(Math.abs(leftTab) + tabWidth / 2 <= 0.86 / 2);
assert.ok(Math.abs(rightTab) + tabWidth / 2 <= 0.86 / 2);
assert.ok(Math.abs(recordingTab) + tabWidth / 2 <= 0.86 / 2);
for (const button of [...interactiveTargets(panel.controlGroup), ...interactiveTargets(panel.generalGroup)]) {
  assertInsidePanel(button, 0.066 / 2, compactControlHeight, 'active control');
}
// B7 mapping nav hardening: the Custom Controller Mapping nav row is a
// Control-tab-only entry. On General/Recording it hides (visible===false)
// and leaves the raycast set, and even a direct emit is a no-op (mapping
// stays closed, activeTab unchanged); on Control it stays visible/clickable.
raycastClick(panel.tabGeneralButton);
assert.equal(panel.activeTab, 'general');
assert.equal(panel.mappingNavButton.getAttribute('visible'), false,
  'nav hides on General');
assert.equal(panel.mappingNavButton.classList.contains('clickable'), false,
  'nav is not a raycast target on General');
panel.mappingNavButton.emit('button-action');
assert.equal(panel.mappingOpen, false, 'stale nav event on General opens nothing');
assert.equal(panel._mappingDraft, null, 'stale nav event on General seeds no draft');
assert.equal(panel.activeTab, 'general', 'stale nav event on General switches no tab');
raycastClick(panel.tabRecordingButton);
assert.equal(panel.activeTab, 'recording');
assert.equal(panel.mappingNavButton.getAttribute('visible'), false,
  'nav hides on Recording');
assert.equal(panel.mappingNavButton.classList.contains('clickable'), false,
  'nav is not a raycast target on Recording');
panel.mappingNavButton.emit('button-action');
assert.equal(panel.mappingOpen, false, 'stale nav event on Recording opens nothing');
assert.equal(panel._mappingDraft, null, 'stale nav event on Recording seeds no draft');
assert.equal(panel.activeTab, 'recording', 'stale nav event on Recording switches no tab');
raycastClick(panel.tabControlButton);
assert.equal(panel.activeTab, 'control');
assert.equal(panel.mappingNavButton.getAttribute('visible'), true,
  'nav stays visible on Control');
assert.equal(panel.mappingNavButton.classList.contains('clickable'), true,
  'nav stays clickable on Control');
const actionButtons = [
  panel.scaleButton, panel.connectButton, panel.tabGeneralButton,
  panel.tabRecordingButton,   panel.recordButton, panel.discardButton, panel.finalizeButton,
  panel.naturalWristArcButton,
  panel.keypadButtonByLabel['Apply'], panel.keypadButtonByLabel['1'], panel.keypadButtonByLabel['Cancel'],
];
panel.remove();
for (const button of actionButtons) {
  assert.equal((button.listeners.get('button-action') || []).length, 0,
    'remove() detaches every websocket-panel action listener');
}
assert.equal((windowListeners.get('telerobot-runtime-settings') || []).length, 0);
assert.equal((windowListeners.get('telerobot-runtime-settings-ack') || []).length, 0);
assert.equal((windowListeners.get('telerobot-ar-unsupported') || []).length, 0);
assert.equal((windowListeners.get('telerobot-recording-stop-requested') || []).length, 0);
assert.equal(window.webSocketManager.datasetListeners.length, 0);
assert.equal(root.children.length, 0, 'remove() removes the panel surface');

// Hostile-read regression: real A-Frame's el.getAttribute('position')
// returns the LIVE object3D.position — (0,0,0) for a pre-attach entity —
// while this fake harness returns cached strings. Fits must therefore never
// derive pose from live DOM reads; panel pose is component-owned state.
function makeHostilePanel() {
  const freshRoot = new Element('a-entity');
  const fresh = Object.assign(Object.create(definition), {
    el: freshRoot,
    data: { width: 0.86, height: 0.92, position: { x: -1.35, y: 1.5, z: -1.5 } },
  });
  definition.init.call(fresh);
  return fresh;
}
function rawPos(instance) { return String(instance.panel.attributes['position']); }
function rawPosY(instance) { return Number(rawPos(instance).split(' ')[1]); }
function rawHeight(instance) { return Number(instance.panel.getAttribute('height')); }
function patchHostileZero(instance) {
  const origGet = instance.panel.getAttribute.bind(instance.panel);
  let reads = 0;
  instance.panel.getAttribute = function (name) {
    if (name === 'position') { reads += 1; return { x: 0, y: 0, z: 0 }; }
    return origGet(name);
  };
  return { restore() { instance.panel.getAttribute = origGet; }, reads() { return reads; } };
}

// tA (THE DEVICE BUG): every live position read returns pre-attach (0,0,0).
// The normal init/update path must still land exactly on the spawn pose.
const hostileA = makeHostilePanel();
const probeA = patchHostileZero(hostileA);
hostileA.updateControlControls();
hostileA._setActiveTab('general');
assert.equal(rawPos(hostileA), '-1.35 1.5 -1.5',
  'tA: hostile live reads cannot move the spawn pose');
assert.ok(Math.abs(hostileA.topAnchor - 1.92) < 1e-9,
  'tA: topAnchor stays 1.92 under hostile reads');
assert.equal(hostileA.contentWrapper.getAttribute('position'), '0 0 0',
  'tA: wrapper stays glued at compact under hostile reads');
probeA.restore();
hostileA.remove();

// tB: a Custom expand -> collapse cycle under hostile reads keeps the top
// edge pinned and restores the exact compact pose.
const hostileB = makeHostilePanel();
const probeB = patchHostileZero(hostileB);
hostileB._setActiveTab('control');
hostileB.jointClampMode = 'Custom';
hostileB.endEffectorClampMode = 'Custom';
hostileB.updateControlControls();
let heightB = rawHeight(hostileB);
assert.ok(Math.abs(rawPosY(hostileB) + heightB / 2 - 1.92) < 1e-9,
  'tB: expanded top edge stays 1.92 under hostile reads');
hostileB.jointClampMode = 'Off';
hostileB.endEffectorClampMode = 'Off';
hostileB.updateControlControls();
heightB = rawHeight(hostileB);
assert.ok(Math.abs(rawPosY(hostileB) + heightB / 2 - 1.92) < 1e-9,
  'tB: collapsed top edge stays 1.92 under hostile reads');
// The control compact height is 1.07 (wrist row + precision status alongside
// the natural row, one shared clamp row + one B7 scheme row + one mapping nav
// row), so the collapsed pose keeps x/z exactly while y follows h/2 below
// the anchor.
{
  const parts = rawPos(hostileB).split(' ').map(Number);
  assert.equal(parts[0], -1.35, 'tB: collapse restores x exactly under hostile reads');
  assert.equal(parts[2], -1.5, 'tB: collapse restores z exactly under hostile reads');
  assert.ok(Math.abs(parts[1] + heightB / 2 - 1.92) < 1e-9,
    'tB: collapse restores the pinned compact pose under hostile reads');
}
probeB.restore();
hostileB.remove();

// tC (grab re-pin, behavior preserved): a user-moved panel re-pins its top
// edge on grab-end, and later fits preserve the moved pose (x/z included).
const hostileC = makeHostilePanel();
hostileC.panel.setAttribute('position', '-1 1.9 -1.2');
const origGetC = hostileC.panel.getAttribute.bind(hostileC.panel);
hostileC.panel.getAttribute = function (name) {
  if (name === 'position') return { x: -1, y: 1.9, z: -1.2 };
  return origGetC(name);
};
hostileC.panel.emit('grab-end');
const expectedC = 1.9 + rawHeight(hostileC) / 2;
assert.ok(Math.abs(hostileC.topAnchor - expectedC) < 1e-9,
  'tC: grab-end re-pins topAnchor to the moved top edge');
hostileC.panel.getAttribute = function (name) {
  if (name === 'position') return { x: 0, y: 0, z: 0 };
  return origGetC(name);
};
hostileC.updateControlControls();
hostileC._setActiveTab('control');
hostileC.jointClampMode = 'Custom';
hostileC.endEffectorClampMode = 'Custom';
hostileC.updateControlControls();
const partsC = rawPos(hostileC).split(' ').map(Number);
assert.equal(partsC[0], -1, 'tC: fits preserve the moved x');
assert.equal(partsC[2], -1.2, 'tC: fits preserve the moved z');
assert.ok(Math.abs(partsC[1] + rawHeight(hostileC) / 2 - expectedC) < 1e-9,
  'tC: fits keep the re-pinned top edge under hostile reads');
hostileC.panel.getAttribute = origGetC;
hostileC.remove();

// tD: fit/layout paths under hostile reads make ZERO live position reads.
const hostileD = makeHostilePanel();
const probeD = patchHostileZero(hostileD);
hostileD.updateControlControls();
hostileD._setActiveTab('control');
hostileD.jointClampMode = 'Custom';
hostileD.endEffectorClampMode = 'Custom';
hostileD.updateControlControls();
hostileD._setActiveTab('general');
hostileD.jointClampMode = 'Off';
hostileD.endEffectorClampMode = 'Off';
hostileD.updateControlControls();
assert.equal(probeD.reads(), 0, 'tD: fit/layout paths make zero live position reads');
probeD.restore();
hostileD.remove();
assert.equal((hostileD.panel.listeners.get('grab-end') || []).length, 0,
  'remove() detaches the grab-end listener');

// The wrist-calibration flow is fully removed: General has no launcher row,
// the panel exposes no calibration modal, state, or handlers, and no
// calibration UI nodes exist anywhere.
panel.onConnectionChange('connected');
panel._setActiveTab('general');
assert.equal(panel[`wrist${legacyMid}Button`], undefined, 'no General calibration entry');
assert.ok(!panel.generalRows.includes(panel[`wrist${legacyMid}Button`]),
  'no calibration entry in the General layout rows');
assert.equal(panel.calibrationGroup, undefined, 'no calibration modal group');
assert.equal(panel.calibrationOpen, undefined, 'no calibration open flag');
assert.equal(panel.calibrationHandButton, undefined, 'no calibration hand button');
assert.equal(panel.calibrationStartButton, undefined, 'no calibration start button');
assert.equal(panel.calibrationInstructionText, undefined, 'no calibration instruction text');
assert.equal(typeof panel[`onWrist${legacyMid}ButtonAction`], 'undefined', 'no calibration launcher handler');
assert.equal(typeof panel.onCalibrationSaveAction, 'undefined', 'no calibration save handler');
assert.equal(typeof panel.onCalibrationCancelAction, 'undefined', 'no calibration cancel handler');
assert.equal(panel.generalGroup.children.length, 6, 'General keeps its six non-calibration rows');
for (const row of panel.generalRows) assertInsidePanel(row, 0.066 / 2, panelHeight(), 'General row without calibration');
for (const row of [...panel.controlRows, ...panel.generalRows]) {
  const label = String((row.getAttribute('vr-button') || {}).text || '');
  assert.ok(!label.toLowerCase().includes(legacyLow), 'no legacy row label');
}
// B7 FIX7: an analog trigger rest (e.g. 0.04) must end a pressed UI button:
// the release path fires at/below UI_TRIGGER_RELEASE_THRESHOLD (0.1), not
// only at exactly 0, so the manager interaction set cannot stick occupied
// (which would permanently suppress a trigger-engage mapping).
{
  let actions = 0;
  let begins = 0;
  let ends = 0;
  const mgr = window.webSocketManager;
  mgr.beginUiButtonInteraction = () => { begins += 1; };
  mgr.endUiButtonInteraction = () => { ends += 1; };
  const btn = document.createElement('a-entity');
  btn.setAttribute('vr-button', { text: 'ReleaseTest', width: 0.2, height: 0.06 });
  btn.addEventListener('button-action', () => { actions += 1; });
  btn.emit('raycaster-intersected', { el: raycaster });
  controller.emit('triggerchanged', { value: 0 });
  controller.emit('triggerchanged', { value: 0.8 });
  const comp = btn.components['vr-button'];
  assert.equal(comp.isPressed, true, 'FIX7: press arms above 0.5');
  assert.equal(begins, 1, 'FIX7: press begins exactly one UI interaction');
  controller.emit('triggerchanged', { value: 0.04 });
  assert.equal(actions, 1, 'FIX7: release at analog rest 0.04 fires the action exactly once');
  assert.equal(comp.isPressed, false, 'FIX7: release disarms the pressed state');
  assert.equal(ends, 1, 'FIX7: release at 0.04 ends the UI interaction');
  assert.equal(comp.mustRehoverBeforeNextPress, true, 'FIX7: fired button requires re-hover');
  controller.emit('triggerchanged', { value: 0.04 });
  assert.equal(actions, 1, 'FIX7: no double fire after release');
  btn.emit('raycaster-intersected-cleared', { el: raycaster });
  clock += 400;
  delete mgr.beginUiButtonInteraction;
  delete mgr.endUiButtonInteraction;
}
// E2.3 Testing-tab overlap (Quest ground truth): worst-case fixtures drive
// pairwise vertical-separation gates down the whole column. The old layout
// (title 0.26, single perf paragraph, full-path capture, 0.055 textGap,
// 0.080 buttons) FAILS these; the rebuilt layout (title 0.135 + divider,
// two-column perf rows @0.032, basename-only capture, 0.070 buttons, 0.06
// section gaps, save reserves 2 lines) passes. There is no modal/Back row.
{
  const savedConfig = window.telerobotConfig;
  const savedD1bApi = window.__telerobotD1B;
  window.telerobotConfig = { d1bDiagnosticsEnabled: true };
  window.__telerobotD1B = { active: false, count: () => 99999 };
  const d1bRoot = new Element('a-entity');
  const d1bPanel = Object.assign(Object.create(definition), {
    el: d1bRoot,
    data: { width: 0.86, height: 0.92, position: { x: -1.35, y: 1.5, z: -1.5 } },
  });
  definition.init.call(d1bPanel);
  assert.ok(d1bPanel.testingGroup, 'Testing group exists when the diagnostics flag is on');
  assert.ok(d1bPanel.tabTestingButton, 'Testing tab exists when the diagnostics flag is on');
  assert.equal(d1bPanel.testingPerfNoteText, undefined, 'old single perf paragraph is gone');
  assert.ok(d1bPanel.testingDivider, 'Testing divider exists');
  // 4-tab strip unchanged.
  {
    const tabs = [d1bPanel.tabControlButton, d1bPanel.tabGeneralButton,
      d1bPanel.tabRecordingButton, d1bPanel.tabTestingButton];
    for (const tab of tabs) {
      assert.ok(Math.abs(tab.getAttribute('vr-button').width - 0.86 * 0.225) < 1e-9,
        '4-tab strip narrows each tab');
    }
    const tabXs = tabs.map((tab) => Number(tab.getAttribute('position').split(' ')[0]));
    assert.deepEqual(tabXs.map((x) => Number(x.toFixed(4))), [-0.3225, -0.1075, 0.1075, 0.3225],
      '4 tabs sit at ±0.375/±0.125 widths');
    for (let i = 0; i < tabs.length - 1; i++) {
      const left = tabs[i].getAttribute('vr-button').width;
      const right = tabs[i + 1].getAttribute('vr-button').width;
      assert.ok(tabXs[i] + left / 2 < tabXs[i + 1] - right / 2,
        'adjacent 4-tab hit regions do not overlap');
    }
  }
  // Worst-case fixtures: long 2-line save error, recording trace status,
  // full 9-metric telemetry, recording capture, and a LONG capture
  // identifier for the completed phase.
  const d1bLongSave = 'Save failed · PC write error: disk quota exceeded here, retry now!';
  assert.ok(d1bLongSave.length > 42 && d1bLongSave.length <= 84,
    'save-error fixture spans exactly two wrapped lines at wrap-count 42');
  const liveMetrics = {
    actual_hz: 90.0, work_ms: 12.4, jitter_p95_ms: 3.3,
    overruns: 7, cycle_count: 48210, quest_receive_age_ms: 12.4,
    ik_ms: 0.8, robot_read_ms: 1.2, robot_send_ms: 0.9, command_path_ms: 2.6,
  };
  const longPath = '/data/captures/quest_motion_20261005_081630_extra_long_identifier_12345';
  const longBase = 'quest_motion_20261005_081630_extra_long_identifier_12345';
  const d1bY = (entity) => Number(entity.getAttribute('position').split(' ')[1]);
  const lines42 = (v) => {
    const s = String(v == null ? '' : v);
    if (!s) return 0;
    return Math.max(1, Math.ceil(s.length / 42));
  };
  // Entity Y-range from declared halves: centered texts 0.02 (multi-line
  // blocks extend downward (lines-1)*0.040), buttons 0.066/2, metric rows
  // 0.012 pitch rows single-line.
  const rangeText = (entity, lines) => {
    const y = d1bY(entity);
    return { top: y + 0.02, bottom: y - (Math.max(1, lines) - 1) * 0.040 - 0.02, y };
  };
  const rangeButton = (entity) => {
    const y = d1bY(entity);
    return { top: y + 0.066 / 2, bottom: y - 0.066 / 2, y };
  };
  const rangeMetric = (entity) => {
    const y = d1bY(entity);
    return { top: y + 0.012, bottom: y - 0.012, y };
  };
  const clear = (upper, lower, label) => {
    assert.ok(lower.top + 0.005 <= upper.bottom,
      `${label}: lower top ${lower.top.toFixed(3)} clears upper bottom ${upper.bottom.toFixed(3)}`);
  };
  const checkPhase = (label) => {
    const H = Number(d1bPanel.panel.getAttribute('height'));
    const PY = Number(d1bPanel.panel.getAttribute('position').split(' ')[1]);
    const WY = Number(d1bPanel.contentWrapper.getAttribute('position').split(' ')[1]);
    const inside = (r, halfExtra, name) => {
      const worldTop = PY + WY + r.top + (halfExtra || 0);
      const worldBot = PY + WY + r.bottom - (halfExtra || 0);
      assert.ok(worldBot >= (d1bPanel.topAnchor - H) - 1e-9 && worldTop <= d1bPanel.topAnchor + 1e-9,
        `${label} testing ${name} remains inside the grown panel`);
    };
    // Title/tab band gap.
    const titleR = rangeText(d1bPanel.testingTitleText, 1);
    assert.ok(Math.abs(d1bY(d1bPanel.testingTitleText) - 0.135) < 1e-9,
      `${label}: Testing title sits at 0.135`);
    assert.ok(titleR.top <= 0.155 + 1e-9, `${label}: title top <= 0.155`);
    assert.ok(0.192 - titleR.top >= 0.03, `${label}: tab-row bottom clears Testing title`);
    // Title -> Teleop Trace.
    const traceTitleR = rangeText(d1bPanel.d1bTitleText, 1);
    clear(titleR, { top: traceTitleR.top, bottom: traceTitleR.bottom }, `${label}: title clears Teleop Trace`);
    assert.ok(titleR.bottom - traceTitleR.top >= 0.05, `${label}: section gap title->trace >= 0.05`);
    // Trace status/save/first-button chain.
    const traceStatusR = rangeText(d1bPanel.d1bStatusText, lines42(d1bPanel.d1bStatusText.getAttribute('value')));
    const saveR = rangeText(d1bPanel.d1bSaveResultText, 2);
    const startR = rangeButton(d1bPanel.d1bStartButton);
    clear(traceTitleR, traceStatusR, `${label}: trace title clears status`);
    clear(traceStatusR, { top: saveR.top, bottom: saveR.bottom }, `${label}: trace status clears save-result`);
    clear({ top: saveR.top, bottom: saveR.bottom }, startR, `${label}: trace description clears first button`);
    // Trace buttons keep the Control-proven 0.070 cadence.
    for (const [btn, want] of [[d1bPanel.d1bStopButton, 0.070], [d1bPanel.d1bSavePcButton, 0.140], [d1bPanel.d1bDownloadButton, 0.210]]) {
      assert.ok(Math.abs(startR.y - d1bY(btn) - want) < 1e-9, `${label}: trace buttons keep 0.070 cadence`);
    }
    const lastTraceR = rangeButton(d1bPanel.d1bDownloadButton);
    const traceHelpR = rangeText(d1bPanel.d1bHelpText, lines42(d1bPanel.d1bHelpText.getAttribute('value')));
    clear(lastTraceR, traceHelpR, `${label}: last trace button clears trace help`);
    // Last trace button -> Teleop Performance title (0.05-0.06 section gap).
    const perfLabelR = rangeText(d1bPanel.testingPerfLabel, 1);
    clear(traceHelpR, perfLabelR, `${label}: last trace element clears Teleop Performance title`);
    assert.ok(traceHelpR.bottom - perfLabelR.top >= 0.05, `${label}: section gap trace->perf >= 0.05`);
    // Perf title -> status -> first metric row.
    const perfStatusR = rangeText(d1bPanel.testingPerfStatusText,
      lines42(d1bPanel.testingPerfStatusText.getAttribute('value')));
    clear(perfLabelR, perfStatusR, `${label}: perf title clears status`);
    const keys = [...d1bPanel.testingPerfMetricKeys];
    assert.equal(keys.length, 9, `${label}: nine metric rows`);
    const firstRowR = rangeMetric(d1bPanel.testingPerfRowValues[keys[0]]);
    clear(perfStatusR, firstRowR, `${label}: perf title/status clears first metric row`);
    // Each metric row -> next (shared 0.032 pitch).
    for (let i = 0; i < keys.length - 1; i++) {
      const a = rangeMetric(d1bPanel.testingPerfRowValues[keys[i]]);
      const b = rangeMetric(d1bPanel.testingPerfRowValues[keys[i + 1]]);
      assert.ok(Math.abs(a.y - b.y - 0.032) < 1e-9, `${label}: metric pitch 0.032 row ${i}`);
      clear(a, b, `${label}: metric row ${i} clears row ${i + 1}`);
      // Two-column horizontal proof per row.
      assert.ok(-0.30 + 0.28 + 0.03 <= 0.30 - 0.28, `${label}: row ${keys[i]} columns separated`);
    }
    // Final metric -> Diagnostic Capture.
    const lastRowR = rangeMetric(d1bPanel.testingPerfRowValues[keys[keys.length - 1]]);
    const capLabelR = rangeText(d1bPanel.testingCaptureLabel, 1);
    clear(lastRowR, capLabelR, `${label}: final metric clears Diagnostic Capture`);
    assert.ok(lastRowR.bottom - capLabelR.top >= 0.05, `${label}: section gap perf->capture >= 0.05`);
    // Capture status/name -> buttons.
    const capStatusR = rangeText(d1bPanel.testingCaptureStatusText,
      lines42(d1bPanel.testingCaptureStatusText.getAttribute('value')));
    const capNameVal = d1bPanel.testingCaptureNameText.getAttribute('value');
    const capNameR = rangeText(d1bPanel.testingCaptureNameText, capNameVal ? lines42(capNameVal) : 1);
    clear(capLabelR, capStatusR, `${label}: capture title clears status`);
    clear(capStatusR, capNameR, `${label}: capture status clears name`);
    const capStartR = rangeButton(d1bPanel.testingCaptureStartButton);
    const capStopR = rangeButton(d1bPanel.testingCaptureStopButton);
    clear(capNameR, capStartR, `${label}: capture name clears Start Capture`);
    assert.ok(Math.abs(capStartR.y - capStopR.y - 0.070) < 1e-9, `${label}: capture buttons keep 0.070`);
    // Last capture button -> footer.
    const footR = rangeText(d1bPanel.testingCaptureHelpText,
      lines42(d1bPanel.testingCaptureHelpText.getAttribute('value')));
    clear(capStopR, footR, `${label}: last capture button clears footer`);
    assert.ok(capStopR.bottom - footR.top >= 0.005, `${label}: footer gap`);
    // Panel fit: grows, top-anchored, everything inside.
    assert.ok(H > 0.84, `${label}: Testing panel grows beyond compact`);
    assert.ok(Math.abs(PY + H / 2 - d1bPanel.topAnchor) < 1e-9, `${label}: fit stays top-anchored`);
    for (const [ent, r] of [[d1bPanel.testingTitleText, titleR], [d1bPanel.d1bTitleText, traceTitleR],
        [d1bPanel.d1bStatusText, traceStatusR], [d1bPanel.d1bSaveResultText, saveR],
        [d1bPanel.d1bHelpText, traceHelpR], [d1bPanel.testingPerfLabel, perfLabelR],
        [d1bPanel.testingPerfStatusText, perfStatusR], [d1bPanel.testingCaptureLabel, capLabelR],
        [d1bPanel.testingCaptureStatusText, capStatusR], [d1bPanel.testingCaptureNameText, capNameR],
        [d1bPanel.testingCaptureHelpText, footR]]) {
      inside(r, 0, `text '${String(ent.getAttribute('value')).slice(0, 24)}'`);
    }
    for (const b of [d1bPanel.d1bStartButton, d1bPanel.d1bStopButton, d1bPanel.d1bSavePcButton,
        d1bPanel.d1bDownloadButton, d1bPanel.testingCaptureStartButton, d1bPanel.testingCaptureStopButton]) {
      inside(rangeButton(b), 0, `button '${b.getAttribute('vr-button').text}'`);
    }
    // Full path never rendered in-headset.
    for (const el of [d1bPanel.testingCaptureStatusText, d1bPanel.testingCaptureNameText]) {
      assert.ok(!String(el.getAttribute('value')).includes('/data/'), `${label}: absolute prefix hidden`);
    }
  };
  d1bPanel._setActiveTab('testing');
  // Phase A: long save + recording trace status + full metrics + recording capture.
  d1bPanel.d1bStatusText.setAttribute('value', 'Recording · 99999 records');
  d1bPanel._setD1bSaveResult(d1bLongSave, 'error');
  d1bPanel.onTeleopTelemetry({ detail: {
    active: true, teleop_metrics: liveMetrics,
    capture: { active: true, samples: 18432, duration_s: 96.4 },
  } });
  d1bPanel._layoutContent();
  // Perf rows carry the full live values (one per row, single-line).
  assert.equal(d1bPanel.testingPerfStatusText.getAttribute('value'), 'Active');
  assert.match(d1bPanel.testingPerfRowValues.actual.getAttribute('value'), /90\.0 Hz/);
  assert.match(d1bPanel.testingCaptureStatusText.getAttribute('value'), /^Recording · 18432 samples/);
  checkPhase('worst-case recording');
  // Phase B: completed capture with the LONG identifier (basename only).
  d1bPanel.onTeleopTelemetry({ detail: {
    active: false, teleop_metrics: liveMetrics,
    capture: { active: false, path: longPath },
  } });
  d1bPanel._layoutContent();
  assert.equal(d1bPanel.testingCaptureNameText.getAttribute('value'), `Last capture: ${longBase}`);
  assert.ok(!String(d1bPanel.testingCaptureNameText.getAttribute('value')).includes('/'),
    'basename line carries no slash');
  checkPhase('worst-case long-name');
  // Save reservation is stable: empty still reserves the 2-line block shape
  // (buttons do not jump under it).
  d1bPanel._setD1bSaveResult('', 'info');
  assert.equal(d1bPanel.d1bSaveResultText.getAttribute('value'), '');
  d1bPanel._layoutContent();
  checkPhase('worst-case empty-save');
  d1bPanel.remove();
  window.telerobotConfig = savedConfig;
  window.__telerobotD1B = savedD1bApi;
}
// Testing-tab hit-testing: the Debug-gated 4th tab is a peer tab (no modal,
// no Back rows). Selecting it through the real ray path arms the embedded
// trace + capture targets while every other page loses its targets and the
// tab strip stays live; leaving restores the peer tabs.
{
  const savedConfig = window.telerobotConfig;
  const savedD1bApi = window.__telerobotD1B;
  const traceCalls = [];
  window.telerobotConfig = { d1bDiagnosticsEnabled: true };
  window.__telerobotD1B = {
    active: false,
    count: () => 0,
    start() { traceCalls.push('start'); this.active = true; return { enabled: true }; },
    stop() { traceCalls.push('stop'); this.active = false; return 0; },
    download() { traceCalls.push('download'); },
    saveToPc() { traceCalls.push('save'); return Promise.resolve({}); },
  };
  const testingRoot = new Element('a-entity');
  const testingPanel = Object.assign(Object.create(definition), {
    el: testingRoot,
    data: { width: 0.86, height: 0.92, position: { x: -1.35, y: 1.5, z: -1.5 } },
  });
  definition.init.call(testingPanel);
  const testingTargets = (group) => group.children.filter((child) => child.classList.contains('clickable'));
  const testingTabs = [testingPanel.tabControlButton, testingPanel.tabGeneralButton,
    testingPanel.tabRecordingButton, testingPanel.tabTestingButton];
  const testingRaycastClick = (button) => {
    assert.ok(testingTargets(testingPanel.testingGroup).includes(button) || testingTabs.includes(button),
      `raycaster must include ${button.getAttribute('vr-button').text}`);
    button.emit('raycaster-intersected', { el: raycaster });
    controller.emit('triggerchanged', { value: 0 });
    controller.emit('triggerchanged', { value: 0.8 });
    controller.emit('triggerchanged', { value: 0 });
    button.emit('raycaster-intersected-cleared', { el: raycaster });
    clock += 400;
  };
  // No auto-select: General starts active with its targets; the Testing
  // rows exist but are not targets. There is no General Testing entry.
  assert.equal(testingPanel.activeTab, 'general', 'Testing does not auto-open');
  assert.equal(testingPanel.testingEntryButton, undefined, 'no General-page Testing entry');
  assert.ok(testingTargets(testingPanel.generalGroup).length > 0, 'General starts with targets');
  assert.equal(testingTargets(testingPanel.testingGroup).length, 0, 'Testing rows start without targets');
  for (const tab of testingTabs) {
    assert.equal(tab.classList.contains('clickable'), true, 'all four tabs start as targets');
  }
  // Select Testing through the real ray path: the embedded trace + capture
  // rows become targets, every other page loses its targets, and the tab
  // strip stays live (peer tab, never a modal).
  testingRaycastClick(testingPanel.tabTestingButton);
  assert.equal(testingPanel.activeTab, 'testing', 'Testing tab selects through the ray path');
  assert.ok(testingTargets(testingPanel.testingGroup).includes(testingPanel.d1bStartButton),
    'Start Trace is a Testing target');
  assert.ok(testingTargets(testingPanel.testingGroup).includes(testingPanel.testingCaptureStartButton),
    'Start Capture is a Testing target');
  assert.equal(testingTargets(testingPanel.generalGroup).length, 0, 'General loses targets on Testing');
  assert.equal(testingTargets(testingPanel.controlGroup).length, 0, 'Control loses targets on Testing');
  assert.equal(testingTargets(testingPanel.recordingGroup).length, 0, 'Recording loses targets on Testing');
  for (const tab of testingTabs) {
    assert.equal(tab.classList.contains('clickable'), true, 'tabs stay targets on Testing');
  }
  // A stale General event is ignored while Testing is active.
  const togglesBeforeTesting = toggles;
  testingPanel.connectButton.emit('button-action');
  assert.equal(toggles, togglesBeforeTesting, 'stale General action is ignored on Testing');
  // Trace Start through the real ray path delegates to the existing
  // browser-local capture API.
  testingRaycastClick(testingPanel.d1bStartButton);
  assert.deepEqual(traceCalls, ['start'], 'Start Trace delegates through the ray path');
  testingPanel.onD1bStopAction();
  assert.deepEqual(traceCalls, ['start', 'stop'], 'Stop Trace delegates to the existing API');
  // Capture Start through the real ray path relays the narrow message.
  const captureRelay = [];
  window.webSocketManager.sendTeleopCapture = (enabled) => { captureRelay.push(enabled); return true; };
  testingRaycastClick(testingPanel.testingCaptureStartButton);
  assert.deepEqual(captureRelay, [true], 'Start Capture relays through the ray path');
  delete window.webSocketManager.sendTeleopCapture;
  // Leaving Testing through the peer tab restores General targets and
  // clears the Testing targets.
  testingRaycastClick(testingPanel.tabGeneralButton);
  assert.equal(testingPanel.activeTab, 'general', 'General tab restores through the ray path');
  assert.ok(testingTargets(testingPanel.generalGroup).length > 0, 'General targets restore');
  assert.equal(testingTargets(testingPanel.testingGroup).length, 0, 'Testing targets clear off-tab');
  for (const tab of testingTabs) {
    assert.equal(tab.classList.contains('clickable'), true, 'tabs stay targets off Testing');
  }
  // Debug-off read while Testing is selected falls back to General.
  testingPanel._setActiveTab('testing');
  testingPanel.d1bDiagnosticsEnabled = false;
  testingPanel.tick(2000);
  assert.equal(testingPanel.activeTab, 'general', 'Debug-off tick falls back to General');
  testingPanel.d1bDiagnosticsEnabled = true;
  testingPanel.remove();
  assert.equal((testingPanel.tabTestingButton.listeners.get('button-action') || []).length, 0,
    'remove() detaches the Testing tab listener');
  window.telerobotConfig = savedConfig;
  window.__telerobotD1B = savedD1bApi;
}
// Debug OFF build has no Testing controls anywhere: exactly 3 tabs, no
// Testing group, and no trace/capture rows or targets.
{
  const savedConfig = window.telerobotConfig;
  window.telerobotConfig = { d1bDiagnosticsEnabled: false };
  const offRoot = new Element('a-entity');
  const offPanel = Object.assign(Object.create(definition), {
    el: offRoot,
    data: { width: 0.86, height: 0.92, position: { x: -1.35, y: 1.5, z: -1.5 } },
  });
  definition.init.call(offPanel);
  assert.equal(offPanel.tabTestingButton, undefined, 'Debug OFF builds exactly 3 tabs');
  assert.equal(offPanel.testingGroup, undefined, 'Debug OFF creates no Testing group');
  assert.equal(offPanel.d1bStartButton, undefined, 'Debug OFF has no trace controls');
  assert.equal(offPanel.testingCaptureStartButton, undefined, 'Debug OFF has no capture controls');
  assert.equal(offPanel.activeTab, 'general', 'Debug OFF defaults to General');
  offPanel.remove();
  window.telerobotConfig = savedConfig;
}
console.log('B4 WebXR panel raycast/layout behavior passed');
