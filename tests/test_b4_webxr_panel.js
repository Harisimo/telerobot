/* Focused no-browser wiring test for the unified WebXR settings panel. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

class Element {
  constructor(tag) {
    this.tagName = tag;
    this.children = [];
    this.parentNode = null;
    this.attributes = {};
    this.components = {};
    this.listeners = new Map();
  }
  setAttribute(name, value, maybeValue) {
    if (arguments.length === 3) value = maybeValue;
    this.attributes[name] = value;
    if (name === 'vr-button') {
      this.components['vr-button'] = {
        setText: (text) => { this.attributes['buttonText'] = text; },
        setColor: (color) => { this.attributes['buttonColor'] = color; },
        setDisabled: (disabled) => { this.attributes['buttonDisabled'] = disabled; },
      };
    }
  }
  getAttribute(name) { return this.attributes[name]; }
  appendChild(child) { child.parentNode = this; this.children.push(child); return child; }
  removeChild(child) { this.children = this.children.filter((item) => item !== child); child.parentNode = null; }
  addEventListener(name, callback) {
    const callbacks = this.listeners.get(name) || [];
    callbacks.push(callback); this.listeners.set(name, callbacks);
  }
  removeEventListener(name, callback) {
    const callbacks = this.listeners.get(name) || [];
    this.listeners.set(name, callbacks.filter((item) => item !== callback));
  }
  emit(name, detail = {}) {
    for (const callback of this.listeners.get(name) || []) callback.call(this, { type: name, detail });
  }
}

const componentDefinitions = {};
const windowListeners = new Map();
const sent = [];
const window = {
  panelsLocked: true,
  _panelElements: [],
  addEventListener: (name, callback) => {
    const callbacks = windowListeners.get(name) || [];
    callbacks.push(callback); windowListeners.set(name, callbacks);
  },
  removeEventListener: () => {},
  localStorage: { getItem: () => null, setItem: () => {} },
  webSocketManager: {
    isConnected: true,
    addConnectionChangeListener: () => {},
    removeConnectionChangeListener: () => {},
    sendRuntimeSettings: (...args) => { sent.push(args); },
  },
};
const document = {
  createElement: (tag) => new Element(tag),
  querySelector: (selector) => {
    if (selector === '#panel-container' || selector === '#terminal-panel') return new Element('a-entity');
    return new Element('a-entity');
  },
};
const context = vm.createContext({
  AFRAME: { registerComponent: (name, definition) => { componentDefinitions[name] = definition; } },
  window, document, console, setTimeout: (fn) => fn(), clearTimeout,
});
vm.runInContext(fs.readFileSync('src/telerobot/web_ui/js/components/websocket-panel.js', 'utf8'), context);

const definition = componentDefinitions['websocket-panel'];
assert.ok(definition);
const root = new Element('a-entity');
const panel = Object.assign(Object.create(definition), {
  el: root,
  data: { width: 0.86, height: 0.92, position: { x: -1.35, y: 1.5, z: -1.5 } },
});
definition.init.call(panel);

assert.equal(root.children.length, 1, 'settings component creates one panel surface');
// Root IS the meshed a-box grab/drag target: geometry + interaction traits
// live on the root and there is NO background child.
assert.equal(panel.panel.tagName, 'a-box', 'root is the meshed panel box');
assert.equal(panel.panel.getAttribute('width'), 0.86);
assert.equal(Number(panel.panel.getAttribute('height')), 0.84);
assert.equal(panel.panel.getAttribute('depth'), '0.02');
assert.equal(panel.panel.getAttribute('color'), '#1a1a2e');
assert.equal(panel.panel.getAttribute('opacity'), '0.94');
assert.equal(panel.panel.getAttribute('class'), 'draggable');
assert.ok(panel.panel.getAttribute('grabbable') !== undefined, 'root keeps grabbable');
assert.ok(panel.panel.getAttribute('draggable') !== undefined, 'root keeps draggable');
assert.ok(panel.panel.getAttribute('look-at-headset') !== undefined, 'root keeps look-at-headset');
assert.equal(panel.panelBackground, undefined, 'no background child');
assert.equal(panel.panel.children.filter((child) => child.tagName === 'a-box').length, 0,
  'no nested background box');
assert.equal(panel.panel.getAttribute('position'), '-1.35 1.5 -1.5',
  'compact state lands exactly on the accepted position');
assert.ok(Math.abs(panel.topAnchor - 1.92) < 1e-9, 'topAnchor = 1.5 + 0.42');
assert.ok(Math.abs(Number(panel.panel.getAttribute('position').split(' ')[1])
  + Number(panel.panel.getAttribute('height')) / 2 - panel.topAnchor) < 1e-9,
  'position.y + h/2 === topAnchor');
assert.equal(panel.contentWrapper.parentNode, panel.panel, 'content wrapper is appended to the panel');
assert.equal(panel.contentWrapper.getAttribute('position'), '0 0 0',
  'wrapper y = h/2 - 0.42 is 0 at compact 0.84');
assert.equal(panel.activeTab, 'general');
assert.equal(panel.controlGroup.getAttribute('visible'), false);
assert.equal(panel.generalGroup.getAttribute('visible'), true);
assert.equal(panel.jointClampMode, 'High', 'joint clamp defaults to High');
assert.equal(panel.endEffectorClampMode, 'High', 'EE clamp defaults to High');
assert.equal(panel.jointClampButton.getAttribute('vr-button').text, 'Joint: High',
  'joint button label shows the High default');
assert.equal(panel.controlGroup.children.length, 11, 'six settings plus two conditional custom controls plus three shared custom help lines');
assert.equal(panel.generalGroup.children.length, 6, 'connection, display, refresh, lock and reset controls');
assert.equal(panel.recordingGroup.children.length, 5, 'recording status, auto-return, and three dataset actions');
assert.equal(panel.tabRecordingButton.getAttribute('vr-button').text, 'Recording');

panel.tabControlButton.emit('button-action');
assert.equal(panel.activeTab, 'control');
assert.equal(panel.controlGroup.getAttribute('visible'), true);
assert.equal(panel.generalGroup.getAttribute('visible'), false);
panel.tabGeneralButton.emit('button-action');
assert.equal(panel.activeTab, 'general');
panel.tabRecordingButton.emit('button-action');
assert.equal(panel.activeTab, 'recording');
assert.equal(panel.controlGroup.getAttribute('visible'), false);
assert.equal(panel.generalGroup.getAttribute('visible'), false);
assert.equal(panel.recordingGroup.getAttribute('visible'), true);
panel.tabControlButton.emit('button-action');

panel.jointClampMode = 'Off';
panel.updateControlControls();
panel.onJointClampButtonAction();
assert.equal(panel.jointClampMode, 'Low');
panel.jointClampMode = 'Custom';
panel.updateControlControls();
assert.equal(panel.jointCustomButton.getAttribute('visible'), true);
panel.jointCustomDeg = 42;
panel.jointClampMode = 'Off';
panel.updateControlControls();
assert.equal(panel.jointCustomButton.getAttribute('visible'), false);
assert.equal(panel.jointCustomDeg, 42, 'hidden custom value is retained');

// Joint Custom button label is Quest-safe words (no degree glyph):
// singular only for exactly 1, EE label keeps 'mm'.
assert.equal(panel.jointCustomButton.getAttribute('vr-button').text, 'Joint Custom: 10 degrees',
  'creation label matches the initial jointCustomDeg with degrees');
for (const [value, expected] of [
  [10, 'Joint Custom: 10 degrees'],
  [1, 'Joint Custom: 1 degree'],
  [0.5, 'Joint Custom: 0.5 degrees'],
  [1.5, 'Joint Custom: 1.5 degrees'],
]) {
  panel.jointCustomDeg = value;
  panel.updateControlControls();
  assert.equal(panel.jointCustomButton.getAttribute('buttonText'), expected, `joint custom label for ${value}`);
}
panel.endEffectorCustomMm = 100;
panel.updateControlControls();
assert.equal(panel.endEffectorCustomButton.getAttribute('buttonText'), 'EE Custom: 100 mm',
  'EE custom label keeps mm');
panel.jointCustomDeg = 42;
panel.updateControlControls();

panel.onScaleButtonAction();
assert.equal(sent.at(-1)[4].joint_movement_clamp, 'Off');
assert.equal(sent.at(-1)[4].end_effector_movement_clamp, 'High');
windowListeners.get('telerobot-runtime-settings')[0]({ detail: {
  revision: 8,
  workspace_scale: '2:1 (Delicate)',
  gripper_trigger_mode: 'Press Trigger to Close',
  motion_smoothing: 'Smooth',
  gripper_speed_mode: 'Slow',
  joint_movement_clamp: 'Custom',
  joint_movement_clamp_custom_deg: 7.5,
  end_effector_movement_clamp: 'Low',
  end_effector_movement_clamp_custom_cm: 2.5,
} });
assert.equal(panel.jointCustomDeg, 7.5);
assert.equal(panel.endEffectorCustomMm, 25);
assert.equal(panel.scaleButton.getAttribute('buttonText'), 'Workspace Scale: 2:1');
assert.equal(panel.endEffectorCustomButton.getAttribute('visible'), false,
  'custom fields are independently controlled by their selected mode');

// Custom entry now opens the in-scene numeric keypad modal instead of
// incrementing. Opening sends nothing and pre-fills the current value.
const tabBeforeKeypad = panel.activeTab;
const sendsBeforeKeypad = sent.length;
panel.onJointCustomButtonAction();
assert.equal(panel.keypadOpen, true);
assert.equal(panel.keypadField, 'joint');
assert.equal(panel.keypadDisplayText.getAttribute('value'), '7.5');
assert.equal(panel.activeTab, tabBeforeKeypad, 'keypad open keeps the active tab');
assert.equal(sent.length, sendsBeforeKeypad, 'opening the keypad sends nothing');

// Digits/dot/Backspace/Clear mutate only the display string: no send and no
// stored-value change while typing.
panel.keypadButtonByLabel['Clear'].emit('button-action');
assert.equal(panel.keypadDisplayText.getAttribute('value'), '');
panel.keypadButtonByLabel['2'].emit('button-action');
panel.keypadButtonByLabel['5'].emit('button-action');
assert.equal(panel.keypadDisplayText.getAttribute('value'), '25');
assert.equal(panel.jointCustomDeg, 7.5, 'typing does not touch the stored value');
assert.equal(sent.length, sendsBeforeKeypad, 'typing sends nothing');

// The display is guarded so the typed value fits the panel width.
panel.keypadButtonByLabel['Clear'].emit('button-action');
for (const digit of ['1', '2', '3', '4', '5', '6', '7', '8']) {
  panel.keypadButtonByLabel[digit].emit('button-action');
}
assert.equal(panel.keypadDisplayText.getAttribute('value'), '1234567');

// Valid Apply stores the value and emits exactly one authoritative update.
panel.keypadButtonByLabel['Clear'].emit('button-action');
panel.keypadButtonByLabel['2'].emit('button-action');
panel.keypadButtonByLabel['5'].emit('button-action');
panel.keypadButtonByLabel['Apply'].emit('button-action');
assert.equal(panel.jointCustomDeg, 25);
assert.equal(panel.clampSettingsDirty, true);
assert.equal(panel.keypadOpen, false, 'valid Apply closes the modal');
assert.equal(sent.length, sendsBeforeKeypad + 1, 'valid Apply sends exactly once');
assert.equal(sent.at(-1)[4].joint_movement_clamp_custom_deg, 25);
assert.equal(panel.activeTab, tabBeforeKeypad, 'Apply keeps the active tab');

// Out-of-range joint input is rejected: the modal stays open and editable,
// and nothing is sent on the failed Apply.
panel.onJointCustomButtonAction();
panel.keypadButtonByLabel['Clear'].emit('button-action');
for (const digit of ['1', '5', '0']) panel.keypadButtonByLabel[digit].emit('button-action');
const sendsBeforeInvalid = sent.length;
panel.keypadButtonByLabel['Apply'].emit('button-action');
assert.equal(panel.keypadOpen, true, 'invalid Apply keeps the modal open');
assert.ok(String(panel.keypadErrorText.getAttribute('value')).length > 0, 'invalid Apply shows an error');
assert.equal(panel.jointCustomDeg, 25, 'failed Apply keeps the stored value');
assert.equal(sent.length, sendsBeforeInvalid, 'failed Apply sends nothing');
// The rejected input stays editable: Backspace then re-Apply succeeds once.
panel.keypadButtonByLabel['Back'].emit('button-action');
assert.equal(panel.keypadDisplayText.getAttribute('value'), '15');
panel.keypadButtonByLabel['Apply'].emit('button-action');
assert.equal(panel.jointCustomDeg, 15);
assert.equal(sent.length, sendsBeforeInvalid + 1);

// Malformed joint input (double dot, trailing dot, empty) is rejected the
// same way, and Cancel discards without sending.
for (const typing of [['5', '.', '.', '3'], ['5', '.'], []]) {
  panel.onJointCustomButtonAction();
  panel.keypadButtonByLabel['Clear'].emit('button-action');
  for (const key of typing) panel.keypadButtonByLabel[key].emit('button-action');
  const sendsBeforeMalformed = sent.length;
  panel.keypadButtonByLabel['Apply'].emit('button-action');
  assert.equal(panel.keypadOpen, true);
  assert.ok(String(panel.keypadErrorText.getAttribute('value')).length > 0);
  assert.equal(sent.length, sendsBeforeMalformed);
  const sendsBeforeCancel = sent.length;
  panel.keypadButtonByLabel['Cancel'].emit('button-action');
  assert.equal(panel.keypadOpen, false);
  assert.equal(sent.length, sendsBeforeCancel, 'Cancel sends nothing');
}
assert.equal(panel.jointCustomDeg, 15, 'cancelled typing leaves the stored value intact');

// EE Custom flows through the same modal; the panel still sends custom_mm
// (the manager converts mm to the shared cm contract).
panel.endEffectorClampMode = 'Custom';
panel.updateControlControls();
panel.onEndEffectorCustomButtonAction();
assert.equal(panel.keypadDisplayText.getAttribute('value'), '25');
panel.keypadButtonByLabel['Clear'].emit('button-action');
for (const digit of ['2', '5', '0']) panel.keypadButtonByLabel[digit].emit('button-action');
const sendsBeforeEe = sent.length;
panel.keypadButtonByLabel['Apply'].emit('button-action');
assert.equal(panel.endEffectorCustomMm, 250);
assert.equal(sent.length, sendsBeforeEe + 1);
assert.equal(sent.at(-1)[4].end_effector_movement_clamp_custom_mm, 250);
// Out-of-range EE input (1500 mm) is rejected without sending.
panel.onEndEffectorCustomButtonAction();
panel.keypadButtonByLabel['Clear'].emit('button-action');
for (const digit of ['1', '5', '0', '0']) panel.keypadButtonByLabel[digit].emit('button-action');
const sendsBeforeEeInvalid = sent.length;
panel.keypadButtonByLabel['Apply'].emit('button-action');
assert.equal(panel.keypadOpen, true);
assert.equal(sent.length, sendsBeforeEeInvalid);
panel.keypadButtonByLabel['Cancel'].emit('button-action');
assert.equal(panel.endEffectorCustomMm, 250);

// Open/close cycles attach no new listeners.
const listenerSnapshot = [
  panel.jointCustomButton, panel.keypadButtonByLabel['Apply'], panel.keypadButtonByLabel['1'],
].map((button) => (button.listeners.get('button-action') || []).length);
for (let i = 0; i < 3; i++) {
  panel.onJointCustomButtonAction();
  panel.keypadButtonByLabel['Cancel'].emit('button-action');
}
assert.deepEqual([
  panel.jointCustomButton, panel.keypadButtonByLabel['Apply'], panel.keypadButtonByLabel['1'],
].map((button) => (button.listeners.get('button-action') || []).length), listenerSnapshot);

// Shared Custom reference block: the exact three-line contract strings,
// visible while ANY Custom row shows on the Control tab, hidden otherwise.
const helpLines = () => [panel.customHelpLine1, panel.customHelpLine2, panel.customHelpLine3];
panel.tabControlButton.emit('button-action');
panel.jointClampMode = 'Custom';
panel.endEffectorClampMode = 'Custom';
panel.updateControlControls();
assert.equal(panel.customHelpLine1.getAttribute('value'), 'Custom values @ 30 Hz');
assert.equal(panel.customHelpLine2.getAttribute('value'), 'Joints: deg/tick · EE: mm/tick');
assert.equal(panel.customHelpLine3.getAttribute('value'), 'Low 5 · Medium 10 · High 20');
for (const line of helpLines()) {
  assert.equal(line.getAttribute('visible'), true);
  assert.equal(line.getAttribute('wrap-count'), '38', 'shared help keeps the pinned wrap-count');
  assert.ok(String(line.getAttribute('value')).length <= 38, 'help line fits on one line');
  assert.ok(line.getAttribute('width') <= 0.86 + 1e-9, 'help stays inside the panel width');
  assert.ok(!String(line.getAttribute('value')).includes('°'), 'Custom help has no degree-symbol dependency');
}
// OR matrix: joint-only and EE-only show the same shared block.
for (const [joint, ee] of [['Custom', 'High'], ['High', 'Custom']]) {
  panel.jointClampMode = joint;
  panel.endEffectorClampMode = ee;
  panel.updateControlControls();
  for (const line of helpLines()) assert.equal(line.getAttribute('visible'), true);
}
// Neither Custom: the block hides completely and reserves no space.
panel.jointClampMode = 'High';
panel.endEffectorClampMode = 'High';
panel.updateControlControls();
for (const line of helpLines()) assert.equal(line.getAttribute('visible'), false);
assert.equal(Number(panel.panel.getAttribute('height')), 0.84, 'no-Custom restores compact');
panel.jointClampMode = 'Custom';
panel.endEffectorClampMode = 'High';
panel.updateControlControls();
panel.tabGeneralButton.emit('button-action');
for (const line of helpLines()) assert.equal(line.getAttribute('visible'), false,
  'help is hidden while the Control tab is not active');
// Top-edge anchor: expand then collapse returns exactly to the compact pose.
panel.tabControlButton.emit('button-action');
panel.jointClampMode = 'Custom';
panel.endEffectorClampMode = 'Custom';
panel.updateControlControls();
const expandedH = Number(panel.panel.getAttribute('height'));
assert.ok(expandedH > 0.84, 'custom expand grows the fitted height');
panel.jointClampMode = 'Off';
panel.endEffectorClampMode = 'Off';
panel.updateControlControls();
assert.equal(Number(panel.panel.getAttribute('height')), 0.84, 'collapse restores the 0.84 height');
assert.equal(panel.panel.getAttribute('position'), '-1.35 1.5 -1.5',
  'after expand -> collapse the position returns exactly');
console.log('B4 unified WebXR panel wiring check passed');
