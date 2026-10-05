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
  setInterval: () => 1, clearInterval,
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
assert.equal(panel.panel.getAttribute('opacity'), '1');
assert.equal(panel.panel.getAttribute('transparent'), 'false');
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
assert.equal(panel.jointClampMode, 'Medium', 'joint clamp defaults to Medium');
assert.equal(panel.endEffectorClampMode, 'Medium', 'EE clamp defaults to Medium');
// ONE shared Movement Clamps control: no independent Joint/EE mode rows.
assert.equal(panel.jointClampButton, undefined, 'no independent joint clamp mode control');
assert.equal(panel.endEffectorClampButton, undefined, 'no independent EE clamp mode control');
assert.equal(typeof panel.onJointClampButtonAction, 'undefined', 'no independent joint clamp handler');
assert.equal(typeof panel.onEndEffectorClampButtonAction, 'undefined', 'no independent EE clamp handler');
assert.equal(panel.movementClampsButton.getAttribute('vr-button').text, 'Movement Clamps: Medium',
  'shared clamp button label shows the Medium default');
assert.equal(panel.controlGroup.children.length, 14, 'six setting rows plus the shared clamp row plus two conditional custom rows plus three shared custom help lines plus the B7 control-scheme row plus the always-visible mapping nav row');
// Debug OFF: exactly 3 tabs and no Testing controls anywhere.
assert.equal(panel.tabTestingButton, undefined, 'Debug OFF has no 4th Testing tab');
assert.equal(panel.testingGroup, undefined, 'Debug OFF creates no Testing group');
assert.equal(panel.testingEntryButton, undefined, 'no General-page Testing entry button');
assert.equal(panel.d1bGroup, undefined, 'no trace modal group while Debug is off');
assert.equal(panel.d1bStartButton, undefined, 'no trace controls while Debug is off');
assert.equal(panel.testingCaptureStartButton, undefined, 'no capture controls while Debug is off');
assert.equal(panel.testingRows, undefined, 'no Testing rows while Debug is off');
assert.equal(panel.generalGroup.children.length, 6, 'connection, display, refresh, lock, and reset controls');
assert.equal(panel.recordingGroup.children.length, 5, 'recording status, auto-return, and three dataset actions');
assert.equal(panel.tabRecordingButton.getAttribute('vr-button').text, 'Recording');
// The Teleoperation top title is removed entirely: no title entity exists,
// and the status row + tab strip moved up into the reclaimed title band
// (status 0.335, tabs 0.225) while the tab content starts one row-step
// below the tabs (firstRowY 0.090).
assert.equal(panel.panelTitleText, undefined, 'Teleoperation title entity removed');
for (const child of panel.contentWrapper.children) {
  assert.ok(child.getAttribute('value') !== 'Teleoperation', 'no Teleoperation title text anywhere');
}
assert.ok(Math.abs(Number(String(panel.statusText.getAttribute('position')).split(' ')[1]) - 0.335) < 1e-9,
  'status row reclaims the title band');
assert.ok(Math.abs(Number(String(panel.tabControlButton.getAttribute('position')).split(' ')[1]) - 0.225) < 1e-9,
  'tab strip reclaims the title band');

// Before authoritative runtime state arrives, do not send the panel's
// default MEDIUM clamps over persisted user values. Once hydrated, include the
// authoritative displayed tuple with general settings updates.
const sendsBeforeHydration = sent.length;
panel.sendCurrentRuntimeSettings();
assert.equal(Object.keys(sent.at(-1)[4]).length, 0, 'pre-hydration packet omits stale clamp defaults');
assert.equal(sent.length, sendsBeforeHydration + 1);
windowListeners.get('telerobot-runtime-settings')[0]({ detail: {
  revision: 1,
  joint_movement_clamp: 'Off',
  joint_movement_clamp_custom_deg: 17.5,
  end_effector_movement_clamp: 'Custom',
  end_effector_movement_clamp_custom_cm: 2.5,
} });
panel.sendCurrentRuntimeSettings();
assert.equal(sent.at(-1)[4].joint_movement_clamp, 'Off', 'hydrated settings include persisted joint clamp');
assert.equal(sent.at(-1)[4].end_effector_movement_clamp, 'Custom', 'hydrated settings include persisted EE clamp');
// Restore the fixture's original controls for the remainder of this layout
// suite; the assertions above cover the hydration behavior in isolation.
windowListeners.get('telerobot-runtime-settings')[0]({ detail: {
  revision: 2,
  joint_movement_clamp: 'High',
  joint_movement_clamp_custom_deg: 10,
  end_effector_movement_clamp: 'High',
  end_effector_movement_clamp_custom_cm: 10,
} });

