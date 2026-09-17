/* B7 focused panel session tests (FIX 9 + FIX 13).
 *
 * Drives the REAL websocket-panel.js (plus the REAL bindings.js resolver) in
 * a Node vm with the same fake-A-Frame harness as the B7 Quest suite.
 *
 * FIX 9: the panel resets its runtime-settings revision tracker on
 * connection-status changes, so the first state/ack of a new connection
 * (backend revision reset to 0 on restart) is accepted, while out-of-order
 * messages within a session are still ignored.
 *
 * FIX 13:
 *  - the ack path applies authoritative state exactly once;
 *  - the mapping pending gate ends only when the staged send is confirmed
 *    (an ack arrives, or a state arrives whose scheme+bindings equal the
 *    staged values), never on an unrelated state;
 *  - hydrated control_bindings keep only known input ids with string values;
 *  - the bounded watchdog shows an explicit "not confirmed" warning instead
 *    of silently re-enabling.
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
});
window.telerobotRecordingCues = { countdown() {}, recordingStarted() {}, recordingStopped() {} };
vm.runInContext(fs.readFileSync('src/telerobot/web_ui/js/bindings.js', 'utf8'), context,
  { filename: 'bindings.js' });
vm.runInContext(fs.readFileSync('src/telerobot/web_ui/js/components/vr-button.js', 'utf8'), context);
vm.runInContext(fs.readFileSync('src/telerobot/web_ui/js/components/websocket-panel.js', 'utf8'), context);

const definition = componentDefinitions['websocket-panel'];
assert.ok(definition);
const Bindings = context.TelerobotBindings;
assert.ok(Bindings);

function makePanel() {
  const root = new Element('a-entity');
  const panel = Object.assign(Object.create(definition), {
    el: root,
    data: { width: 0.86, height: 0.92, position: { x: -1.35, y: 1.5, z: -1.5 } },
  });
  definition.init.call(panel);
  return panel;
}
function lastSend() { return settingsSends.at(-1); }
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function main() {
  // ---------- FIX 9: revision reset on reconnect ----------
  {
    const panel = makePanel();
    assert.equal(panel.controlScheme, 'Standard');
    // Authoritative state at revision 5 applies.
    panel.onRuntimeSettingsState({ detail: { revision: 5, control_scheme: 'Alternative' } });
    assert.equal(panel.controlScheme, 'Alternative');
    assert.equal(panel.runtimeSettingsRevision, 5);
    // Stale lower revision within the session is ignored.
    panel.onRuntimeSettingsState({ detail: { revision: 3, control_scheme: 'Standard' } });
    assert.equal(panel.controlScheme, 'Alternative', 'stale rev without reconnect is ignored');
    // A stale ack within the session is ignored too.
    panel.onRuntimeSettingsAck({
      detail: { revision: 2, accepted: true, control_scheme: 'Standard' },
    });
    assert.equal(panel.controlScheme, 'Alternative', 'stale ack without reconnect is ignored');
    // Simulate a backend restart: connection flaps, revision resets to 0.
    panel.onConnectionChange('disconnected');
    panel.onConnectionChange('connected');
    assert.equal(panel.runtimeSettingsRevision, -1, 'reconnect resets the revision tracker');
    panel.onRuntimeSettingsState({ detail: { revision: 0, control_scheme: 'Standard' } });
    assert.equal(panel.controlScheme, 'Standard', 'first state of the new connection applies');
    assert.equal(panel.runtimeSettingsRevision, 0);
    // The stale guard works again within the new session.
    panel.onRuntimeSettingsState({ detail: { revision: 4, control_scheme: 'Alternative' } });
    assert.equal(panel.controlScheme, 'Alternative');
    panel.onRuntimeSettingsState({ detail: { revision: 1, control_scheme: 'Standard' } });
    assert.equal(panel.controlScheme, 'Alternative', 'stale rev in the new session is ignored');
    panel.remove();
    console.log('ok fix9 - revision resets on reconnect, stale guard kept within a session');
  }

  // ---------- FIX 13a: ack applies state exactly once ----------
  {
    const panel = makePanel();
    let stateCalls = 0;
    const original = panel.onRuntimeSettingsState;
    panel.onRuntimeSettingsState = (event) => {
      stateCalls += 1;
      return original.call(panel, event);
    };
    panel.onRuntimeSettingsAck({
      detail: { revision: 1, accepted: true, control_scheme: 'Alternative' },
    });
    assert.equal(stateCalls, 1, 'accepted ack applies state exactly once');
    assert.equal(panel.controlScheme, 'Alternative');
    panel.onRuntimeSettingsAck({
      detail: { revision: 2, accepted: false, control_scheme: 'Standard' },
    });
    assert.equal(stateCalls, 2, 'rejected ack applies state exactly once');
    assert.equal(panel.controlScheme, 'Standard');
    assert.equal(panel.statusText.getAttribute('value'), 'Runtime settings rejected');
    panel.remove();
    console.log('ok fix13a - ack applies state exactly once');
  }

  // ---------- FIX 13b: pending ends on confirmation, not on unrelated state ----------
  {
    const panel = makePanel();
    let revision = 10;
    const state = (detail) => {
      revision += 1;
      panel.onRuntimeSettingsState({ detail: { revision, ...detail } });
    };
    state({ control_scheme: 'Standard' });
    assert.equal(panel.controlScheme, 'Standard');
    // Stage Standard -> Alternative (scheme-only: no stored bindings yet).
    panel.onControlSchemeButtonAction();
    assert.ok(panel.controlMappingPending !== null, 'tap stages a pending send');
    assert.equal(lastSend()[7], 'Alternative');
    // An unrelated state (different scheme + draft) updates the display but
    // must NOT end the pending send.
    const customDraft = Bindings.alternativeBindings();
    state({ control_scheme: 'Custom', control_bindings: { ...customDraft } });
    assert.equal(panel.controlScheme, 'Custom', 'unrelated state updates the display');
    assert.ok(panel.controlMappingPending !== null, 'unrelated state keeps the pending send');
    // The matching authoritative state ends it.
    state({ control_scheme: 'Alternative' });
    assert.equal(panel.controlScheme, 'Alternative');
    assert.equal(panel.controlMappingPending, null, 'matching state ends the pending send');
    // An ack ends a staged send even when it carries different values (the
    // ack IS the per-send confirmation, e.g. a rejection restore).
    panel.onControlSchemeButtonAction(); // Alternative -> Custom staged
    assert.ok(panel.controlMappingPending !== null, 'second tap stages again');
    revision += 1;
    panel.onRuntimeSettingsAck({
      detail: { revision, accepted: false, control_scheme: 'Alternative' },
    });
    assert.equal(panel.controlMappingPending, null, 'ack ends the pending send');
    assert.equal(panel.controlScheme, 'Alternative', 'rejected ack restores the applied display');
    panel.remove();
    console.log('ok fix13b - pending ends on matching state/ack only');
  }

  // ---------- FIX 13c: unknown-key filtering on hydration ----------
  {
    const panel = makePanel();
    let revision = 50;
    revision += 1;
    panel.onRuntimeSettingsState({
      detail: {
        revision,
        control_scheme: 'Custom',
        control_bindings: {
          ...Bindings.standardBindings(), jetpack: 'engage', trigger: 5,
        },
      },
    });
    assert.ok(!('jetpack' in (panel.controlBindings || {})),
      'unknown input keys are dropped on hydration');
    assert.ok(!('trigger' in (panel.controlBindings || {})) || typeof panel.controlBindings.trigger === 'string',
      'non-string values are dropped on hydration');
    for (const key of Object.keys(panel.controlBindings || {})) {
      assert.ok(Bindings.INPUT_IDS.includes(key), `hydrated key ${key} is a known input`);
      assert.equal(typeof panel.controlBindings[key], 'string');
    }
    // The next outgoing packet carries no poisoned keys.
    const sendsBefore = settingsSends.length;
    panel.sendCurrentRuntimeSettings();
    assert.equal(settingsSends.length, sendsBefore + 1);
    const outgoing = lastSend()[8];
    assert.ok(outgoing && !('jetpack' in outgoing), 'outgoing packet has no unknown keys');
    for (const key of Object.keys(outgoing || {})) {
      assert.ok(Bindings.INPUT_IDS.includes(key), `outgoing key ${key} is a known input`);
    }
    panel.remove();
    console.log('ok fix13c - hydration drops unknown/non-string keys');
  }

  // ---------- FIX 13d: watchdog warning + recovery ----------
  {
    const panel = makePanel();
    let revision = 70;
    revision += 1;
    panel.onRuntimeSettingsState({ detail: { revision, control_scheme: 'Standard' } });
    panel.controlMappingPendingMs = 30;
    panel.onControlSchemeButtonAction(); // Standard -> Alternative staged
    assert.ok(panel.controlMappingPending !== null, 'tap stages a pending send');
    await sleep(120);
    assert.equal(panel.controlMappingPending, null, 'watchdog clears the pending send');
    assert.equal(
      panel.mappingStatusText.getAttribute('value'),
      'Mapping change not confirmed — verify the displayed values',
      'watchdog shows an explicit not-confirmed warning');
    assert.equal(panel.controlMappingUnconfirmed, true);
    // The next authoritative mapping hydration clears the warning.
    revision += 1;
    panel.onRuntimeSettingsState({ detail: { revision, control_scheme: 'Alternative' } });
    assert.equal(panel.controlMappingUnconfirmed, false, 'hydration clears the warning flag');
    assert.notEqual(
      panel.mappingStatusText.getAttribute('value'),
      'Mapping change not confirmed — verify the displayed values',
      'hydration clears the warning text');
    panel.remove();
    console.log('ok fix13d - watchdog warns, hydration recovers');
  }
}

main().then(
  () => { console.log('B7 panel runtime session tests passed'); },
  (error) => { console.error(error); console.error('B7 panel runtime session tests: FAILED'); process.exit(1); },
);
