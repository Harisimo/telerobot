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
    beginWristPivotCapture: () => true,
    cancelWristPivotCapture: () => true,
    saveWristPivotCalibration: (hand) => { window._savedCalibrationHand = hand; return true; },
    clearWristPivotCalibration: (hand) => { window._clearedCalibrationHand = hand; return true; },
    wristPivotCalibrations: { right: { sample_count: 7 } },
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
  // Pivot and Natural Arc are full-width Control rows in the control group,
  // so they are covered by the same interactive-target set as every row.
  assert.ok(interactiveTargets(panel.controlGroup).includes(button) ||
    interactiveTargets(panel.generalGroup).includes(button) ||
    interactiveTargets(panel.recordingGroup).includes(button) ||
    [panel.tabControlButton, panel.tabGeneralButton, panel.tabRecordingButton].includes(button),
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
assert.equal(interactiveTargets(panel.generalGroup).length, 6);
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
assert.ok(panel.controlRows.includes(panel.wristPivotCompensationButton));
assert.equal(panel.wristPivotCompensationButton.classList.contains('clickable'), true,
  'Wrist Pivot is clickable on the Control tab');
assert.ok(panel.controlRows.includes(panel.naturalWristArcButton));
assert.equal(panel.naturalWristArcButton.classList.contains('clickable'), true,
  'Natural Arc is clickable on the Control tab');

raycastClick(panel.tabGeneralButton);
assert.equal(panel.activeTab, 'general');
assert.equal(interactiveTargets(panel.controlGroup).length, 0);
assert.equal(interactiveTargets(panel.generalGroup).length, 6, 'disabled Reset is not a ray target');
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
assert.ok(Math.abs(compactControlHeight - 1.035) < 1e-9, 'Control uses its fitted compact height (0.955 + one mapping nav row)');
assertTopAnchored(compactControlHeight, 'Control compact');
// Pivot and Natural Arc each own a full-width row: x=0, full button width,
// consecutive slots at the compact control cadence.
for (const [button, slot] of [
  [panel.wristPivotCompensationButton, 4],
  [panel.naturalWristArcButton, 5],
]) {
  const buttonData = button.getAttribute('vr-button');
  assert.equal(xOf(button), 0, `${buttonData.text} owns a full-width row at x=0`);
  assert.ok(Math.abs(buttonData.width - 0.86 * 0.78) < 1e-9,
    `${buttonData.text} uses the full button width`);
  assert.ok(Math.abs(yOf(button) - (0.090 - slot * 0.070)) < 1e-9,
    `${buttonData.text} sits in consecutive slot ${slot}`);
  assertInsidePanel(button, 0.066 / 2, compactControlHeight, `${buttonData.text} row`);
}
assert.ok(Math.abs(yOf(panel.wristPivotCompensationButton) - yOf(panel.naturalWristArcButton) - 0.070) < 1e-9,
  'pivot/natural rows are consecutive');
// Pivot is a 2-state toggle Off <-> On through the raycast path,
// emitting exactly one settings update per step.
const pivotPostsBefore = settingsPosts;
raycastClick(panel.wristPivotCompensationButton);
assert.equal(panel.wristPivotCompensation, 'On', 'Wrist Pivot toggles to On through the raycast path');
assert.match(panel.wristPivotCompensationButton.getAttribute('vr-button').text, /^Wrist Pivot Compensation: On/);
assert.equal(settingsPosts, pivotPostsBefore + 1, 'On emits exactly one settings update');
raycastClick(panel.wristPivotCompensationButton);
assert.equal(panel.wristPivotCompensation, 'Off', 'Wrist Pivot cycles back to Off through the raycast path');
assert.match(panel.wristPivotCompensationButton.getAttribute('vr-button').text, /^Wrist Pivot Compensation: Off/);
assert.equal(settingsPosts, pivotPostsBefore + 2, 'Off emits exactly one settings update');
// The label states the EFFECTIVE behavior: this harness calibrations record
// ({right: {sample_count: 7}}) carries no valid offset_m for the selected
// hand, so an armed mode advertises the Off baseline it actually runs.
raycastClick(panel.wristPivotCompensationButton);
assert.equal(panel.wristPivotCompensationButton.getAttribute('vr-button').text,
  'Wrist Pivot Compensation: On (no calibration → Off)');
panel.calibrationState = { right: { offset_m: [0.04, 0.03, 0.05], sample_count: 7 } };
panel.updateControlControls();
assert.equal(panel.wristPivotCompensationButton.getAttribute('vr-button').text,
  'Wrist Pivot Compensation: On (Calibrated)');
panel.calibrationState = { right: { sample_count: 7 } };
panel.wristPivotCompensation = 'Off';
panel.updateControlControls();
// A mode toggle while disconnected is refused through the raycast path too:
// the displayed mode stays authoritative and nothing is sent.
{
  const postsBeforeDisconnect = settingsPosts;
  window.webSocketManager.isConnected = false;
  raycastClick(panel.wristPivotCompensationButton);
  assert.equal(panel.wristPivotCompensation, 'Off', 'disconnected raycast toggle keeps the authoritative mode');
  assert.equal(panel.wristPivotCompensationButton.getAttribute('vr-button').text, 'Wrist Pivot Compensation: Off');
  assert.equal(settingsPosts, postsBeforeDisconnect, 'disconnected raycast toggle sends nothing');
  // The Natural Arc toggle refuses while disconnected too: the mode stays
  // Off and nothing is sent (same guard shape as the pivot handler).
  raycastClick(panel.naturalWristArcButton);
  assert.equal(panel.naturalWristArc, 'Off', 'disconnected raycast arc toggle keeps the authoritative mode');
  assert.equal(panel.naturalWristArcButton.getAttribute('vr-button').text, 'Natural Arc: Off');
  assert.equal(settingsPosts, postsBeforeDisconnect, 'disconnected raycast arc toggle sends nothing');
  window.webSocketManager.isConnected = true;
  raycastClick(panel.wristPivotCompensationButton);
  assert.equal(panel.wristPivotCompensation, 'On', 'reconnected raycast toggle cycles again');
  assert.equal(settingsPosts, postsBeforeDisconnect + 1, 'reconnected raycast toggle sends exactly once');
  panel.wristPivotCompensation = 'Off';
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
// Mutual exclusion through the raycast path: enabling Arc forces a live
// pivot On back to Off; while Arc is On the pivot row is not a ray target
// (grey/disabled) and cannot fire; disabling Arc restores clickability but
// pivot stays Off (never auto-to-On).
raycastClick(panel.wristPivotCompensationButton);
assert.equal(panel.wristPivotCompensation, 'On', 'pivot arms through the raycast path before exclusion');
const exclusionPostsBefore = settingsPosts;
raycastClick(panel.naturalWristArcButton);
assert.equal(panel.naturalWristArc, 'On', 'Natural Arc toggles through the raycast path');
assert.equal(panel.wristPivotCompensation, 'Off', 'enabling Arc forces pivot Off');
assert.equal(panel.wristPivotCompensationButton.getAttribute('vr-button').text,
  'Wrist Pivot Compensation: Unavailable');
assert.equal(panel.wristPivotCompensationButton.classList.contains('clickable'), false,
  'excluded pivot is not a raycast target');
// The fake element collapses 3-arg material writes, so the grey paint itself
// is not readable back here: assert the disabled data bit that production
// vr-button renders as #888888 grey.
assert.equal(panel.wristPivotCompensationButton.getAttribute('vr-button').disabled, true,
  'excluded pivot is disabled (grey)');
assert.equal(settingsPosts, exclusionPostsBefore + 1, 'Arc enable emits exactly one settings update');
// A direct activation while excluded cannot fire: the panel action guard
// requires the clickable raycast bit, so the mode stays Off and nothing posts.
panel.wristPivotCompensationButton.emit('button-action');
assert.equal(panel.wristPivotCompensation, 'Off', 'excluded pivot cannot activate');
assert.equal(settingsPosts, exclusionPostsBefore + 1, 'excluded pivot sends nothing');
// A Control→General→Control tab round-trip while Arc is On must not re-arm
// the excluded pivot: every _syncInteractiveTargets() call keeps the
// disabled row non-clickable, so it still cannot fire.
raycastClick(panel.tabGeneralButton);
assert.equal(panel.activeTab, 'general');
raycastClick(panel.tabControlButton);
assert.equal(panel.activeTab, 'control');
assert.equal(panel.wristPivotCompensationButton.classList.contains('clickable'), false,
  'excluded pivot survives a tab round-trip without re-arming');
assert.equal(panel.wristPivotCompensationButton.getAttribute('vr-button').disabled, true,
  'excluded pivot stays disabled (grey) across a tab round-trip');
const roundTripPostsBefore = settingsPosts;
panel.wristPivotCompensationButton.emit('button-action');
assert.equal(panel.wristPivotCompensation, 'Off', 'round-tripped excluded pivot cannot activate');
assert.equal(settingsPosts, roundTripPostsBefore, 'round-tripped excluded pivot sends nothing');
raycastClick(panel.naturalWristArcButton);
assert.equal(panel.naturalWristArc, 'Off');
assert.equal(panel.wristPivotCompensation, 'Off', 'disabling Arc never auto-enables pivot');
assert.equal(panel.wristPivotCompensationButton.classList.contains('clickable'), true,
  'pivot is clickable again after Arc Off');
assert.equal(panel.wristPivotCompensationButton.getAttribute('vr-button').disabled, false,
  'pivot is re-enabled after Arc Off');
assert.equal(panel.wristPivotCompensationButton.getAttribute('vr-button').text, 'Wrist Pivot Compensation: Off');
raycastClick(panel.wristPivotCompensationButton);
assert.equal(panel.wristPivotCompensation, 'On', 'pivot toggles again after Arc Off');
panel.wristPivotCompensation = 'Off';
panel.updateControlControls();
panel.jointClampMode = 'Custom';
panel.endEffectorClampMode = 'Custom';
panel.updateControlControls();
assert.equal(panel.jointCustomButton.getAttribute('visible'), true);
assert.equal(panel.endEffectorCustomButton.getAttribute('visible'), true);
assert.equal(panel.jointCustomButton.classList.contains('clickable'), true);
assert.equal(panel.endEffectorCustomButton.classList.contains('clickable'), true);
assert.ok(Math.abs(yOf(panel.jointCustomButton) - (yOf(panel.endEffectorClampButton) - 0.080)) < 1e-9);
assert.ok(Math.abs(yOf(panel.endEffectorCustomButton) - (yOf(panel.jointCustomButton) - 0.080)) < 1e-9);
const bothCustomHeight = panelHeight();
assert.ok(bothCustomHeight > compactControlHeight);
assert.ok(Math.abs(bothCustomHeight - 1.275) < 1e-9,
  'both Custom rows plus the ONE shared three-line help block determine the fitted panel height (1.195 + one mapping nav row)');
assertTopAnchored(bothCustomHeight, 'both-Custom');
for (const row of panel.controlRows) {
  assertInsidePanel(row, 0.066 / 2, bothCustomHeight, 'both-Custom Control row');
}
// The shared Custom reference block uses the exact three-line contract
// strings, sits inside the fitted panel, and appears while ANY Custom row
// is visible. Each line fits its 0.7912 block on one line at wrap-count
// 38: the longest line ('Joints: deg/tick · EE: mm/tick', 30 chars) spans
// 30/38 * 0.7912 ~= 0.625 of the block.
assert.equal(panel.customHelpLine1.getAttribute('value'), 'Custom values @ 30 Hz');
assert.equal(panel.customHelpLine2.getAttribute('value'), 'Joints: deg/tick · EE: mm/tick');
assert.equal(panel.customHelpLine3.getAttribute('value'), 'Low 5 · Medium 10 · High 20');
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
  // (30 chars) spans 30*0.7912/38.5 = 0.6166 of its 0.7912 block.
  assertReadableText(help, 0.7912, 38, String(help.getAttribute('value')).length,
    `help '${help.getAttribute('value')}'`, 0.019);
}

// OR matrix: joint-only and EE-only show the same shared block at the same
// seat (no per-source stacking); neither Custom hides it completely.
for (const [joint, ee] of [['Custom', 'Off'], ['Off', 'Custom']]) {
  panel.jointClampMode = joint;
  panel.endEffectorClampMode = ee;
  panel.updateControlControls();
  for (const help of [panel.customHelpLine1, panel.customHelpLine2, panel.customHelpLine3]) {
    assert.equal(help.getAttribute('visible'), true);
  }
}
const jointOnlyHeight = panelHeight();
assert.ok(Math.abs(jointOnlyHeight - 1.195) < 1e-9,
  'single-Custom plus the shared block fits the measured single height (1.115 + one mapping nav row)');
panel.jointClampMode = 'Custom';
panel.endEffectorClampMode = 'Custom';
panel.updateControlControls();
assert.ok(Math.abs(panelHeight() - 1.275) < 1e-9,
  'both-Custom restores the measured both height');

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
assert.ok(Math.abs(panelHeight() - 1.195) < 1e-9,
  'single-Custom help layout restores the fitted panel height (1.115 + one mapping nav row)');
assertTopAnchored(panelHeight(), 'single-Custom');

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
// The control compact height is 1.035 (0.955 + one mapping nav row), so the moved top edge is 2.0175.
const movedTop = 1.5 + compactControlHeight / 2;
panel.panel.setAttribute('position', '-1 1.5 -1.2');
panel.panel.emit('grab-end');
panel.updateControlControls();
assert.ok(Math.abs(panel.topAnchor - movedTop) < 1e-9,
  'moved compact re-derives the top edge from the live position');
assert.equal(panel.panel.getAttribute('position'), '-1 1.5 -1.2',
  'compact fit preserves a user-moved panel pose');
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
assert.equal(panel.panel.getAttribute('position'), '-1 1.5 -1.2',
  'collapse returns to the moved compact pose');
panel.panel.setAttribute('position', '-1.35 1.5 -1.5');
panel.panel.emit('grab-end');
panel.updateControlControls();
assert.equal(panel.panel.getAttribute('position'), '-1.35 1.5 -1.5',
  'restoring the default pose re-anchors exactly');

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
  panel.tabRecordingButton, panel.recordButton, panel.discardButton, panel.finalizeButton,
  panel.wristPivotCompensationButton, panel.naturalWristArcButton,
  panel.keypadButtonByLabel['Apply'], panel.keypadButtonByLabel['1'], panel.keypadButtonByLabel['Cancel'],
];
panel.remove();
for (const button of actionButtons) {
  assert.equal((button.listeners.get('button-action') || []).length, 0,
    'remove() detaches every websocket-panel action listener');
}
assert.equal((windowListeners.get('telerobot-runtime-settings') || []).length, 0);
assert.equal((windowListeners.get('telerobot-runtime-settings-ack') || []).length, 0);
assert.equal((windowListeners.get('telerobot-wrist-pivot-home-readiness') || []).length, 0);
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
// The control compact height is 1.035 (pivot + natural rows + one B7 scheme
// row + one mapping nav row), so the collapsed pose keeps x/z exactly
// while y follows h/2 below the anchor.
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