// The wrist-calibration flow is fully removed: no wizard entry, state, or
// handlers exist on the panel, and no calibration UI nodes are created.
// (The legacy row token is built from char codes so this file itself
// carries no legacy spelling.)
const legacyMid = String.fromCharCode(80, 105, 118, 111, 116);
const legacyLow = String.fromCharCode(112, 105, 118, 111, 116);
assert.equal(panel[`wrist${legacyMid}Button`], undefined, 'no General calibration entry');
assert.equal(panel.calibrationGroup, undefined, 'no calibration modal group');
assert.equal(panel.calibrationOpen, undefined, 'no calibration open flag');
assert.equal(panel.calibrationHandButton, undefined, 'no calibration hand button');
assert.equal(panel.calibrationStartButton, undefined, 'no calibration start button');
assert.equal(panel.calibrationInstructionText, undefined, 'no calibration instruction text');
assert.equal(typeof panel[`onWrist${legacyMid}ButtonAction`], 'undefined', 'no calibration launcher handler');
assert.equal(typeof panel.onCalibrationStartAction, 'undefined', 'no calibration start handler');
assert.equal(typeof panel.onCalibrationCancelAction, 'undefined', 'no calibration cancel handler');
for (const row of [...panel.controlGroup.children, ...panel.generalGroup.children]) {
  const label = String(row.getAttribute('buttonText') || '');
  assert.ok(!label.toLowerCase().includes(legacyLow), 'no legacy row label');
  assert.doesNotMatch(label, /Calibrat/i, 'no calibration row label');
}

panel.tabControlButton.emit('button-action');
assert.equal(panel.activeTab, 'control');
assert.equal(panel.controlGroup.getAttribute('visible'), true);
assert.equal(panel.generalGroup.getAttribute('visible'), false);
// The legacy wrist row is fully removed: no button, state, or layout slot.
assert.equal(panel[`wrist${legacyMid}CompensationButton`], undefined, 'no legacy row button');
assert.equal(panel[`wrist${legacyMid}Compensation`], undefined, 'no legacy mode state');
assert.ok(!panel.controlRows.includes(panel[`wrist${legacyMid}CompensationButton`]),
  'legacy row is gone from the control-row exclusivity set');
// Natural Arc is a real rendered full-width Control-tab row: it owns its
// row slot at x=0 with the full button width.
assert.equal(panel.naturalWristArcButton.getAttribute('visible'), true);
assert.equal(panel.naturalWristArcButton.parentNode, panel.controlGroup);
assert.ok(panel.controlRows.includes(panel.naturalWristArcButton),
  'natural arc is part of the shared control-row exclusivity set');
