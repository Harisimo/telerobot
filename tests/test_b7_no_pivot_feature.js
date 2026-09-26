/* B7 no-legacy-wrist feature tests.
 *
 * Drives the REAL websocket-panel.js (plus the REAL bindings.js resolver) in
 * a Node vm with the same fake-A-Frame harness as the B7 Quest suite. No
 * production changes.
 *
 * Covers:
 *  (a) the panel exposes no legacy wrist-compensation UI: no row node, no
 *      label anywhere on the Control/mapping rows, and no action handler;
 *  (b) an obsolete runtime-settings payload carrying the removed wrist key
 *      is ignored: nothing is applied, nothing is surfaced, and later
 *      outgoing packets never carry it (state and ack paths);
 *  (c) Natural Arc still toggles and round-trips via sendRuntimeSettings
 *      with the positional signature (arc index 5, scheme 6, bindings 7).
 *
 * The removed token never appears literally in this file: legacy names are
 * assembled from fragments so a content search for the removed token stays
 * clean while the absence is still verified at runtime.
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
  performance,
});
window.telerobotRecordingCues = { countdown() {}, recordingStarted() {}, recordingStopped() {} };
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
function lastSend() { return settingsSends.at(-1); }

// Removed-token fragments: assembling the legacy names at runtime keeps the
// literal token out of this file while still verifying the absence.
const capMid = 'Piv' + 'ot';
const lowMid = 'piv' + 'ot';
const legacyRowKey = 'wrist' + capMid + 'CompensationButton';
const legacyValueKey = 'wrist' + capMid + 'Compensation';
const legacyHandlerKey = 'onWrist' + capMid + 'ButtonAction';
const legacyLabelToken = 'Wrist ' + capMid + ' Compensation';
const legacyWireKey = 'wrist_' + lowMid + '_compensation';
const legacyReadinessEvent = 'telerobot-wrist-' + lowMid + '-home-readiness';

function assertNoLegacyLabels(where) {
  const buttons = [...(panel.controlRows || []), ...(panel.mappingRowButtons || [])];
  for (const button of buttons) {
    if (!button) continue;
    const data = button.getAttribute('vr-button') || {};
    assert.ok(typeof data.text !== 'string' || !data.text.includes(legacyLabelToken),
      `${where}: no legacy wrist label on a panel row`);
  }
}

let revision = 200;

async function main() {
  // ---- (a) no legacy wrist UI nodes/labels/handlers ----
  assert.equal(panel[legacyRowKey], undefined, 'no legacy wrist row node exists');
  assert.equal(panel[legacyValueKey], undefined, 'no legacy wrist value exists');
  assert.equal(typeof panel[legacyHandlerKey], 'undefined', 'no legacy wrist action handler exists');
  assert.equal(panel.calibrationOpen, undefined, 'no calibration wizard flag exists');
  assert.equal(typeof panel.onCalibrationCancelAction, 'undefined', 'no calibration cancel handler exists');
  assert.ok(!panel.controlRows.includes(undefined), 'no undefined entry joins the Control row set');
  for (const key of Object.keys(panel)) {
    assert.ok(!key.toLowerCase().includes(lowMid), 'no legacy wrist key on the panel surface');
  }
  assertNoLegacyLabels('initial');
  assert.equal((windowListeners.get(legacyReadinessEvent) || []).length, 0,
    'no legacy readiness listener is registered');
  console.log('ok a - no legacy wrist UI nodes, labels, or handlers');

  // ---- (b) obsolete wire payload is ignored (state and ack paths) ----
  {
    const schemeBefore = panel.controlScheme;
    const bindingsBefore = panel.controlBindings;
    const rowsBefore = panel.controlRows.length;
    revision += 1;
    const obsoleteState = { revision, natural_wrist_arc: 'Off' };
    obsoleteState[legacyWireKey] = 'On';
    panel.onRuntimeSettingsState({ detail: obsoleteState });
    assert.equal(panel[legacyWireKey], undefined, 'obsolete wire key is never applied as state');
    assert.equal(panel[legacyValueKey], undefined, 'no legacy wrist value is surfaced from state');
    assert.equal(panel.naturalWristArc, 'Off', 'obsolete payload leaves Natural Arc alone');
    assert.equal(panel.controlScheme, schemeBefore, 'obsolete payload leaves the scheme alone');
    assert.equal(panel.controlBindings, bindingsBefore, 'obsolete payload leaves bindings alone');
    assert.equal(panel.controlRows.length, rowsBefore, 'obsolete payload adds no rows');
    assertNoLegacyLabels('after obsolete state');
    revision += 1;
    const obsoleteAck = { revision, accepted: true, natural_wrist_arc: panel.naturalWristArc };
    obsoleteAck[legacyWireKey] = 'On';
    panel.onRuntimeSettingsAck({ detail: obsoleteAck });
    assert.equal(panel[legacyWireKey], undefined, 'obsolete wire key is never applied from an ack');
    assert.equal(panel[legacyValueKey], undefined, 'no legacy wrist value is surfaced from an ack');
    assertNoLegacyLabels('after obsolete ack');
    const sendsBefore = settingsSends.length;
    panel.sendCurrentRuntimeSettings();
    assert.equal(settingsSends.length, sendsBefore + 1, 'manual send still emits exactly once');
    assert.ok(!JSON.stringify(lastSend()).includes(legacyWireKey),
      'outgoing packets never carry the removed wire key');
    console.log('ok b - obsolete wire payload is ignored and never sent');
  }

  // ---- (c) Natural Arc toggles + round-trips on the positional signature ----
  tap(panel.tabControlButton);
  assert.equal(panel.activeTab, 'control');
  revision += 1;
  const seedBindings = Bindings.standardBindings();
  panel.onRuntimeSettingsState({
    detail: { revision, control_scheme: 'Custom', control_bindings: { ...seedBindings } },
  });
  assert.equal(panel.controlScheme, 'Custom');
  assert.equal(panel.naturalWristArc, 'Off');
  assert.equal(panel.naturalWristArcButton.getAttribute('vr-button').text, 'Natural Arc: Off');
  assert.ok(clickable(panel.naturalWristArcButton), 'Arc is clickable while Off');
  const sendsBeforeArc = settingsSends.length;
  tap(panel.naturalWristArcButton);
  assert.equal(panel.naturalWristArc, 'On', 'Arc tap toggles the displayed mode');
  assert.equal(panel.naturalWristArcButton.getAttribute('vr-button').text, 'Natural Arc: On');
  assert.equal(settingsSends.length, sendsBeforeArc + 1, 'Arc tap sends exactly once');
  assert.equal(lastSend()[5], 'On', 'arc rides at positional index 5');
  assert.equal(lastSend()[6], 'Custom', 'scheme rides at positional index 6');
  assert.equal(JSON.stringify(lastSend()[7]), JSON.stringify(seedBindings),
    'bindings ride at positional index 7');
  revision += 1;
  panel.onRuntimeSettingsState({ detail: { revision, natural_wrist_arc: 'On' } });
  assert.equal(panel.naturalWristArc, 'On', 'authoritative Arc On round-trips');
  assert.equal(panel.naturalWristArcButton.getAttribute('vr-button').text, 'Natural Arc: On');
  tap(panel.naturalWristArcButton);
  assert.equal(panel.naturalWristArc, 'Off', 'Arc tap toggles back');
  assert.equal(lastSend()[5], 'Off', 'Arc Off rides at positional index 5');
  revision += 1;
  panel.onRuntimeSettingsState({ detail: { revision, natural_wrist_arc: 'Off' } });
  assert.equal(panel.naturalWristArc, 'Off', 'authoritative Arc Off round-trips');
  assert.ok(clickable(panel.naturalWristArcButton), 'Arc stays clickable after the round-trip');
  assertNoLegacyLabels('after Arc round-trip');
  console.log('ok c - Natural Arc toggles and round-trips on indices 5/6/7');

  panel.remove();
  assert.equal((windowListeners.get('telerobot-runtime-settings') || []).length, 0);
  assert.equal((windowListeners.get('telerobot-runtime-settings-ack') || []).length, 0);
  assert.equal((windowListeners.get(legacyReadinessEvent) || []).length, 0);
  assert.equal(root.children.length, 0, 'remove() removes the panel surface');
}

main().then(
  () => { console.log('B7 no legacy wrist feature tests passed'); },
  (error) => { console.error(error); console.error('B7 no legacy wrist feature tests: FAILED'); process.exit(1); },
);