// B6.1: the launcher is a real General row, included in layout and raycast
// targets, and the modal replaces the tab content without overlap.
panel.onConnectionChange('connected');
panel._setActiveTab('general');
assert.ok(panel.generalRows.includes(panel.wristPivotButton));
assert.ok(interactiveTargets(panel.generalGroup).includes(panel.wristPivotButton));
for (const row of panel.generalRows) assertInsidePanel(row, 0.066 / 2, panelHeight(), 'B6.1 General row');
panel.onWristPivotButtonAction();
assert.equal(panel.calibrationOpen, true);
assert.equal(panel.calibrationGroup.getAttribute('visible'), true);
assert.equal(panel.generalGroup.getAttribute('visible'), false);
for (const button of [panel.calibrationHandButton, panel.calibrationStartButton,
  panel.calibrationReadyButton, panel.calibrationSaveButton, panel.calibrationRetryButton,
  panel.calibrationClearButton, panel.calibrationCancelButton]) {
  assertInsidePanel(button, 0.066 / 2, panelHeight(), 'B6.1 modal button');
}
assert.equal(interactiveTargets(panel.calibrationGroup).length, 3,
  'only hand/start/cancel are active on the intro screen');
panel.onWristPivotCaptureStarted({ detail: { hand: 'right', phase: 0, totalPhases: 3, stage: 'set_home_wait', home: true } });
assert.match(panel.calibrationInstructionText.getAttribute('value'), /normal teleop position/);
panel.onWristPivotHomeCaptured({ detail: { hand: 'right', position: [1, 2, 3], rotation: [0, 0, 0, 1] } });
assert.equal(panel.calibrationHomeGuide.getAttribute('position'), '1 2 3');
const homeGuide = panel.calibrationHomeGuide;
panel.onWristPivotCapturePhase({ detail: { hand: 'right', phase: 1, totalPhases: 3, stage: 'instruction' } });
assert.match(panel.calibrationInstructionText.getAttribute('value'), /blue HOME box/);
assert.equal(homeGuide.getAttribute('position'), '1 2 3', 'HOME guide remains world locked');
assert.equal(homeGuide.parentNode !== null, true);
panel.onWristPivotCaptureProcessing();
panel.onWristPivotResult({ detail: {
  hand: 'right', valid: true, offset_m: [0.01, 0.02, 0.03], sample_count: 40,
  matrix_rank: 6, condition_indicator: 12.5, residual_rms_m: 0.001, residual_max_m: 0.002,
} });
assert.match(panel.calibrationTitleText.getAttribute('value'), /CALIBRATION COMPLETE/);
assert.match(panel.calibrationInstructionText.getAttribute('value'), /Offset/);
assert.match(panel.calibrationStatusText.getAttribute('value'), /RMS error/);
assert.match(panel.calibrationMetricText.getAttribute('value'), /Max error/);
assert.match(panel.calibrationDetailText.getAttribute('value'), /Samples/);
assert.ok(interactiveTargets(panel.calibrationGroup).includes(panel.calibrationSaveButton));
assert.ok(interactiveTargets(panel.calibrationGroup).includes(panel.calibrationRetryButton));
panel.onCalibrationSaveAction();
assert.equal(window._savedCalibrationHand, 'right');
panel.onCalibrationClearAction();
assert.equal(window._clearedCalibrationHand, 'right');
panel.onCalibrationCancelAction();
assert.equal(panel.calibrationOpen, false);
assert.equal(panel.generalGroup.getAttribute('visible'), true);
assert.equal(interactiveTargets(panel.calibrationGroup).length, 0,
  'wizard buttons are not stale raycast targets after Cancel');
