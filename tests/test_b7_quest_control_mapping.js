/* B7 Phase D: Quest/WebXR configurable controller mapping panel UI.
 *
 * Behavioral fake-A-Frame test driving the REAL websocket-panel.js (plus the
 * REAL bindings.js resolver) in a Node vm — same harness pattern as the B4
 * panel suites. Covers: the Control Scheme row + its Standard -> Alternative
 * -> Custom -> Standard cycle through AUTHORITATIVE state/ack (taps never
 * flip the display optimistically; they stage a pending send that disables
 * the scheme/Edit/mapping rows until the authoritative broadcast, a
 * connection change, or the watchdog recovers); the Edit Mapping row
 * (Custom-only, opens the sub-panel without cycling schemes); the Custom
 * mapping sub-panel (modal exclusivity, 9 input rows, compatible-only
 * cycling, exactly-one-engage transfer, Done, fallback status);
 * requirement-13 contextual Trigger / Grip Speed visibility; settings send
 * gating (absent pre-hydration); ack correction; remove() cleanup;
 * raycast-target coherence.
 */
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
const settingsSends = [];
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
    connectionStatus: 'connected',
    addConnectionChangeListener: () => {},
    removeConnectionChangeListener: () => {},
    sendRuntimeSettings: (...args) => { settingsSends.push(args); return true; },
    datasetListeners: [],
    addDatasetStateListener(callback) { this.datasetListeners.push(callback); },
    removeDatasetStateListener(callback) {
      this.datasetListeners = this.datasetListeners.filter((item) => item !== callback);
    },
    requestDatasetState: () => true,
    triggerAction: async () => {},
    beginWristPivotCapture: () => true,
    cancelWristPivotCapture: () => true,
    saveWristPivotCalibration: () => true,
    clearWristPivotCalibration: () => true,
    setWristPivotCalibrationActive: () => true,
    wristPivotCalibrations: {},
  },
};
const document = {
  createElement: (tag) => new Element(tag),
  querySelector: () => new Element('a-entity'),
  querySelectorAll: (selector) => selector === '[raycaster]' ? raycasters : [],
};
const raycaster = new Element('a-entity');
raycaster.components.raycaster = {
  refreshes: 0,
  refreshObjects() { this.refreshes += 1; }
};
raycasters.push(raycaster);
const context = vm.createContext({
  AFRAME: { registerComponent: (name, definition) => { componentDefinitions[name] = definition; } },
  window, document, console, setTimeout, clearTimeout, setInterval, clearInterval,
  // vr-button's re-arm cooldown reads performance.now(); the real page has it.
  performance,
});
window.telerobotRecordingCues = { countdown() {}, recordingStarted() {}, recordingStopped() {} };
// bindings.js first: the panel reads the TelerobotBindings global at runtime.
vm.runInContext(fs.readFileSync('src/telerobot/web_ui/js/bindings.js', 'utf8'), context,
  { filename: 'bindings.js' });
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
const Bindings = context.TelerobotBindings;
assert.ok(Bindings, 'bindings.js exposes TelerobotBindings to the panel context');

function clickable(button) { return !!button.classList.contains('clickable'); }
function tap(button, label) {
  assert.ok(clickable(button), `${label || button.getAttribute('vr-button').text} must be clickable to tap`);
  button.emit('button-action');
}
function yOf(entity) { return Number(String(entity.getAttribute('position')).split(' ')[1]); }
function xOf(entity) { return Number(String(entity.getAttribute('position')).split(' ')[0]); }
function panelHeight() { return Number(panel.panel.getAttribute('height')); }
function schemeText() { return panel.controlSchemeButton.getAttribute('vr-button').text; }
function editText() { return panel.editMappingButton.getAttribute('vr-button').text; }
function mappingLabel(input) {
  return panel.mappingButtonByInput[input].getAttribute('vr-button').text;
}
function engageCount() {
  return Object.values(panel.controlBindings || {}).filter((action) => action === 'engage').length;
}
function lastSend() { return settingsSends.at(-1); }
function controlClickable() {
  return panel.controlGroup.children.filter((child) => clickable(child));
}
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

// Authoritative delivery, exactly as the backend would broadcast it. Every
// helper bumps the revision so the panel accepts the packet.
let revision = 100;
function confirmScheme(scheme) {
  revision += 1;
  panel.onRuntimeSettingsState({ detail: { revision, control_scheme: scheme } });
}
function confirmSchemeWithBindings(scheme, bindings) {
  revision += 1;
  panel.onRuntimeSettingsState({
    detail: { revision, control_scheme: scheme, control_bindings: { ...bindings } },
  });
}
function confirmBindings(bindings) {
  confirmSchemeWithBindings('Custom', bindings);
}
// Tap one mapping row and confirm the authoritative echo of exactly the
// staged draft that was sent (the backend applies valid drafts verbatim).
function tapMappingAndConfirm(input) {
  const before = settingsSends.length;
  tap(panel.mappingButtonByInput[input]);
  assert.equal(settingsSends.length, before + 1, `mapping tap on ${input} sends once`);
  assert.equal(lastSend()[7], 'Custom');
  const staged = lastSend()[8];
  assert.ok(staged !== undefined, `mapping tap on ${input} carries a draft`);
  confirmBindings(staged);
  return staged;
}