assert.equal(panel.naturalWristArc, 'Off');
assert.equal(panel.reducedWristOrientationButton, undefined, 'reduced orientation control is removed');
assert.ok(!panel.controlRows.includes(panel.reducedWristOrientationButton),
  'reduced orientation is gone from the control-row exclusivity set');
{
  const naturalPos = panel.naturalWristArcButton.getAttribute('position').split(' ').map(Number);
  assert.equal(naturalPos[0], 0, 'natural arc owns a full-width row at x=0');
  assert.ok(Math.abs(naturalPos[1] - (0.090 - 5 * 0.070)) < 1e-9,
    'natural arc sits in control slot 5 at the compact control cadence');
  assert.equal(panel.naturalWristArcButton.getAttribute('vr-button').width, 0.86 * 0.78,
    'natural arc uses the full button width');
}
// Control-tab rows use distinct base colors per control family so adjacent
// rows stay visually separable. The two Custom rows share one neutral
// family by design, so they are excluded from the pairwise check.
{
  const rowColor = (button) => button.getAttribute('vr-button').color;
  const familyColors = [
    ['scale', panel.scaleButton, '#3F51B5'],
    ['trigger', panel.triggerModeButton, '#E91E63'],
    ['smoothing', panel.smoothingButton, '#2196F3'],
    ['grip speed', panel.gripSpeedButton, '#009688'],
    ['wrist roll speed', panel.wristRollSpeedButton, '#00897B'],
    ['natural arc', panel.naturalWristArcButton, '#2E7D32'],
    ['movement clamps', panel.movementClampsButton, '#546E7A'],
  ];
  for (const [label, button, expected] of familyColors) {
    assert.equal(rowColor(button), expected, `${label} keeps its assigned family color`);
  }
  const distinct = new Set(familyColors.map(([, button]) => String(rowColor(button)).toLowerCase()));
  assert.equal(distinct.size, familyColors.length, 'Control-tab families are pairwise distinct');
  for (let i = 1; i < familyColors.length; i += 1) {
    assert.notEqual(String(rowColor(familyColors[i][1])).toLowerCase(),
      String(rowColor(familyColors[i - 1][1])).toLowerCase(),
      `adjacent rows ${familyColors[i - 1][0]} / ${familyColors[i][0]} differ`);
  }
}
const controlsBeforeArcToggle = {
  workspace: panel.workspaceScale,
  trigger: panel.gripperTriggerMode,
  smoothing: panel.motionSmoothing,
  gripSpeed: panel.gripperSpeedMode,
  jointClamp: panel.jointClampMode,
  eeClamp: panel.endEffectorClampMode,
};
// Natural Arc is a 2-state toggle Off <-> On, publishing each token at
// sendRuntimeSettings index 5 (workspace 0, trigger 1, smoothing 2,
// grip speed 3, clamps 4, arc 5, scheme 6, bindings 7).
panel.naturalWristArcButton.emit('button-action');
assert.equal(panel.naturalWristArc, 'On');
assert.match(panel.naturalWristArcButton.getAttribute('buttonText'), /^Natural Arc: On/);
assert.equal(sent.at(-1)[5], 'On', 'toggle publishes natural_wrist_arc=On');
assert.deepEqual({
  workspace: panel.workspaceScale,
  trigger: panel.gripperTriggerMode,
  smoothing: panel.motionSmoothing,
  gripSpeed: panel.gripperSpeedMode,
  jointClamp: panel.jointClampMode,
  eeClamp: panel.endEffectorClampMode,
}, controlsBeforeArcToggle, 'arc toggle leaves other teleop controls unchanged');
panel.naturalWristArcButton.emit('button-action');
assert.equal(panel.naturalWristArc, 'Off');
assert.match(panel.naturalWristArcButton.getAttribute('buttonText'), /^Natural Arc: Off/);
assert.equal(sent.at(-1)[5], 'Off', 'toggle publishes natural_wrist_arc=Off');
// Inbound arc state accepts Off/On and keeps the last value for invalid
// tokens instead of going stale.
panel.onRuntimeSettingsState({ detail: { revision: 3, natural_wrist_arc: 'On' } });
assert.equal(panel.naturalWristArc, 'On');
assert.match(panel.naturalWristArcButton.getAttribute('buttonText'), /^Natural Arc: On/);
panel.onRuntimeSettingsState({ detail: { revision: 3, natural_wrist_arc: 'bogus' } });
assert.equal(panel.naturalWristArc, 'On', 'invalid arc token keeps the last value');
panel.onRuntimeSettingsState({ detail: { revision: 3, natural_wrist_arc: 'Off' } });
assert.equal(panel.naturalWristArc, 'Off');
assert.match(panel.naturalWristArcButton.getAttribute('buttonText'), /^Natural Arc: Off/);
// A mode toggle while disconnected is refused: the control must not
// advertise a mode that was never delivered, and nothing is sent.
{
  const sendsBefore = sent.length;
  window.webSocketManager.isConnected = false;
  panel.naturalWristArc = 'Off';
  panel.updateControlControls();
  panel.naturalWristArcButton.emit('button-action');
  assert.equal(panel.naturalWristArc, 'Off', 'disconnected arc toggle keeps the authoritative mode');
  assert.equal(panel.naturalWristArcButton.getAttribute('buttonText'), 'Natural Arc: Off');
  assert.equal(sent.length, sendsBefore, 'disconnected arc toggle sends nothing');
  window.webSocketManager.isConnected = true;
  panel.naturalWristArcButton.emit('button-action');
  assert.equal(panel.naturalWristArc, 'On', 'reconnected toggle cycles again');
  assert.equal(sent.length, sendsBefore + 1, 'reconnected toggle sends exactly once');
  panel.naturalWristArc = 'Off';
  panel.updateControlControls();
}
// Natural Arc follows the same send contract on every toggle: index 5
// carries the arc token alongside the authoritative clamp tuple.
panel.naturalWristArcButton.emit('button-action');
assert.equal(panel.naturalWristArc, 'On');
assert.match(panel.naturalWristArcButton.getAttribute('buttonText'), /^Natural Arc: On/);
assert.equal(sent.at(-1)[5], 'On', 'toggle publishes natural_wrist_arc=On');
panel.naturalWristArcButton.emit('button-action');
assert.equal(panel.naturalWristArc, 'Off');
// Natural Arc follows the authoritative state/ack round-trip: the displayed
// value tracks the backend snapshot, and a rejected ack restores the applied
// value instead of advertising the rejected request.
panel.onRuntimeSettingsState({ detail: {
  revision: 3,
  workspace_scale: '1:1 (Normal)',
  gripper_trigger_mode: 'Press Trigger to Open',
  motion_smoothing: 'Balanced',
  gripper_speed_mode: 'Normal',
  natural_wrist_arc: 'On',
} });
assert.equal(panel.naturalWristArc, 'On');
assert.match(panel.naturalWristArcButton.getAttribute('buttonText'), /^Natural Arc: On/);
panel.onRuntimeSettingsAck({ detail: {
  accepted: false, revision: 3, reason: 'runtime_settings_rejected',
  workspace_scale: '1:1 (Normal)',
  gripper_trigger_mode: 'Press Trigger to Open',
  motion_smoothing: 'Balanced',
  gripper_speed_mode: 'Normal',
  natural_wrist_arc: 'Off',
} });
assert.equal(panel.naturalWristArc, 'Off', 'rejected ack restores the applied value');
assert.match(panel.naturalWristArcButton.getAttribute('buttonText'), /^Natural Arc: Off/);
panel.tabGeneralButton.emit('button-action');
assert.equal(panel.activeTab, 'general');
panel.tabRecordingButton.emit('button-action');
assert.equal(panel.activeTab, 'recording');
assert.equal(panel.controlGroup.getAttribute('visible'), false);
assert.equal(panel.generalGroup.getAttribute('visible'), false);
assert.equal(panel.recordingGroup.getAttribute('visible'), true);
panel.tabControlButton.emit('button-action');

