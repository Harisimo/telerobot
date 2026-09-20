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
let calibrationGateActive = false;
const calibrationGateCalls = [];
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
    setWristPivotCalibrationActive: (active) => {
      calibrationGateActive = active;
      calibrationGateCalls.push(active);
    },
    cancelWristPivotCapture: () => {},
    beginWristPivotCapture: () => true,
    readyWristPivotCapture: () => true,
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
assert.equal(panel.jointClampMode, 'High', 'joint clamp defaults to High');
assert.equal(panel.endEffectorClampMode, 'High', 'EE clamp defaults to High');
assert.equal(panel.jointClampButton.getAttribute('vr-button').text, 'Joint: High',
  'joint button label shows the High default');
assert.equal(panel.controlGroup.children.length, 15, 'eight settings plus two conditional custom controls plus three shared custom help lines plus the B7 control-scheme row plus the always-visible mapping nav row');
assert.equal(panel.generalGroup.children.length, 7, 'connection, display, refresh, lock, reset, and wrist-pivot controls');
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
// default HIGH clamps over persisted user values. Once hydrated, include the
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

// B6.1 wizard keeps the intro screen (and enabled Start) while the hand is
// toggled; it then exposes distinct instruction/countdown/GO/capture states.
panel.onWristPivotButtonAction();
assert.match(panel.calibrationInstructionText.getAttribute('value'), /Keep your hand in roughly one place/);
assert.match(panel.calibrationStatusText.getAttribute('value'), /3 small movements/);
assert.match(panel.calibrationMetricText.getAttribute('value'), /TWIST.*UP \/ DOWN.*LEFT \/ RIGHT/);
assert.match(panel.calibrationDetailText.getAttribute('value'), /three motions/);
assert.doesNotMatch(panel.calibrationDetailText.getAttribute('value'), /\b(above|below)\b/i);
assert.equal(panel.calibrationCrossGroup.getAttribute('visible'), true, 'geometric cross is visible on intro');
assert.equal(panel.calibrationCrossHorizontal.getAttribute('geometry').primitive, 'box');
assert.equal(panel.calibrationCrossVertical.getAttribute('geometry').primitive, 'box');
assert.equal(panel.calibrationCrossCenter.getAttribute('geometry').primitive, 'sphere');
const yOf = (entity) => Number(String(entity.getAttribute('position')).split(' ')[1]);
const crossCenterY = yOf(panel.calibrationCrossGroup);
const crossHalfHeight = panel.calibrationCrossVertical.getAttribute('geometry').height / 2;
const crossBounds = [crossCenterY - crossHalfHeight, crossCenterY + crossHalfHeight];
const textBand = (entity, halfHeight = 0.022) => {
  const center = yOf(entity); return [center - halfHeight, center + halfHeight];
};
const intersects = (a, b) => a[0] < b[1] && b[0] < a[1];
assert.equal(intersects(crossBounds, textBand(panel.calibrationInstructionText)), false);
assert.equal(intersects(crossBounds, textBand(panel.calibrationStatusText)), false);
assert.equal(intersects(crossBounds, textBand(panel.calibrationMetricText)), false);
assert.equal(intersects(crossBounds, textBand(panel.calibrationDetailText)), false);
const buttonBand = textBand(panel.calibrationStartButton, panel.layout.buttonHeight / 2);
assert.equal(intersects(crossBounds, buttonBand), false, 'cross does not overlap intro controls');
const withinPanel = (band) => band[0] > -panel.currentHeight / 2 && band[1] < panel.currentHeight / 2;
assert.equal(withinPanel(crossBounds), true, 'cross remains within fitted calibration panel');
[
  textBand(panel.calibrationInstructionText), textBand(panel.calibrationStatusText),
  textBand(panel.calibrationMetricText), textBand(panel.calibrationDetailText), buttonBand
].forEach((band) => assert.equal(withinPanel(band), true, 'calibration content remains within fitted panel'));
panel.onCalibrationHandAction();
assert.equal(panel.calibrationPhase, 'intro');
assert.equal(panel.calibrationStartButton.getAttribute('visible'), true);
assert.equal(panel.calibrationCountdownText.getAttribute('wrap-count'), '6');
assert.equal(panel.calibrationCountdownText.getAttribute('font'), 'roboto');
assert.equal(panel.calibrationCountdownText.getAttribute('scale'), '2.4 2.4 2.4');
assert.equal(panel.calibrationCountdownText.getAttribute('align'), 'center');
assert.equal(panel.calibrationCountdownText.getAttribute('anchor'), 'center');
assert.equal(panel.calibrationCountdownText.getAttribute('baseline'), 'center');
assert.equal(panel.calibrationCountdownText.getAttribute('position'), '0 0.04 0.022');
assert.equal(panel.calibrationInstructionText.getAttribute('wrap-count'), '52');
panel.onWristPivotCaptureStarted({ detail: { phase: 1, totalPhases: 3, stage: 'instruction', remainingMs: 3000 } });
assert.equal(panel.calibrationTitleText.getAttribute('value'), 'STEP 1 / 3');
assert.match(panel.calibrationMetricText.getAttribute('value'), /TURN A DOORKNOB/);
assert.match(panel.calibrationDetailText.getAttribute('value'), /Twist the controller left and right/);
assert.match(panel.calibrationInstructionText.getAttribute('value'), /blue HOME box/);
assert.equal(panel.calibrationReadyButton.getAttribute('visible'), false);
panel.onWristPivotCapturePhase({ detail: { phase: 2, totalPhases: 3, stage: 'instruction', remainingMs: 2500 } });
assert.match(panel.calibrationMetricText.getAttribute('value'), /NOD UP AND DOWN/);
assert.match(panel.calibrationDetailText.getAttribute('value'), /up and down/);
panel.onWristPivotCapturePhase({ detail: { phase: 3, totalPhases: 3, stage: 'instruction', remainingMs: 3000 } });
assert.match(panel.calibrationMetricText.getAttribute('value'), /SWEEP LEFT AND RIGHT/);
assert.match(panel.calibrationDetailText.getAttribute('value'), /left and right/);
panel.onWristPivotCaptureCountdown({ detail: { phase: 3, totalPhases: 3, value: 3, remainingMs: 1000 } });
assert.equal(panel.calibrationCountdownText.getAttribute('value'), '3');
assert.doesNotMatch(panel.calibrationCountdownText.getAttribute('value'), /Tilt/);
assert.equal(panel.calibrationInstructionText.getAttribute('visible'), false, 'countdown hides instruction body');
assert.equal(panel.calibrationStatusText.getAttribute('visible'), false, 'countdown hides status body');
assert.equal(panel.calibrationMetricText.getAttribute('visible'), false, 'countdown hides motion text');
assert.equal(panel.calibrationDetailText.getAttribute('visible'), false, 'countdown hides detail text');
assert.equal(panel.calibrationCrossGroup.getAttribute('visible'), false, 'countdown hides cross');
assert.equal(panel.calibrationCancelButton.getAttribute('visible'), false, 'countdown hides buttons');
panel.onWristPivotCaptureGo({ detail: { phase: 3, totalPhases: 3, remainingMs: 1000 } });
assert.equal(panel.calibrationCountdownText.getAttribute('value'), 'GO!');
assert.equal(panel.calibrationPhase, 'countdown', 'GO remains a countdown presentation');
assert.equal(panel.calibrationCaptureRemainingMs, 1000, 'GO carries only its countdown duration');
assert.equal(panel.calibrationInstructionText.getAttribute('visible'), false, 'GO keeps instruction body hidden');
assert.equal(panel.calibrationProgressTrack.getAttribute('visible'), false, 'GO keeps progress hidden');
panel.onWristPivotCaptureProgress({ detail: { phase: 3, totalPhases: 3, stage: 'capture', remainingMs: 5000 } });
assert.equal(panel.calibrationCaptureRemainingMs, 5000, 'capture progress begins at the full five-second window');
assert.equal(panel.calibrationInstructionText.getAttribute('value'), 'MOVE NOW');
assert.equal(panel.calibrationInstructionText.getAttribute('visible'), true, 'MOVE NOW restores capture layout');
assert.equal(panel.calibrationCountdownText.getAttribute('visible'), false, 'GO is hidden during capture');
assert.equal(panel.calibrationProgressTrack.getAttribute('visible'), true, 'progress appears only during capture');
panel.calibrationOpen = false;