async function main() {
  // ---- 1. Scheme row exists: full-width readable row on the Control page ----
  assert.equal(panel.controlSchemeButton.parentNode, panel.controlGroup);
  assert.ok(panel.controlRows.includes(panel.controlSchemeButton));
  assert.equal(schemeText(), 'Control Scheme: Standard');
  assert.equal(xOf(panel.controlSchemeButton), 0, 'scheme owns a full-width row at x=0');
  assert.ok(Math.abs(panel.controlSchemeButton.getAttribute('vr-button').width - 0.86 * 0.78) < 1e-9,
    'scheme uses the full button width');
  assert.equal(panel.controlSchemeButton.components['vr-button'].buttonText.getAttribute('wrap-count'), undefined,
    'scheme row keeps the default text wrapping like the other action rows');
  panel.tabControlButton.emit('button-action');
  assert.equal(panel.activeTab, 'control');
  assert.ok(clickable(panel.controlSchemeButton), 'scheme is clickable on the Control tab');
  // The scheme row sits LAST so the established slots 0-7 are untouched.
  assert.ok(Math.abs(yOf(panel.controlSchemeButton) - (0.055 - 7 * 0.070 - 0.080)) < 1e-9,
    'scheme sits in the slot right after the packed base rows');
  assert.ok(Math.abs(panelHeight() - 0.99) < 1e-9,
    'Control compact height grows 0.91 -> 0.99 for exactly one added full-width row');
  // ---- 1b. Edit Mapping row: full-width, Custom-only companion ----
  assert.equal(panel.editMappingButton.parentNode, panel.controlGroup,
    'Edit row lives on the Control page');
  assert.ok(panel.controlRows.includes(panel.editMappingButton),
    'Edit row joins the Control row set');
  assert.equal(editText(), 'Edit Mapping');
  assert.equal(xOf(panel.editMappingButton), 0, 'Edit owns a full-width row at x=0');
  assert.ok(Math.abs(panel.editMappingButton.getAttribute('vr-button').width - 0.86 * 0.78) < 1e-9,
    'Edit uses the full button width');
  assert.equal(panel.editMappingButton.getAttribute('visible'), false,
    'Edit is hidden while the scheme is Standard');
  assert.ok(!clickable(panel.editMappingButton), 'hidden Edit is not a raycast target');

  // ---- 2. Authoritative cycle: tap stages + sends, display flips only on state ----
  const sendsBeforeCycle = settingsSends.length;
  tap(panel.controlSchemeButton); // Standard -> Alternative staged
  assert.equal(panel.controlScheme, 'Standard', 'no display flip before the authoritative message');
  assert.equal(schemeText(), 'Control Scheme: Standard');
  assert.equal(settingsSends.length, sendsBeforeCycle + 1, 'scheme tap sends immediately');
  assert.equal(lastSend()[7], 'Alternative', 'Alternative send carries control_scheme');
  assert.equal(lastSend()[8], undefined, 'no stored bindings yet, so control_bindings stays omitted');
  assert.equal(panel.mappingOpen, false, 'Alternative does not open the sub-panel');
  assert.ok(!clickable(panel.controlSchemeButton), 'pending send disables the scheme row');
  // Rapid second tap while pending sends no divergent draft.
  panel.onControlSchemeButtonAction();
  assert.equal(settingsSends.length, sendsBeforeCycle + 1, 'rapid tap while pending sends nothing');
  assert.equal(panel.controlScheme, 'Standard', 'rapid tap changes no display');
  confirmScheme('Alternative');
  assert.equal(panel.controlScheme, 'Alternative', 'authoritative state flips the display');
  assert.equal(schemeText(), 'Control Scheme: Alternative');
  assert.ok(clickable(panel.controlSchemeButton), 'authoritative state recovers the scheme row');
  assert.equal(panel.mappingOpen, false, 'Alternative does not open the sub-panel');
  // Alternative has no gripper_analog: the Trigger row hides but keeps state.
  assert.equal(panel.triggerModeButton.getAttribute('visible'), false, 'Alternative hides Trigger: Open/Close');
  assert.equal(panel.gripSpeedButton.getAttribute('visible'), true, 'Alternative keeps Grip Speed (open/close)');
  assert.equal(panel.gripperTriggerMode, 'Press Trigger to Open', 'hidden Trigger keeps its stored value');
  assert.ok(!clickable(panel.triggerModeButton), 'hidden Trigger is not a raycast target');

  // ---- 2b. Alternative -> Custom: staged, confirmed, sub-panel opens ----
  tap(panel.controlSchemeButton); // Alternative -> Custom staged
  assert.equal(panel.controlScheme, 'Alternative', 'no display flip before the authoritative message');
  assert.equal(schemeText(), 'Control Scheme: Alternative');
  assert.equal(lastSend()[7], 'Custom', 'Custom send carries control_scheme');
  assert.deepEqual(lastSend()[8], Bindings.alternativeBindings(),
    'fresh Custom draft is seeded from the previously effective (Alternative) mapping');
  assert.equal(panel.controlBindings, null, 'staged draft does not touch the displayed bindings');
  assert.equal(panel.mappingOpen, false, 'nothing opens before the authoritative message');
  panel.onControlSchemeButtonAction(); // rapid tap while pending: ignored
  assert.equal(lastSend()[7], 'Custom', 'rapid tap sends no divergent draft');
  confirmSchemeWithBindings('Custom', lastSend()[8]);
  assert.equal(panel.controlScheme, 'Custom');
  assert.equal(schemeText(), 'Control Scheme: Custom');
  assert.equal(panel.mappingOpen, true, 'confirming the staged Custom opens the mapping sub-panel');
  assert.deepEqual(panel.controlBindings, Bindings.alternativeBindings(),
    'confirmed draft hydrates the displayed bindings');
  assert.ok(clickable(panel.controlSchemeButton) === false, 'modal exclusivity still owns the scheme row');
  panel.onMappingDoneAction();
  assert.equal(panel.mappingOpen, false, 'Done closes the sub-panel');
  assert.equal(panel.controlScheme, 'Custom', 'Done keeps the Custom scheme');
  // Edit row appears exactly under Custom, one packed step below the scheme row.
  assert.equal(panel.editMappingButton.getAttribute('visible'), true, 'Edit shows while Custom');
  assert.ok(clickable(panel.editMappingButton), 'Edit is clickable while Custom');
  assert.ok(Math.abs(yOf(panel.editMappingButton) - (yOf(panel.controlSchemeButton) - 0.080)) < 1e-9,
    'Edit sits one packed step below the scheme row');
  assert.ok(Math.abs(panelHeight() - 0.99) < 1e-9,
    'Custom compact height stays 0.99 while the Edit row replaces the hidden Trigger row');

  // ---- 2c. Edit reopens without cycling schemes ----
  {
    const sendsBeforeEdit = settingsSends.length;
    tap(panel.editMappingButton);
    assert.equal(panel.mappingOpen, true, 'Edit opens the mapping sub-panel');
    assert.equal(panel.controlScheme, 'Custom', 'Edit never cycles the scheme');
    assert.equal(settingsSends.length, sendsBeforeEdit, 'Edit sends nothing');
    assert.equal(schemeText(), 'Control Scheme: Custom');
    panel.onMappingDoneAction();
    assert.equal(panel.mappingOpen, false, 'Done closes the Edit-opened sub-panel');
    assert.equal(panel.controlScheme, 'Custom', 'Done keeps the Custom scheme');
  }

  // ---- 2d. Custom -> Standard through the authoritative path ----
  tap(panel.controlSchemeButton); // Custom -> Standard staged
  assert.equal(panel.controlScheme, 'Custom', 'no display flip before the authoritative message');
  confirmScheme('Standard');
  assert.equal(panel.controlScheme, 'Standard');
  assert.equal(schemeText(), 'Control Scheme: Standard');
  assert.equal(panel.mappingOpen, false, 'leaving Custom opens no sub-panel');
  assert.equal(panel.triggerModeButton.getAttribute('visible'), true, 'Standard restores the Trigger row');
  assert.equal(panel.gripSpeedButton.getAttribute('visible'), true, 'Standard restores Grip Speed');
  assert.equal(panel.editMappingButton.getAttribute('visible'), false, 'leaving Custom hides Edit');
  assert.ok(!clickable(panel.editMappingButton), 'hidden Edit is not a raycast target');

  // ---- 2e. Connection change recovers a pending send ----
  tap(panel.controlSchemeButton); // Standard -> Alternative staged
  assert.ok(!clickable(panel.controlSchemeButton), 'pending send disables the scheme row');
  panel.onConnectionChange('disconnected');
  assert.equal(panel.controlMappingPending, null, 'connection change drops the pending send');
  assert.ok(clickable(panel.controlSchemeButton), 'connection change re-enables the scheme row');
  assert.equal(panel.controlScheme, 'Standard', 'display stays authoritative through the flap');
  panel.onConnectionChange('connected');
  {
    const sendsBefore = settingsSends.length;
    tap(panel.controlSchemeButton); // Standard -> Alternative staged again
    assert.equal(settingsSends.length, sendsBefore + 1, 'sends work again after recovery');
    confirmScheme('Alternative');
    assert.equal(panel.controlScheme, 'Alternative');
  }

  // ---- 2f. Watchdog recovers a pending send that is never confirmed ----
  panel.controlMappingPendingMs = 30;
  tap(panel.controlSchemeButton); // Alternative -> Custom staged
  assert.ok(!clickable(panel.controlSchemeButton), 'pending send disables the scheme row');
  await sleep(100);
  assert.equal(panel.controlMappingPending, null, 'watchdog clears the pending send');
  assert.ok(clickable(panel.controlSchemeButton), 'watchdog re-enables the scheme row');
  assert.equal(panel.controlScheme, 'Alternative', 'display never flipped without authority');
  panel.controlMappingPendingMs = 2000;
  tap(panel.controlSchemeButton); // Alternative -> Custom staged again
  confirmSchemeWithBindings('Custom', lastSend()[8]);
  assert.equal(panel.controlScheme, 'Custom');
  assert.equal(panel.mappingOpen, true, 'post-watchdog sends confirm normally');
  panel.onMappingDoneAction();
  assert.equal(panel.mappingOpen, false);

  // ---- 3. Modal exclusivity: only mapping controls are clickable ----
  tap(panel.editMappingButton); // Custom editor via Edit (no scheme cycling)
  assert.equal(panel.mappingOpen, true);
  for (const button of [...panel.controlRows, ...panel.generalRows, ...panel.recordingRows,
      panel.tabControlButton, panel.tabGeneralButton, panel.tabRecordingButton]) {
    assert.equal(clickable(button), false,
      `mapping exclusivity removes ${button.getAttribute('vr-button').text}`);
  }
  assert.equal(panel.mappingRowButtons.length, 9, 'one row per supported input');
  for (const button of [...panel.mappingRowButtons, panel.mappingDoneButton]) {
    assert.equal(clickable(button), true, 'mapping controls stay clickable while open');
  }
  // A stale tab event cannot fire while the modal is open (guarded handler).
  panel.tabGeneralButton.emit('button-action');
  assert.equal(panel.activeTab, 'control', 'stale events cannot switch tabs while mapping is open');

  // ---- 4. Nine rows in order with the seeded Alternative labels ----
  const expectedOrder = ['grip', 'trigger', 'face_primary', 'face_secondary',
    'thumbstick_left', 'thumbstick_right', 'thumbstick_up', 'thumbstick_down', 'thumbstick_x'];
  // Spread into the test realm: the panel array carries the vm realm prototype.
  assert.deepEqual([...panel.mappingInputOrder], expectedOrder);
  panel.mappingInputOrder.forEach((input, index) => {
    assert.equal(panel.mappingRowButtons[index], panel.mappingButtonByInput[input],
      `row ${index} is the ${input} input`);
  });
  assert.equal(mappingLabel('grip'), 'Grip: Engage / Clutch');
  assert.equal(mappingLabel('trigger'), 'Trigger: None');
  assert.equal(mappingLabel('face_primary'), 'A / X: Gripper Close');
  assert.equal(mappingLabel('face_secondary'), 'B / Y: Gripper Open');
  assert.equal(mappingLabel('thumbstick_left'), 'Thumbstick Left: None');
  assert.equal(mappingLabel('thumbstick_right'), 'Thumbstick Right: None');
  assert.equal(mappingLabel('thumbstick_up'), 'Thumbstick Up: None');
  assert.equal(mappingLabel('thumbstick_down'), 'Thumbstick Down: None');
  assert.equal(mappingLabel('thumbstick_x'), 'Thumbstick X: Wrist Roll Analog');
  assert.equal(panel.mappingTitleText.getAttribute('value'), 'Controller Mapping');
  assert.equal(panel.mappingStatusText.getAttribute('value'), 'Custom mapping active',
    'valid draft shows the active custom status');
  // Modal geometry: title / rows / status / Done fit the fitted panel.
  {
    const height = panelHeight();
    for (const entity of [...panel.mappingRowButtons, panel.mappingDoneButton,
        panel.mappingTitleText, panel.mappingStatusText]) {
      const worldY = Number(panel.panel.getAttribute('position').split(' ')[1])
        + Number(panel.contentWrapper.getAttribute('position').split(' ')[1]) + yOf(entity);
      assert.ok(worldY - 0.033 >= (panel.topAnchor - height) - 1e-9
        && worldY + 0.033 <= panel.topAnchor + 1e-9, 'mapping content stays inside the fitted panel');
      assert.ok(Math.abs(xOf(entity)) + 0.86 * 0.78 / 2 <= 0.86 / 2 + 1e-9 || entity.tagName === 'a-text',
        'mapping rows stay inside the panel width');
    }
    for (let i = 1; i < panel.mappingRowButtons.length; i++) {
      assert.ok(Math.abs((yOf(panel.mappingRowButtons[i - 1]) - yOf(panel.mappingRowButtons[i])) - 0.080) < 1e-9,
        'mapping rows use the standard rowStep cadence');
    }
  }

  // ---- 5. Compatible-only cycling (driven by the table, never hard-coded) ----
  {
    const labelBefore = mappingLabel('thumbstick_x');
    tap(panel.mappingButtonByInput.thumbstick_x);
    assert.equal(mappingLabel('thumbstick_x'), labelBefore,
      'no label flip before the authoritative message');
    assert.equal(lastSend()[7], 'Custom');
    assert.equal(lastSend()[8].thumbstick_x, 'none');
    assert.ok(!clickable(panel.mappingButtonByInput.thumbstick_x),
      'pending send disables the mapping rows');
    const sendsWhilePending = settingsSends.length;
    panel.onMappingInputAction('thumbstick_x'); // rapid tap while pending: ignored
    assert.equal(settingsSends.length, sendsWhilePending, 'rapid mapping taps send no divergent drafts');
    confirmBindings(lastSend()[8]);
    assert.equal(mappingLabel('thumbstick_x'), 'Thumbstick X: None');
    assert.ok(clickable(panel.mappingButtonByInput.thumbstick_x),
      'authoritative state recovers the mapping rows');
    tapMappingAndConfirm('thumbstick_x');
    assert.equal(mappingLabel('thumbstick_x'), 'Thumbstick X: Wrist Roll Analog',
      'thumbstick_x cycles only through its two compatible actions');
  }
  // Face primary walks its exact table order from Gripper Close.
  const faceTable = Bindings.COMPATIBILITY.face_primary;
  assert.ok(faceTable.indexOf('none') !== -1, 'None is part of every cycle');
  const faceLabels = {
    none: 'None', engage: 'Engage / Clutch', gripper_open: 'Gripper Open',
    gripper_close: 'Gripper Close', wrist_roll_left: 'Wrist Roll Left', wrist_roll_right: 'Wrist Roll Right'
  };
  let faceAction = panel.controlBindings.face_primary;
  assert.equal(faceAction, 'gripper_close');
  for (let step = 0; step < 3; step++) {
    tapMappingAndConfirm('face_primary');
    faceAction = faceTable[(faceTable.indexOf(faceAction) + 1) % faceTable.length];
    // Every step must show exactly the table's next action and nothing else.
    assert.equal(mappingLabel('face_primary'), `A / X: ${faceLabels[faceAction]}`,
      `face_primary step ${step} follows the compatibility table`);
    assert.ok(faceTable.indexOf(panel.controlBindings.face_primary) !== -1,
      'every cycled value stays inside the compatibility table');
    assert.equal(engageCount(), 1, 'exactly one engage binding survives every step');
  }
  assert.equal(faceAction, 'none', 'close -> left -> right -> none follows the table order');
  // The engage step transfers Engage away from grip instead of duplicating it.
  tapMappingAndConfirm('face_primary');
  assert.equal(panel.controlBindings.face_primary, 'engage');
  assert.equal(panel.controlBindings.grip, 'none', 'transfer clears the previous engage holder');
  assert.equal(engageCount(), 1);
  assert.equal(mappingLabel('face_primary'), 'A / X: Engage / Clutch');
  // Cycling AWAY from the sole engage leaves zero engages: the draft is
  // invalid, so the status must report the Standard fallback (nothing is
  // auto-reassigned; only transfers TO engage are specified).
  tapMappingAndConfirm('face_primary');
  assert.equal(panel.controlBindings.face_primary, 'gripper_open');
  assert.equal(engageCount(), 0);
  assert.equal(panel.mappingStatusText.getAttribute('value'),
    'Mapping invalid - Standard fallback active');
  tapMappingAndConfirm('face_primary');
  assert.equal(panel.controlBindings.face_primary, 'gripper_close', 'a full walk returns to the start');
  // Restore a valid draft through the grip row (none -> engage, no transfer
  // needed since no other input holds engage).
  tapMappingAndConfirm('grip');
  assert.equal(panel.controlBindings.grip, 'engage');
  assert.equal(engageCount(), 1);
  assert.equal(panel.mappingStatusText.getAttribute('value'), 'Custom mapping active');

  // ---- 6. Engage transfer keeps exactly one engage binding ----
  assert.equal(panel.controlBindings.grip, 'engage', 'the grip row restored the valid draft');
  assert.equal(panel.controlBindings.face_primary, 'gripper_close');
  tapMappingAndConfirm('trigger'); // None -> Engage: must steal it back cleanly
  assert.equal(panel.controlBindings.trigger, 'engage');
  assert.equal(engageCount(), 1, 'cycling to Engage transfers it instead of duplicating');
  assert.equal(mappingLabel('trigger'), 'Trigger: Engage / Clutch');
  tapMappingAndConfirm('grip'); // None -> Engage: steals from trigger
  assert.equal(panel.controlBindings.grip, 'engage');
  assert.equal(panel.controlBindings.trigger, 'none', 'the previous engage holder falls back to None');
  assert.equal(engageCount(), 1);
  assert.equal(mappingLabel('grip'), 'Grip: Engage / Clutch');
  assert.equal(mappingLabel('trigger'), 'Trigger: None');

  // ---- 7. Done closes and restores interactivity WITHOUT re-sending ----
  // Every row tap already sent its staged draft through the pending
  // protocol and the display only shows authoritative values, so Done must
  // not re-send: a duplicate of the last applied packet outside the
  // pending gate arms the server's one-in-flight guard with no panel
  // pending to gate the next tap, spuriously rejecting the next send.
  const sendsBeforeDone = settingsSends.length;
  tap(panel.mappingDoneButton);
  assert.equal(panel.mappingOpen, false);
  assert.equal(settingsSends.length, sendsBeforeDone, 'Done sends nothing: row taps already sent');
  assert.equal(panel.controlScheme, 'Custom', 'Done keeps the Custom scheme');
  assert.equal(engageCount(), 1, 'Done leaves the confirmed single-engage draft intact');
  assert.ok(clickable(panel.tabGeneralButton), 'Done restores the tab strip');
  assert.ok(clickable(panel.controlSchemeButton), 'Done restores the scheme row');
  assert.ok(clickable(panel.editMappingButton), 'Done restores the Edit row');
  assert.ok(clickable(panel.triggerModeButton) === (panel.triggerModeButton.getAttribute('visible') !== false),
    'Done restores contextual raycast state');
  assert.equal(clickable(panel.mappingDoneButton), false, 'Done is not a target outside the modal');

  // ---- 7b. Regression: unedited Done sends nothing ----
  {
    const sendsBefore = settingsSends.length;
    tap(panel.editMappingButton);
    assert.equal(panel.mappingOpen, true, 'Edit reopens the sub-panel without sending');
    panel.onMappingDoneAction();
    assert.equal(panel.mappingOpen, false, 'unedited Done closes');
    assert.equal(settingsSends.length, sendsBefore, 'unedited Done sends nothing');
    assert.equal(panel.controlScheme, 'Custom', 'unedited Done keeps the scheme');
  }

  // ---- 7c. Regression: Done while a staged send is pending adds no send ----
  {
    tap(panel.editMappingButton);
    assert.equal(panel.mappingOpen, true);
    const sendsBefore = settingsSends.length;
    tap(panel.mappingButtonByInput.grip); // stages + sends, arms the pending send
    assert.equal(settingsSends.length, sendsBefore + 1, 'row tap sends its staged draft');
    assert.ok(panel.controlMappingPending, 'row tap arms the pending send');
    tap(panel.mappingDoneButton); // Done stays clickable while pending
    assert.equal(panel.mappingOpen, false, 'Done closes while a send is pending');
    assert.equal(settingsSends.length, sendsBefore + 1, 'Done adds no second send while pending');
    confirmBindings(lastSend()[8]); // authoritative echo clears the pending send
    assert.equal(panel.controlMappingPending, null, 'authoritative echo clears the pending send');
    assert.equal(panel.controlScheme, 'Custom', 'pending Done keeps the scheme');
  }

  // ---- 7d. Regression: a background refresh mid-hold must not cancel a mapping press ----
  // The 1 Hz dataset poll (socket.onmessage -> _notifyDatasetState ->
  // onDatasetState -> refreshRecordingUi -> _syncInteractiveTargets) once
  // ran a blind deactivate/reactivate pass whose pre-clear tore down the
  // held press (vr-button onMouseLeave), so the release never fired.
  {
    tap(panel.editMappingButton);
    assert.equal(panel.mappingOpen, true);
    const row = panel.mappingButtonByInput.grip;
    const comp = row.components['vr-button'];
    assert.ok(clickable(row), 'grip row is clickable while the modal is open');
    // Real Quest ray/trigger path: hover, then release-then-press (clears
    // the held-on-entry guard exactly like the browser driver synthesizes).
    const hand = new Element('a-entity');
    let fired = false;
    const onFired = () => { fired = true; };
    row.addEventListener('button-action', onFired);
    row.emit('raycaster-intersected', { el: hand });
    hand.emit('triggerchanged', { value: 0 });
    hand.emit('triggerchanged', { value: 0.7 });
    assert.equal(comp.isPressed, true, 'press registers on the mapping row');
    // Background dataset-state refresh lands mid-hold.
    const sendsBeforeRefresh = settingsSends.length;
    panel.onDatasetState({ configured: false, recording: false, finalized: false, auto_return: true });
    assert.equal(settingsSends.length, sendsBeforeRefresh, 'dataset refresh sends nothing');
    assert.equal(comp.isPressed, true, 'mid-hold refresh preserves the held press');
    assert.ok(clickable(row), 'mid-hold refresh keeps the row a raycast target');
    // Release fires the action: the tap cycles the draft exactly once.
    hand.emit('triggerchanged', { value: 0 });
    assert.equal(fired, true, 'release after a mid-hold refresh still fires');
    assert.equal(settingsSends.length, sendsBeforeRefresh + 1, 'refreshed tap sends its staged draft');
    assert.equal(lastSend()[7], 'Custom');
    confirmBindings(lastSend()[8]); // authoritative echo clears the pending send
    assert.equal(panel.controlMappingPending, null);
    row.emit('raycaster-intersected-cleared', { el: hand });
    row.removeEventListener('button-action', onFired);
    panel.onMappingDoneAction();
    assert.equal(panel.mappingOpen, false);
  }

  // ---- 8. Invalid draft shows the fallback status; fallback drives visibility ----
  revision += 1;
  panel.onRuntimeSettingsState({ detail: {
    revision,
    control_scheme: 'Custom',
    control_bindings: {
      grip: 'none', trigger: 'none', face_primary: 'none', face_secondary: 'none',
      thumbstick_x: 'none', thumbstick_left: 'none', thumbstick_right: 'none',
      thumbstick_up: 'none', thumbstick_down: 'none',
    },
  } });
  assert.equal(panel.controlScheme, 'Custom');
  assert.equal(schemeText(), 'Control Scheme: Custom');
  assert.equal(panel.mappingStatusText.getAttribute('value'),
    'Mapping invalid - Standard fallback active', 'invalid draft reports the Standard fallback');
  assert.equal(panel.triggerModeButton.getAttribute('visible'), true,
    'fallback uses the Standard effective mapping, so Trigger shows');
  assert.equal(panel.gripSpeedButton.getAttribute('visible'), true);
  // A valid Custom map without analog motion hides Trigger but keeps Speed.
  revision += 1;
  panel.onRuntimeSettingsState({ detail: {
    revision,
    control_scheme: 'Custom',
    control_bindings: {
      grip: 'engage', trigger: 'none', face_primary: 'gripper_close', face_secondary: 'gripper_open',
      thumbstick_x: 'none', thumbstick_left: 'wrist_roll_left', thumbstick_right: 'wrist_roll_right',
      thumbstick_up: 'none', thumbstick_down: 'none',
    },
  } });
  assert.equal(panel.mappingStatusText.getAttribute('value'), 'Custom mapping active');
  assert.equal(panel.triggerModeButton.getAttribute('visible'), false, 'no gripper_analog hides Trigger');
  assert.equal(panel.gripSpeedButton.getAttribute('visible'), true, 'open/close keeps Grip Speed');
  assert.equal(panel.gripperTriggerMode, 'Press Trigger to Open', 'hidden rows keep stored values');
  assert.equal(panel.gripperSpeedMode, 'Normal');
  // Hidden settings still send normally: the base fields ride every packet.
  panel.sendCurrentRuntimeSettings();
  assert.equal(lastSend()[1], 'Press Trigger to Open', 'hidden Trigger mode still sends');
  assert.equal(lastSend()[3], 'Normal', 'hidden Grip Speed still sends');
  // Reopen the editor through the Edit row on the hydrated draft: labels
  // follow the stored map and no scheme changes hands.
  {
    const sendsBeforeEdit = settingsSends.length;
    tap(panel.editMappingButton);
    assert.equal(panel.mappingOpen, true);
    assert.equal(panel.controlScheme, 'Custom', 'Edit never cycles the scheme');
    assert.equal(settingsSends.length, sendsBeforeEdit, 'Edit sends nothing');
    assert.equal(mappingLabel('face_primary'), 'A / X: Gripper Close', 'stored draft survives scheme cycling');
    panel.onMappingDoneAction();
  }

  // ---- 9. Hydration + ack integration (revision-guarded, authoritative) ----
  panel.onRuntimeSettingsState({ detail: { revision: 39, control_scheme: 'Bogus' } });
  assert.equal(panel.controlScheme, 'Custom', 'stale revisions cannot clobber the scheme');
  revision += 1;
  panel.onRuntimeSettingsState({ detail: { revision, control_scheme: 'Nope' } });
  assert.equal(panel.controlScheme, 'Custom', 'unknown scheme tokens are ignored');
  // A staged scheme change ignores stale and unknown pushes, then the
  // authoritative ack resolves it: no optimistic display at any point.
  tap(panel.controlSchemeButton); // Custom -> Standard staged
  assert.equal(panel.controlScheme, 'Custom', 'no display flip before the authoritative message');
  assert.equal(schemeText(), 'Control Scheme: Custom');
  panel.onRuntimeSettingsState({ detail: { revision: panel.runtimeSettingsRevision - 1, control_scheme: 'Alternative' } });
  assert.equal(panel.controlScheme, 'Custom', 'stale pushes never clear the pending send');
  assert.ok(!clickable(panel.controlSchemeButton), 'pending send survives the stale push');
  revision += 1;
  panel.onRuntimeSettingsAck({ detail: {
    revision, accepted: true, control_scheme: 'Alternative', control_bindings: null,
  } });
  assert.equal(panel.controlScheme, 'Alternative', 'authoritative ack resolves the staged display');
  assert.equal(schemeText(), 'Control Scheme: Alternative');
  assert.ok(clickable(panel.controlSchemeButton), 'authoritative ack recovers the scheme row');
  // A null bindings push is ignored (not stored), so the prior draft survives.
  assert.ok(panel.controlBindings !== null, 'null bindings pushes never clear the stored draft');

  // ---- 10. Pre-hydration sends omit the mapping fields entirely ----
  {
    const freshRoot = new Element('a-entity');
    const fresh = Object.assign(Object.create(definition), {
      el: freshRoot,
      data: { width: 0.86, height: 0.92, position: { x: -1.35, y: 1.5, z: -1.5 } },
    });
    definition.init.call(fresh);
    assert.equal(fresh.controlScheme, 'Standard');
    assert.equal(fresh.controlBindings, null);
    const sendsBefore = settingsSends.length;
    fresh.sendCurrentRuntimeSettings();
    assert.equal(settingsSends.length, sendsBefore + 1);
    assert.equal(settingsSends.at(-1)[7], undefined, 'pre-hydration send omits control_scheme');
    assert.equal(settingsSends.at(-1)[8], undefined, 'pre-hydration send omits control_bindings');
    fresh.remove();
  }

  // ---- 11. Calibration / A-X paths are untouched by the mapping UI ----
  const windowListenerCountBefore = [...windowListeners.values()].reduce((sum, list) => sum + list.length, 0);
  panel.onWristPivotButtonAction();
  assert.equal(panel.calibrationOpen, true, 'calibration wizard still opens');
  assert.equal(panel.mappingOpen, false, 'calibration never disturbs the mapping state');
  panel.onCalibrationCancelAction();
  assert.equal(panel.calibrationOpen, false);
  const windowListenerCountAfter = [...windowListeners.values()].reduce((sum, list) => sum + list.length, 0);
  assert.equal(windowListenerCountAfter, windowListenerCountBefore,
    'mapping open/close cycles add no window listeners');

  // ---- 12. Raycast coherence: clickable set matches the visible set ----
  panel._setActiveTab('control');
  {
    const visibleControl = panel.controlGroup.children.filter((child) =>
      child.getAttribute('visible') !== false && child.getAttribute('visible') !== 'false');
    assert.deepEqual(controlClickable(), visibleControl,
      'every visible Control row is clickable and no hidden row is');
  }
  panel.onControlSchemeButtonAction(); // Alternative -> Custom staged: display must not flip yet
  assert.equal(panel.mappingOpen, false, 'no modal before the authoritative message');
  assert.equal(panel.controlScheme, 'Alternative', 'no display flip before the authoritative message');
  confirmSchemeWithBindings('Custom', panel.controlBindings || lastSend()[8]);
  assert.equal(panel.mappingOpen, true);
  assert.equal(panel.mappingGroup.children.filter((child) => clickable(child)).length, 10,
    'only the 9 mapping rows plus Done are clickable while open');
  assert.equal(controlClickable().length, 0);
  assert.ok(raycaster.components.raycaster.refreshes > 0, 'modal transitions refresh raycasters');
  panel.onMappingDoneAction();

  // ---- 12b. Offline tap never freezes the rows (no pending state) ----
  {
    // Scheme tap while offline (modal closed): staged send warns/drops.
    const sendsBeforeOffline = settingsSends.length;
    const schemeBeforeOffline = panel.controlScheme;
    window.webSocketManager.isConnected = false;
    try {
      panel.onControlSchemeButtonAction();
      assert.equal(settingsSends.length, sendsBeforeOffline, 'offline tap sends nothing');
      assert.equal(panel.controlMappingPending, null, 'offline tap enters no pending state');
      assert.equal(panel._pendingOpenMappingOnCustom, false,
        'offline tap leaves no deferred Custom open');
      assert.equal(panel.controlScheme, schemeBeforeOffline, 'offline tap never flips the display');
      assert.ok(clickable(panel.controlSchemeButton), 'offline tap leaves the scheme row enabled');
      assert.ok(clickable(panel.editMappingButton), 'offline tap leaves the Edit row enabled');
    } finally {
      window.webSocketManager.isConnected = true;
    }
    // Mapping-row tap while offline (modal open): equally freeze-free.
    tap(panel.editMappingButton); // opens the editor, sends nothing
    assert.equal(panel.mappingOpen, true);
    window.webSocketManager.isConnected = false;
    try {
      const mappingSendsBefore = settingsSends.length;
      panel.onMappingInputAction('thumbstick_x');
      assert.equal(settingsSends.length, mappingSendsBefore, 'offline mapping tap sends nothing');
      assert.equal(panel.controlMappingPending, null, 'offline mapping tap enters no pending state');
      assert.ok(clickable(panel.mappingButtonByInput.thumbstick_x),
        'offline mapping tap leaves the mapping rows enabled');
    } finally {
      window.webSocketManager.isConnected = true;
    }
    panel.onMappingDoneAction();
    assert.equal(panel.mappingOpen, false);
    // Back online, taps stage + send exactly as before.
    const sendsBeforeOnline = settingsSends.length;
    tap(panel.controlSchemeButton);
    assert.equal(settingsSends.length, sendsBeforeOnline + 1, 'online tap sends again after recovery');
    assert.ok(panel.controlMappingPending !== null, 'online tap re-enters the pending state');
    confirmSchemeWithBindings(lastSend()[7], lastSend()[8]);
    panel.onMappingDoneAction();
  }

  // ---- 13. remove() detaches every new listener/handler ----
  const actionButtons = [
    panel.controlSchemeButton, panel.editMappingButton, panel.mappingDoneButton,
    ...panel.mappingRowButtons,
    panel.scaleButton, panel.triggerModeButton, panel.tabControlButton,
  ];
  const refreshesBeforeRemove = raycaster.components.raycaster.refreshes;
  panel.remove();
  for (const button of actionButtons) {
    assert.equal((button.listeners.get('button-action') || []).length, 0,
      'remove() detaches every websocket-panel action listener');
  }
  assert.equal(panel.controlMappingPending, null, 'remove() drops any pending mapping send');
  assert.equal((windowListeners.get('telerobot-runtime-settings') || []).length, 0);
  assert.equal((windowListeners.get('telerobot-runtime-settings-ack') || []).length, 0);
  assert.equal((windowListeners.get('telerobot-wrist-pivot-home-readiness') || []).length, 0);
  assert.equal((windowListeners.get('telerobot-recording-stop-requested') || []).length, 0);
  assert.equal(window.webSocketManager.datasetListeners.length, 0);
  assert.equal(root.children.length, 0, 'remove() removes the panel surface');
  assert.equal(panel.mappingOpen, false, 'remove() resets the modal flag');
  assert.ok(raycaster.components.raycaster.refreshes >= refreshesBeforeRemove);
}

main().then(
  () => { console.log('B7 Quest control mapping panel behavior passed'); },
  (error) => { console.error(error); console.error('B7 Quest control mapping panel behavior: FAILED'); process.exit(1); },
);