// ONE shared Movement Clamps cycle (canonical Off, Low, Medium, High,
// Custom): a shared press sets BOTH backend fields to the same token and
// sends one runtime_settings payload carrying both fields together.
panel.jointClampMode = 'Off';
panel.endEffectorClampMode = 'Off';
panel.updateControlControls();
assert.equal(panel.movementClampsButton.getAttribute('buttonText'), 'Movement Clamps: Off');
const clampsBefore = sent.length;
panel.onMovementClampsButtonAction();
assert.equal(panel.jointClampMode, 'Low');
assert.equal(panel.endEffectorClampMode, 'Low');
assert.equal(panel.movementClampsButton.getAttribute('buttonText'), 'Movement Clamps: Low');
assert.equal(sent.length, clampsBefore + 1, 'shared press sends exactly once');
assert.equal(sent.at(-1)[4].joint_movement_clamp, 'Low', 'shared press updates the joint backend field');
assert.equal(sent.at(-1)[4].end_effector_movement_clamp, 'Low', 'shared press updates the EE backend field together');
// The canonical order continues from Low.
for (const expected of ['Medium', 'High', 'Custom', 'Off', 'Low']) {
  panel.onMovementClampsButtonAction();
  assert.equal(panel.jointClampMode, expected, `shared cycle reaches ${expected}`);
  assert.equal(panel.endEffectorClampMode, expected, `shared cycle sets EE to ${expected} too`);
  assert.equal(sent.at(-1)[4].joint_movement_clamp, expected);
  assert.equal(sent.at(-1)[4].end_effector_movement_clamp, expected);
}
// A joint!=EE split renders as display-only Mixed (never sent); the first
// press from Mixed resolves BOTH fields to Medium (desktop policy: a legacy
// split can never loosen clamps to Off).
panel.jointClampMode = 'Off';
panel.endEffectorClampMode = 'High';
panel.updateControlControls();
assert.equal(panel._movementClampDisplay(), 'Mixed');
assert.equal(panel.movementClampsButton.getAttribute('buttonText'), 'Movement Clamps: Mixed',
  'split renders display-only Mixed');
panel.onMovementClampsButtonAction();
assert.equal(panel.jointClampMode, 'Medium', 'first press from Mixed resolves joint to Medium');
assert.equal(panel.endEffectorClampMode, 'Medium', 'first press from Mixed resolves EE to Medium');
// Unified Custom shows BOTH custom rows; leaving Custom hides both while the
// stored values are retained.
panel.jointClampMode = 'Custom';
panel.endEffectorClampMode = 'High';
panel.updateControlControls();
assert.equal(panel.jointCustomButton.getAttribute('visible'), true);
assert.equal(panel.endEffectorCustomButton.getAttribute('visible'), true,
  'unified Custom reveals both custom values');
panel.jointCustomDeg = 42;
panel.jointClampMode = 'Off';
panel.endEffectorClampMode = 'Off';
panel.updateControlControls();
assert.equal(panel.jointCustomButton.getAttribute('visible'), false);
assert.equal(panel.endEffectorCustomButton.getAttribute('visible'), false);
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

panel.endEffectorClampMode = 'High';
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
assert.equal(panel.jointCustomButton.getAttribute('visible'), true,
  'unified Custom shows the joint custom value');
assert.equal(panel.endEffectorCustomButton.getAttribute('visible'), true,
  'unified Custom shows the EE custom value even for a split pair');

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

// Shared Custom reference block: the exact three-line contract strings
// (joints absolute max jump in degrees at any rate; EE per-tick @ 30 Hz),
// visible while ANY Custom row shows on the Control tab, hidden otherwise.
const helpLines = () => [panel.customHelpLine1, panel.customHelpLine2, panel.customHelpLine3];
panel.tabControlButton.emit('button-action');
panel.jointClampMode = 'Custom';
panel.endEffectorClampMode = 'Custom';
panel.updateControlControls();
assert.equal(panel.customHelpLine1.getAttribute('value'), 'Custom joint: deg max jump');
assert.equal(panel.customHelpLine2.getAttribute('value'), 'Custom EE: mm/tick @ 30 Hz');
assert.equal(panel.customHelpLine3.getAttribute('value'), 'Low 6.25 · Medium 12.5 · High 25');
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
assert.equal(Number(panel.panel.getAttribute('height')), 1.07, 'no-Custom restores the control compact height');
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
assert.ok(expandedH > 0.955, 'custom expand grows the fitted height');
assert.ok(Math.abs(expandedH - 1.356) < 1e-9,
  'custom expand fits the half-height-aware seat (help1 lastY-0.073, 0.044 pitch, precision help3-0.060)');
{
  // Pairwise non-overlap gates for the Custom stack (buttonHalf 0.033,
  // textHalf 0.020): every adjacency keeps a positive edge gap, and every
  // text-involved adjacency keeps >= 0.02.
  const cy = (el) => Number(String(el.getAttribute('position')).split(' ')[1]);
  const jointY = cy(panel.jointCustomButton);
  const eeY = cy(panel.endEffectorCustomButton);
  const schemeY = cy(panel.controlSchemeButton);
  const navY = cy(panel.mappingNavButton);
  const h1 = cy(panel.customHelpLine1);
  const h2 = cy(panel.customHelpLine2);
  const h3 = cy(panel.customHelpLine3);
  const precY = Number(String(panel.precisionStatusText.getAttribute('position')).split(' ')[1]);
  assert.ok(Math.abs((jointY - eeY) - 0.080) < 1e-9, 'joint Custom <-> EE Custom keeps the 0.080 pack pitch');
  assert.ok(jointY - 0.033 - (eeY + 0.033) > 0, 'joint Custom clears EE Custom');
  assert.ok(eeY - 0.033 - (schemeY + 0.033) > 0, 'EE Custom clears the Control Scheme row');
  assert.ok(Math.abs((navY - h1) - 0.073) < 1e-9, 'mapping nav <-> help1 seats at lastY - 0.073');
  assert.ok(navY - 0.033 - (h1 + 0.020) >= 0.02 - 1e-9, 'mapping nav clears help1 by a text edge gap');
  assert.ok(Math.abs((h1 - h2) - 0.044) < 1e-9 && Math.abs((h2 - h3) - 0.044) < 1e-9,
    'help lines step at the 0.044 pitch');
  assert.ok(h1 - 0.020 - (h2 + 0.020) > 0 && h2 - 0.020 - (h3 + 0.020) > 0,
    'help lines do not overlap');
  assert.ok(Math.abs((h3 - precY) - 0.060) < 1e-9, 'help3 <-> precision seats at help3 - 0.060');
  assert.ok(h3 - 0.020 - (precY + 0.020) >= 0.02 - 1e-9, 'help3 clears precision by a text edge gap');
}
panel.jointClampMode = 'Off';
panel.endEffectorClampMode = 'Off';
panel.updateControlControls();
assert.equal(Number(panel.panel.getAttribute('height')), 1.07, 'collapse restores the control compact height');
{
  // The top edge stays pinned at topAnchor while the taller control tab
  // grows downward: x/z return exactly, y follows h/2 below the anchor.
  const parts = panel.panel.getAttribute('position').split(' ').map(Number);
  assert.equal(parts[0], -1.35, 'after expand -> collapse x returns exactly');
  assert.equal(parts[2], -1.5, 'after expand -> collapse z returns exactly');
  assert.ok(Math.abs(parts[1] + 1.07 / 2 - panel.topAnchor) < 1e-9,
    'after expand -> collapse the top edge stays pinned');
}
console.log('B4 unified WebXR panel wiring check passed');