// Retry must re-enable the transport gate before the guided overview;
// the failed-capture handler has already released it.
panel.calibrationOpen = true;
panel.onWristPivotCaptureFailed({ detail: { reason: 'tracking lost' } });
assert.equal(calibrationGateActive, false);
panel.onCalibrationStartAction();
assert.equal(panel.calibrationPhase, 'instruction');
assert.equal(calibrationGateActive, true);
assert.deepEqual(calibrationGateCalls.slice(-2), [false, true]);
panel.onCalibrationCancelAction();
panel.calibrationOpen = false;

panel.tabControlButton.emit('button-action');
assert.equal(panel.activeTab, 'control');
assert.equal(panel.controlGroup.getAttribute('visible'), true);
assert.equal(panel.generalGroup.getAttribute('visible'), false);
// Pivot + Natural Arc are real rendered full-width Control-tab rows: each
// owns its own consecutive row slot at x=0 with the full button width.
assert.equal(panel.wristPivotCompensationButton.getAttribute('visible'), true);
assert.equal(panel.wristPivotCompensationButton.parentNode, panel.controlGroup);
assert.equal(panel.wristPivotCompensation, 'Off');
assert.equal(panel.naturalWristArcButton.getAttribute('visible'), true);
assert.equal(panel.naturalWristArcButton.parentNode, panel.controlGroup);
assert.ok(panel.controlRows.includes(panel.naturalWristArcButton),
  'natural arc is part of the shared control-row exclusivity set');