panel.onWristPivotButtonAction();
panel.calibrationPhase = 'result';
panel.calibrationResult = { valid: true };
panel.onCalibrationSaveAction();
panel.onCalibrationCancelAction();
panel.onWristPivotButtonAction();
panel.onWristPivotSaved({ detail: { hand: 'right', valid: true, calibration: { offset_m: [9, 9, 9] } } });
assert.equal(panel.calibrationPhase, 'intro', 'late Save response cannot close or overwrite a reopened wizard');
panel.onWristPivotResult({ detail: {
  hand: 'right', valid: true, offset_m: [0.9, 0.9, 0.9], sample_count: 99,
} });
assert.equal(panel.calibrationPhase, 'intro', 'delayed result cannot replace a reopened intro');
panel.onWristPivotHomeCaptured({ detail: { hand: 'right', position: [4, 5, 6], rotation: [0, 0, 0, 1] } });
assert.ok(panel.calibrationHomeGuide, 'HOME guide exists before disconnect');
panel.calibrationHomeCaptured = true;
panel.onConnectionChange('disconnected');
assert.equal(panel.calibrationPhase, 'error');
assert.match(panel.calibrationInstructionText.getAttribute('value'), /WebSocket disconnected/);
assert.equal(panel.calibrationHomeGuide, null, 'disconnect removes scene-root HOME guide');
assert.equal(panel.calibrationHomeCaptured, false, 'disconnect resets HOME guide state');
panel.onCalibrationCancelAction();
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
console.log('B4 WebXR panel raycast/layout behavior passed');