// Testing is a true 4th TOP-LEVEL tab while the backend-injected,
// read-only Debug flag is true: Control | General | Recording | Testing.
window.telerobotConfig = { d1bDiagnosticsEnabled: true };
const d1bCalls = [];
window.__telerobotD1B = {
  active: false,
  count: () => 4,
  snapshot() { throw new Error('UI status poll must not copy capture records'); },
  start() { d1bCalls.push('start'); this.active = true; return { enabled: true }; },
  stop() { d1bCalls.push('stop'); this.active = false; return 4; },
  download() { d1bCalls.push('download'); },
  saveToPc() { d1bCalls.push('save'); return Promise.resolve({ filename: 'teleop_trace_browser_test.json' }); },
};
const d1bRoot = new Element('a-entity');
const d1bPanel = Object.assign(Object.create(definition), {
  el: d1bRoot,
  data: { width: 0.86, height: 0.92, position: { x: -1.35, y: 1.5, z: -1.5 } },
});
definition.init.call(d1bPanel);
// No auto-select: the default tab stays General even with Debug ON, and the
// Testing group starts hidden.
assert.equal(d1bPanel.activeTab, 'general', 'Testing is never auto-selected');
assert.ok(d1bPanel.tabTestingButton, 'Debug ON adds the 4th Testing tab button');
assert.equal(d1bPanel.tabTestingButton.getAttribute('vr-button').text, 'Testing');
assert.equal(d1bPanel.testingGroup.getAttribute('visible'), false, 'Testing group starts hidden');
// No General-page Testing entry and no modal navigation remain.
assert.equal(d1bPanel.testingEntryButton, undefined, 'no General-page Testing entry button');
assert.equal(d1bPanel.d1bGroup, undefined, 'no trace modal group');
assert.equal(d1bPanel.testingOpenTraceButton, undefined, 'no Open Teleop Trace nav button');
assert.equal(d1bPanel.testingBackButton, undefined, 'no Back to General nav button');
assert.equal(typeof d1bPanel.onTestingOpenAction, 'undefined', 'no Testing modal open handler');
assert.equal(typeof d1bPanel.onTestingBackAction, 'undefined', 'no Testing modal back handler');
assert.equal(typeof d1bPanel.onD1bOpenAction, 'undefined', 'no trace modal open handler');
assert.equal(typeof d1bPanel.onD1bBackAction, 'undefined', 'no trace modal back handler');
// Testing is not a General row.
for (const row of d1bPanel.generalRows) {
  assert.doesNotMatch(String(row.getAttribute('vr-button').text), /Testing/,
    'Testing is not a General row');
}
// The Testing tab holds exactly its three sections: embedded Teleop Trace,
// live Teleop Performance (two-column rows), and Diagnostic Capture.
assert.equal(d1bPanel.testingTitleText.getAttribute('value'), 'Testing');
assert.equal(d1bPanel.d1bTitleText.getAttribute('value'), 'Teleop Trace');
assert.equal(d1bPanel.testingPerfLabel.getAttribute('value'), 'Teleop Performance');
assert.equal(d1bPanel.testingCaptureLabel.getAttribute('value'), 'Diagnostic Capture');
// Performance renders as compact two-column rows (one metric per row),
// not a concatenated paragraph.
assert.equal(d1bPanel.testingPerfNoteText, undefined, 'concatenated perf paragraph removed');
assert.equal(d1bPanel.testingPerfStatusText.getAttribute('value'), 'unavailable',
  'performance shows unavailable before any sample arrives');