assert.equal(panel.naturalWristArc, 'Off');
assert.equal(panel.reducedWristOrientationButton, undefined, 'reduced orientation control is removed');
assert.ok(!panel.controlRows.includes(panel.reducedWristOrientationButton),
  'reduced orientation is gone from the control-row exclusivity set');
{
  const pivotPos = panel.wristPivotCompensationButton.getAttribute('position').split(' ').map(Number);
  const naturalPos = panel.naturalWristArcButton.getAttribute('position').split(' ').map(Number);
  assert.equal(pivotPos[0], 0, 'pivot owns a full-width row at x=0');
  assert.equal(naturalPos[0], 0, 'natural arc owns a full-width row at x=0');
  assert.ok(naturalPos[1] < pivotPos[1],
    'natural arc sits in the consecutive slot below pivot');
  assert.ok(Math.abs((pivotPos[1] - naturalPos[1]) - 0.070) < 1e-9,
    'pivot/natural rows use the compact control cadence');
  assert.equal(panel.wristPivotCompensationButton.getAttribute('vr-button').width, 0.86 * 0.78,
    'pivot uses the full button width');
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
    ['pivot', panel.wristPivotCompensationButton, '#795548'],
    ['natural arc', panel.naturalWristArcButton, '#2E7D32'],
    ['joint clamp', panel.jointClampButton, '#546E7A'],
    ['EE clamp', panel.endEffectorClampButton, '#37474F'],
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
const controlsBeforePivotToggle = {
  workspace: panel.workspaceScale,
  trigger: panel.gripperTriggerMode,
  smoothing: panel.motionSmoothing,
  gripSpeed: panel.gripperSpeedMode,
  jointClamp: panel.jointClampMode,
  eeClamp: panel.endEffectorClampMode,
};
// Pivot is a 2-state toggle Off <-> On, publishing each token.
panel.wristPivotCompensationButton.emit('button-action');
assert.equal(panel.wristPivotCompensation, 'On');
assert.match(panel.wristPivotCompensationButton.getAttribute('buttonText'), /^Wrist Pivot Compensation: On/);
assert.equal(sent.at(-1)[5], 'On', 'toggle publishes wrist_pivot_compensation=On');
assert.deepEqual({
  workspace: panel.workspaceScale,
  trigger: panel.gripperTriggerMode,
  smoothing: panel.motionSmoothing,
  gripSpeed: panel.gripperSpeedMode,
  jointClamp: panel.jointClampMode,
  eeClamp: panel.endEffectorClampMode,
}, controlsBeforePivotToggle, 'pivot toggle leaves other teleop controls unchanged');
panel.wristPivotCompensationButton.emit('button-action');
assert.equal(panel.wristPivotCompensation, 'Off');
assert.match(panel.wristPivotCompensationButton.getAttribute('buttonText'), /^Wrist Pivot Compensation: Off/);
assert.equal(sent.at(-1)[5], 'Off', 'toggle publishes wrist_pivot_compensation=Off');
// Inbound state accepts Off/On plus legacy aliases ("Full" == On,
// "Roll Only" == Off) and falls back to "Off" for invalid values instead
// of going stale.
panel.onRuntimeSettingsState({ detail: { revision: 3, wrist_pivot_compensation: 'Full' } });
assert.equal(panel.wristPivotCompensation, 'On', 'legacy Full normalizes to On');
assert.match(panel.wristPivotCompensationButton.getAttribute('buttonText'), /^Wrist Pivot Compensation: On/);
panel.onRuntimeSettingsState({ detail: { revision: 3, wrist_pivot_compensation: 'full' } });
assert.equal(panel.wristPivotCompensation, 'On', 'lowercase full normalizes to On (backend alias contract)');
panel.onRuntimeSettingsState({ detail: { revision: 3, wrist_pivot_compensation: 'On' } });
assert.equal(panel.wristPivotCompensation, 'On');
panel.onRuntimeSettingsState({ detail: { revision: 3, wrist_pivot_compensation: 'Roll Only' } });
assert.equal(panel.wristPivotCompensation, 'Off', 'removed Roll Only token falls back to Off');
panel.onRuntimeSettingsState({ detail: { revision: 3, wrist_pivot_compensation: 'bogus' } });
assert.equal(panel.wristPivotCompensation, 'Off', 'invalid token falls back to Off');
assert.match(panel.wristPivotCompensationButton.getAttribute('buttonText'), /^Wrist Pivot Compensation: Off/);
// A mode toggle while disconnected is refused: the control must not
// advertise a mode that was never delivered, and nothing is sent.
{
  const sendsBefore = sent.length;
  window.webSocketManager.isConnected = false;
  panel.wristPivotCompensation = 'Off';
  panel.updateControlControls();
  panel.wristPivotCompensationButton.emit('button-action');
  assert.equal(panel.wristPivotCompensation, 'Off', 'disconnected toggle keeps the authoritative mode');
  assert.equal(panel.wristPivotCompensationButton.getAttribute('buttonText'), 'Wrist Pivot Compensation: Off');
  assert.equal(sent.length, sendsBefore, 'disconnected toggle sends nothing');
  // The Natural Arc toggle carries the same disconnected guard: the mode
  // stays Off and nothing is sent.
  panel.naturalWristArcButton.emit('button-action');
  assert.equal(panel.naturalWristArc, 'Off', 'disconnected arc toggle keeps the authoritative mode');
  assert.equal(panel.naturalWristArcButton.getAttribute('buttonText'), 'Natural Arc: Off');
  assert.equal(sent.length, sendsBefore, 'disconnected arc toggle sends nothing');
  window.webSocketManager.isConnected = true;
  panel.wristPivotCompensationButton.emit('button-action');
  assert.equal(panel.wristPivotCompensation, 'On', 'reconnected toggle cycles again');
  assert.equal(sent.length, sendsBefore + 1, 'reconnected toggle sends exactly once');
}
// The label keeps the selected token visible but states the EFFECTIVE
// behavior: without a valid calibration for the selected hand the live
// path runs the Off baseline. (The calibration wizard above toggled the
// selected hand to 'left', so pin it explicitly here.)
panel.wristPivotCompensation = 'On';
panel.calibrationHand = 'right';
panel.calibrationState = {};
panel.updateControlControls();
assert.equal(panel.wristPivotCompensationButton.getAttribute('buttonText'),
  'Wrist Pivot Compensation: On (no calibration → Off)');
panel.calibrationState = { left: { offset_m: [0.04, 0.03, 0.05], sample_count: 9 } };
panel.updateControlControls();
assert.equal(panel.wristPivotCompensationButton.getAttribute('buttonText'),
  'Wrist Pivot Compensation: On (no calibration → Off)', 'the other hand record never substitutes');
panel.calibrationState = { right: { offset_m: [0.04, 0.03, 0.05], sample_count: 9 } };
panel.updateControlControls();
assert.equal(panel.wristPivotCompensationButton.getAttribute('buttonText'),
  'Wrist Pivot Compensation: On (Calibrated)');
panel.calibrationState = { right: { offset_m: [0.04, NaN, 0.05], sample_count: 9 } };
panel.updateControlControls();
assert.equal(panel.wristPivotCompensationButton.getAttribute('buttonText'),
  'Wrist Pivot Compensation: On (no calibration → Off)', 'a malformed offset is still the Off baseline');
panel.calibrationState = {};
panel.wristPivotCompensation = 'Off';
panel.updateControlControls();
assert.equal(panel.wristPivotCompensationButton.getAttribute('buttonText'), 'Wrist Pivot Compensation: Off');
// Mutual exclusion: enabling Natural Arc forces pivot Off, disables the
// pivot row (grey), and never sends Arc On + Pivot On. Disabling Arc
// re-enables the row but pivot stays Off (never auto-to-On).
panel.wristPivotCompensation = 'On';
panel.calibrationState = { right: { offset_m: [0.04, 0.03, 0.05], sample_count: 9 } };
panel.updateControlControls();
assert.match(panel.wristPivotCompensationButton.getAttribute('buttonText'), /^Wrist Pivot Compensation: On \(Calibrated\)/);
panel.naturalWristArcButton.emit('button-action');
assert.equal(panel.naturalWristArc, 'On');
assert.equal(panel.wristPivotCompensation, 'Off', 'enabling Arc forces pivot Off');
assert.equal(panel.wristPivotCompensationButton.getAttribute('buttonText'),
  'Wrist Pivot Compensation: Unavailable');
assert.equal(panel.wristPivotCompensationButton.getAttribute('buttonDisabled'), true,
  'pivot row is disabled (grey) while Arc is On');
assert.equal(sent.at(-1)[5], 'Off', 'arc-enable send carries pivot Off (never Arc On + Pivot On)');
assert.equal(sent.at(-1)[6], 'On', 'arc-enable send carries arc On');
// A stray pivot activation while Arc is On is refused: the mode stays Off
// and nothing is sent.
{
  const sendsBeforeStray = sent.length;
  panel.wristPivotCompensationButton.emit('button-action');
  assert.equal(panel.wristPivotCompensation, 'Off', 'stray pivot toggle while Arc On stays Off');
  assert.equal(panel.wristPivotCompensationButton.getAttribute('buttonText'),
    'Wrist Pivot Compensation: Unavailable');
  assert.equal(sent.length, sendsBeforeStray, 'stray pivot toggle sends nothing');
}
panel.naturalWristArcButton.emit('button-action');
assert.equal(panel.naturalWristArc, 'Off');
assert.equal(panel.wristPivotCompensation, 'Off', 'disabling Arc never auto-enables pivot');
assert.equal(panel.wristPivotCompensationButton.getAttribute('buttonDisabled'), false,
  'pivot row is re-enabled after Arc Off');
assert.equal(panel.wristPivotCompensationButton.getAttribute('buttonText'), 'Wrist Pivot Compensation: Off');
panel.calibrationState = {};
panel.updateControlControls();
panel.naturalWristArcButton.emit('button-action');
assert.equal(panel.naturalWristArc, 'On');
assert.match(panel.naturalWristArcButton.getAttribute('buttonText'), /^Natural Arc: On/);
assert.equal(sent.at(-1)[6], 'On', 'toggle publishes natural_wrist_arc=On');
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
assert.equal(Number(panel.panel.getAttribute('height')), 1.035, 'no-Custom restores the control compact height (0.955 + one mapping nav row)');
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
assert.ok(expandedH > 1.035, 'custom expand grows the fitted height');
panel.jointClampMode = 'Off';
panel.endEffectorClampMode = 'Off';
panel.updateControlControls();
assert.equal(Number(panel.panel.getAttribute('height')), 1.035, 'collapse restores the control compact height (0.955 + one mapping nav row)');
{
  // The top edge stays pinned at topAnchor while the taller control tab
  // grows downward: x/z return exactly, y follows h/2 below the anchor.
  const parts = panel.panel.getAttribute('position').split(' ').map(Number);
  assert.equal(parts[0], -1.35, 'after expand -> collapse x returns exactly');
  assert.equal(parts[2], -1.5, 'after expand -> collapse z returns exactly');
  assert.ok(Math.abs(parts[1] + 1.035 / 2 - panel.topAnchor) < 1e-9,
    'after expand -> collapse the top edge stays pinned');
}
console.log('B4 unified WebXR panel wiring check passed');
