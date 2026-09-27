/* B7 Phase D: Quest/WebXR configurable controller mapping panel UI.
 *
 * Behavioral fake-A-Frame test driving the REAL websocket-panel.js (plus the
 * REAL bindings.js resolver) in a Node vm — same harness pattern as the B4
 * panel suites. Covers: the Control Scheme row + its Standard -> Alternative
 * -> Custom -> Standard cycle through AUTHORITATIVE state/ack (taps never
 * flip the display optimistically; they stage a pending send that disables
 * the scheme/nav/mapping rows until the authoritative broadcast, a
 * connection change, or the watchdog recovers; confirming Custom never
 * auto-opens the editor); the single always-visible Custom Controller
 * Mapping nav row (the only mapping entry); the mapping sub-page (tabs stay
 * visible above a divider + gap and stay interactive, 6 input rows, full
 * compatible-list NON-DESTRUCTIVE cycling where a tap sets ONLY the tapped
 * row — the draft may transiently hold zero or multiple Clutches and
 * validation reports the blocking reason instead of auto-repairing,
 * verbatim seeding with no sanitization resets, exact status strings,
 * amber non-blocking warnings with Apply enabled, Apply gating while
 * invalid, Apply/Back, fallback status); requirement-13 contextual rows as
 * visible+disabled (Trigger) / hidden (Grip Speed); settings send gating
 * (absent pre-hydration); ack correction; remove() cleanup; raycast-target
 * coherence. There is no global Clutch selector: engage (Clutch) is an
 * ordinary action on eligible rows and the first holder row reads
 * "<base> — Clutch".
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
function draftBindings() { return { ...(panel._mappingDraft.bindings || {}) }; }
// Tap ONE mapping row: under the non-destructive UX the tap sets ONLY the
// tapped row, so the batch produces zero sends and zero pending state while
// EVERY other row stays byte-identical. Labels update immediately.
function tapRowOnce(input, expectedAction) {
  assert.ok(panel._mappingDraft, 'a local draft exists while the editor is open');
  const before = draftBindings();
  const sendsBefore = settingsSends.length;
  tap(panel.mappingButtonByInput[input]);
  assert.equal(settingsSends.length, sendsBefore, `tap on ${input} sends nothing`);
  assert.equal(panel.controlMappingPending, null, 'draft taps enter no pending state');
  for (const key of Object.keys(before)) {
    if (key === input) continue;
    assert.equal(panel._mappingDraft.bindings[key], before[key],
      `tap on ${input} leaves ${key} byte-identical (${before[key]})`);
  }
  if (expectedAction !== undefined) {
    assert.equal(panel._mappingDraft.bindings[input], expectedAction,
      `${input} steps to ${expectedAction}`);
  }
}
function mappingNotice() {
  return panel.mappingNoticeText.getAttribute('value');
}
function mappingStatus() {
  return panel.mappingStatusText.getAttribute('value');
}
function mappingStatusColor() {
  return panel.mappingStatusText.getAttribute('color');
}
function applyDisabled() {
  return panel.mappingApplyButton.components['vr-button'].data.disabled === true;
}
// Sweep every user-facing mapping string: no legacy transfer/draft wording
// and no raw input/action ids may remain anywhere in the sub-panel.
function assertNoLegacyWording(contextLabel) {
  assert.equal(panel.mappingClutchButton, undefined, 'no clutch selector button exists');
  assert.equal(typeof panel.onMappingClutchAction, 'undefined', 'no clutch selector handler exists');
  assert.equal(panel._clutchChoiceInputs, undefined, 'no clutch-choice helper remains');
  assert.equal(panel._mappingVisibleInputs, undefined, 'no analog-omission helper remains');
  assert.equal(panel._stickDirectionInputs, undefined, 'no stick-direction helper remains');
  const texts = [
    ...Object.keys(panel.mappingButtonByInput).map(mappingLabel),
    mappingNotice(), mappingStatus(),
  ];
  for (const text of texts) {
    for (const banned of ['Clutch moved', 'Draft scheme', 'Apply to send', 'Draft mapping',
        'Mapping valid', 'needs exactly one clutch', 'sanitized', 'Sanitized']) {
      assert.ok(!text.includes(banned), `${contextLabel}: no legacy wording "${banned}" in: ${text}`);
    }
    for (const raw of ['engage', 'gripper_analog', 'gripper_open', 'gripper_close',
        'wrist_roll_analog', 'wrist_roll_left', 'wrist_roll_right',
        'face_primary', 'face_secondary', 'thumbstick_x', 'thumbstick_y']) {
      assert.ok(!text.includes(raw), `${contextLabel}: no raw id "${raw}" in: ${text}`);
    }
  }
}
function draftEngageCount() {
  assert.ok(panel._mappingDraft, 'a local draft exists while the editor is open');
  return Object.values(panel._mappingDraft.bindings).filter((action) => action === 'engage').length;
}
// Commit the draft through the explicit Apply control: exactly one send +
// the pending state, editor closes. Returns the staged draft for confirm.
function applyDraft(expectedScheme) {
  const before = settingsSends.length;
  tap(panel.mappingApplyButton);
  assert.equal(settingsSends.length, before + 1, 'Apply sends exactly once');
  assert.ok(panel.controlMappingPending, 'Apply enters the pending state');
  assert.equal(panel.controlMappingPending.origin, 'mapping-apply');
  assert.equal(panel.mappingOpen, false, 'Apply closes the editor');
  assert.equal(lastSend()[6], expectedScheme || 'Custom', 'Apply sends the draft scheme');
  return lastSend()[7];
}
// Console.warn capture for the no-spam proof: draft edits must never emit
// the production 'invalid control bindings' fallback warning.
const invalidBindingWarnings = [];
const realConsoleWarn = console.warn;
console.warn = (...args) => {
  if (args.some((a) => typeof a === 'string' && /invalid control bindings/i.test(a))) {
    invalidBindingWarnings.push(args.map(String).join(' '));
  }
  return realConsoleWarn(...args);
};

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
  // The scheme row owns slot 8 (E1 adds the Wrist Roll Speed row to the
  // packed base rows) and the nav row packs one step below it. The compact
  // Control height also seats the E1 precision status line under the nav.
  assert.ok(Math.abs(yOf(panel.controlSchemeButton) - (0.090 - 7 * 0.070 - 1 * 0.080)) < 1e-9,
    'scheme owns slot 8 right after the packed base rows');
  assert.ok(Math.abs(panelHeight() - 1.15) < 1e-9,
    'Control compact height is 1.15 with the nav row, wrist row, and precision status');
  // ---- 1b. No Edit Mapping row: the nav row is the single mapping entry ----
  assert.equal(panel.editMappingButton, undefined, 'the old Custom-only Edit row is removed');
  assert.ok(!panel.controlRows.includes(undefined), 'no undefined entry joins the Control row set');
  assert.equal(typeof panel.onEditMappingAction, 'undefined', 'the Edit action handler is removed');
  // ---- 1c. Mapping nav row: always visible, opens the sub-page ----
  assert.equal(panel.mappingNavButton.parentNode, panel.controlGroup,
    'nav row lives on the Control page');
  assert.ok(panel.controlRows.includes(panel.mappingNavButton),
    'nav row joins the Control row set');
  assert.equal(panel.mappingNavButton.getAttribute('vr-button').text, 'Custom Controller Mapping  >');
  assert.equal(xOf(panel.mappingNavButton), 0, 'nav owns a full-width row at x=0');
  assert.ok(Math.abs(panel.mappingNavButton.getAttribute('vr-button').width - 0.86 * 0.78) < 1e-9,
    'nav uses the full button width');
  assert.ok(clickable(panel.mappingNavButton), 'nav is clickable on the Control tab');
  assert.ok(Math.abs(yOf(panel.mappingNavButton) - (yOf(panel.controlSchemeButton) - 0.080)) < 1e-9,
    'nav sits one packed step below the scheme row');
  // ---- 1d. No Teleoperation top title; status + tabs reclaim the band ----
  assert.equal(panel.panelTitleText, undefined, 'Teleoperation title entity removed');
  for (const child of panel.contentWrapper.children) {
    assert.ok(child.getAttribute('value') !== 'Teleoperation', 'no Teleoperation title text anywhere');
  }
  assert.ok(Math.abs(yOf(panel.statusText) - 0.335) < 1e-9, 'status row reclaims the title band');
  assert.ok(Math.abs(yOf(panel.tabControlButton) - 0.225) < 1e-9, 'tab strip reclaims the title band');

  // ---- 2. Authoritative cycle: tap stages + sends, display flips only on state ----
  const sendsBeforeCycle = settingsSends.length;
  tap(panel.controlSchemeButton); // Standard -> Alternative staged
  assert.equal(panel.controlScheme, 'Standard', 'no display flip before the authoritative message');
  assert.equal(schemeText(), 'Control Scheme: Standard');
  assert.equal(settingsSends.length, sendsBeforeCycle + 1, 'scheme tap sends immediately');
  assert.equal(lastSend()[6], 'Alternative', 'Alternative send carries control_scheme');
  assert.equal(lastSend()[7], undefined, 'no stored bindings yet, so control_bindings stays omitted');
  assert.equal(panel.mappingOpen, false, 'Alternative does not open the sub-page');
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
  // Alternative carries the analog gripper on thumbstick Y: the Trigger row
  // stays visible and enabled (generic any-holder rule) while keeping its
  // stored value.
  assert.equal(panel.triggerModeButton.getAttribute('visible'), true, 'Alternative keeps Trigger visible');
  assert.equal(panel.triggerModeButton.components['vr-button'].data.disabled, false,
    'Alternative enables Trigger (stick-Y analog holder)');
  assert.equal(panel.gripSpeedButton.getAttribute('visible'), true, 'Alternative keeps Grip Speed (stick-Y analog)');
  assert.equal(panel.gripperTriggerMode, 'Press Trigger to Open', 'excluded Trigger keeps its stored value');
  assert.ok(clickable(panel.triggerModeButton), 'enabled Trigger is a raycast target');

  // ---- 2b. Alternative -> Custom: staged, confirmed, nothing auto-opens ----
  // Built inside the vm realm (cloneBindings runs in-context) so the
  // strict deep-equal below compares like with like across realms.
  const alternativeSeed = Bindings.cloneBindings(Bindings.alternativeBindings());
  tap(panel.controlSchemeButton); // Alternative -> Custom staged
  assert.equal(panel.controlScheme, 'Alternative', 'no display flip before the authoritative message');
  assert.equal(schemeText(), 'Control Scheme: Alternative');
  assert.equal(lastSend()[6], 'Custom', 'Custom send carries control_scheme');
  assert.deepEqual(lastSend()[7], alternativeSeed,
    'fresh Custom seed is the Alternative mapping (fully compatible)');
  assert.ok(Bindings.validateBindings(lastSend()[7]).valid, 'the staged Custom seed validates');
  assert.equal(panel.controlBindings, null, 'staged draft does not touch the displayed bindings');
  assert.equal(panel.mappingOpen, false, 'nothing opens before the authoritative message');
  panel.onControlSchemeButtonAction(); // rapid tap while pending: ignored
  assert.equal(lastSend()[6], 'Custom', 'rapid tap sends no divergent draft');
  confirmSchemeWithBindings('Custom', lastSend()[7]);
  assert.equal(panel.controlScheme, 'Custom');
  assert.equal(schemeText(), 'Control Scheme: Custom');
  assert.equal(panel.mappingOpen, false, 'confirming Custom never auto-opens the editor (nav only)');
  assert.deepEqual(panel.controlBindings, alternativeSeed,
    'confirmed draft hydrates the displayed bindings');
  assert.ok(clickable(panel.controlSchemeButton), 'confirm recovers the scheme row (no modal owns it)');
  assert.ok(clickable(panel.mappingNavButton), 'the single nav row stays clickable under Custom');
  assert.ok(Math.abs(panelHeight() - 1.15) < 1e-9,
    'Custom compact height stays 1.15 with the enabled Trigger + nav rows (stick-Y analog shows Grip Speed)');

  // ---- 2c. Nav opens without cycling schemes ----
  {
    const sendsBeforeEdit = settingsSends.length;
    tap(panel.mappingNavButton);
    assert.equal(panel.mappingOpen, true, 'nav opens the mapping sub-page');
    assert.equal(panel.controlScheme, 'Custom', 'nav never cycles the scheme');
    assert.equal(settingsSends.length, sendsBeforeEdit, 'nav sends nothing');
    assert.equal(schemeText(), 'Control Scheme: Custom');
    panel.onMappingBackAction();
    assert.equal(panel.mappingOpen, false, 'Back closes the nav-opened sub-page');
    assert.equal(panel.controlScheme, 'Custom', 'Back keeps the Custom scheme');
  }

  // ---- 2d. Custom -> Standard through the authoritative path ----
  tap(panel.controlSchemeButton); // Custom -> Standard staged
  assert.equal(panel.controlScheme, 'Custom', 'no display flip before the authoritative message');
  confirmScheme('Standard');
  assert.equal(panel.controlScheme, 'Standard');
  assert.equal(schemeText(), 'Control Scheme: Standard');
  assert.equal(panel.mappingOpen, false, 'leaving Custom opens no sub-page');
  assert.equal(panel.triggerModeButton.getAttribute('visible'), true, 'Standard keeps the Trigger row visible');
  assert.equal(panel.triggerModeButton.components['vr-button'].data.disabled, false,
    'Standard (analog) re-enables Trigger');
  assert.ok(clickable(panel.triggerModeButton), 'Standard Trigger is clickable again');
  assert.equal(panel.gripSpeedButton.getAttribute('visible'), true, 'Standard restores Grip Speed');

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
  confirmSchemeWithBindings('Custom', lastSend()[7]);
  assert.equal(panel.controlScheme, 'Custom');
  assert.equal(panel.mappingOpen, false, 'post-watchdog confirm still never auto-opens');
  panel.onMappingBackAction();
  assert.equal(panel.mappingOpen, false);

  // ---- 3. Sub-page interactivity: rows + Apply + Back + LIVE tabs ----
  tap(panel.mappingNavButton); // Custom editor via nav (no scheme cycling)
  assert.equal(panel.mappingOpen, true);
  for (const button of [...panel.controlRows, ...panel.generalRows, ...panel.recordingRows]) {
    assert.equal(clickable(button), false,
      `mapping exclusivity removes ${button.getAttribute('vr-button').text}`);
  }
  assert.equal(panel.mappingRowButtons.length, 6, 'one button per supported input is created');
  assertNoLegacyWording('open');
  for (const button of [...panel.mappingRowButtons,
      panel.mappingApplyButton, panel.mappingBackButton,
      panel.tabControlButton, panel.tabGeneralButton, panel.tabRecordingButton]) {
    assert.equal(clickable(button), true, 'mapping rows, Apply, Back and the tab strip stay clickable while open');
  }
  for (const input of panel.mappingInputOrder) {
    assert.equal(panel.mappingButtonByInput[input].getAttribute('visible'), true,
      `${input} row is visible in the Custom editor`);
  }

  // ---- 4. Six visible rows in order with the seeded Alternative labels ----
  // The first row holding engage carries the "— Clutch" suffix; every other
  // row reads "<base>: <action>". All 6 rows show in every draft.
  const expectedOrder = ['grip', 'trigger', 'face_primary', 'face_secondary',
    'thumbstick_y', 'thumbstick_x'];
  // Spread into the test realm: the panel array carries the vm realm prototype.
  assert.deepEqual([...panel.mappingInputOrder], expectedOrder);
  panel.mappingInputOrder.forEach((input, index) => {
    assert.equal(panel.mappingRowButtons[index], panel.mappingButtonByInput[input],
      `row ${index} is the ${input} input`);
  });
  assert.equal(mappingLabel('grip'), 'Grip — Clutch');
  assert.equal(mappingLabel('trigger'), 'Trigger: Precision Mode');
  assert.equal(mappingLabel('face_primary'), 'A / X: Wrist Roll Right');
  assert.equal(mappingLabel('face_secondary'), 'B / Y: Wrist Roll Left');
  assert.equal(mappingLabel('thumbstick_y'), 'Thumbstick Up / Down: Gripper Analog');
  assert.equal(mappingLabel('thumbstick_x'), 'Thumbstick Left / Right: None');
  assert.deepEqual(Object.keys(panel._mappingDraft.bindings).sort(), [...expectedOrder].sort(),
    'the draft carries exactly the 6 keys');
  assert.deepEqual(panel._mappingDraft.bindings, alternativeSeed,
    'verbatim seed matches the applied map with no resets');
  // Every row is a raycast target and a pending target in every draft.
  for (const input of expectedOrder) {
    assert.ok(clickable(panel.mappingButtonByInput[input]),
      `${input} row is a raycast target`);
    assert.ok(panel._mappingPendingTargets().includes(panel.mappingButtonByInput[input]),
      `${input} row is a pending target`);
  }
  assertNoLegacyWording('seeded rows');
  assert.equal(panel.mappingTitleText.getAttribute('value'), 'Custom Controller Mapping');
  assert.equal(mappingStatus(), 'No unsaved changes',
    'pristine valid draft is quiet');
  assert.equal(mappingStatusColor(), '#b0bec5', 'quiet status uses the neutral color');
  assert.equal(mappingNotice(), '', 'no warning line on a pristine compatible open');
  assert.equal(panel.mappingNoticeText.getAttribute('visible'), false, 'empty warning line hides');
  assert.equal(applyDisabled(), false, 'Apply is enabled on a pristine valid draft');
  assert.ok(clickable(panel.mappingApplyButton), 'Apply is a raycast target on a valid draft');
  // User-facing status/notice text layout: bounded width, wrapping, anchor.
  for (const [entity, label] of [
    [panel.mappingNoticeText, 'notice'], [panel.mappingStatusText, 'status'],
  ]) {
    assert.ok(Math.abs(Number(entity.getAttribute('width')) - 0.86 * 0.92) < 1e-9,
      `${label} uses the bounded 0.7912 text width`);
    assert.equal(entity.getAttribute('wrap-count'), '38', `${label} wraps at the shared count`);
    assert.equal(entity.getAttribute('anchor'), 'center', `${label} stays centered`);
    assert.equal(entity.getAttribute('baseline'), 'center', `${label} keeps the centered baseline`);
  }
  assert.equal(panel.mappingNoticeText.getAttribute('color'), '#FFE082', 'warning line is amber');
  // Title / tabs gap: the tab strip stays visible above the sub-page with a
  // divider + clear vertical gap before the mapping title.
  assert.ok(panel.mappingDivider, 'a divider separates the tabs from the mapping title');
  assert.equal(panel.mappingDivider.tagName, 'a-box', 'the divider is a plain non-interactive box');
  assert.ok(!clickable(panel.mappingDivider), 'the divider is never a raycast target');
  assert.ok(Math.abs(Number(panel.mappingDivider.getAttribute('width')) - 0.86 * 0.9) < 1e-9,
    'the divider spans the content width');
  assert.ok(Math.abs(yOf(panel.mappingDivider) - 0.14) < 1e-9, 'the divider owns its seat');
  assert.ok(Math.abs(yOf(panel.mappingTitleText) - 0.08) < 1e-9, 'the mapping title owns its seat');
  assert.ok(yOf(panel.tabControlButton) > yOf(panel.mappingDivider)
    && yOf(panel.mappingDivider) > yOf(panel.mappingTitleText),
    'tabs sit above the divider and the divider sits above the title');
  assert.ok(yOf(panel.tabControlButton) - yOf(panel.mappingTitleText) >= 0.14,
    'a clear vertical gap separates the tabs from the mapping title');
  // Modal geometry: divider / title / 6 rows / warning / status / Apply / back.
  // All 6 rows lay out at the standard cadence from the top input seat,
  // so the warning/status/Apply/back seats are fixed for single-line text
  // with dynamic reservation below the ACTUAL last text row.
  {
    const height = panelHeight();
    const visibleMappingRows = panel.mappingRowButtons.filter((button) =>
      button.getAttribute('visible') !== false && button.getAttribute('visible') !== 'false');
    assert.equal(visibleMappingRows.length, 6, 'Custom editor lays out 6 visible rows');
    for (const entity of [...visibleMappingRows,
        panel.mappingApplyButton, panel.mappingBackButton,
        panel.mappingTitleText, panel.mappingDivider, panel.mappingNoticeText, panel.mappingStatusText]) {
      const worldY = Number(panel.panel.getAttribute('position').split(' ')[1])
        + Number(panel.contentWrapper.getAttribute('position').split(' ')[1]) + yOf(entity);
      assert.ok(worldY - 0.033 >= (panel.topAnchor - height) - 1e-9
        && worldY + 0.033 <= panel.topAnchor + 1e-9, 'mapping content stays inside the fitted panel');
      assert.ok(Math.abs(xOf(entity)) + 0.86 * 0.78 / 2 <= 0.86 / 2 + 1e-9 || entity.tagName === 'a-text',
        'mapping rows stay inside the panel width');
    }
    assert.ok(Math.abs(yOf(visibleMappingRows[0]) - (0.015)) < 1e-9, 'inputs start at the top input seat');
    for (let i = 1; i < visibleMappingRows.length; i++) {
      assert.ok(Math.abs((yOf(visibleMappingRows[i - 1]) - yOf(visibleMappingRows[i])) - 0.080) < 1e-9,
        'mapping rows use the standard rowStep cadence');
    }
    for (let i = 0; i < visibleMappingRows.length - 1; i++) {
      assert.ok(yOf(visibleMappingRows[i]) - yOf(visibleMappingRows[i + 1]) >= 0.066 + 0.01,
        'mapping rows never overlap');
    }
    assert.ok(Math.abs(yOf(panel.mappingNoticeText) - (-0.465)) < 1e-9, 'warning sits below the rows');
    assert.ok(Math.abs(yOf(panel.mappingStatusText) - (-0.545)) < 1e-9, 'status sits below the warning');
    assert.ok(Math.abs(yOf(panel.mappingApplyButton) - (-0.625)) < 1e-9, 'Apply owns its row');
    assert.ok(Math.abs(yOf(panel.mappingBackButton) - (-0.705)) < 1e-9, 'back sits below Apply');
  }

  // ---- 5. Row compat lists come straight from the production table ----
  // Grip/Trigger/faces carry engage as an ordinary action; the thumbstick
  // axes carry the analog actions plus precision (never engage, never
  // digital gripper/roll).
  assert.deepEqual([...Bindings.COMPATIBILITY.grip],
    ['none', 'engage', 'gripper_analog', 'precision_toggle']);
  assert.deepEqual([...Bindings.COMPATIBILITY.trigger],
    ['none', 'engage', 'gripper_analog', 'precision_toggle']);
  assert.deepEqual([...Bindings.COMPATIBILITY.face_primary],
    ['none', 'engage', 'gripper_open', 'gripper_close', 'wrist_roll_left', 'wrist_roll_right',
     'precision_toggle']);
  assert.deepEqual([...Bindings.COMPATIBILITY.thumbstick_y],
    ['none', 'gripper_analog', 'wrist_roll_analog', 'precision_toggle']);
  assert.deepEqual([...panel._compatibleActionsFor('grip')],
    [...Bindings.COMPATIBILITY.grip], 'rows cycle the full compat list');
  assert.deepEqual([...panel._compatibleActionsFor('thumbstick_x')],
    [...Bindings.COMPATIBILITY.thumbstick_x]);
  assertNoLegacyWording('compat lists');

  // ---- 5w. NON-DESTRUCTIVE cycling walk: every tap moves ONLY the tapped row ----
  // From the Alternative seed each intermediate state below asserts ALL other
  // rows byte-identical, zero sends, and no pending state. The walk passes
  // through two-Clutch (red block, Apply disabled) and zero-Clutch states,
  // gripper/roll warnings, and ends on a valid dirty draft.
  // S0: grip=engage, trigger=precision_toggle, fp=roll-right, fs=roll-left,
  // ty=gripper_analog, tx=none.
  tapRowOnce('trigger', 'none'); // S1a: precision -> none (single clutch on grip)
  assert.equal(mappingLabel('trigger'), 'Trigger: None');
  assert.equal(draftEngageCount(), 1, 'precision cleared, clutch stays on grip');
  assert.equal(mappingNotice(), '', 'single analog holder never warns');
  assert.equal(mappingStatus(), 'Unsaved changes — Apply to save');
  assert.equal(applyDisabled(), false);
  tapRowOnce('trigger', 'engage'); // S1b: two Clutches (grip + trigger)
  assert.equal(draftEngageCount(), 2, 'non-destructive tap keeps the previous holder');
  assert.equal(panel._mappingDraft.bindings.grip, 'engage', 'previous holder untouched');
  assert.equal(mappingLabel('grip'), 'Grip — Clutch', 'first holder keeps the suffix');
  assert.equal(mappingLabel('trigger'), 'Trigger: Clutch', 'second holder reads the plain action label');
  assert.equal(mappingStatus(), 'Clutch is assigned to multiple controls');
  assert.equal(mappingStatusColor(), '#EF9A9A', 'blocking status is red');
  assert.equal(mappingNotice(), '', 'no warning alongside the two-Clutch block');
  assert.equal(applyDisabled(), true, 'Apply is disabled while invalid');
  assert.ok(!clickable(panel.mappingApplyButton), 'disabled Apply is not a raycast target');
  assert.ok(clickable(panel.mappingButtonByInput.trigger), 'rows stay live so the draft can be repaired');
  assertNoLegacyWording('two-Clutch block');
  {
    const sendsBefore = settingsSends.length;
    panel.onMappingApplyAction(); // invalid Apply: direct call, no raycast target
    assert.equal(settingsSends.length, sendsBefore, 'invalid Apply sends nothing');
    assert.equal(panel.mappingOpen, true, 'invalid Apply stays in the editor');
    assert.equal(panel.controlMappingPending, null, 'invalid Apply enters no pending state');
  }
  tapRowOnce('grip', 'gripper_analog'); // S2: clutch=trigger; duplicate analog holders
  assert.equal(draftEngageCount(), 1, 'exactly one clutch again');
  assert.equal(mappingLabel('trigger'), 'Trigger — Clutch', 'suffix follows the single holder');
  assert.equal(mappingLabel('grip'), 'Grip: Gripper Analog');
  assert.equal(mappingNotice(), 'Warning: Gripper Analog is mapped to multiple controls');
  assert.equal(mappingStatus(), 'Unsaved changes — Apply to save');
  assert.equal(mappingStatusColor(), '#FFE082', 'dirty-valid status is amber');
  assert.equal(applyDisabled(), false, 'Apply stays enabled alongside warnings');
  assert.ok(clickable(panel.mappingApplyButton), 'Apply stays a raycast target alongside warnings');
  assertNoLegacyWording('gripper duplicate warning');
  tapRowOnce('grip', 'precision_toggle'); // S3: precision cycles on the grip row
  assert.equal(mappingLabel('grip'), 'Grip: Precision Mode');
  assert.equal(draftEngageCount(), 1);
  assert.equal(mappingNotice(), '', 'single analog holder never warns');
  assert.equal(mappingStatus(), 'Unsaved changes — Apply to save');
  assert.equal(applyDisabled(), false);
  tapRowOnce('grip', 'none'); // S3b: warnings clear
  assert.equal(draftEngageCount(), 1);
  assert.equal(mappingNotice(), '', 'warnings clear when the mix is gone');
  assert.equal(mappingStatus(), 'Unsaved changes — Apply to save');
  assert.equal(applyDisabled(), false);
  tapRowOnce('face_secondary', 'wrist_roll_right'); // S4: left -> right (matches fp)
  assert.equal(mappingLabel('face_secondary'), 'B / Y: Wrist Roll Right');
  assert.equal(draftEngageCount(), 1, 'cycling another row keeps the clutch');
  assert.equal(mappingNotice(), 'Warning: Wrist Roll Right is mapped to multiple controls',
    'matching digitals warn as duplicates');
  assert.equal(mappingStatus(), 'Unsaved changes — Apply to save');
  assert.equal(applyDisabled(), false);
  tapRowOnce('face_secondary', 'precision_toggle'); // S4b: right -> precision
  assert.equal(mappingLabel('face_secondary'), 'B / Y: Precision Mode');
  assert.equal(mappingNotice(), '', 'single digital never warns');
  tapRowOnce('face_secondary', 'none'); // S4c: back to none
  assert.equal(mappingLabel('face_secondary'), 'B / Y: None');
  assert.equal(mappingNotice(), '');
  assert.equal(draftEngageCount(), 1);
  tapRowOnce('thumbstick_x', 'gripper_analog'); // S5: duplicate gripper holders (ty + tx)
  assert.equal(mappingLabel('thumbstick_x'), 'Thumbstick Left / Right: Gripper Analog');
  assert.equal(mappingNotice(), 'Warning: Gripper Analog is mapped to multiple controls');
  assert.equal(draftEngageCount(), 1);
  assert.equal(applyDisabled(), false);
  tapRowOnce('thumbstick_x', 'wrist_roll_analog'); // S6: roll mix (analog tx + digitals)
  assert.equal(mappingLabel('thumbstick_x'), 'Thumbstick Left / Right: Wrist Roll Analog');
  assert.equal(mappingNotice(), 'Warning: Wrist Roll has both analog and button controls');
  assert.equal(draftEngageCount(), 1);
  assert.equal(applyDisabled(), false, 'Apply stays enabled alongside the roll warning');
  assertNoLegacyWording('roll mix warning');
  tapRowOnce('thumbstick_x', 'precision_toggle'); // S7: precision cycles on the axis row
  assert.equal(mappingLabel('thumbstick_x'), 'Thumbstick Left / Right: Precision Mode');
  assert.equal(mappingNotice(), '');
  assert.equal(draftEngageCount(), 1);
  tapRowOnce('thumbstick_x', 'none'); // S8: back to the seed value
  assert.equal(mappingLabel('thumbstick_x'), 'Thumbstick Left / Right: None');
  assert.equal(mappingNotice(), '');
  assert.equal(draftEngageCount(), 1);
  tapRowOnce('grip', 'engage'); // S9: clutch=grip; two Clutches (grip + trigger)
  assert.equal(draftEngageCount(), 2);
  assert.equal(mappingLabel('grip'), 'Grip — Clutch', 'first holder keeps the suffix');
  assert.equal(mappingLabel('trigger'), 'Trigger: Clutch');
  assert.equal(mappingStatus(), 'Clutch is assigned to multiple controls');
  assert.equal(mappingStatusColor(), '#EF9A9A');
  assert.equal(applyDisabled(), true, 'Apply is disabled on the second two-Clutch state');
  assertNoLegacyWording('second two-Clutch block');
  {
    const sendsBefore = settingsSends.length;
    panel.onMappingApplyAction();
    assert.equal(settingsSends.length, sendsBefore, 'second invalid Apply sends nothing');
    assert.equal(panel.mappingOpen, true, 'second invalid Apply stays in the editor');
    assert.equal(panel.controlMappingPending, null);
  }
  tapRowOnce('trigger', 'gripper_analog'); // S10: clutch=grip; duplicate analog (trigger + ty)
  assert.equal(draftEngageCount(), 1);
  assert.equal(mappingLabel('trigger'), 'Trigger: Gripper Analog');
  assert.equal(mappingNotice(), 'Warning: Gripper Analog is mapped to multiple controls');
  assert.equal(mappingStatus(), 'Unsaved changes — Apply to save');
  assert.equal(applyDisabled(), false);
  tapRowOnce('trigger', 'precision_toggle'); // S10b: single holder again
  assert.equal(mappingLabel('trigger'), 'Trigger: Precision Mode');
  assert.equal(mappingNotice(), '');
  tapRowOnce('trigger', 'none'); // S10c: warnings clear
  assert.equal(mappingNotice(), '');
  assert.equal(draftEngageCount(), 1);
  tapRowOnce('grip', 'gripper_analog'); // S11: ZERO clutches + duplicate analog
  assert.equal(draftEngageCount(), 0, 'holder cycled away: zero clutches');
  assert.equal(mappingNotice(), 'Warning: Gripper Analog is mapped to multiple controls',
    'duplicate warning still shows while blocked');
  assert.equal(mappingStatus(), 'Choose one Clutch before applying');
  assert.equal(mappingStatusColor(), '#EF9A9A', 'zero-Clutch block is red');
  assert.equal(applyDisabled(), true, 'Apply is disabled with zero clutches');
  assertNoLegacyWording('zero-Clutch block');
  {
    const sendsBefore = settingsSends.length;
    panel.onMappingApplyAction();
    assert.equal(settingsSends.length, sendsBefore, 'zero-Clutch Apply sends nothing');
    assert.equal(panel.mappingOpen, true, 'zero-Clutch Apply stays in the editor');
    assert.equal(panel.controlMappingPending, null);
  }
  tapRowOnce('grip', 'precision_toggle'); // S12: still zero; single holder
  assert.equal(draftEngageCount(), 0);
  assert.equal(mappingLabel('grip'), 'Grip: Precision Mode');
  assert.equal(mappingNotice(), '');
  assert.equal(mappingStatus(), 'Choose one Clutch before applying');
  assert.equal(applyDisabled(), true);
  tapRowOnce('grip', 'none'); // S13: still zero
  assert.equal(draftEngageCount(), 0);
  assert.equal(mappingNotice(), '');
  tapRowOnce('grip', 'engage'); // S14: clutch=grip; valid dirty draft
  assert.equal(draftEngageCount(), 1);
  assert.equal(mappingLabel('grip'), 'Grip — Clutch');
  assert.equal(mappingNotice(), '', 'valid repair clears warnings');
  assert.equal(mappingStatus(), 'Unsaved changes — Apply to save');
  assert.equal(applyDisabled(), false);
  assert.ok(clickable(panel.mappingApplyButton), 'repaired Apply is a raycast target again');
  // Open+Close pair silence, from the repaired draft
  // {grip:engage, trigger:none, fp:right, fs:none, ty:gripper_analog, tx:none}.
  tapRowOnce('thumbstick_y', 'wrist_roll_analog'); // analog gripper away; roll mix appears
  assert.equal(mappingNotice(), 'Warning: Wrist Roll has both analog and button controls');
  tapRowOnce('thumbstick_y', 'precision_toggle'); // no analog anywhere
  assert.equal(mappingLabel('thumbstick_y'), 'Thumbstick Up / Down: Precision Mode');
  assert.equal(mappingNotice(), '');
  tapRowOnce('face_primary', 'precision_toggle'); // right -> precision (matches ty)
  assert.equal(mappingLabel('face_primary'), 'A / X: Precision Mode');
  assert.equal(draftEngageCount(), 1);
  assert.equal(mappingNotice(), 'Warning: Precision Mode is mapped to multiple controls',
    'duplicate precision warns like any duplicated action');
  tapRowOnce('face_primary', 'none');
  assert.equal(mappingLabel('face_primary'), 'A / X: None');
  tapRowOnce('face_primary', 'engage'); // two Clutches (grip + fp)
  assert.equal(draftEngageCount(), 2);
  assert.equal(mappingStatus(), 'Clutch is assigned to multiple controls');
  tapRowOnce('face_primary', 'gripper_open'); // clutch=grip; single digital
  assert.equal(draftEngageCount(), 1);
  assert.equal(mappingLabel('face_primary'), 'A / X: Gripper Open');
  assert.equal(mappingNotice(), '', 'single digital never warns');
  assert.equal(mappingStatus(), 'Unsaved changes — Apply to save');
  tapRowOnce('face_secondary', 'engage'); // none -> engage: two Clutches (grip + fs)
  assert.equal(draftEngageCount(), 2);
  assert.equal(mappingLabel('face_secondary'), 'B / Y: Clutch');
  assert.equal(mappingStatus(), 'Clutch is assigned to multiple controls');
  assert.equal(applyDisabled(), true, 'Apply is disabled on the third two-Clutch state');
  assertNoLegacyWording('third two-Clutch block');
  {
    const sendsBefore = settingsSends.length;
    panel.onMappingApplyAction();
    assert.equal(settingsSends.length, sendsBefore, 'third invalid Apply sends nothing');
    assert.equal(panel.mappingOpen, true);
    assert.equal(panel.controlMappingPending, null);
  }
  tapRowOnce('face_secondary', 'gripper_open'); // duplicate open + clutch=grip
  assert.equal(mappingLabel('face_secondary'), 'B / Y: Gripper Open');
  assert.equal(draftEngageCount(), 1);
  assert.equal(mappingNotice(), 'Warning: Gripper Open is mapped to multiple controls',
    'duplicate open warns while valid');
  assert.equal(applyDisabled(), false, 'duplicate warning does not block Apply');
  tapRowOnce('face_secondary', 'gripper_close'); // open+close pair, no analog: silent
  assert.equal(draftEngageCount(), 1);
  assert.equal(mappingLabel('face_secondary'), 'B / Y: Gripper Close');
  assert.equal(mappingNotice(), '', 'complementary Open+Close pair stays silent');
  assert.equal(mappingStatus(), 'Unsaved changes — Apply to save');
  assert.equal(applyDisabled(), false);
  assert.ok(clickable(panel.mappingApplyButton), 'final Apply is a raycast target');
  assert.ok(Bindings.validateBindings(panel._mappingDraft.bindings).valid,
    'walked draft validates');
  assertNoLegacyWording('walked draft');
  assert.equal(JSON.stringify(panel.controlBindings), JSON.stringify(alternativeSeed),
    'applied mapping untouched by the non-destructive walk');
  // No user-facing string may use legacy transfer/draft wording or render
  // raw ids: concise labels only.
  for (const text of [mappingNotice(), mappingStatus()]) {
    assert.ok(text.length <= 64, `concise user-facing text: ${text}`);
  }

  // ---- 5e. Grip never offers Grip Open/Close (string/action sweep) ----
  // The grip row cycles None -> Clutch -> Gripper Analog -> Precision Mode
  // -> None: the compat list carries analog + precision (not open/close)
  // and no user-facing grip row/label ever offers the removed digital
  // gripper actions.
  {
    const gripOptions = [...panel._compatibleActionsFor('grip')];
    assert.deepEqual(gripOptions, ['none', 'engage', 'gripper_analog', 'precision_toggle'],
      'grip row offers exactly None/Clutch/Gripper Analog/Precision Mode');
    assert.ok(!gripOptions.includes('gripper_open'), 'grip never offers Gripper Open');
    assert.ok(!gripOptions.includes('gripper_close'), 'grip never offers Gripper Close');
    assert.equal(Bindings.isCompatible('grip', 'gripper_open'), false,
      'gripper_open rejected on grip');
    assert.equal(Bindings.isCompatible('grip', 'gripper_close'), false,
      'gripper_close rejected on grip');
    assert.equal(Bindings.isCompatible('grip', 'gripper_analog'), true,
      'gripper_analog accepted on grip');
    assert.equal(Bindings.isCompatible('grip', 'precision_toggle'), true,
      'precision_toggle accepted on grip');
    for (const label of [mappingLabel('grip'), mappingNotice(), mappingStatus()]) {
      assert.ok(!label.includes('Gripper Open'), `no Grip Open wording: ${label}`);
      assert.ok(!label.includes('Gripper Close'), `no Grip Close wording: ${label}`);
    }
  }
  // Axis rows can never take the clutch: a full cycle never shows engage and
  // every step leaves all other rows byte-identical. (The walked draft left
  // ty on precision, so the cycle runs precision -> none -> analog ->
  // roll -> precision.)
  {
    const sendsBefore = settingsSends.length;
    tapRowOnce('thumbstick_y', 'none'); // precision_toggle -> none
    assert.equal(mappingLabel('thumbstick_y'), 'Thumbstick Up / Down: None');
    assert.equal(mappingNotice(), '', 'open+close pair stays silent without analog');
    tapRowOnce('thumbstick_y', 'gripper_analog'); // none -> gripper_analog
    assert.equal(mappingLabel('thumbstick_y'), 'Thumbstick Up / Down: Gripper Analog');
    assert.equal(mappingNotice(), 'Warning: Gripper has both analog and button controls',
      'axis analog joins the gripper mix warning');
    tapRowOnce('thumbstick_y', 'wrist_roll_analog'); // gripper_analog -> wrist_roll_analog
    assert.equal(mappingLabel('thumbstick_y'), 'Thumbstick Up / Down: Wrist Roll Analog');
    assert.equal(mappingNotice(), '', 'no roll digitals present, so no roll warning');
    tapRowOnce('thumbstick_y', 'precision_toggle'); // wrist_roll_analog -> precision (never engage)
    assert.equal(mappingLabel('thumbstick_y'), 'Thumbstick Up / Down: Precision Mode');
    assert.equal(draftEngageCount(), 1, 'axis cycling never moves the clutch');
    assert.equal(mappingLabel('grip'), 'Grip — Clutch');
    assert.equal(mappingNotice(), '', 'axis warnings clear at the end of the cycle');
    assert.equal(settingsSends.length, sendsBefore, 'axis taps send nothing');
    assertNoLegacyWording('axis cycle');
  }
  // Back out of the walked draft without applying: the applied labels return
  // (the Apply-once path below redoes the walk result deterministically).
  panel.onMappingBackAction();
  assert.equal(panel.mappingOpen, false, 'Back closes after the walk');
  assert.equal(panel._mappingDraft, null, 'Back discards the walked draft');
  // No fallback warning spam from editing: nothing above touched the resolver.
  assert.equal(invalidBindingWarnings.length, 0,
    'draft edits emit zero invalid-bindings warnings');

  // ---- 6. Gripper context rows derive from the EFFECTIVE applied map ----
  // The Alternative effective map carries gripper_analog on thumbstick Y,
  // so Trigger stays visible and enabled while Grip Speed stays — and the
  // whole draft walk above changed neither.
  assert.equal(panel.triggerModeButton.getAttribute('visible'), true, 'analog map keeps Trigger visible');
  assert.equal(panel.triggerModeButton.components['vr-button'].data.disabled, false,
    'analog map enables Trigger');
  assert.equal(panel.gripSpeedButton.getAttribute('visible'), true, 'Alternative map keeps Grip Speed');
  assert.deepEqual(panel._effectiveControlBindings(), alternativeSeed,
    'effective applied map unchanged by draft edits');
  // Gripper-context analog detection is a generic value scan: a grip-held
  // gripper_analog counts exactly like any other holder (Trigger enabled,
  // Grip Speed shown). Probed without touching the authoritative display.
  {
    const savedBindings = panel.controlBindings;
    const savedScheme = panel.controlScheme;
    panel.controlScheme = 'Custom';
    panel.controlBindings = {
      grip: 'gripper_analog', trigger: 'none', face_primary: 'engage',
      face_secondary: 'none', thumbstick_y: 'none', thumbstick_x: 'none',
    };
    assert.ok(Bindings.validateBindings(panel.controlBindings).valid,
      'grip-analog probe map validates');
    panel.updateControlControls();
    assert.equal(panel.triggerModeButton.getAttribute('visible'), true,
      'grip-held analog keeps Trigger visible');
    assert.equal(panel.triggerModeButton.components['vr-button'].data.disabled, false,
      'grip-held analog enables Trigger');
    // (No clickable check here: the mapping editor is closed by the walk
    // Back above, and Control rows are clickable again on the Control tab —
    // the probe only checks visibility/disabled state.)
    assert.equal(panel.gripSpeedButton.getAttribute('visible'), true,
      'grip-held analog keeps Grip Speed');
    panel.controlBindings = savedBindings;
    panel.controlScheme = savedScheme;
    panel.updateControlControls();
    assert.deepEqual(panel._effectiveControlBindings(), alternativeSeed,
      'probe restores the applied map');
    assert.equal(panel.triggerModeButton.components['vr-button'].data.disabled, false,
      'restore re-enables Trigger for the analog map');
  }

  // ---- 7. Valid Apply sends exactly once; brief "Mapping applied" ----
  // Build a valid dirty draft deterministically from the Alternative seed
  // and commit through the explicit Apply control: exactly ONE
  // runtime_settings packet through the existing pending/ack/watchdog
  // protocol. The authoritative echo then adopts the applied values and
  // the closed status briefly reads "Mapping applied".
  {
    tap(panel.mappingNavButton);
    assert.equal(panel.mappingOpen, true, 'nav reopens for the Apply');
    assert.equal(mappingStatus(), 'No unsaved changes', 'reopen re-seeds pristine');
    tapRowOnce('trigger', 'none'); // seed precision -> none (keeps later taps single-holder)
    assert.equal(mappingLabel('trigger'), 'Trigger: None');
    assert.equal(draftEngageCount(), 1, 'clutch stays on grip');
    assert.equal(mappingNotice(), '', 'single analog holder never warns');
    tapRowOnce('face_secondary', 'wrist_roll_right'); // seed roll-left -> roll-right (matches fp)
    assert.equal(mappingLabel('face_secondary'), 'B / Y: Wrist Roll Right');
    assert.equal(mappingNotice(), 'Warning: Wrist Roll Right is mapped to multiple controls',
      'matching seed digitals warn as duplicates');
    tapRowOnce('face_secondary', 'precision_toggle'); // roll-right -> precision
    assert.equal(mappingLabel('face_secondary'), 'B / Y: Precision Mode');
    tapRowOnce('face_secondary', 'none');
    assert.equal(mappingLabel('face_secondary'), 'B / Y: None');
    tapRowOnce('face_secondary', 'engage'); // none -> engage: two Clutches (grip + fs)
    assert.equal(draftEngageCount(), 2, 'two clutches block');
    assert.equal(mappingStatus(), 'Clutch is assigned to multiple controls');
    assert.equal(applyDisabled(), true);
    tapRowOnce('face_secondary', 'gripper_open'); // engage -> open: repaired
    assert.equal(mappingLabel('face_secondary'), 'B / Y: Gripper Open');
    assert.equal(draftEngageCount(), 1, 'clutch home on grip again');
    assert.equal(mappingNotice(), 'Warning: Gripper has both analog and button controls',
      'analog stick-Y plus digital open warns');
    tapRowOnce('grip', 'gripper_analog'); // engage -> analog: zero clutches
    assert.equal(mappingStatus(), 'Choose one Clutch before applying');
    tapRowOnce('grip', 'precision_toggle'); // analog -> precision: still zero
    assert.equal(mappingLabel('grip'), 'Grip: Precision Mode');
    assert.equal(mappingStatus(), 'Choose one Clutch before applying');
    tapRowOnce('grip', 'none'); // precision -> none: still zero
    assert.equal(mappingStatus(), 'Choose one Clutch before applying');
    tapRowOnce('grip', 'engage'); // none -> engage: repaired
    assert.equal(mappingLabel('grip'), 'Grip — Clutch');
    assert.equal(mappingStatus(), 'Unsaved changes — Apply to save');
    tapRowOnce('thumbstick_y', 'wrist_roll_analog'); // analog gripper away; roll mix appears
    assert.equal(mappingLabel('thumbstick_y'), 'Thumbstick Up / Down: Wrist Roll Analog');
    assert.equal(mappingNotice(), 'Warning: Wrist Roll has both analog and button controls');
    tapRowOnce('thumbstick_y', 'precision_toggle'); // no analog anywhere: quiet final draft
    assert.equal(mappingLabel('thumbstick_y'), 'Thumbstick Up / Down: Precision Mode');
    assert.equal(mappingNotice(), '', 'final draft carries no warnings');
    assertNoLegacyWording('pre-Apply draft');
    const draftBefore = JSON.parse(JSON.stringify(panel._mappingDraft.bindings));
    const staged = applyDraft();
    assert.equal(JSON.stringify(staged), JSON.stringify(draftBefore),
      'Apply sends the full local draft');
    assert.deepEqual(panel.controlBindings, alternativeSeed,
      'display still shows the old applied map until authority arrives');
    confirmBindings(staged);
    assert.equal(panel.controlMappingPending, null, 'authoritative echo clears the pending send');
    assert.equal(JSON.stringify(panel.controlBindings), JSON.stringify(draftBefore),
      'echo adopts the applied draft');
    assert.equal(engageCount(), 1, 'applied draft keeps exactly one engage');
    assert.equal(mappingStatus(), 'Mapping applied', 'brief applied confirmation after success');
    assert.equal(mappingStatusColor(), '#A5D6A7', 'applied confirmation uses the success color');
    // Reopening clears the flash and re-seeds verbatim from the applied map.
    tap(panel.mappingNavButton);
    assert.equal(panel.mappingOpen, true);
    assert.equal(mappingStatus(), 'No unsaved changes', 'flash clears on reopen; pristine draft is quiet');
    assert.deepEqual(panel._mappingDraft.bindings, panel.controlBindings,
      'reopen re-seeds verbatim from the applied map');
    panel.onMappingBackAction();
    assert.equal(panel.mappingOpen, false);
  }
  assert.equal(panel.controlScheme, 'Custom', 'Apply keeps the Custom scheme');
  assert.ok(clickable(panel.tabGeneralButton), 'Apply/close restores the tab strip');
  assert.ok(clickable(panel.controlSchemeButton), 'Apply/close restores the scheme row');
  assert.ok(clickable(panel.mappingNavButton), 'Apply/close restores the single nav row');
  assert.equal(panel.triggerModeButton.getAttribute('visible'), true,
    'Apply/close keeps the contextual Trigger row visible');
  assert.ok(!clickable(panel.triggerModeButton),
    'Apply/close keeps the no-analog Trigger row non-interactive');
  assert.equal(clickable(panel.mappingApplyButton), false, 'Apply is not a target outside the modal');
  assert.equal(clickable(panel.mappingBackButton), false, 'Back is not a target outside the modal');

  // ---- 7b. Back discards the draft and restores the applied display ----
  // Applied §7: grip=engage, trigger=none, fp=roll-right, fs=open,
  // ty=precision, tx=none.
  {
    tap(panel.mappingNavButton);
    assert.equal(panel.mappingOpen, true, 'nav reopens the sub-page without sending');
    const sendsBefore = settingsSends.length;
    tapRowOnce('face_secondary', 'gripper_close'); // open -> close
    assert.equal(mappingLabel('face_secondary'), 'B / Y: Gripper Close', 'draft label follows the tap');
    assert.equal(mappingLabel('grip'), 'Grip — Clutch', 'non-destructive tap keeps the holder');
    tapRowOnce('face_secondary', 'wrist_roll_left'); // close -> left: single digital, silent
    assert.equal(mappingLabel('face_secondary'), 'B / Y: Wrist Roll Left', 'draft label follows the tap');
    assert.equal(mappingNotice(), '', 'single digital never warns against the opposite roll');
    tapRowOnce('face_secondary', 'wrist_roll_right'); // left -> right: duplicate right draft
    assert.equal(mappingLabel('face_secondary'), 'B / Y: Wrist Roll Right', 'draft label follows the tap');
    assert.equal(mappingNotice(), 'Warning: Wrist Roll Right is mapped to multiple controls',
      'duplicate right warns without blocking');
    assert.equal(mappingStatus(), 'Unsaved changes — Apply to save');
    assert.equal(applyDisabled(), false, 'Apply stays enabled on a duplicate warning');
    assertNoLegacyWording('duplicate right');
    tap(panel.mappingBackButton);
    assert.equal(panel.mappingOpen, false, 'Back closes');
    assert.equal(settingsSends.length, sendsBefore, 'Back sends nothing');
    assert.equal(panel.controlScheme, 'Custom', 'Back keeps the scheme');
    assert.equal(panel._mappingDraft, null, 'Back discards the draft');
    assert.equal(mappingNotice(), '', 'Back clears the warning line');
    assert.equal(engageCount(), 1, 'Back leaves the applied single-engage draft intact');
    // Reopen: the draft re-seeds from the applied map, not the discarded edit.
    tap(panel.mappingNavButton);
    assert.equal(mappingLabel('grip'), 'Grip — Clutch', 'reopen restores the applied label');
    assert.equal(mappingStatus(), 'No unsaved changes');
    assert.equal(mappingNotice(), '', 'reopen starts with no warning');
    panel.onMappingBackAction();
    assert.equal(settingsSends.length, sendsBefore, 'unedited Back sends nothing');
  }

  // ---- 7c. Apply while a send is pending adds no second send ----
  // (The §7 applied draft left ty on precision, so the cycle runs
  // precision -> none -> analog.)
  {
    tap(panel.mappingNavButton);
    assert.equal(panel.mappingOpen, true);
    tapRowOnce('thumbstick_y', 'none'); // precision -> none
    tapRowOnce('thumbstick_y', 'gripper_analog'); // none -> analog: dirty valid draft
    const staged = applyDraft(); // arms the pending send, closes the editor
    assert.ok(panel.controlMappingPending, 'Apply arms the pending send');
    panel.onMappingApplyAction(); // stray Apply with no draft/while pending: ignored
    assert.equal(lastSend()[7], staged, 'stray Apply sends nothing new');
    confirmBindings(staged); // authoritative echo clears the pending send
    assert.equal(panel.controlMappingPending, null, 'authoritative echo clears the pending send');
    assert.equal(panel.controlScheme, 'Custom', 'Apply keeps the scheme');
    assert.equal(mappingStatus(), 'Mapping applied', 'second Apply also flashes the confirmation');
    panel.onMappingBackAction(); // closed already; no-op guard path
  }

  // ---- 7d. Regression: a background refresh mid-hold must not cancel a mapping press ----
  // The 1 Hz dataset poll (socket.onmessage -> _notifyDatasetState ->
  // onDatasetState -> refreshRecordingUi -> _syncInteractiveTargets) once
  // ran a blind deactivate/reactivate pass whose pre-clear tore down the
  // held press (vr-button onMouseLeave), so the release never fired.
  {
    tap(panel.mappingNavButton);
    assert.equal(panel.mappingOpen, true);
    // Exercise a face row: the press must survive a mid-hold refresh and
    // the release must cycle the draft exactly once without sending.
    const row = panel.mappingButtonByInput.face_primary;
    const comp = row.components['vr-button'];
    assert.ok(clickable(row), 'face row is clickable while the modal is open');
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
    // Release fires the action: the tap cycles the DRAFT exactly once and
    // sends nothing (draft UX).
    hand.emit('triggerchanged', { value: 0 });
    assert.equal(fired, true, 'release after a mid-hold refresh still fires');
    assert.equal(settingsSends.length, sendsBeforeRefresh, 'refreshed tap only edits the draft');
    assert.equal(panel.controlMappingPending, null);
    row.emit('raycaster-intersected-cleared', { el: hand });
    row.removeEventListener('button-action', onFired);
    // Back discards the refreshed tap: the applied labels return.
    const appliedFace = panel.controlBindings.face_primary;
    panel.onMappingBackAction();
    assert.equal(panel.mappingOpen, false);
    assert.equal(panel.controlBindings.face_primary, appliedFace, 'Back restores the applied face row');
  }

  // ---- 7e. Duplicate + mixed warnings; complementary pairs stay silent ----
  // Applied map here: S11 + ty=gripper_analog (from §7c).
  {
    tap(panel.mappingNavButton);
    assert.equal(panel.mappingOpen, true);
    // Duplicate analog holders are legal: warn once, stay valid, Apply live.
    assert.equal(mappingNotice(), 'Warning: Gripper has both analog and button controls',
      'applied gripper mix re-seeds its warning verbatim');
    assert.equal(mappingStatus(), 'No unsaved changes', 'pristine duplicate draft is quiet');
    assert.equal(applyDisabled(), false, 'Apply stays enabled on a pristine warning draft');
    assert.ok(clickable(panel.mappingApplyButton));
    assertNoLegacyWording('pristine warning draft');
    panel.onMappingBackAction();
  }
  {
    // Roll mix + combined collapse, from the applied gripper-mix state
    // {grip:engage, trigger:none, fp:roll-right, fs:open, ty:gripper_analog}.
    tap(panel.mappingNavButton);
    assert.equal(mappingStatus(), 'No unsaved changes', 'reopen is pristine despite the warning');
    tapRowOnce('thumbstick_y', 'wrist_roll_analog'); // analog gripper -> roll: roll mix only
    assert.equal(mappingNotice(), 'Warning: Wrist Roll has both analog and button controls');
    assert.equal(mappingStatus(), 'Unsaved changes — Apply to save');
    assert.equal(applyDisabled(), false, 'Apply stays enabled on a warning');
    tapRowOnce('thumbstick_x', 'gripper_analog'); // none -> analog: gripper mix joins
    assert.equal(mappingNotice(),
      'Warning: Gripper has both analog and button controls (+1 more)',
      'combined warnings collapse to first + count');
    assert.equal(mappingStatus(), 'Unsaved changes — Apply to save');
    assert.equal(applyDisabled(), false, 'Apply stays enabled on combined warnings');
    assert.ok(mappingNotice().length <= 80, 'collapsed warning stays concise');
    assertNoLegacyWording('combined warnings');
    panel.onMappingBackAction();
  }
  {
    // Complementary digital pairs alone never warn (open+close is pinned
    // by the 5w walk ending; left+right is pinned here).
    tap(panel.mappingNavButton);
    tapRowOnce('thumbstick_y', 'wrist_roll_analog'); // gripper analog away; roll mix (fp=R)
    assert.equal(mappingNotice(), 'Warning: Wrist Roll has both analog and button controls');
    tapRowOnce('thumbstick_y', 'precision_toggle'); // quiet
    assert.equal(mappingNotice(), '');
    tapRowOnce('thumbstick_y', 'none'); // mix clears with the analog
    assert.equal(mappingNotice(), '');
    tapRowOnce('face_secondary', 'gripper_close'); // open -> close
    assert.equal(mappingLabel('face_secondary'), 'B / Y: Gripper Close');
    assert.equal(mappingNotice(), '', 'single digitals never warn');
    tapRowOnce('face_secondary', 'wrist_roll_left'); // close -> left: complementary pair
    assert.equal(mappingLabel('face_secondary'), 'B / Y: Wrist Roll Left');
    assert.equal(mappingNotice(), '', 'complementary Left+Right pair stays silent');
    assert.ok(Bindings.validateBindings(panel._mappingDraft.bindings).valid,
      'complementary roll pair validates');
    assert.equal(applyDisabled(), false);
    tapRowOnce('face_secondary', 'wrist_roll_right'); // left -> right: duplicate right
    assert.equal(mappingLabel('face_secondary'), 'B / Y: Wrist Roll Right');
    assert.equal(mappingNotice(), 'Warning: Wrist Roll Right is mapped to multiple controls',
      'duplicate right warns without blocking');
    panel.onMappingBackAction();
  }

  // ---- 8. Invalid draft shows the fallback status; fallback drives visibility ----
  revision += 1;
  panel.onRuntimeSettingsState({ detail: {
    revision,
    control_scheme: 'Custom',
    control_bindings: {
      grip: 'none', trigger: 'none', face_primary: 'none', face_secondary: 'none',
      thumbstick_y: 'none', thumbstick_x: 'none',
    },
  } });
  assert.equal(panel.controlScheme, 'Custom');
  assert.equal(schemeText(), 'Control Scheme: Custom');
  assert.equal(mappingStatus(),
    'Mapping invalid - Standard fallback active', 'invalid draft reports the Standard fallback');
  assert.equal(panel.triggerModeButton.getAttribute('visible'), true,
    'fallback uses the Standard effective mapping, so Trigger shows');
  assert.equal(panel.gripSpeedButton.getAttribute('visible'), true);
  // A valid Custom map without analog motion disables Trigger but keeps Speed.
  revision += 1;
  panel.onRuntimeSettingsState({ detail: {
    revision,
    control_scheme: 'Custom',
    control_bindings: {
      grip: 'engage', trigger: 'none', face_primary: 'gripper_close', face_secondary: 'gripper_open',
      thumbstick_y: 'none', thumbstick_x: 'wrist_roll_analog',
    },
  } });
  assert.equal(mappingStatus(), 'Custom mapping active');
  assert.equal(panel.triggerModeButton.getAttribute('visible'), true, 'no gripper_analog keeps Trigger visible');
  assert.equal(panel.triggerModeButton.components['vr-button'].data.disabled, true,
    'no gripper_analog disables Trigger');
  assert.ok(!clickable(panel.triggerModeButton), 'disabled Trigger is not a raycast target');
  assert.equal(panel.gripSpeedButton.getAttribute('visible'), true, 'open/close keeps Grip Speed');
  assert.equal(panel.gripperTriggerMode, 'Press Trigger to Open', 'excluded rows keep stored values');
  assert.equal(panel.gripperSpeedMode, 'Normal');
  // E1.3 pre-hydration speed gate: runtime settings never hydrated here (no
  // clamp keys arrived), so both speed keys are omitted — never clobbering
  // stored speeds with defaults — while the base fields ride every packet.
  panel.sendCurrentRuntimeSettings();
  assert.equal(lastSend()[1], 'Press Trigger to Open', 'excluded Trigger mode still sends');
  assert.equal(lastSend()[3], undefined, 'pre-hydration Grip Speed key omitted');
  assert.equal(lastSend()[8], undefined, 'pre-hydration Wrist Roll Speed key omitted');
  assert.ok(!JSON.stringify(lastSend()).includes('gripper_speed_mode'),
    'pre-hydration packet carries no gripper speed key at all');
  assert.ok(!JSON.stringify(lastSend()).includes('wrist_roll_speed_mode'),
    'pre-hydration packet carries no wrist roll speed key at all');
  // Hydrate runtime settings (clamp keys mark hydration); stored speeds
  // ride normally from here on.
  revision += 1;
  panel.onRuntimeSettingsState({ detail: {
    revision,
    joint_movement_clamp: 'High',
    end_effector_movement_clamp: 'High',
  } });
  panel.sendCurrentRuntimeSettings();
  assert.equal(lastSend()[3], 'Normal', 'post-hydration Grip Speed sends');
  assert.equal(lastSend()[8], 'Normal', 'post-hydration Wrist Roll Speed sends');
  // Reopen the editor through the nav row on the hydrated draft: labels
  // follow the stored map and no scheme changes hands.
  {
    const sendsBeforeEdit = settingsSends.length;
    tap(panel.mappingNavButton);
    assert.equal(panel.mappingOpen, true);
    assert.equal(panel.controlScheme, 'Custom', 'nav never cycles the scheme');
    assert.equal(settingsSends.length, sendsBeforeEdit, 'nav sends nothing');
    assert.equal(mappingLabel('face_primary'), 'A / X: Gripper Close', 'stored draft survives scheme cycling');
    assert.equal(mappingLabel('grip'), 'Grip — Clutch', 'holder row follows the stored map');
    assertNoLegacyWording('hydrated reopen');
    panel.onMappingBackAction();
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

  // ---- 9b. Rejected apply never flashes "Mapping applied" ----
  // A valid draft Applied through the explicit control (pending origin
  // mapping-apply), then rejected by the backend ack (accepted:false with
  // the authoritative pre-apply values): the pending send clears, the
  // display restores authority, the closed mapping status shows the
  // quiet/rejection state — never "Mapping applied" — and the transient
  // connection label names the rejection.
  {
    const preApply = {
      grip: 'engage', trigger: 'none', face_primary: 'gripper_close',
      face_secondary: 'gripper_open', thumbstick_y: 'none',
      thumbstick_x: 'wrist_roll_analog',
    };
    revision += 1;
    panel.onRuntimeSettingsState({ detail: {
      revision,
      control_scheme: 'Custom',
      control_bindings: { ...preApply },
    } });
    assert.equal(panel.controlScheme, 'Custom');
    assert.equal(panel.mappingOpen, false);
    tap(panel.mappingNavButton);
    assert.equal(panel.mappingOpen, true, 'nav reopens for the rejected Apply');
    assert.equal(mappingStatus(), 'No unsaved changes', 'reopen re-seeds pristine');
    tapRowOnce('thumbstick_y', 'gripper_analog'); // none -> analog: valid dirty draft
    assert.equal(applyDisabled(), false, 'Apply stays enabled on the valid dirty draft');
    const stagedReject = applyDraft();
    assert.ok(panel.controlMappingPending, 'Apply arms the pending send');
    assert.equal(panel.controlMappingPending.origin, 'mapping-apply');
    assert.equal(panel.mappingOpen, false, 'Apply closes the editor');
    assert.equal(stagedReject.thumbstick_y, 'gripper_analog', 'staged draft carries the edit');
    revision += 1;
    panel.onRuntimeSettingsAck({ detail: {
      revision, accepted: false, control_scheme: 'Custom',
      control_bindings: { ...preApply },
    } });
    assert.equal(panel.controlMappingPending, null, 'rejected ack clears the pending send');
    assert.equal(panel._mappingAppliedFlash, false, 'rejected apply sets no applied flash');
    assert.notEqual(mappingStatus(), 'Mapping applied',
      'a rejected apply never shows "Mapping applied"');
    assert.equal(mappingStatus(), 'Custom mapping active',
      'rejected apply falls back to the quiet valid status');
    assert.equal(panel.statusText.getAttribute('value'), 'Runtime settings rejected',
      'rejection names itself on the transient connection label');
    assert.ok(clickable(panel.controlSchemeButton), 'rejected ack recovers the scheme row');
    assert.ok(clickable(panel.mappingNavButton), 'rejected ack recovers the nav row');
    // Restore the §9-end state (Alternative scheme) for the sections below.
    confirmScheme('Alternative');
    assert.equal(panel.controlScheme, 'Alternative');
  }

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
    assert.equal(settingsSends.at(-1)[6], undefined, 'pre-hydration send omits control_scheme');
    assert.equal(settingsSends.at(-1)[7], undefined, 'pre-hydration send omits control_bindings');
    // E1.3 pre-hydration speed gate: stored Fast/Slow survive an unrelated
    // pre-hydration send (both keys omitted); an intentional speed change
    // transmits only its own key; hydration restores full values.
    assert.equal(settingsSends.at(-1)[3], undefined, 'pre-hydration send omits gripper_speed_mode');
    assert.equal(settingsSends.at(-1)[8], undefined, 'pre-hydration send omits wrist_roll_speed_mode');
    assert.ok(!JSON.stringify(settingsSends.at(-1)).includes('gripper_speed_mode'),
      'pre-hydration packet carries no gripper speed key at all');
    fresh.gripperSpeedMode = 'Fast';
    fresh.wristRollSpeedMode = 'Slow';
    fresh.sendCurrentRuntimeSettings();
    assert.equal(settingsSends.at(-1)[3], undefined, 'stored Fast still omitted pre-hydration');
    assert.equal(settingsSends.at(-1)[8], undefined, 'stored Slow still omitted pre-hydration');
    fresh.onGripSpeedButtonAction(); // Fast -> Slow: intentional change transmits
    assert.equal(settingsSends.at(-1)[3], 'Slow', 'pre-hydration intentional Grip change transmits');
    assert.equal(settingsSends.at(-1)[8], undefined, 'pre-hydration Wrist key still omitted');
    assert.equal(fresh.gripperSpeedDirty, true, 'intentional Grip change arms its dirty flag');
    assert.equal(fresh.wristRollSpeedDirty, false, 'untouched Wrist flag stays clean');
    fresh.onWristRollSpeedButtonAction(); // Slow -> Normal: intentional change transmits
    assert.equal(settingsSends.at(-1)[8], 'Normal', 'pre-hydration intentional Wrist change transmits');
    assert.equal(settingsSends.at(-1)[3], 'Slow', 'dirty Grip key keeps transmitting');
    // E1.3 offline guard (same shape as the Natural Arc button): a
    // disconnected click mutates neither the effective selection nor the
    // display, sends nothing, and queues nothing.
    window.webSocketManager.isConnected = false;
    try {
      const gripBefore = fresh.gripperSpeedMode;
      const wristBefore = fresh.wristRollSpeedMode;
      const sendsBeforeOfflineSpeed = settingsSends.length;
      const gripLabelBefore = fresh.gripSpeedButton.getAttribute('vr-button').text;
      const wristLabelBefore = fresh.wristRollSpeedButton.getAttribute('vr-button').text;
      fresh.onGripSpeedButtonAction();
      fresh.onWristRollSpeedButtonAction();
      assert.equal(fresh.gripperSpeedMode, gripBefore, 'offline Grip click changes no effective selection');
      assert.equal(fresh.wristRollSpeedMode, wristBefore, 'offline Wrist click changes no effective selection');
      assert.equal(fresh.gripSpeedButton.getAttribute('vr-button').text, gripLabelBefore,
        'offline Grip click changes no displayed value');
      assert.equal(fresh.wristRollSpeedButton.getAttribute('vr-button').text, wristLabelBefore,
        'offline Wrist click changes no displayed value');
      assert.equal(settingsSends.length, sendsBeforeOfflineSpeed, 'offline speed clicks send nothing');
    } finally {
      window.webSocketManager.isConnected = true;
    }
    // Reconnect hydration displays the authoritative speeds (effective
    // selection and labels follow the state, not the ignored clicks).
    fresh.onRuntimeSettingsState({ detail: {
      revision: 7, gripper_speed_mode: 'Fast', wrist_roll_speed_mode: 'Slow',
    } });
    assert.equal(fresh.gripperSpeedMode, 'Fast', 'hydration adopts authoritative Grip speed');
    assert.equal(fresh.wristRollSpeedMode, 'Slow', 'hydration adopts authoritative Wrist speed');
    assert.equal(fresh.gripSpeedButton.getAttribute('vr-button').text, 'Grip Speed: Fast',
      'hydration displays authoritative Grip speed');
    assert.equal(fresh.wristRollSpeedButton.getAttribute('vr-button').text, 'Wrist Roll Speed: Slow',
      'hydration displays authoritative Wrist speed');
    fresh.remove();
  }

  // ---- 11. No legacy wrist surface: mapping UI owns no extra listeners ----
  // The legacy wrist row, its handlers, and the calibration wizard are
  // removed, so the mapping UI is the only modal and open/close cycles add
  // no listeners. Legacy names are built without the literal so a grep for
  // the removed token stays clean while the absence is still verified.
  {
    const legacyMid = 'Piv' + 'ot';
    assert.equal(panel['wrist' + legacyMid + 'CompensationButton'], undefined,
      'no legacy wrist row exists');
    assert.equal(typeof panel['onWrist' + legacyMid + 'ButtonAction'], 'undefined',
      'no legacy wrist action handler exists');
    assert.equal(panel.calibrationOpen, undefined, 'no calibration wizard flag exists');
    assert.equal(typeof panel.onCalibrationCancelAction, 'undefined', 'no calibration cancel handler exists');
    const windowListenerCountBefore = [...windowListeners.values()].reduce((sum, list) => sum + list.length, 0);
    tap(panel.mappingNavButton);
    assert.equal(panel.mappingOpen, true, 'nav opens the mapping sub-page');
    panel.onMappingBackAction();
    assert.equal(panel.mappingOpen, false, 'back closes the mapping sub-page');
    const windowListenerCountAfter = [...windowListeners.values()].reduce((sum, list) => sum + list.length, 0);
    assert.equal(windowListenerCountAfter, windowListenerCountBefore,
      'mapping open/close cycles add no window listeners');
  }

  // ---- 12. Raycast coherence: clickable set matches the visible+enabled set ----
  // Context-excluded rows stay visible but disabled, so they are visible
  // without being clickable; every other visible Control row is clickable
  // and no hidden row is.
  panel._setActiveTab('control');
  function enabledControl() {
    return panel.controlGroup.children.filter((child) => {
      if (child.getAttribute('visible') === false || child.getAttribute('visible') === 'false') return false;
      const component = child.components && child.components['vr-button'];
      return !(component && component.data && component.data.disabled);
    });
  }
  assert.deepEqual(controlClickable(), enabledControl(),
    'every visible+enabled Control row is clickable; hidden and disabled rows are not');
  panel.onControlSchemeButtonAction(); // Alternative -> Custom staged: display must not flip yet
  assert.equal(panel.mappingOpen, false, 'no modal before the authoritative message');
  assert.equal(panel.controlScheme, 'Alternative', 'no display flip before the authoritative message');
  confirmSchemeWithBindings('Custom', panel.controlBindings || lastSend()[7]);
  assert.equal(panel.mappingOpen, false, 'confirm never auto-opens the editor (nav only)');
  tap(panel.mappingNavButton);
  assert.equal(panel.mappingOpen, true, 'nav opens the editor after confirm');
  assert.equal(panel.mappingGroup.children.filter((child) => clickable(child)).length, 8,
    'only the 6 mapping rows, Apply and back are clickable in the sub-page (tabs live outside it)');
  assert.ok(clickable(panel.tabControlButton), 'Control tab stays clickable while open');
  assert.ok(clickable(panel.tabGeneralButton), 'General tab stays clickable while open');
  assert.ok(clickable(panel.tabRecordingButton), 'Recording tab stays clickable while open');
  assert.equal(controlClickable().length, 0);
  assert.ok(raycaster.components.raycaster.refreshes > 0, 'modal transitions refresh raycasters');
  panel.onMappingBackAction();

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
      assert.equal(panel.mappingOpen, false, 'offline tap never opens the editor');
      assert.equal(panel.controlScheme, schemeBeforeOffline, 'offline tap never flips the display');
      assert.ok(clickable(panel.controlSchemeButton), 'offline tap leaves the scheme row enabled');
      assert.ok(clickable(panel.mappingNavButton), 'offline tap leaves the nav row enabled');
    } finally {
      window.webSocketManager.isConnected = true;
    }
    // Mapping-row tap while offline (modal open): edits the draft only.
    tap(panel.mappingNavButton); // opens the editor, sends nothing
    assert.equal(panel.mappingOpen, true);
    assert.ok(panel._mappingDraft, 'editor seeds a local draft');
    window.webSocketManager.isConnected = false;
    try {
      const mappingSendsBefore = settingsSends.length;
      const draftBeforeAxisTap = JSON.stringify(panel._mappingDraft.bindings);
      panel.onMappingInputAction('thumbstick_y');
      assert.notEqual(JSON.stringify(panel._mappingDraft.bindings), draftBeforeAxisTap,
        'axis row tap cycles the draft like any other row');
      assert.equal(settingsSends.length, mappingSendsBefore, 'offline mapping tap sends nothing');
      assert.equal(panel.controlMappingPending, null, 'offline mapping tap enters no pending state');
      assert.ok(clickable(panel.mappingButtonByInput.thumbstick_y),
        'offline mapping tap leaves the mapping rows enabled');
      // Unknown inputs are ignored: the draft is untouched.
      const draftBeforeUnknownTap = JSON.stringify(panel._mappingDraft.bindings);
      panel.onMappingInputAction('thumbstick_up');
      assert.equal(JSON.stringify(panel._mappingDraft.bindings), draftBeforeUnknownTap,
        'unknown input tap mutates nothing');
      assert.equal(settingsSends.length, mappingSendsBefore, 'unknown input tap sends nothing');
    } finally {
      window.webSocketManager.isConnected = true;
    }
    panel.onMappingBackAction(); // Back discards the offline draft edit
    assert.equal(panel._mappingDraft, null, 'Back discards the offline draft');
    assert.equal(panel.mappingOpen, false);
    // Back online, taps stage + send exactly as before.
    const sendsBeforeOnline = settingsSends.length;
    tap(panel.controlSchemeButton);
    assert.equal(settingsSends.length, sendsBeforeOnline + 1, 'online tap sends again after recovery');
    assert.ok(panel.controlMappingPending !== null, 'online tap re-enters the pending state');
    confirmSchemeWithBindings(lastSend()[6], lastSend()[7]);
    panel.onMappingBackAction();
  }

  // ---- 13. Tabs discard the draft: General, Recording, Control-while-open ----
  // Selecting any tab while the sub-page is open discards the local draft,
  // sends nothing, closes the sub-page, and switches immediately — no
  // confirmation, no logs. Returning to Control shows the normal Controls
  // page with the applied mappings.
  {
    // Applied state entering this section: Standard + stored Alternative
    // map (from the §12b online confirm).
    assert.equal(panel.controlScheme, 'Standard');
    // Clone inside the vm realm (cloneBindings runs in-context) so the
    // strict deep-equal below compares like with like across realms.
    const appliedBefore = Bindings.cloneBindings(panel.controlBindings);
    for (const [tabButton, tabName] of [
      [panel.tabGeneralButton, 'general'],
      [panel.tabRecordingButton, 'recording'],
      [panel.tabControlButton, 'control'],
    ]) {
      if (panel.activeTab !== 'control') {
        const sendsBeforeReturn = settingsSends.length;
        tap(panel.tabControlButton);
        assert.equal(panel.activeTab, 'control');
        assert.equal(settingsSends.length, sendsBeforeReturn, 'return to Control sends nothing');
      }
      tap(panel.mappingNavButton);
      assert.equal(panel.mappingOpen, true, `nav reopens before the ${tabName} discard`);
      tapRowOnce('face_primary', panel._mappingDraft.bindings.face_primary === 'gripper_close'
        ? 'wrist_roll_left' : 'gripper_close');
      assert.equal(mappingStatus(), 'Unsaved changes — Apply to save', 'draft is dirty before the discard');
      const sendsBeforeTab = settingsSends.length;
      const panelLogs = [];
      const savedLog = console.log;
      const savedWarn = console.warn;
      const savedError = console.error;
      const savedDebug = console.debug;
      console.log = (...args) => { panelLogs.push(['log', ...args]); };
      console.warn = (...args) => { panelLogs.push(['warn', ...args]); };
      console.error = (...args) => { panelLogs.push(['error', ...args]); };
      console.debug = (...args) => { panelLogs.push(['debug', ...args]); };
      try {
        tap(tabButton, `${tabName} tab`);
      } finally {
        console.log = savedLog;
        console.warn = savedWarn;
        console.error = savedError;
        console.debug = savedDebug;
      }
      assert.equal(panelLogs.length, 0, `${tabName} tab switch logs nothing`);
      assert.equal(settingsSends.length, sendsBeforeTab, `${tabName} tab switch sends nothing`);
      assert.equal(panel.mappingOpen, false, `${tabName} tab switch closes the sub-page`);
      assert.equal(panel._mappingDraft, null, `${tabName} tab switch discards the draft`);
      assert.equal(panel.controlMappingPending, null, `${tabName} tab switch enters no pending state`);
      assert.equal(panel.activeTab, tabName, `${tabName} tab switch lands on ${tabName}`);
      assert.deepEqual(panel.controlBindings, appliedBefore,
        `${tabName} tab switch leaves the applied map untouched`);
    }
    // Returning to Control later shows the normal Controls page with applied mappings.
    tap(panel.tabControlButton);
    assert.equal(panel.activeTab, 'control');
    assert.equal(panel.controlGroup.getAttribute('visible'), true, 'Control page visible on return');
    assert.equal(panel.mappingGroup.getAttribute('visible'), false, 'sub-page hidden on return');
    assert.ok(clickable(panel.controlSchemeButton), 'scheme row interactive on return');
    assert.ok(clickable(panel.mappingNavButton), 'nav row interactive on return');
    {
      const sendsBeforeReturn = settingsSends.length;
      tap(panel.mappingNavButton);
      assert.equal(panel.mappingOpen, true, 'nav reopens on return without sending');
      assert.equal(settingsSends.length, sendsBeforeReturn, 'return reopen sends nothing');
      assert.deepEqual(panel._mappingDraft.bindings, appliedBefore,
        'return draft re-seeds verbatim from the applied map');
      assert.equal(mappingLabel('grip'),
        appliedBefore.grip === 'engage' ? 'Grip — Clutch' : `Grip: ${appliedBefore.grip}`,
        'return labels show the applied holder');
      assert.equal(mappingStatus(), 'No unsaved changes', 'return draft is pristine and quiet');
      panel.onMappingBackAction();
      assert.equal(panel.mappingOpen, false);
    }
  }

  // ---- 14. Reconnect discards the draft; scheme draft sends only on Apply ----
  {
    // Reach Custom through the authoritative path (confirm never opens the
    // editor — only the nav row does).
    tap(panel.controlSchemeButton); // Standard -> Alternative staged
    confirmScheme('Alternative');
    tap(panel.controlSchemeButton); // Alternative -> Custom staged
    confirmSchemeWithBindings('Custom', lastSend()[7]);
    assert.equal(panel.mappingOpen, false, 'Custom confirm never auto-opens the editor');
    tap(panel.mappingNavButton);
    assert.equal(panel.mappingOpen, true, 'nav opens the editor after confirm');
    assert.ok(panel._mappingDraft, 'editor seeds a local draft');
    assert.deepEqual(panel._mappingDraft.bindings, panel.controlBindings,
      'draft seeds from the applied map');
    assert.equal(panel._mappingDraft.scheme, 'Custom');
    // Dirty the draft without sending, then flap the connection: the draft
    // is discarded, the editor shows the applied map, nothing is sent.
    const sendsBeforeFlap = settingsSends.length;
    tapRowOnce('face_primary', 'wrist_roll_left'); // close -> left: valid dirty draft
    assert.equal(mappingStatus(), 'Unsaved changes — Apply to save');
    panel.onConnectionChange('disconnected');
    assert.equal(panel._mappingDraft, null, 'reconnect discards the draft');
    assert.equal(panel.mappingOpen, true, 'editor stays open on the applied map');
    assert.equal(mappingLabel('face_primary'), 'A / X: Gripper Close',
      'labels fall back to the applied map');
    assert.equal(settingsSends.length, sendsBeforeFlap, 'reconnect sends nothing');
    panel.onConnectionChange('connected');
    assert.equal(panel._mappingDraft, null, 'draft stays discarded after reconnect');
    assert.equal(settingsSends.length, sendsBeforeFlap, 'reconnect sends nothing');
    // Scheme draft: scheme taps while the editor is open mutate only the
    // draft — nothing is sent until Apply commits it.
    panel._openMapping(); // reseed (the editor is open; the flap discarded the draft)
    assert.ok(panel._mappingDraft, 'reseed restores the draft');
    const sendsBeforeScheme = settingsSends.length;
    panel.onControlSchemeButtonAction(); // Custom -> Standard in the draft
    assert.equal(panel._mappingDraft.scheme, 'Standard', 'scheme tap edits the draft');
    assert.equal(panel.controlScheme, 'Custom', 'applied scheme untouched by the scheme draft');
    assert.equal(settingsSends.length, sendsBeforeScheme, 'scheme draft sends nothing');
    assert.equal(panel.controlMappingPending, null, 'scheme draft enters no pending state');
    assert.equal(mappingNotice(), '', 'scheme draft raises no warning line');
    assert.equal(mappingStatus(), 'Unsaved changes — Apply to save');
    assertNoLegacyWording('scheme draft');
    applyDraft('Standard');
    assert.equal(panel.controlMappingPending.scheme, 'Standard');
    confirmScheme('Standard');
    assert.equal(panel.controlScheme, 'Standard', 'Apply commits the draft scheme');
    assert.equal(panel.controlMappingPending, null);
  }

  // ---- 15. Nav opens the sub-page from any scheme; Natural Arc toggles ----
  {
    // Scheme is Standard here (§14 ended there): the nav row still opens
    // the editor, seeding the draft from the effective/applied mapping.
    assert.equal(panel.controlScheme, 'Standard');
    const sendsBeforeNav = settingsSends.length;
    tap(panel.mappingNavButton);
    assert.equal(panel.mappingOpen, true, 'nav opens the mapping sub-page');
    assert.ok(panel._mappingDraft, 'nav seeds a local draft');
    assert.equal(panel._mappingDraft.scheme, 'Standard', 'draft carries the current scheme');
    assert.equal(settingsSends.length, sendsBeforeNav, 'nav sends nothing');
    assert.equal(mappingLabel('grip'), 'Grip — Clutch', 'holder suffix seeds from the effective holder');
    assertNoLegacyWording('preset nav open');
    panel.onMappingBackAction();
    assert.equal(panel.mappingOpen, false, 'back row discards the nav-opened draft');
    assert.equal(panel._mappingDraft, null);
    assert.equal(settingsSends.length, sendsBeforeNav, 'back sends nothing');
  }
  {
    // Natural Arc is a standalone toggle with no legacy interaction: it owns
    // a full-width Control row, sends via the positional runtime-settings
    // signature (arc index 5, scheme 6, bindings 7), and round-trips through
    // authoritative state.
    assert.equal(panel.naturalWristArc, 'Off');
    assert.equal(panel.naturalWristArcButton.getAttribute('vr-button').text, 'Natural Arc: Off');
    assert.ok(clickable(panel.naturalWristArcButton), 'Arc is clickable while Off');
    const sendsBeforeArc = settingsSends.length;
    tap(panel.naturalWristArcButton);
    assert.equal(panel.naturalWristArc, 'On', 'Arc tap toggles the displayed mode');
    assert.equal(panel.naturalWristArcButton.getAttribute('vr-button').text, 'Natural Arc: On');
    assert.equal(settingsSends.length, sendsBeforeArc + 1, 'Arc tap sends exactly once');
    assert.equal(lastSend()[5], 'On', 'Arc send carries natural_wrist_arc at index 5');
    revision += 1;
    panel.onRuntimeSettingsState({ detail: { revision, natural_wrist_arc: 'On' } });
    assert.equal(panel.naturalWristArc, 'On', 'authoritative Arc state round-trips');
    assert.equal(panel.naturalWristArcButton.getAttribute('vr-button').text, 'Natural Arc: On');
    tap(panel.naturalWristArcButton);
    assert.equal(panel.naturalWristArc, 'Off', 'Arc tap toggles back');
    assert.equal(lastSend()[5], 'Off', 'Arc Off send carries natural_wrist_arc at index 5');
    revision += 1;
    panel.onRuntimeSettingsState({ detail: { revision, natural_wrist_arc: 'Off' } });
    assert.equal(panel.naturalWristArc, 'Off', 'authoritative Arc Off round-trips');
    assert.ok(clickable(panel.naturalWristArcButton), 'Arc stays clickable after the round-trip');
    assert.deepEqual(controlClickable(), enabledControl(),
      'no disabled row stays clickable across the Arc toggle');
  }

  // ---- 16. Missing rules metadata fails closed for Custom ----
  // Without bindings.js the Custom draft cannot be proven valid: validation
  // reports invalid with a human-readable reason and Apply sends nothing,
  // while the metadata-free presets stay valid.
  {
    const realBindingsLib = panel._bindingsLib;
    panel._bindingsLib = () => null;
    try {
      const custom = panel._validateMappingDraft(
        { scheme: 'Custom', bindings: Bindings.standardBindings() });
      assert.equal(custom.valid, false, 'Custom without rules metadata is invalid (fail closed)');
      assert.ok(String(((custom.errors || [])[0] || {}).message || '')
        .includes('mapping rules unavailable'), 'Custom names the missing rules');
      assert.equal(
        panel._validateMappingDraft({ scheme: 'Standard', bindings: Bindings.standardBindings() }).valid,
        true, 'Standard needs no metadata');
      assert.equal(
        panel._validateMappingDraft({ scheme: 'Alternative', bindings: Bindings.alternativeBindings() }).valid,
        true, 'Alternative needs no metadata');
      // The Apply path stays blocked while the rules are unavailable.
      panel.mappingOpen = true;
      panel._mappingDraft = { scheme: 'Custom', bindings: Bindings.standardBindings() };
      panel._updateMappingUi();
      assert.equal(mappingStatus(), 'Mapping rules unavailable');
      assert.equal(mappingStatusColor(), '#EF9A9A', 'missing-rules block is red');
      assert.equal(applyDisabled(), true, 'Apply is disabled while the rules are unavailable');
      const sendsBefore = settingsSends.length;
      panel.onMappingApplyAction();
      assert.equal(settingsSends.length, sendsBefore, 'Apply with unavailable rules sends nothing');
      assert.equal(panel.mappingOpen, true, 'Apply with unavailable rules stays in the editor');
      assert.equal(panel.controlMappingPending, null, 'Apply with unavailable rules enters no pending state');
      panel.onMappingBackAction();
      assert.equal(panel.mappingOpen, false, 'Back discards the rules-unavailable draft');
      assert.equal(panel._mappingDraft, null);
    } finally {
      panel._bindingsLib = realBindingsLib;
    }
  }

  // ---- 17. Verbatim seeding: no sanitize resets, validation reports ----
  // A stored/effective seed is drafted byte-for-byte — including legacy or
  // invalid maps (axis engage, duplicated analogs). Nothing is reset, no
  // notice is raised; validation reports any problem and gates Apply.
  {
    // 17a: the compatible Alternative seed drafts unchanged and quiet.
    revision += 1;
    panel.onRuntimeSettingsState({ detail: {
      revision, control_scheme: 'Custom', control_bindings: { ...Bindings.alternativeBindings() },
    } });
    assert.equal(panel.controlScheme, 'Custom');
    {
      const sendsBeforeSeed = settingsSends.length;
      tap(panel.mappingNavButton);
      assert.equal(panel.mappingOpen, true);
      assert.deepEqual(panel._mappingDraft.bindings, alternativeSeed,
        'open seeds the compatible map verbatim');
      assert.deepEqual(Object.keys(panel._mappingDraft.bindings).sort(),
        [...expectedOrder].sort(), 'verbatim draft keeps exactly the 6 keys');
      assert.equal(panel._mappingDraft.bindings.grip, 'engage', 'compatible holder kept');
      assert.equal(draftEngageCount(), 1, 'exactly one clutch in the verbatim seed');
      assert.equal(mappingNotice(), '', 'no notice on a verbatim open');
      assert.equal(mappingStatus(), 'No unsaved changes');
      assert.ok(Bindings.validateBindings(panel._mappingDraft.bindings).valid,
        'verbatim seed validates');
      assert.equal(settingsSends.length, sendsBeforeSeed, 'verbatim open sends nothing');
      panel.onMappingBackAction();
      assert.equal(panel.mappingOpen, false);
    }
    // 17b: a legacy axis engage drafts VERBATIM (no clearing, no Grip
    // default): validation reports the incompatibility with input/action
    // labels and Apply stays disabled until repaired.
    revision += 1;
    const legacySeed = {
      grip: 'none', trigger: 'none', face_primary: 'gripper_close',
      face_secondary: 'gripper_open', thumbstick_y: 'engage',
      thumbstick_x: 'gripper_analog',
    };
    panel.onRuntimeSettingsState({ detail: {
      revision,
      control_scheme: 'Custom',
      control_bindings: { ...legacySeed },
    } });
    {
      tap(panel.mappingNavButton);
      assert.equal(panel.mappingOpen, true);
      // String comparison: the legacy seed literal lives in the test realm
      // while the draft lives in the vm realm (prototypes differ).
      assert.equal(JSON.stringify(panel._mappingDraft.bindings), JSON.stringify(legacySeed),
        'legacy seed drafts verbatim: axis engage kept, no Grip default');
      assert.equal(panel._mappingDraft.bindings.thumbstick_y, 'engage',
        'incompatible axis engage is NOT cleared on open');
      assert.equal(panel._mappingDraft.bindings.grip, 'none',
        'no holder is defaulted on open');
      assert.equal(mappingNotice(), 'Warning: Gripper has both analog and button controls',
        'the verbatim seed still reports its legitimate amber warning alongside the block');
      assert.equal(mappingStatus(), 'Thumbstick Up / Down cannot use Clutch',
        'incompatibility reported with input/action labels, never raw ids');
      assert.equal(mappingStatusColor(), '#EF9A9A');
      assert.equal(applyDisabled(), true, 'Apply disabled on the invalid verbatim seed');
      assertNoLegacyWording('legacy verbatim seed');
      const sendsBefore = settingsSends.length;
      panel.onMappingApplyAction();
      assert.equal(settingsSends.length, sendsBefore, 'invalid verbatim Apply sends nothing');
      assert.equal(panel.mappingOpen, true, 'invalid verbatim Apply stays in the editor');
      assert.equal(panel.controlMappingPending, null);
      panel.onMappingBackAction();
      assert.equal(panel.mappingOpen, false);
    }
    // 17b2: duplicated analog holders draft VERBATIM (no conflict clear):
    // legal duplicates warn once, stay valid, and Apply stays enabled.
    revision += 1;
    const dupeSeed = {
      grip: 'engage', trigger: 'none', face_primary: 'none',
      face_secondary: 'none', thumbstick_y: 'gripper_analog',
      thumbstick_x: 'gripper_analog',
    };
    panel.onRuntimeSettingsState({ detail: {
      revision,
      control_scheme: 'Custom',
      control_bindings: { ...dupeSeed },
    } });
    {
      tap(panel.mappingNavButton);
      assert.equal(panel.mappingOpen, true);
      assert.equal(JSON.stringify(panel._mappingDraft.bindings), JSON.stringify(dupeSeed),
        'duplicate seed drafts verbatim: later conflict NOT cleared');
      assert.equal(panel._mappingDraft.bindings.thumbstick_x, 'gripper_analog',
        'later analog holder kept');
      assert.equal(draftEngageCount(), 1, 'exactly one clutch in the dupe seed');
      assert.equal(mappingNotice(), 'Warning: Gripper Analog is mapped to multiple controls',
        'duplicate analog warns without blocking');
      assert.equal(mappingStatus(), 'No unsaved changes', 'pristine dupe draft is quiet');
      assert.equal(applyDisabled(), false, 'Apply stays enabled on a legal duplicate');
      assert.ok(clickable(panel.mappingApplyButton));
      assert.ok(Bindings.validateBindings(panel._mappingDraft.bindings).valid,
        'duplicated map validates (duplicates legal)');
      assertNoLegacyWording('dupe verbatim seed');
      panel.onMappingBackAction();
      assert.equal(panel.mappingOpen, false);
    }
    // 17b3: duplicates survive the scheme-row send path (no analog dedupe).
    // An applied Custom draft with duplicate analog holders (grip + LR both
    // Gripper Analog), scheme-cycled OUTSIDE the editor, stages a send that
    // retains BOTH duplicates: _sanitizeDraftBindingsForCustom keeps
    // compatibility clearing and the exactly-one-engage repair only.
    {
      const dupeApplied = {
        grip: 'gripper_analog', trigger: 'none', face_primary: 'engage',
        face_secondary: 'none', thumbstick_y: 'none',
        thumbstick_x: 'gripper_analog',
      };
      assert.ok(Bindings.validateBindings(dupeApplied).valid,
        'duplicate grip+LR gripper map is valid (duplicates legal)');
      revision += 1;
      panel.onRuntimeSettingsState({ detail: {
        revision,
        control_scheme: 'Alternative',
        control_bindings: { ...dupeApplied },
      } });
      assert.equal(panel.mappingOpen, false, 'no editor open for the scheme-row path');
      assert.equal(panel.controlMappingPending, null, 'no send in flight before the tap');
      const sendsBeforeDupe = settingsSends.length;
      tap(panel.controlSchemeButton); // Alternative -> Custom staged outside the editor
      assert.equal(settingsSends.length, sendsBeforeDupe + 1, 'scheme tap sends immediately');
      assert.equal(lastSend()[6], 'Custom', 'staged send targets Custom');
      assert.equal(panel.mappingOpen, false, 'scheme cycling never opens the editor');
      assert.equal(panel.controlScheme, 'Alternative', 'no display flip before the authoritative message');
      // Realm-safe comparison: the staged copy lives in the vm realm.
      assert.equal(JSON.stringify(lastSend()[7]), JSON.stringify(dupeApplied),
        'staged send retains BOTH duplicate analog holders verbatim');
      assert.equal(lastSend()[7].grip, 'gripper_analog', 'grip holder kept');
      assert.equal(lastSend()[7].thumbstick_x, 'gripper_analog', 'later LR holder kept (no dedupe)');
      assert.equal(lastSend()[7].face_primary, 'engage', 'single clutch kept');
      assert.ok(Bindings.validateBindings(lastSend()[7]).valid, 'the staged duplicate send validates');
      confirmSchemeWithBindings('Custom', lastSend()[7]);
      assert.equal(panel.controlScheme, 'Custom');
      assert.equal(JSON.stringify(panel.controlBindings), JSON.stringify(dupeApplied),
        'authoritative echo adopts the duplicate map intact');
      assert.equal(panel.mappingOpen, false, 'confirming Custom never auto-opens the editor');
    }
    // 17c: Standard/Alternative drafts display the preset contents as-is —
    // all 6 rows stay visible and clickable; in-editor scheme switches send
    // nothing and raise no notices.
    panel.controlScheme = 'Standard';
    panel.controlBindings = null;
    panel.updateControlControls();
    {
      const sendsBeforePreset = settingsSends.length;
      tap(panel.mappingNavButton);
      assert.equal(panel.mappingOpen, true);
      assert.equal(panel._mappingDraft.scheme, 'Standard');
      assert.deepEqual(panel._mappingDraft.bindings, Bindings.standardBindings(),
        'preset draft displays the preset contents as-is');
      assert.equal(mappingLabel('thumbstick_x'),
        'Thumbstick Left / Right: Wrist Roll Analog');
      assert.equal(mappingLabel('thumbstick_y'),
        'Thumbstick Up / Down: None');
      // Both axis rows stay visible raycast targets in a preset draft.
      for (const input of expectedOrder) {
        assert.equal(panel.mappingButtonByInput[input].getAttribute('visible'), true,
          `preset draft keeps the ${input} row visible`);
        assert.ok(clickable(panel.mappingButtonByInput[input]),
          `preset ${input} row stays a raycast target`);
      }
      assert.equal(mappingNotice(), '', 'no notice for a preset draft');
      assert.equal(mappingStatus(), 'No unsaved changes');
      assert.equal(settingsSends.length, sendsBeforePreset, 'preset open sends nothing');
      // In-editor switch Standard -> Alternative: still no sanitization.
      panel.onControlSchemeButtonAction();
      assert.equal(panel._mappingDraft.scheme, 'Alternative', 'scheme tap edits the draft');
      assert.equal(settingsSends.length, sendsBeforePreset, 'scheme draft sends nothing');
      assert.equal(mappingNotice(), '', 'no notice leaving/entering presets');
      assert.equal(mappingStatus(), 'Unsaved changes — Apply to save');
      assertNoLegacyWording('preset scheme draft');
      // In-editor switch Alternative -> Custom: bindings untouched, every
      // row stays, still no resets.
      panel.onControlSchemeButtonAction();
      assert.equal(panel._mappingDraft.scheme, 'Custom', 'scheme tap edits the draft');
      assert.equal(panel._mappingDraft.bindings.thumbstick_x, 'wrist_roll_analog',
        'switch to Custom keeps the axis analog verbatim');
      assert.equal(panel.mappingButtonByInput.thumbstick_x.getAttribute('visible'), true,
        'switching the draft to Custom keeps all 6 rows');
      assert.ok(clickable(panel.mappingButtonByInput.thumbstick_x),
        'axis row stays a raycast target after the switch');
      assert.equal(panel._mappingDraft.bindings.grip, 'engage', 'compatible holder kept');
      assert.equal(draftEngageCount(), 1, 'exactly one clutch after switch');
      assert.equal(mappingNotice(), '', 'no notice when nothing resets');
      assert.equal(mappingStatus(), 'Unsaved changes — Apply to save');
      assert.ok(Bindings.validateBindings(panel._mappingDraft.bindings).valid,
        'switched draft validates');
      assert.equal(settingsSends.length, sendsBeforePreset, 'scheme draft sends nothing');
      panel.onMappingBackAction();
      assert.equal(panel.mappingOpen, false, 'Back discards the scheme draft');
      assert.equal(panel._mappingDraft, null);
    }
  }

  // ---- 18. Concise warning + dynamic Apply/Back reservation ----
  // Warning text is concise and wraps at the shared count; Apply/Back seat
  // below the ACTUAL last text row so wrapped multi-line text never
  // collides with them and no mapping row clips.
  {
    tap(panel.mappingNavButton);
    assert.equal(panel.mappingOpen, true);
    // Concise policy: every warning/status string the panel renders fits
    // the shared wrap with no legacy wording and no raw ids.
    for (const text of [mappingNotice(), mappingStatus()]) {
      assert.ok(text.length <= 80, `concise user-facing text: ${text}`);
    }
    assertNoLegacyWording('pristine concise');
    // Mechanism: a two-line duplicate-analog warning pushes status/Apply/Back
    // down with comfortable spacing while every row stays inside the panel.
    // (Standard preset holds trigger=gripper_analog, so ty=analog duplicates
    // it: legal, warn-once, Apply live.)
    tapRowOnce('thumbstick_y', 'gripper_analog'); // none -> analog: 55-char warning
    assert.equal(mappingNotice(), 'Warning: Gripper Analog is mapped to multiple controls');
    assert.ok(mappingNotice().length > 38, 'the warning wraps to two lines');
    panel._layoutContent();
    const statusY = yOf(panel.mappingStatusText);
    const applyY = yOf(panel.mappingApplyButton);
    const backY = yOf(panel.mappingBackButton);
    const grownHeight = panelHeight();
    assert.ok(Math.abs(yOf(panel.mappingNoticeText) - (-0.465)) < 1e-9,
      'warning keeps its seat below the rows');
    assert.ok(statusY <= yOf(panel.mappingNoticeText) - 0.08 + 1e-9,
      'status clears a multi-line warning');
    assert.ok(Math.abs(statusY - (-0.585)) < 1e-9, 'two-line warning seats status one line lower');
    assert.ok(applyY <= statusY - 0.08 + 1e-9, 'Apply clears the status line');
    assert.ok(backY <= applyY - 0.08 + 1e-9, 'back clears Apply');
    for (const entity of [...panel.mappingRowButtons,
        panel.mappingApplyButton, panel.mappingBackButton,
        panel.mappingTitleText, panel.mappingDivider, panel.mappingNoticeText, panel.mappingStatusText]) {
      const worldY = Number(panel.panel.getAttribute('position').split(' ')[1])
        + Number(panel.contentWrapper.getAttribute('position').split(' ')[1]) + yOf(entity);
      assert.ok(worldY - 0.033 >= (panel.topAnchor - grownHeight) - 1e-9
        && worldY + 0.033 <= panel.topAnchor + 1e-9, 'wrapped content stays inside the fitted panel');
    }
    assert.ok(grownHeight > 1.24 - 1e-9, 'multi-line text grows the fitted panel');
    panel.onMappingBackAction();
    assert.equal(panel.mappingOpen, false);
    assert.ok(Math.abs(panelHeight() - 1.15) < 1e-9, 'Control compact restored after the modal');
  }

  // ---- 19. Single nav entry; scheme cycling never opens the editor ----
  {
    // Exactly one mapping navigation entry with the pinned label; the old
    // Edit Mapping row is gone everywhere (layout, rows, handlers).
    const mappingEntries = panel.controlGroup.children.filter((child) => {
      const data = child.getAttribute('vr-button') || {};
      return typeof data.text === 'string' && data.text.includes('Mapping');
    });
    assert.equal(mappingEntries.length, 1, 'exactly one mapping navigation entry');
    assert.equal(mappingEntries[0], panel.mappingNavButton, 'the entry is the nav row');
    assert.equal(panel.mappingNavButton.getAttribute('vr-button').text, 'Custom Controller Mapping  >');
    for (const child of panel.controlGroup.children) {
      const data = child.getAttribute('vr-button') || {};
      assert.ok(!(typeof data.text === 'string' && data.text.includes('Edit Mapping')),
        'no Edit Mapping string anywhere on the Control tab');
    }
    assert.equal(panel.editMappingButton, undefined);
    assert.ok(!panel.controlRows.includes(undefined));
    assert.equal(typeof panel.onEditMappingAction, 'undefined');
    // Full scheme cycle through authority: the editor never opens on its
    // own — only the nav row opens it.
    assert.equal(panel.controlScheme, 'Standard');
    tap(panel.controlSchemeButton); // Standard -> Alternative staged
    confirmScheme('Alternative');
    assert.equal(panel.controlScheme, 'Alternative');
    assert.equal(panel.mappingOpen, false, 'Alternative confirm opens nothing');
    tap(panel.controlSchemeButton); // Alternative -> Custom staged
    confirmSchemeWithBindings('Custom', lastSend()[7]);
    assert.equal(panel.controlScheme, 'Custom');
    assert.equal(panel.mappingOpen, false, 'Custom confirm opens nothing');
    tap(panel.controlSchemeButton); // Custom -> Standard staged
    confirmScheme('Standard');
    assert.equal(panel.controlScheme, 'Standard');
    assert.equal(panel.mappingOpen, false, 'Standard confirm opens nothing');
    assert.ok(clickable(panel.mappingNavButton), 'nav stays clickable across the cycle');
  }

  // ---- 19b. Nav row is Control-tab-only: hidden + non-interactive elsewhere ----
  // The nav row's per-element visibility matches its effective state: on
  // General/Recording it reads visible===false and is not clickable, and a
  // direct emit('button-action') is a no-op (mapping stays closed, activeTab
  // unchanged, nothing sent, no draft seeded). On Control it stays
  // visible/clickable with the pinned label and geometry as today.
  {
    tap(panel.tabControlButton);
    assert.equal(panel.activeTab, 'control');
    assert.equal(panel.mappingNavButton.getAttribute('visible'), true,
      'nav is visible on the Control tab');
    assert.ok(clickable(panel.mappingNavButton), 'nav is clickable on the Control tab');
    for (const [tabButton, tabName] of [
      [panel.tabGeneralButton, 'general'],
      [panel.tabRecordingButton, 'recording'],
    ]) {
      tap(tabButton, `${tabName} tab`);
      assert.equal(panel.activeTab, tabName);
      assert.equal(panel.mappingNavButton.getAttribute('visible'), false,
        `nav hides on ${tabName}`);
      assert.equal(clickable(panel.mappingNavButton), false,
        `nav is not a raycast target on ${tabName}`);
      const sendsBeforeStaleNav = settingsSends.length;
      panel.mappingNavButton.emit('button-action');
      assert.equal(panel.mappingOpen, false, `stale nav event on ${tabName} opens nothing`);
      assert.equal(panel._mappingDraft, null, `stale nav event on ${tabName} seeds no draft`);
      assert.equal(panel.activeTab, tabName, `stale nav event on ${tabName} switches no tab`);
      assert.equal(settingsSends.length, sendsBeforeStaleNav, `stale nav event on ${tabName} sends nothing`);
      // The guarded handler is a no-op off the Control tab even when called
      // directly (bypassing the clickable guard in _makeButton).
      panel.onMappingNavAction();
      assert.equal(panel.mappingOpen, false, `direct nav action on ${tabName} opens nothing`);
      assert.equal(panel._mappingDraft, null, `direct nav action on ${tabName} seeds no draft`);
      assert.equal(panel.activeTab, tabName, `direct nav action on ${tabName} switches no tab`);
      assert.equal(settingsSends.length, sendsBeforeStaleNav, `direct nav action on ${tabName} sends nothing`);
    }
    tap(panel.tabControlButton);
    assert.equal(panel.activeTab, 'control');
    assert.equal(panel.mappingNavButton.getAttribute('visible'), true,
      'nav returns visible on Control');
    assert.ok(clickable(panel.mappingNavButton), 'nav returns clickable on Control');
    assert.equal(panel.mappingNavButton.getAttribute('vr-button').text, 'Custom Controller Mapping  >',
      'nav keeps its pinned label');
  }

  // ---- 13. remove() detaches every new listener/handler ----
  const actionButtons = [
    panel.controlSchemeButton, panel.mappingNavButton,
    panel.mappingApplyButton,
    panel.mappingBackButton, ...panel.mappingRowButtons,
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
  assert.equal((windowListeners.get('telerobot-recording-stop-requested') || []).length, 0);
  assert.equal(window.webSocketManager.datasetListeners.length, 0);
  assert.equal(root.children.length, 0, 'remove() removes the panel surface');
  assert.equal(panel.mappingOpen, false, 'remove() resets the modal flag');
  assert.equal(panel._mappingDraft, null, 'remove() discards the local draft');
  assert.ok(raycaster.components.raycaster.refreshes >= refreshesBeforeRemove);
}

main().then(
  () => { console.log('B7 Quest control mapping panel behavior passed'); },
  (error) => { console.error(error); console.error('B7 Quest control mapping panel behavior: FAILED'); process.exit(1); },
);