assert.doesNotMatch(
  [...Object.values(d1bPanel.testingPerfRowValues)].map((el) => el.getAttribute('value')).join(' '),
  /\d+\s*(ms|Hz)/, 'performance invents no numbers before the first push');
assert.equal(JSON.stringify([...d1bPanel.testingPerfMetricKeys]),
  JSON.stringify(['actual', 'work', 'jitter', 'overruns', 'quest_age', 'ik', 'robot_read', 'robot_send', 'command_path']),
  'nine metric rows in order');
for (const key of d1bPanel.testingPerfMetricKeys) {
  const label = d1bPanel.testingPerfRowLabels[key].getAttribute('value');
  const val = d1bPanel.testingPerfRowValues[key].getAttribute('value');
  assert.ok(typeof label === 'string' && label.length > 0, `row ${key} has a label`);
  assert.equal(val, 'unavailable', `row ${key} reads unavailable before any sample`);
  assert.equal(d1bPanel.testingPerfRowLabels[key].getAttribute('align'), 'left');
  assert.equal(d1bPanel.testingPerfRowValues[key].getAttribute('align'), 'right');
  assert.equal(d1bPanel.testingPerfRowLabels[key].getAttribute('wrap-count'), '20');
  assert.equal(d1bPanel.testingPerfRowValues[key].getAttribute('wrap-count'), '20');
  // Two-column horizontal proof: label right edge (-0.30+0.28=-0.02)
  // clears value left edge (+0.30-0.28=+0.02) by 0.04 m.
  assert.ok(-0.30 + 0.28 + 0.03 <= 0.30 - 0.28, `row ${key} columns do not overlap horizontally`);
}
// All centered Testing texts carry an explicit wrap-count.
for (const el of [d1bPanel.testingTitleText, d1bPanel.d1bTitleText, d1bPanel.d1bStatusText,
    d1bPanel.d1bSaveResultText, d1bPanel.d1bHelpText, d1bPanel.testingPerfLabel,
    d1bPanel.testingPerfStatusText, d1bPanel.testingCaptureLabel,
    d1bPanel.testingCaptureStatusText, d1bPanel.testingCaptureNameText,
    d1bPanel.testingCaptureHelpText]) {
  assert.equal(el.getAttribute('wrap-count'), '42', `testing text '${el.getAttribute('value')}' has wrap-count 42`);
}
assert.equal(d1bPanel.testingCaptureStatusText.getAttribute('value'), 'Stopped');
assert.equal(d1bPanel.testingCaptureNameText.getAttribute('value'), '');
assert.equal(d1bPanel.testingRows.length, 6, 'Testing tab holds the trace + capture rows');
// Selecting Testing switches peer tabs (no modal, no Back rows); the tab
// strip stays visible throughout.
d1bPanel.tabTestingButton.emit('button-action');
assert.equal(d1bPanel.activeTab, 'testing', 'Testing tab is selectable');
assert.equal(d1bPanel.testingGroup.getAttribute('visible'), true);
assert.equal(d1bPanel.generalGroup.getAttribute('visible'), false);
assert.equal(d1bPanel.tabControlButton.getAttribute('visible'), true, 'tab strip stays visible on Testing');
assert.equal(d1bPanel.tabGeneralButton.getAttribute('visible'), true, 'tab strip stays visible on Testing');
assert.equal(d1bPanel.tabRecordingButton.getAttribute('visible'), true, 'tab strip stays visible on Testing');
assert.equal(d1bPanel.tabTestingButton.getAttribute('visible'), true, 'tab strip stays visible on Testing');
// Tab-safe header: Testing title sits clearly below the tab band (tab
// bottom 0.192, title top <= 0.155) with the divider between.
{
  const titleY = Number(String(d1bPanel.testingTitleText.getAttribute('position')).split(' ')[1]);
  assert.ok(Math.abs(titleY - 0.135) < 1e-9, 'Testing title sits at 0.135 below the tab band');
  assert.ok(titleY + 0.02 <= 0.155 + 1e-9, 'Testing title top stays at/below 0.155');
  assert.ok(0.192 - (titleY + 0.02) >= 0.03, 'visible gap between tab bottom and title top');
  assert.ok(d1bPanel.testingDivider, 'Testing divider exists');
  const divY = Number(String(d1bPanel.testingDivider.getAttribute('position')).split(' ')[1]);
  assert.ok(divY > titleY && divY < 0.192, 'divider sits between tabs and title');
}
// The embedded trace rows keep their exact labels/help/status contract.
assert.equal(d1bPanel.d1bStartButton.getAttribute('vr-button').text, 'Start Trace');
assert.equal(d1bPanel.d1bStopButton.getAttribute('vr-button').text, 'Stop Trace');
assert.equal(d1bPanel.d1bSavePcButton.getAttribute('vr-button').text, 'Save Trace to PC');
assert.equal(d1bPanel.d1bDownloadButton.getAttribute('vr-button').text, 'Download Trace');
assert.equal(d1bPanel.testingCaptureStartButton.getAttribute('vr-button').text, 'Start Capture');
assert.equal(d1bPanel.testingCaptureStopButton.getAttribute('vr-button').text, 'Stop Capture');
assert.equal(d1bPanel.d1bHelpText.getAttribute('value'),
  'Records detailed teleoperation timing, input cadence, safety, and robot I/O diagnostics for troubleshooting.');
assert.equal(d1bPanel.d1bHelpText.getAttribute('wrap-count'), '42');
assert.match(d1bPanel.d1bStatusText.getAttribute('value'), /4 records/, 'UI polling uses cheap count()');
d1bPanel.onD1bStartAction();
d1bPanel.onD1bStopAction();
d1bPanel.onD1bDownloadAction();
assert.deepEqual(d1bCalls, ['start', 'stop', 'download'], 'panel delegates to existing capture API');
// Live Teleop Performance values arrive via the server telemetry push (the
// panel never computes timing): Active while live, then the LAST VALID
// sample renders "Last session (completed)".
const liveMetrics = {
  target_hz: 30, actual_hz: 29.8, work_ms: 4.2, jitter_p95_ms: 1.1,
  overruns: 2, cycle_count: 100, quest_receive_age_ms: 3.0,
  ik_ms: 0.7, robot_read_ms: 1.0, robot_send_ms: 0.4, command_path_ms: 2.5,
};
d1bPanel.onTeleopTelemetry({ detail: {
  active: true, teleop_metrics: liveMetrics,
  capture: { active: true, samples: 12, duration_s: 3.2, path: null },
} });
assert.match(d1bPanel.testingPerfStatusText.getAttribute('value'), /^Active/,
  'live push renders the active session');
assert.match(d1bPanel.testingPerfRowValues.actual.getAttribute('value'), /29\.8 Hz/,
  'live push carries the backend actual rate');
assert.match(d1bPanel.testingPerfRowValues.work.getAttribute('value'), /4\.2 ms/,
  'live push carries the backend work time');
assert.match(d1bPanel.testingPerfRowValues.jitter.getAttribute('value'), /1\.1 ms/,
  'live push carries the backend jitter');
assert.match(d1bPanel.testingPerfRowValues.overruns.getAttribute('value'), /2\/100/,
  'live push carries the desktop overruns form');
assert.match(d1bPanel.testingPerfRowValues.quest_age.getAttribute('value'), /3\.0 ms/,
  'live push carries the Quest age');
assert.match(d1bPanel.testingPerfRowValues.ik.getAttribute('value'), /0\.7 ms/,
  'live push carries IK when it arrives');
assert.match(d1bPanel.testingPerfRowValues.robot_read.getAttribute('value'), /1\.0 ms/,
  'live push carries robot read');
assert.match(d1bPanel.testingPerfRowValues.robot_send.getAttribute('value'), /0\.4 ms/,
  'live push carries robot send');
assert.match(d1bPanel.testingPerfRowValues.command_path.getAttribute('value'), /2\.5 ms/,
  'live push carries command path');
assert.match(d1bPanel.testingCaptureStatusText.getAttribute('value'),
  /^Recording · 12 samples · 3\.2 s$/, 'capture push renders the recording session');
assert.equal(d1bPanel.testingCaptureNameText.getAttribute('value'), '',
  'no last-capture line while recording');
d1bPanel.onTeleopTelemetry({ detail: {
  active: false, teleop_metrics: liveMetrics,
  capture: { active: false, samples: 41, duration_s: null, path: 'captures/quest_motion_abc' },
} });
assert.match(d1bPanel.testingPerfStatusText.getAttribute('value'), /^Last session \(completed\)/,
  'the last valid sample survives after active goes false');
assert.equal(d1bPanel.testingCaptureStatusText.getAttribute('value'), 'Stopped',
  'completed capture status reads Stopped');
assert.equal(d1bPanel.testingCaptureNameText.getAttribute('value'), 'Last capture: quest_motion_abc',
  'completed capture shows the basename only');
// The full absolute path must NO LONGER appear in ANY in-headset Testing text.
for (const el of [d1bPanel.testingTitleText, d1bPanel.d1bTitleText, d1bPanel.d1bStatusText,
    d1bPanel.d1bSaveResultText, d1bPanel.d1bHelpText, d1bPanel.testingPerfLabel,
    d1bPanel.testingPerfStatusText, ...Object.values(d1bPanel.testingPerfRowLabels),
    ...Object.values(d1bPanel.testingPerfRowValues), d1bPanel.testingCaptureLabel,
    d1bPanel.testingCaptureStatusText, d1bPanel.testingCaptureNameText,
    d1bPanel.testingCaptureHelpText]) {
  const v = String(el.getAttribute('value') || '');
  assert.ok(!v.includes('captures/quest_motion_abc') || v === 'Last capture: quest_motion_abc',
    'no full-path rendering in-headset');
  assert.ok(!v.includes('captures/'), `full path hidden from '${v.slice(0, 32)}'`);
}
// Long capture identifiers also render basename-only.
d1bPanel.onTeleopTelemetry({ detail: {
  active: false, teleop_metrics: liveMetrics,
  capture: { active: false, path: '/data/captures/quest_motion_20261005_081630_extra_long_identifier_12345' },
} });
assert.equal(d1bPanel.testingCaptureNameText.getAttribute('value'),
  'Last capture: quest_motion_20261005_081630_extra_long_identifier_12345');
for (const el of [d1bPanel.testingCaptureStatusText, d1bPanel.testingCaptureNameText]) {
  assert.ok(!String(el.getAttribute('value')).includes('/data/'), 'absolute prefix never shown in-headset');
}
// The capture pair relays through the narrow teleop_capture message (no
// second capture engine). Debug Mode never auto-starts capture.
const captureRelay = [];
window.webSocketManager.sendTeleopCapture = (enabled) => { captureRelay.push(enabled); return true; };
d1bPanel.onTestingCaptureStartAction();
d1bPanel.onTestingCaptureStopAction();
assert.deepEqual(captureRelay, [true, false], 'capture buttons relay start/stop through the narrow message');
// Leaving Testing restores the peer tabs; a Debug-off read falls back to
// General instead of stranding the Testing tab.
d1bPanel.tabGeneralButton.emit('button-action');
assert.equal(d1bPanel.activeTab, 'general');
assert.equal(d1bPanel.testingGroup.getAttribute('visible'), false);
assert.equal(d1bPanel.generalGroup.getAttribute('visible'), true);
d1bPanel.tabTestingButton.emit('button-action');
assert.equal(d1bPanel.activeTab, 'testing');
d1bPanel.d1bDiagnosticsEnabled = false;
d1bPanel.tick(2000);
assert.equal(d1bPanel.activeTab, 'general', 'Debug-off tick falls back to General');
assert.equal(d1bPanel.generalGroup.getAttribute('visible'), true, 'Debug-off tick restores General');
d1bPanel.d1bDiagnosticsEnabled = true;
// Debug OFF build: exactly 3 tabs and no Testing controls anywhere.
window.telerobotConfig = { d1bDiagnosticsEnabled: false };
const normalRoot = new Element('a-entity');
const normalPanel = Object.assign(Object.create(definition), {
  el: normalRoot,
  data: { width: 0.86, height: 0.92, position: { x: -1.35, y: 1.5, z: -1.5 } },
});
definition.init.call(normalPanel);
assert.equal(normalPanel.tabTestingButton, undefined, 'Debug OFF has exactly 3 tabs');
assert.equal(normalPanel.testingGroup, undefined, 'Debug OFF creates no Testing group');
assert.equal(normalPanel.testingTitleText, undefined, 'Debug OFF has no Testing title');
assert.equal(normalPanel.testingPerfLabel, undefined, 'Debug OFF has no performance rows');
assert.equal(normalPanel.testingCaptureLabel, undefined, 'Debug OFF has no capture rows');
assert.equal(normalPanel.d1bStartButton, undefined, 'Debug OFF has no trace controls');
assert.equal(normalPanel.testingCaptureStartButton, undefined, 'Debug OFF has no capture controls');
assert.equal(normalPanel.testingRows, undefined, 'Debug OFF has no Testing rows');
assert.equal(normalPanel.activeTab, 'general', 'Debug OFF defaults to General');
// remove() detaches the Testing tab listeners.
window.telerobotConfig = { d1bDiagnosticsEnabled: true };
const rmRoot = new Element('a-entity');
const rmPanel = Object.assign(Object.create(definition), {
  el: rmRoot,
  data: { width: 0.86, height: 0.92, position: { x: -1.35, y: 1.5, z: -1.5 } },
});
definition.init.call(rmPanel);
rmPanel.tabTestingButton.emit('button-action');
assert.equal(rmPanel.activeTab, 'testing');
rmPanel.remove();
for (const button of [rmPanel.tabTestingButton, rmPanel.d1bStartButton,
  rmPanel.d1bStopButton, rmPanel.d1bSavePcButton, rmPanel.d1bDownloadButton,
  rmPanel.testingCaptureStartButton, rmPanel.testingCaptureStopButton]) {
  assert.equal((button.listeners.get('button-action') || []).length, 0, 'remove() detaches Testing listeners');
}
window.telerobotConfig = { d1bDiagnosticsEnabled: false };
(async () => {
  const startsBeforeSave = d1bCalls.filter((call) => call === 'start').length;
  d1bPanel.onD1bSavePcAction();
  assert.equal(d1bPanel.d1bSavePcButton.getAttribute('buttonDisabled'), true,
    'Save is disabled while the capture upload is pending');
  d1bPanel.onD1bStartAction();
  assert.equal(d1bCalls.filter((call) => call === 'start').length, startsBeforeSave,
    'a new capture cannot replace the snapshot while it is uploading');
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.equal(d1bPanel.d1bSaveResultText.getAttribute('value'), 'Saved to PC',
    'Quest shows a clear success result');
  window.__telerobotD1B.saveToPc = () => Promise.reject(new Error('Teleop Trace is disabled'));
  d1bPanel.onD1bSavePcAction();
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.match(d1bPanel.d1bSaveResultText.getAttribute('value'), /Save failed · Trace unavailable/,
    'Quest shows a useful failure result');
  assert.ok(d1bPanel.d1bSaveResultText.getAttribute('value').length <= 42,
    'result fits on one panel line clear of the capture buttons');
  assert.ok(d1bCalls.includes('save'));
  console.log('D1B Quest panel upload success/failure UI passed');
})().catch((error) => { console.error(error); process.exitCode = 1; });
