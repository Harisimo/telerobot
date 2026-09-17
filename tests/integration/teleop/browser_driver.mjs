// Real-browser CDP driver for the hardwareless teleop harness (Node 24
// built-ins only: child_process/fs/os/path + global fetch/WebSocket).
//
// Launches NOTHING except headless Chrome, navigates the REAL production
// page (with real CDN assets), installs the synthetic XR controller API
// AFTER load by patching only the XR hardware seams, runs one browser
// scenario's page-side actions, and writes results/assertions to --out.
//
// Mock boundary: the XR hardware is synthetic (fake Gamepad objects,
// synthetic poses, synthetic ray/trigger events shaped exactly like the
// A-Frame events the real raycaster/controller components emit).
// Everything else is real: A-Frame scene, all production UI components,
// the binding resolver, the websocket manager, the real backend server
// over a real websocket.
//
// Real event paths used (never bypassed):
//   grip  -> el.emit('gripdown'/'gripup')            (component handlers)
//   A/B   -> el.emit('abuttondown/up','x../b..')     (component handlers)
//   stick -> el.emit('thumbstickmoved',{x,y})        (component handler)
//   trigger analog -> fake gamepad button 0 value    (pollGamepadInputs)
//   UI click -> raycaster-intersected + triggerchanged on the hand entity
//           (vr-button + controller-axes handlers, same as Quest input)

import { spawn } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

const DEFAULT_CHROME =
  'C:\\Users\\pavlo\\AppData\\Local\\ms-playwright\\chromium-1228\\chrome-win64\\chrome.exe';

function parseArgs(argv) {
  const out = {
    url: null, scenario: null, seed: 20260917, out: null,
    debugPort: 19371, chrome: DEFAULT_CHROME, swiftshader: false,
    readyTimeoutMs: 90000, actionTimeoutMs: 30000,
  };
  for (let i = 2; i < argv.length; i++) {
    const a = argv[i];
    const next = () => argv[++i];
    if (a === '--url') out.url = next();
    else if (a === '--scenario') out.scenario = next();
    else if (a === '--seed') out.seed = Number(next());
    else if (a === '--out') out.out = next();
    else if (a === '--debug-port') out.debugPort = Number(next());
    else if (a === '--chrome') out.chrome = next();
    else if (a === '--swiftshader') out.swiftshader = true;
    else if (a === '--ready-timeout-ms') out.readyTimeoutMs = Number(next());
    else if (a === '--action-timeout-ms') out.actionTimeoutMs = Number(next());
    else throw new Error('unknown arg: ' + a);
  }
  if (!out.url || !out.scenario || !out.out) {
    throw new Error('required: --url --scenario --out');
  }
  return out;
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// ---------------------------------------------------------------------------
// Pre-load instrumentation: counts addEventListener/removeEventListener per
// target and outstanding setTimeout/setInterval. Installed via
// Page.addScriptToEvaluateOnNewDocument so it observes the whole page life.
// ---------------------------------------------------------------------------
const PRELOAD_SRC = `
(() => {
  if (window.__teleopCounts) return;
  const counts = { add: {}, remove: {}, timeouts: 0, intervals: 0 };
  window.__teleopCounts = counts;
  function keyOf(t) {
    if (t === window) return 'window';
    if (t === document) return 'document';
    try {
      if (t && t.tagName) return String(t.tagName);
      if (t && t.constructor && t.constructor.name) return 'ctor:' + t.constructor.name;
    } catch (e) {}
    return typeof t;
  }
  const proto = EventTarget.prototype;
  const origAdd = proto.addEventListener;
  const origRem = proto.removeEventListener;
  proto.addEventListener = function (type, listener, opts) {
    try {
      const k = keyOf(this);
      counts.add[k] = (counts.add[k] || 0) + 1;
    } catch (e) {}
    return origAdd.call(this, type, listener, opts);
  };
  proto.removeEventListener = function (type, listener, opts) {
    try {
      const k = keyOf(this);
      counts.remove[k] = (counts.remove[k] || 0) + 1;
    } catch (e) {}
    return origRem.call(this, type, listener, opts);
  };
  const pendingTimeouts = new Set();
  const pendingIntervals = new Set();
  const oST = window.setTimeout.bind(window);
  const oSI = window.setInterval.bind(window);
  const oCT = window.clearTimeout.bind(window);
  const oCI = window.clearInterval.bind(window);
  window.setTimeout = function (fn, ms, ...rest) {
    const id = oST(function (...a) {
      pendingTimeouts.delete(id);
      counts.timeouts = pendingTimeouts.size;
      return fn(...a);
    }, ms, ...rest);
    pendingTimeouts.add(id);
    counts.timeouts = pendingTimeouts.size;
    return id;
  };
  window.clearTimeout = function (id) {
    pendingTimeouts.delete(id);
    counts.timeouts = pendingTimeouts.size;
    return oCT(id);
  };
  window.setInterval = function (fn, ms, ...rest) {
    const id = oSI(fn, ms, ...rest);
    pendingIntervals.add(id);
    counts.intervals = pendingIntervals.size;
    return id;
  };
  window.clearInterval = function (id) {
    pendingIntervals.delete(id);
    counts.intervals = pendingIntervals.size;
    return oCI(id);
  };
  window.__teleopReadyCheck = function () {
    try {
      const scene = document.querySelector('a-scene');
      const right = document.querySelector('#right-hand');
      const left = document.querySelector('#left-hand');
      const rc = right && right.components ? right.components['controller-axes'] : null;
      const lc = left && left.components ? left.components['controller-axes'] : null;
      return {
        aframe: !!(window.AFRAME && window.AFRAME.version),
        aframeVersion: window.AFRAME ? String(window.AFRAME.version) : null,
        sceneLoaded: !!(scene && scene.hasLoaded),
        rightAxes: !!rc,
        leftAxes: !!lc,
        manager: !!window.webSocketManager,
        bindings: !!window.TelerobotBindings,
      };
    } catch (e) {
      return { error: String(e) };
    }
  };
})();
`;

// ---------------------------------------------------------------------------
// Synthetic XR controller API. Installed AFTER load; patches only the XR
// hardware seams (gamepad source, tracking flag/pose, object3D pose).
// ---------------------------------------------------------------------------
const TELEOP_API_SRC = `
(() => {
  if (window.__teleop) return window.__teleop;
  const FAKE = {};
  const acks = [];
  const states = [];
  const pageErrors = [];
  window.addEventListener('telerobot-runtime-settings-ack', (e) => {
    const d = (e && e.detail) || {};
    acks.push({ t: Date.now(), accepted: d.accepted, scheme: d.control_scheme,
      revision: d.revision, reason: d.reason || null });
    if (acks.length > 400) acks.shift();
  });
  window.addEventListener('telerobot-runtime-settings', (e) => {
    const d = (e && e.detail) || {};
    states.push({ t: Date.now(), scheme: d.control_scheme, revision: d.revision,
      arc: d.natural_wrist_arc, pivot: d.wrist_pivot_compensation,
      smoothing: d.motion_smoothing, gripSpeed: d.gripper_speed_mode });
    if (states.length > 400) states.shift();
  });
  window.addEventListener('error', (e) => {
    pageErrors.push({ t: Date.now(), message: String((e && e.message) || e) });
    if (pageErrors.length > 200) pageErrors.shift();
  });

  function handEl(hand) { return document.querySelector('#' + hand + '-hand'); }
  function comp(hand) {
    const el = handEl(hand);
    return el && el.components ? el.components['controller-axes'] : null;
  }
  function panel() {
    const el = document.querySelector('#websocket-panel');
    return el && el.components ? el.components['websocket-panel'] : null;
  }
  function blankButtons() {
    const b = [];
    for (let i = 0; i < 8; i++) b.push({ pressed: false, value: 0, touched: false });
    return b;
  }
  function ensureFake(hand) {
    if (!FAKE[hand]) {
      const st = { buttons: blankButtons(), axes: [0, 0],
        gamepadPresent: true, posePresent: true, gamepad: null };
      st.gamepad = { buttons: st.buttons, axes: st.axes, connected: true,
        id: 'teleop-synthetic', mapping: 'xr-standard' };
      FAKE[hand] = st;
    }
    return FAKE[hand];
  }
  function install(hand) {
    const c = comp(hand);
    if (!c) throw new Error('no controller-axes for ' + hand);
    if (!c.__teleopInstalled) {
      const st = ensureFake(hand);
      st.edges = [];
      st.commandedPos = null;
      const origGamepad = c.getControllerGamepad.bind(c);
      const origPose = c.getRawTrackedPose.bind(c);
      c.getControllerGamepad = function () {
        if (!st.gamepadPresent) return null;
        return st.gamepad;
      };
      c.getRawTrackedPose = function () {
        if (!st.posePresent) return null;
        return origPose();
      };
      // Edge observation wrappers (harness instrumentation only: behavior
      // delegates to the real handlers). Records the latch/object/commanded
      // pose at every logical engage edge so a stale-latch phantom becomes
      // attributable evidence instead of a silent IK poison.
      const origRising = c._onEngageRising.bind(c);
      const origFalling = c._onEngageFalling.bind(c);
      c._onEngageRising = function () {
        const out = origRising();
        try {
          st.edges.push({ edge: 'rising', t: Date.now(),
            latchPos: [c.grabStartPosition.x, c.grabStartPosition.y, c.grabStartPosition.z],
            objPos: [c.el.object3D.position.x, c.el.object3D.position.y, c.el.object3D.position.z],
            commanded: st.commandedPos ? st.commandedPos.slice() : null,
            grip: !!c.gripPressed, trigger: c.triggerValue });
          if (st.edges.length > 60) st.edges.shift();
        } catch (e) {}
        return out;
      };
      c._onEngageFalling = function () {
        const out = origFalling();
        try {
          st.edges.push({ edge: 'falling', t: Date.now(),
            latchPos: null,
            objPos: [c.el.object3D.position.x, c.el.object3D.position.y, c.el.object3D.position.z],
            commanded: st.commandedPos ? st.commandedPos.slice() : null,
            grip: !!c.gripPressed, trigger: c.triggerValue });
          if (st.edges.length > 60) st.edges.shift();
        } catch (e) {}
        return out;
      };
      c.controllerTracked = true;
      c.__teleopInstalled = true;
      void origGamepad;
    }
    return c;
  }
  function setBtn(st, i, v) {
    let pressed, value;
    if (typeof v === 'boolean') { pressed = v; value = v ? 1 : 0; }
    else if (typeof v === 'number') { value = v; pressed = v > 0.5; }
    else return;
    st.buttons[i] = { pressed, value, touched: pressed };
  }
  function copy(o) { return o === undefined ? null : JSON.parse(JSON.stringify(o)); }

  function readState() {
    const m = window.webSocketManager || null;
    const p = panel();
    const hands = {};
    for (const hand of ['left', 'right']) {
      const c = comp(hand);
      if (!c) { hands[hand] = null; continue; }
      let effective = null, fallback = null, errors = null;
      try {
        if (c.controlResolver && c.controlResolver.getEffectiveConfig) {
          effective = c.controlResolver.getEffectiveConfig();
        }
        if (c.controlResolver && c.controlResolver.isFallbackActive) {
          fallback = c.controlResolver.isFallbackActive();
        }
        if (c.controlResolver && c.controlResolver.getValidationErrors) {
          errors = c.controlResolver.getValidationErrors();
        }
      } catch (e) {}
      let edges = null;
      try {
        const st = ensureFake(hand);
        edges = (st.edges || []).slice(-12);
      } catch (e2) {}
      let objPos = null;
      try {
        objPos = [c.el.object3D.position.x, c.el.object3D.position.y, c.el.object3D.position.z];
      } catch (e3) {}
      hands[hand] = {
        engaged: !!c.isGrabbing,
        physical: { grip: !!c.gripPressed, trigger: c.triggerValue,
          buttonA: !!c.buttonA, buttonB: !!c.buttonB,
          joystickX: c.joystickX, joystickY: c.joystickY },
        resolved: { trigger: c._resolvedTrigger, joystickX: c._resolvedJoystickX },
        effective, fallback, errors, edges, objPos,
      };
    }
    let panelState = null;
    if (p) {
      let mappingStatus = null;
      try {
        mappingStatus = p.mappingStatusText
          ? p.mappingStatusText.getAttribute('value') : null;
      } catch (e) {}
      let schemeText = null;
      try {
        const btn = p.controlSchemeButton;
        const vrb = btn && btn.components ? btn.components['vr-button'] : null;
        schemeText = vrb ? vrb.data.text : null;
      } catch (e) {}
      panelState = { scheme: p.controlScheme, bindings: copy(p.controlBindings),
        pending: !!p.controlMappingPending, mappingOpen: !!p.mappingOpen,
        mappingStatus, schemeText, activeTab: p.activeTab || null,
        unconfirmed: !!p.controlMappingUnconfirmed };
    }
    return {
      connected: !!(m && m.isConnected),
      status: m ? m.connectionStatus : null,
      sequence: m ? m.controllerSequence : null,
      controllerData: m ? copy(m.controllerData) : null,
      runtime: m ? copy(m.runtimeSettings) : null,
      uiButtons: m && m._uiButtonInteractions ? m._uiButtonInteractions.size : null,
      uiGrabs: m && m._uiGrabInteractions ? m._uiGrabInteractions.size : null,
      hands, panel: panelState,
      acks: acks.slice(), states: states.slice(), pageErrors: pageErrors.slice(),
      counts: copy(window.__teleopCounts),
    };
  }

  function findButton(label) {
    const els = document.querySelectorAll('[vr-button]');
    for (let i = 0; i < els.length; i++) {
      const c = els[i].components && els[i].components['vr-button'];
      if (c && c.data && c.data.text === label) return els[i];
    }
    return null;
  }
  function findButtonByPrefix(prefix) {
    const els = document.querySelectorAll('[vr-button]');
    for (let i = 0; i < els.length; i++) {
      const c = els[i].components && els[i].components['vr-button'];
      if (c && c.data && typeof c.data.text === 'string'
        && c.data.text.indexOf(prefix) === 0) return els[i];
    }
    return null;
  }
  // Mapping-modal-scoped lookup: control-tab rows (e.g. 'Trigger: Open')
  // share prefixes with mapping rows (e.g. 'Trigger: ...'), so modal rows
  // are located only among the mapping group's own buttons.
  function mappingRowByPrefix(prefix) {
    try {
      const pel = document.querySelector('#websocket-panel');
      const p = pel && pel.components ? pel.components['websocket-panel'] : null;
      const group = p ? p.mappingGroup : null;
      if (!group) return null;
      const els = group.querySelectorAll('[vr-button]');
      for (let i = 0; i < els.length; i++) {
        const c = els[i].components && els[i].components['vr-button'];
        if (c && c.data && typeof c.data.text === 'string'
          && c.data.text.indexOf(prefix) === 0) return els[i];
      }
    } catch (e) {}
    return null;
  }
  function refreshRaycasters() {
    try {
      const rcs = document.querySelectorAll('[raycaster]');
      for (let i = 0; i < rcs.length; i++) {
        const rc = rcs[i].components && rcs[i].components.raycaster;
        if (rc && typeof rc.refreshObjects === 'function') rc.refreshObjects();
      }
    } catch (e) {}
  }

  // Real ray/trigger click: the SAME A-Frame events the headset raycaster
  // and controller components emit (raycaster-intersected on the button
  // with the hand entity as detail.el; triggerchanged on the hand entity).
  // Boundary: headless Chrome has no XR input source, so the raycast
  // intersection itself is synthesized; the button press/release path
  // (vr-button) and the controller input path (controller-axes) are real.
  function pointAndClick(label, opts) {
    return new Promise((resolve) => {
      opts = opts || {};
      const hand = opts.hand || 'right';
      const pressValue = opts.pressValue === undefined ? 0.7 : opts.pressValue;
      const holdMs = opts.holdMs === undefined ? 150 : opts.holdMs;
      const usePrefix = !!opts.prefix;
      const finish = (out) => resolve(out);
      let btn;
      try {
        install(hand);
        btn = usePrefix ? findButtonByPrefix(label) : findButton(label);
      } catch (e) {
        finish({ ok: false, error: 'install/find failed: ' + e.message });
        return;
      }
      if (!btn) {
        finish({ ok: false, error: 'button not found: ' + label });
        return;
      }
      refreshRaycasters();
      const hel = handEl(hand);
      const st = ensureFake(hand);
      const prevTrig = st.buttons[0].value;
      const out = { ok: true, label, fired: false };
      const onAction = () => { out.fired = true; };
      try {
        btn.emit('raycaster-intersected', { el: hel });
        btn.addEventListener('button-action', onAction);
        setBtn(st, 0, pressValue);
        // Clear the held-on-entry guard exactly like a released trigger
        // would, then press for real (both handlers observe each event).
        hel.emit('triggerchanged', { value: 0 });
        hel.emit('triggerchanged', { value: pressValue });
        out.pressState = readState();
        out.pressSeq = out.pressState.sequence;
        setTimeout(() => {
          try {
            out.holdState = readState();
            hel.emit('triggerchanged', { value: 0 });
            setBtn(st, 0, prevTrig);
            out.releaseState = readState();
            btn.emit('raycaster-intersected-cleared', { el: hel });
          } catch (e) {
            out.ok = false;
            out.error = 'release failed: ' + e.message;
          }
          try { btn.removeEventListener('button-action', onAction); } catch (e) {}
          finish(out);
        }, holdMs);
      } catch (e) {
        try { btn.removeEventListener('button-action', onAction); } catch (e2) {}
        finish({ ok: false, error: 'press failed: ' + e.message });
      }
    });
  }

  function setVisibility(state) {
    try {
      Object.defineProperty(document, 'visibilityState',
        { configurable: true, get: () => state });
    } catch (e) {}
    try {
      Object.defineProperty(document, 'hidden',
        { configurable: true, get: () => state !== 'visible' });
    } catch (e) {}
    try {
      document.dispatchEvent(new Event('visibilitychange'));
    } catch (e) {}
    return { visibilityState: document.visibilityState };
  }

  const api = {
    setGamepad(hand, spec) {
      install(hand);
      const st = ensureFake(hand);
      if (!spec || typeof spec !== 'object') return readState();
      if (spec.trigger !== undefined) setBtn(st, 0, spec.trigger);
      if (spec.grip !== undefined) setBtn(st, 1, !!spec.grip);
      if (spec.stickClick !== undefined) setBtn(st, 3, !!spec.stickClick);
      if (spec.primary !== undefined) setBtn(st, 4, !!spec.primary);
      if (spec.secondary !== undefined) setBtn(st, 5, !!spec.secondary);
      if (typeof spec.stickX === 'number') st.axes[0] = spec.stickX;
      if (typeof spec.stickY === 'number') st.axes[1] = spec.stickY;
      return readState();
    },
    setPose(hand, pos, quat) {
      const c = install(hand);
      const st = ensureFake(hand);
      st.commandedPos = [pos[0], pos[1], pos[2]];
      c.el.object3D.position.set(pos[0], pos[1], pos[2]);
      c.el.object3D.quaternion.set(quat[0], quat[1], quat[2], quat[3]);
      // Verify the write stuck: the production tick/components must not
      // have reset or replaced the pose out from under the synthetic
      // input (a silent pose staleness here becomes a stale latch that
      // poisons the backend IK on the next engage edge).
      const actual = [c.el.object3D.position.x, c.el.object3D.position.y, c.el.object3D.position.z];
      const dx = actual[0] - pos[0], dy = actual[1] - pos[1], dz = actual[2] - pos[2];
      if (Math.sqrt(dx * dx + dy * dy + dz * dz) > 1e-9) {
        throw new Error('setPose did not stick for ' + hand
          + ': wrote ' + JSON.stringify(pos) + ' read ' + JSON.stringify(actual));
      }
      return readState();
    },
    grip(hand, held) {
      const c = install(hand);
      const st = ensureFake(hand);
      // Keep the polled grip button consistent with the event state so the
      // debounced button-1 reconciliation never fights a deliberate hold.
      setBtn(st, 1, !!held);
      c.el.emit(held ? 'gripdown' : 'gripup');
      return readState();
    },
    press(hand, which, held) {
      const c = install(hand);
      const st = ensureFake(hand);
      const right = hand === 'right';
      if (which === 'primary') {
        setBtn(st, 4, !!held);
        c.el.emit(right
          ? (held ? 'abuttondown' : 'abuttonup')
          : (held ? 'xbuttondown' : 'xbuttonup'));
      } else if (which === 'secondary') {
        setBtn(st, 5, !!held);
        c.el.emit(held ? 'bbuttondown' : 'bbuttonup');
      } else if (which === 'stickClick') {
        setBtn(st, 3, !!held);
      } else {
        throw new Error('unknown press target: ' + which);
      }
      return readState();
    },
    stick(hand, x, y) {
      const c = install(hand);
      const st = ensureFake(hand);
      st.axes[0] = x;
      st.axes[1] = y;
      c.el.emit('thumbstickmoved', { x, y });
      return readState();
    },
    disconnectController(hand) {
      install(hand);
      const c = comp(hand);
      ensureFake(hand).gamepadPresent = false;
      // Real loss path: the SAME controllerdisconnected A-Frame event the
      // tracked-controls component emits on hardware loss, so the
      // production stale-input reset + engage-latch release run unmodified.
      // Only the loss itself is synthetic (headless Chrome has no XR). The
      // detail mirrors the real shape ({name}) so unrelated listeners that
      // read it cannot throw on a null detail.
      try { c.el.emit('controllerdisconnected', { name: 'teleop-synthetic' }); } catch (e) {}
      return readState();
    },
    connectController(hand) {
      const c = install(hand);
      const st = ensureFake(hand);
      st.gamepadPresent = true;
      c.controllerTracked = true;
      try { c.el.emit('controllerconnected', { name: 'teleop-synthetic' }); } catch (e) {}
      return readState();
    },
    panelDrag(selector, holdMs) {
      // Real panel-drag path: the SAME A-Frame grab-start/grab-end events
      // super-hands emits on a Quest trigger-drag, delivered to the SAME
      // panel entity that owns the production grab-start/grab-end
      // listeners, so the real panel handlers register the manager
      // _uiGrabInteractions set exactly like hardware input. Only the
      // raycast intersection is synthetic (headless has no XR input
      // source). Resolves after holdMs with the held/released engage state
      // for suppression assertions. NOTE: A-Frame emit() does not reach
      // child listeners, so the target is the component's panel entity
      // itself, not the host whose id the selector names.
      return new Promise((resolve) => {
        holdMs = holdMs === undefined ? 400 : holdMs;
        const finish = (out) => resolve(out);
        let hel, panelEl;
        try {
          install('right');
          hel = handEl('right');
          const host = document.querySelector(selector);
          const comp = host && host.components ? host.components['websocket-panel'] : null;
          panelEl = (comp && comp.panel) || null;
        } catch (e) {
          finish({ ok: false, error: 'install/find failed: ' + e.message });
          return;
        }
        if (!panelEl) {
          finish({ ok: false, error: 'panel with grab handler not found: ' + selector });
          return;
        }
        const out = { ok: true, selector };
        try {
          // Detail shape matches what super-hands emits on a real Quest
          // trigger-drag: its grabbable startButtonOk reads
          // detail.buttonEvent.type against the startButtons
          // ('triggerdown'), and endButtonOk reads 'triggerup'. A missing
          // buttonEvent throws inside super-hands.
          panelEl.emit('grab-start', { hand: hel, buttonEvent: { type: 'triggerdown' } });
          setTimeout(() => {
            try {
              out.heldState = readState();
              out.heldEngaged = !!out.heldState?.hands?.right?.engaged;
              try {
                out.uiActive = window.webSocketManager
                  && typeof window.webSocketManager.hasActiveUiButtonInteraction === 'function'
                  ? window.webSocketManager.hasActiveUiButtonInteraction() : null;
              } catch (e2) { out.uiActive = null; }
              out.heldSeq = out.heldState.sequence;
            } catch (e) {
              out.ok = false;
              out.error = 'held read failed: ' + e.message;
            }
            try {
              panelEl.emit('grab-end', { hand: hel, buttonEvent: { type: 'triggerup' } });
              out.releaseState = readState();
            } catch (e) {
              out.ok = false;
              out.error = 'grab-end failed: ' + e.message;
            }
            finish(out);
          }, holdMs);
        } catch (e) {
          finish({ ok: false, error: 'grab-start failed: ' + e.message });
        }
      });
    },
    setObject3D(hand, present) {
      const c = install(hand);
      ensureFake(hand).posePresent = !!present;
      c.controllerTracked = !!present;
      return readState();
    },
    readState,
    pointAndClick,
    findButtonLabel: (prefix) => {
      const b = findButtonByPrefix(prefix);
      if (!b) return null;
      const c = b.components && b.components['vr-button'];
      return c ? c.data.text : null;
    },
    mappingRowLabel: (prefix) => {
      const b = mappingRowByPrefix(prefix);
      if (!b) return null;
      const c = b.components && b.components['vr-button'];
      return c ? c.data.text : null;
    },
    clickMappingRow: (prefix, holdMs) => {
      const b = mappingRowByPrefix(prefix);
      if (!b) return { ok: false, error: 'mapping row not found: ' + prefix };
      const c = b.components && b.components['vr-button'];
      const label = c ? c.data.text : prefix;
      return api.pointAndClick(label, { holdMs });
    },
    listenerCounts() { return copy(window.__teleopCounts); },
    timerCounts() {
      const c = window.__teleopCounts || {};
      return { timeouts: c.timeouts || 0, intervals: c.intervals || 0 };
    },
    visibility: setVisibility,
    collectConsoleErrors() { return pageErrors.slice(); },
    ackCount() { return acks.length; },
    stateCount() { return states.length; },
  };
  window.__teleop = api;
  return Object.keys(api);
})
`;

// ---------------------------------------------------------------------------
// Minimal CDP client over the global WebSocket (Node 24 built-in).
// ---------------------------------------------------------------------------
class CdpSession {
  constructor(wsUrl) {
    this.wsUrl = wsUrl;
    this.nextId = 1;
    this.pending = new Map();
    this.handlers = new Map();
    this.consoleErrors = [];
    this.pageExceptions = [];
    this.netFailures = [];
  }

  async connect() {
    this.ws = new WebSocket(this.wsUrl);
    await new Promise((resolve, reject) => {
      const t = setTimeout(() => reject(new Error('cdp connect timeout')), 15000);
      this.ws.addEventListener('open', () => { clearTimeout(t); resolve(); });
      this.ws.addEventListener('error', (e) => { clearTimeout(t); reject(new Error('cdp ws error')); });
    });
    this.ws.addEventListener('message', (event) => {
      let msg;
      try { msg = JSON.parse(String(event.data)); } catch { return; }
      if (msg.id !== undefined && this.pending.has(msg.id)) {
        const { resolve, reject } = this.pending.get(msg.id);
        this.pending.delete(msg.id);
        if (msg.error) reject(new Error('cdp: ' + JSON.stringify(msg.error)));
        else resolve(msg.result);
      } else if (msg.method) {
        const list = this.handlers.get(msg.method) || [];
        for (const fn of list) {
          try { fn(msg.params || {}); } catch {}
        }
        this.recordEvent(msg.method, msg.params || {});
      }
    });
  }

  // Environmental-noise classification. The harness page server serves
  // ONLY the static web_ui directory: there is no camera backend (the
  // video-panel /cameras polls fail), no /api/* backend, and no favicon.
  // Those failures are allow-listed as benign-by-origin (localhost page
  // server only); the RAW records are always kept in the output. Anything
  // else -- uncaught exceptions, teleop-path console errors, CDN or asset
  // failures -- is fatal.
  static isBenignConsoleText(text) {
    return String(text || '').includes('Failed to fetch cameras');
  }

  static isBenignNetUrl(url) {
    try {
      const u = new URL(String(url || ''));
      if (u.hostname !== '127.0.0.1' && u.hostname !== 'localhost') return false;
      return u.pathname === '/favicon.ico' || u.pathname === '/cameras'
        || u.pathname.startsWith('/api/');
    } catch {
      return false;
    }
  }

  recordEvent(method, params) {
    if (method === 'Runtime.consoleAPICalled') {
      if (params.type === 'error') {
        const text = (params.args || []).map((a) => a.description || a.value || '').join(' ');
        this.consoleErrors.push({ type: 'console.error', text: text.slice(0, 500) });
      }
    } else if (method === 'Runtime.exceptionThrown') {
      const desc = params.exceptionDetails
        ? (params.exceptionDetails.text + ' ' + ((params.exceptionDetails.exception || {}).description || ''))
        : 'unknown';
      this.pageExceptions.push({ type: 'exception', text: String(desc).slice(0, 500) });
    } else if (method === 'Log.entryAdded') {
      const entry = params.entry || {};
      if (entry.level === 'error') {
        this.pageExceptions.push({ type: 'log.error', text: String(entry.text || '').slice(0, 500) });
      }
    } else if (method === 'Network.loadingFailed') {
      this.netFailures.push({ url: String(params.blockedReason || params.errorText || '') + ' ' + (params.type || '') });
    } else if (method === 'Network.responseReceived') {
      const status = (params.response || {}).status;
      const url = (params.response || {}).url || '';
      if (status >= 400 && !url.includes('control-terminal')) {
        this.netFailures.push({ url, status });
      }
    }
  }

  on(method, fn) {
    if (!this.handlers.has(method)) this.handlers.set(method, []);
    this.handlers.get(method).push(fn);
  }

  send(method, params = {}) {
    const id = this.nextId++;
    const payload = JSON.stringify({ id, method, params });
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      this.ws.send(payload);
      setTimeout(() => {
        if (this.pending.has(id)) {
          this.pending.delete(id);
          reject(new Error('cdp timeout: ' + method));
        }
      }, 30000);
    });
  }

  async evaluate(expression, awaitPromise = false) {
    const res = await this.send('Runtime.evaluate', {
      expression, awaitPromise, returnByValue: true,
    });
    if (res.exceptionDetails) {
      throw new Error('page eval threw: ' + JSON.stringify(res.exceptionDetails).slice(0, 500));
    }
    return res.result ? res.result.value : undefined;
  }

  close() {
    try { this.ws.close(); } catch {}
  }
}

function launchChrome(exe, port, profile, swiftshader) {
  const args = [
    '--headless=new', '--disable-gpu', '--no-first-run',
    '--no-default-browser-check', `--user-data-dir=${profile}`,
    `--remote-debugging-port=${port}`, 'about:blank',
  ];
  if (swiftshader) args.splice(2, 0, '--enable-unsafe-swiftshader');
  return spawn(exe, args, { stdio: 'ignore' });
}

async function waitForTargets(port, timeoutMs) {
  const deadline = Date.now() + timeoutMs;
  let lastErr = null;
  while (Date.now() < deadline) {
    try {
      const res = await fetch(`http://127.0.0.1:${port}/json/list`);
      if (res.ok) {
        const targets = await res.json();
        const page = targets.find((t) => t.type === 'page' && t.webSocketDebuggerUrl);
        if (page) return page;
      }
    } catch (e) { lastErr = e; }
    await sleep(400);
  }
  throw new Error('no page target after ' + timeoutMs + 'ms: ' + (lastErr && lastErr.message));
}

// ---------------------------------------------------------------------------
// Driver helpers (run in Node, drive the page via CDP evaluate).
// ---------------------------------------------------------------------------
function makeHelpers(cdp, opts, shared) {
  const ev = (expr, awaitPromise = false) => cdp.evaluate(expr, awaitPromise);
  const call = (expr) => ev(`window.__teleop.${expr}`);

  async function waitFor(check, { timeout = opts.actionTimeoutMs, poll = 150, desc = 'condition' } = {}) {
    const deadline = Date.now() + timeout;
    let last = null;
    while (Date.now() < deadline) {
      last = await check();
      if (last) return last;
      await sleep(poll);
    }
    throw new Error('timeout waiting: ' + desc + ' last=' + JSON.stringify(last));
  }

  async function readState() {
    return call('readState()');
  }

  async function settle({ minFrames = 3, timeout = opts.actionTimeoutMs } = {}) {
    // Wait until the panel is not staging a mapping send and frames flow.
    const s0 = await readState();
    const seq0 = s0.sequence || 0;
    await waitFor(async () => {
      const s = await readState();
      return !s.panel?.pending && (s.sequence || 0) >= seq0 + minFrames;
    }, { timeout, desc: 'settle (pending clear + frames)' });
    return readState();
  }

  async function waitAcks(count, timeout = opts.actionTimeoutMs) {
    await waitFor(async () => (await ev('window.__teleop.ackCount()')) >= count,
      { timeout, desc: `acks>=${count}` });
  }

  async function clickRow(label, { prefix = false, holdMs = 150 } = {}) {
    const res = await ev(
      `window.__teleop.pointAndClick(${JSON.stringify(label)}, {prefix: ${prefix}, holdMs: ${holdMs}})`,
      true);
    if (!res || !res.ok) throw new Error('pointAndClick failed: ' + JSON.stringify(res));
    return res;
  }

  async function setScheme(target) {
    for (let i = 0; i < 4; i++) {
      const s = await readState();
      if (s.panel && s.panel.scheme === target && !s.panel.pending) return s;
      const ack0 = await ev('window.__teleop.ackCount()');
      await clickRow('Control Scheme:', { prefix: true });
      await waitFor(async () => (await ev('window.__teleop.ackCount()')) > ack0,
        { desc: 'scheme ack' });
      await settle();
      // vr-button re-arm cooldown: a fired button ignores hover re-entry
      // for ~300ms, so consecutive taps on the same row must be spaced.
      await sleep(450);
    }
    const s = await readState();
    if (!s.panel || s.panel.scheme !== target) {
      throw new Error(`scheme did not reach ${target}: ` + JSON.stringify(s.panel));
    }
    return s;
  }

  async function tapMappingRow(inputPrefix, times) {
    // inputPrefix like 'Grip:' / 'Trigger:' / 'A / X:'; taps cycle the row.
    // Modal-scoped lookup: control-tab rows share these prefixes.
    // Every tap must fire through the real ray/trigger path (fired:true);
    // a tap whose held press is cancelled (e.g. by a background panel
    // refresh) fails loudly here instead of silently desyncing the draft.
    for (let i = 0; i < times; i++) {
      const ack0 = await ev('window.__teleop.ackCount()');
      const res = await ev(
        `window.__teleop.clickMappingRow(${JSON.stringify(inputPrefix)}, 150)`, true);
      if (!res || !res.ok || !res.fired) {
        throw new Error(`mapping tap failed ${inputPrefix} #${i}: ` + JSON.stringify(res));
      }
      await waitFor(async () => (await ev('window.__teleop.ackCount()')) > ack0,
        { desc: `mapping ack ${inputPrefix} tap ${i}` });
      await settle();
      // Same-row re-arm cooldown (see setScheme).
      await sleep(450);
    }
  }

  async function ensureConnected() {
    let s = await readState();
    if (s.connected) return s;
    // Real UI path: General tab -> Connect button.
    await clickRow('General');
    await sleep(400);
    await clickRow('Connect');
    await waitFor(async () => (await readState()).connected,
      { timeout: 20000, desc: 'manager connected' });
    // Back to the Control tab for the scheme rows.
    await clickRow('Control');
    await sleep(400);
    return readState();
  }

  return { ev, call, waitFor, readState, settle, waitAcks, clickRow, setScheme, tapMappingRow, ensureConnected };
}

function newResult(scenario, seed) {
  return {
    scenario, seed, ok: true, errors: [], snapshots: {}, phases: [],
    steps: [], counters: null, consoleErrors: [], netFailures: [],
    consoleFatal: [], netFatal: [], pageErrors: [],
    acks: [], states: [], durationMs: 0,
  };
}

function fail(result, message, context) {
  result.ok = false;
  result.errors.push({ message, context: context || null });
}

function phaseSeq(result, name, seqStart, seqEnd, expect) {
  result.phases.push({ name, seqStart, seqEnd, expect: expect || {} });
}

// ---------------------------------------------------------------------------
// Scenarios (browser-side actions; server-side assertions run in the suite).
// ---------------------------------------------------------------------------
const P0 = [0.1, 1.2, -0.3];
const Q_IDENTITY = [0, 0, 0, 1];

async function scen_browser_load(h, result, opts) {
  const ready = await h.ev('window.__teleopReadyCheck()');
  if (!ready || ready.aframeVersion !== '1.5.0') {
    fail(result, 'aframe 1.5.0 not ready', ready);
    return;
  }
  result.snapshots.ready = ready;
  if (!ready.rightAxes || !ready.leftAxes || !ready.manager || !ready.bindings) {
    fail(result, 'page components incomplete', ready);
    return;
  }
  const s0 = await h.ensureConnected();
  result.snapshots.connected = {
    sequence: s0.sequence, status: s0.status,
    controllerData: s0.controllerData, runtime: s0.runtime,
  };
  // Neutral handshake: frames flow, both hands disabled, trigger neutral.
  await h.settle({ minFrames: 5 });
  const ack0 = await h.ev('window.__teleop.ackCount()');
  // Real UI send: cycle the Smoothing row once (harmless for later motion).
  await h.clickRow('Smooth: Balanced', { prefix: true });
  await h.waitAcks(ack0 + 1);
  const s1 = await h.settle();
  const lastAck = (s1.acks || [])[s1.acks.length - 1];
  const lastState = (s1.states || [])[s1.states.length - 1];
  result.snapshots.afterSmoothing = {
    ack: lastAck, state: lastState, runtime: s1.runtime,
    schemeText: s1.panel && s1.panel.schemeText,
  };
  if (!lastAck || lastAck.accepted !== true) fail(result, 'smoothing send not acked', lastAck);
  const runtime = s1.runtime || {};
  if (typeof runtime.natural_wrist_arc !== 'string') {
    fail(result, 'runtime_settings_state lacks natural_wrist_arc', runtime);
  }
  if (!s1.panel || !s1.panel.schemeText
    || s1.panel.schemeText.indexOf('Control Scheme:') !== 0) {
    fail(result, 'Control Scheme row not visible', s1.panel);
  }
  // Live-frame neutrality (evidence, server_retry.jsonl seq 0..3): only
  // the explicit seq-0 handshake carries trigger 0.5 (suite asserts that
  // frame); live Standard frames carry the REAL polled trigger value,
  // which rests at 0 like a Quest trigger at rest. Neutrality here means
  // disengaged (enabled=false) with the rest trigger, never motion.
  const right = (s1.controllerData || {}).right || {};
  if (right.enabled !== false || Math.abs((right.trigger ?? -1) - 0) > 1e-9) {
    fail(result, 'live packet not neutral-rest', right);
  }
}

async function scen_browser_standard(h, result, opts) {
  await h.ensureConnected();
  await h.setScheme('Standard');
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 0, primary: false, secondary: false, grip: false, stickX: 0, stickY: 0, stickClick: false })})`);
  await h.ev(`window.__teleop.setPose('right', ${JSON.stringify(P0)}, ${JSON.stringify(Q_IDENTITY)})`);
  await h.settle({ minFrames: 5 });

  // Engage: grip press latches grabStart at P0.
  await h.ev(`window.__teleop.grip('right', true)`);
  await h.settle({ minFrames: 3 });
  let s = await h.readState();
  if (!s.hands.right.engaged) fail(result, 'grip did not engage', s.hands.right);
  const seqEngaged = s.sequence;

  // Pose translation while engaged.
  for (let i = 1; i <= 6; i++) {
    const p = [P0[0] + 0.008 * i, P0[1], P0[2]];
    await h.ev(`window.__teleop.setPose('right', ${JSON.stringify(p)}, ${JSON.stringify(Q_IDENTITY)})`);
    await sleep(120);
  }
  s = await h.readState();
  const seqMoved = s.sequence;
  // Standard analog mapping transmits the RAW trigger value (evidence:
  // engaged_move frames all carry 0.0 = the fake-gamepad rest value set
  // above); 0.5 is only the digital/clutch neutral, not the analog rest.
  phaseSeq(result, 'engaged_move', seqEngaged, seqMoved,
    { enabled: true, trigger: 0, joystickX: 0, moved: true });

  // Release => hold (static pose).
  await h.ev(`window.__teleop.grip('right', false)`);
  await sleep(350);
  s = await h.readState();
  if (s.hands.right.engaged) fail(result, 'release did not disengage', s.hands.right);
  const seqReleased = s.sequence;
  phaseSeq(result, 'released_hold', seqMoved, seqReleased,
    { enabled: false, trigger: 0, joystickX: 0, hold: true });

  // Trigger sweep both directions while engaged (grip re-press).
  await h.ev(`window.__teleop.grip('right', true)`);
  await h.settle({ minFrames: 3 });
  const sweepBounds = [];
  for (const value of [1.0, 0.0, 0.5]) {
    const b0 = (await h.readState()).sequence;
    await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: value })})`);
    await h.waitFor(async () => {
      const q = await h.readState();
      return Math.abs(q.hands.right.physical.trigger - value) < 1e-9;
    }, { desc: `trigger poll ${value}` });
    await sleep(400);
    const b1 = (await h.readState()).sequence;
    sweepBounds.push({ value, seqStart: b0, seqEnd: b1 });
    const trig = (await h.readState()).hands.right.resolved.trigger;
    if (Math.abs(trig - value) > 1e-9) {
      fail(result, `sweep resolver mismatch at ${value}`, { resolved: trig });
    }
  }
  result.snapshots.sweep = sweepBounds;
  phaseSeq(result, 'trigger_sweep', sweepBounds[0].seqStart,
    sweepBounds[sweepBounds.length - 1].seqEnd, { enabled: true });
  await h.ev(`window.__teleop.grip('right', false)`);
  await sleep(250);

  // Thumbstick X => wrist_roll while engaged.
  await h.ev(`window.__teleop.grip('right', true)`);
  await h.settle({ minFrames: 3 });
  const r0 = (await h.readState()).sequence;
  await h.ev(`window.__teleop.stick('right', 1.0, 0)`);
  await h.waitFor(async () => {
    const q = await h.readState();
    return Math.abs(q.hands.right.physical.joystickX - 1.0) < 1e-9;
  }, { desc: 'stick poll 1.0' });
  await sleep(700);
  const r1 = (await h.readState()).sequence;
  const rollOut = (await h.readState()).hands.right.resolved.joystickX;
  if (Math.abs(rollOut - 1.0) > 1e-9) fail(result, 'stick resolver mismatch', { rollOut });
  await h.ev(`window.__teleop.stick('right', 0, 0)`);
  await h.ev(`window.__teleop.grip('right', false)`);
  await sleep(250);
  phaseSeq(result, 'roll_hold', r0, r1,
    { enabled: true, trigger: 0.5, joystickX: 1.0, rollNegative: true });
}

async function scen_browser_alternative(h, result, opts) {
  await h.ensureConnected();
  await h.setScheme('Alternative');
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 0.5, primary: false, secondary: false, grip: false, stickX: 0, stickY: 0 })})`);
  await h.ev(`window.__teleop.setPose('right', ${JSON.stringify(P0)}, ${JSON.stringify(Q_IDENTITY)})`);
  await h.settle({ minFrames: 5 });
  await h.ev(`window.__teleop.grip('right', true)`);
  await h.settle({ minFrames: 3 });
  let s = await h.readState();
  if (!s.hands.right.engaged) fail(result, 'alternative grip did not engage', s.hands.right);

  async function holdButtons(primary, secondary, name, expectTrigger) {
    const b0 = (await h.readState()).sequence;
    await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ primary, secondary })})`);
    await h.ev(`window.__teleop.press('right', 'primary', ${primary})`);
    await h.ev(`window.__teleop.press('right', 'secondary', ${secondary})`);
    await sleep(400);
    const q = await h.readState();
    const b1 = q.sequence;
    const trig = q.hands.right.resolved.trigger;
    if (Math.abs(trig - expectTrigger) > 1e-9) {
      fail(result, `${name}: resolved trigger ${trig} != ${expectTrigger}`, q.hands.right);
    }
    phaseSeq(result, name, b0, b1, { enabled: true, trigger: expectTrigger, joystickX: 0 });
  }

  // Under the default "Press Trigger to Open": A closes (0.0), B opens
  // (1.0). B runs FIRST: the Quest-like trigger rest (0) drives the
  // velocity gripper fully closed before any button is pressed, so A-first
  // would start saturated with no measurable close excursion. Opening
  // from 0 then closing from ~100 gives both directions full travel.
  await holdButtons(false, true, 'alt_open_B', 1.0);
  await holdButtons(true, false, 'alt_close_A', 0.0);
  await holdButtons(true, true, 'alt_both_neutral', 0.5);
  await holdButtons(false, false, 'alt_none_neutral', 0.5);
  await h.ev(`window.__teleop.grip('right', false)`);
  await sleep(250);
}

async function ensureCustomClutch(h, result) {
  // From a Standard-derived Custom draft: Grip engage->open->close->none
  // (3 taps), Trigger analog->none->engage (2 taps). Exactly-one-engage
  // transfer moves the clutch atomically on the final tap.
  await h.setScheme('Custom');
  let s = await h.readState();
  if (!s.panel.mappingOpen) {
    await h.clickRow('Edit Mapping');
    await sleep(500);
    s = await h.readState();
  }
  if (!s.panel.mappingOpen) throw new Error('mapping modal did not open: ' + JSON.stringify(s.panel));
  await h.tapMappingRow('Grip:', 3);
  await h.tapMappingRow('Trigger:', 2);
  await h.clickRow('Done');
  await h.settle();
  s = await h.readState();
  const bindings = (s.hands.right.effective || {}).bindings || {};
  if (s.hands.right.effective?.scheme !== 'Custom' || bindings.trigger !== 'engage') {
    throw new Error('clutch map not effective: ' + JSON.stringify(s.hands.right.effective));
  }
  if (s.hands.right.fallback) throw new Error('clutch map unexpectedly in fallback');
  return s;
}

async function scen_browser_custom_clutch(h, result, opts) {
  await h.ensureConnected();
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 0, primary: false, secondary: false, grip: false, stickX: 0, stickY: 0 })})`);
  await h.ev(`window.__teleop.setPose('right', ${JSON.stringify(P0)}, ${JSON.stringify(Q_IDENTITY)})`);
  await h.settle({ minFrames: 5 });
  await ensureCustomClutch(h, result);
  // Pose-staleness check (evidence hunt, 20260917-203231 artifact): the
  // commanded pose may have been reset during the modal UI clicks. Read
  // back the live object3D position BEFORE re-asserting; a mismatch here
  // names the reset window precisely.
  {
    const pre = await h.readState();
    const actual = (((pre.hands || {}).right || {}).objPos || [0, 0, 0]);
    result.snapshots.poseAfterModal = actual;
  }

  // Drive the clutch: trigger 0 -> 1 engages; packet trigger pinned at 0.5.
  // Engage-edge hygiene (evidence, 20260917-203231 artifact): the first
  // engaged frame once carried the ABSOLUTE pose (grabStart latched at the
  // origin after ~5s of modal UI clicks), injecting a ~1.2m phantom step
  // that wound up the real IK into a limit cycle spanning the hold window.
  // The production contract latches "current pose" at the edge, so the
  // test re-asserts the commanded pose immediately before the edge and
  // fails fast if the first transmitted delta is not ~0 (phantom
  // detector: converts silent backend poisoning into loud evidence).
  await h.ev(`window.__teleop.setPose('right', ${JSON.stringify(P0)}, ${JSON.stringify(Q_IDENTITY)})`);
  await sleep(120);
  const b0 = (await h.readState()).sequence;
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 1.0 })})`);
  await h.waitFor(async () => (await h.readState()).hands.right.engaged === true,
    { desc: 'clutch engage' });
  await h.settle({ minFrames: 3 });
  {
    // Edge-attributed phantom check: the last rising edge must have
    // latched ~the commanded pose. Latch/object/commanded triples are
    // recorded page-side by the install() edge wrappers.
    const e = await h.readState();
    const edges = (((e.hands || {}).right || {}).edges || []).filter(
      (x) => x && x.edge === 'rising');
    const last = edges[edges.length - 1];
    result.snapshots.engageEdge = last || null;
    if (last && last.latchPos && last.commanded) {
      const dx = last.latchPos[0] - last.commanded[0];
      const dy = last.latchPos[1] - last.commanded[1];
      const dz = last.latchPos[2] - last.commanded[2];
      const drift = Math.sqrt(dx * dx + dy * dy + dz * dz);
      if (!(drift < 0.05)) {
        fail(result, 'stale latch at engage edge (IK would wind up)',
          { latchPos: last.latchPos, commanded: last.commanded, objPos: last.objPos });
      }
    }
    const pos = (((e.controllerData || {}).right || {}).pos || [0, 0, 0]);
    const norm = Math.sqrt(pos[0] * pos[0] + pos[1] * pos[1] + pos[2] * pos[2]);
    if (!(norm < 0.05)) {
      fail(result, 'phantom engage delta (IK would wind up)', { pos });
    }
  }
  // Move the pose while engaged (arm must move; gripper must not).
  for (let i = 1; i <= 4; i++) {
    const p = [P0[0] + 0.008 * i, P0[1], P0[2]];
    await h.ev(`window.__teleop.setPose('right', ${JSON.stringify(p)}, ${JSON.stringify(Q_IDENTITY)})`);
    await sleep(120);
  }
  let q = await h.readState();
  const b1 = q.sequence;
  if (Math.abs(q.hands.right.resolved.trigger - 0.5) > 1e-9) {
    fail(result, 'clutch packet trigger not pinned', q.hands.right.resolved);
  }
  phaseSeq(result, 'clutch_engaged', b0, b1,
    { enabled: true, trigger: 0.5, joystickX: 0, moved: true, gripHold: true });
  // Deterministic release: trigger back under the release threshold.
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 0.0 })})`);
  await h.waitFor(async () => (await h.readState()).hands.right.engaged === false,
    { desc: 'clutch release' });
  await sleep(300);
  q = await h.readState();
  if (Math.abs(q.hands.right.resolved.trigger - 0.5) > 1e-9) {
    fail(result, 'clutch release trigger not 0.5', q.hands.right.resolved);
  }
  phaseSeq(result, 'clutch_released', b1, q.sequence,
    { enabled: false, trigger: 0.5, joystickX: 0, hold: true });
}

async function scen_browser_scheme_switch(h, result, opts) {
  await h.ensureConnected();
  await h.setScheme('Standard');
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 0.5, grip: false })})`);
  await h.ev(`window.__teleop.setPose('right', ${JSON.stringify(P0)}, ${JSON.stringify(Q_IDENTITY)})`);
  await h.settle({ minFrames: 5 });

  // Engaged switch: grip held while cycling to Alternative.
  await h.ev(`window.__teleop.grip('right', true)`);
  await h.settle({ minFrames: 3 });
  let s = await h.readState();
  if (!s.hands.right.engaged) fail(result, 'pre-switch engage failed', s.hands.right);
  const ack0 = await h.ev('window.__teleop.ackCount()');
  const w0 = s.sequence;
  await h.clickRow('Control Scheme:', { prefix: true });
  await h.waitAcks(ack0 + 1);
  s = await h.settle();
  const w1 = s.sequence;
  if (s.hands.right.engaged) fail(result, 'engaged switch did not force release', s.hands.right);
  if (s.panel.scheme !== 'Alternative') fail(result, 'switch did not reach Alternative', s.panel);
  phaseSeq(result, 'switch_engaged_std_alt', w0, w1, { hold: true });
  result.snapshots.switch1 = { acks: s.acks.slice(-2) };
  // Arc/Pivot baseline starts AFTER the first apply+ack: manager runtime
  // hydrates from authoritative broadcasts, so a pre-switch capture is
  // still empty (vacuous undefined-vs-value mismatch). The server-side
  // switch:arc-pivot check independently covers every acked apply.
  const arcBefore = (await h.readState()).runtime || {};
  if (arcBefore.natural_wrist_arc === undefined
    || arcBefore.wrist_pivot_compensation === undefined) {
    fail(result, 'Arc/Pivot baseline not hydrated after first switch', arcBefore);
  }

  // Disengaged switches: Alternative -> Custom -> Standard.
  await h.ev(`window.__teleop.grip('right', false)`);
  await sleep(300);
  for (const target of ['Custom', 'Standard']) {
    const a0 = await h.ev('window.__teleop.ackCount()');
    const v0 = (await h.readState()).sequence;
    await h.clickRow('Control Scheme:', { prefix: true });
    await h.waitAcks(a0 + 1);
    // Switching TO Custom auto-opens the mapping modal; close it via Done.
    let q = await h.settle();
    if (q.panel.mappingOpen) {
      await h.clickRow('Done');
      q = await h.settle();
    }
    const v1 = q.sequence;
    if (q.panel.scheme !== target) fail(result, `switch did not reach ${target}`, q.panel);
    phaseSeq(result, `switch_disengaged_to_${target.toLowerCase()}`, v0, v1, { hold: true });
    await sleep(450);
  }
  const arcAfter = (await h.readState()).runtime || {};
  result.snapshots.arcPivot = {
    before: { arc: arcBefore.natural_wrist_arc, pivot: arcBefore.wrist_pivot_compensation },
    after: { arc: arcAfter.natural_wrist_arc, pivot: arcAfter.wrist_pivot_compensation },
  };
  if (arcBefore.natural_wrist_arc !== arcAfter.natural_wrist_arc
    || arcBefore.wrist_pivot_compensation !== arcAfter.wrist_pivot_compensation) {
    fail(result, 'Arc/Pivot values did not survive scheme switches', result.snapshots.arcPivot);
  }
}

async function scen_browser_invalid_fallback(h, result, opts) {
  await h.ensureConnected();
  await h.setScheme('Custom');
  let s = await h.readState();
  if (!s.panel.mappingOpen) {
    await h.clickRow('Edit Mapping');
    await sleep(500);
    s = await h.readState();
  }
  if (!s.panel.mappingOpen) throw new Error('mapping modal did not open');
  // Remove the only engage input (Grip engage->open->close->none): the
  // stored draft is transport-valid but semantically invalid.
  const v0 = s.sequence;
  await h.tapMappingRow('Grip:', 3);
  s = await h.settle();
  const v1 = s.sequence;
  result.snapshots.fallback = {
    mappingStatus: s.panel.mappingStatus,
    effective: s.hands.right.effective,
    fallback: s.hands.right.fallback,
    errors: s.hands.right.errors,
  };
  if (!s.panel.mappingStatus || s.panel.mappingStatus.indexOf('Standard fallback') === -1) {
    fail(result, 'panel does not show fallback', s.panel);
  }
  if (s.hands.right.effective?.scheme !== 'Standard' || !s.hands.right.fallback) {
    fail(result, 'browser resolver not in Standard fallback', s.hands.right.effective);
  }
  phaseSeq(result, 'invalid_apply', v0, v1, { hold: true, fallbackStandard: true });
  await h.clickRow('Done');
  await h.settle();
}

async function scen_browser_ui_precedence(h, result, opts) {
  await h.ensureConnected();
  await h.ev(`window.__teleop.setPose('right', ${JSON.stringify(P0)}, ${JSON.stringify(Q_IDENTITY)})`);
  await h.settle({ minFrames: 5 });
  // Harmless rows to click (each click sends real settings + ack).
  const clickTargets = ['Smooth: Balanced', 'Grip Speed: Normal', 'Workspace Scale: 1:1', 'Trigger: Open'];

  async function suppressCase(name, setup, holdInput, releaseInput, label) {
    await setup();
    await h.settle({ minFrames: 3 });
    let s = await h.readState();
    if (!s.hands.right.engaged) {
      fail(result, `${name}: engage input did not engage`, s.hands.right);
      return;
    }
    const seqEngaged = s.sequence;
    // Real pointer/raycast ordering: hover + trigger press on a panel row
    // while the engage input is physically held.
    const click = await h.ev(
      `window.__teleop.pointAndClick(${JSON.stringify(label)}, {holdMs: 300})`, true);
    if (!click || !click.ok || !click.fired) {
      fail(result, `${name}: UI click did not fire`, click);
      return;
    }
    const holdEngaged = click.holdState?.hands?.right?.engaged;
    if (holdEngaged !== false) {
      fail(result, `${name}: engage not suppressed during UI interaction`, click.holdState?.hands?.right);
    }
    phaseSeq(result, `${name}_suppressed`, click.pressSeq, click.holdState.sequence,
      { enabled: false, trigger: 0.5 });
    await h.settle({ minFrames: 2 });
    // Ending the interaction resumes only via a FRESH release + press
    // (requireFreshEngage latch): still disengaged without re-press.
    s = await h.readState();
    if (s.hands.right.engaged) {
      fail(result, `${name}: re-engaged without fresh press`, s.hands.right);
    }
    await releaseInput();
    await sleep(200);
    const seqPreFresh = (await h.readState()).sequence;
    await holdInput();
    await h.settle({ minFrames: 3 });
    s = await h.readState();
    if (!s.hands.right.engaged) {
      fail(result, `${name}: fresh press did not re-engage`, s.hands.right);
    }
    // Dwell engaged past the suite's phase-window edge trim (150 ms per
    // edge) so the re-engaged tail is observed rather than trimmed away;
    // the window below therefore covers sustained re-engagement only. The
    // strict page-side assertions above plus the suite's dedicated
    // precedence:anyEnabled check cover re-engagement. Keep the phase for
    // windowing only (no single enabled value fits the full span, which
    // includes the suppressed interval and disengaged gap by construction).
    await sleep(400);
    s = await h.readState();
    if (!s.hands.right.engaged) {
      fail(result, `${name}: re-engage did not hold`, s.hands.right);
    }
    phaseSeq(result, `${name}_reengaged`, seqPreFresh, s.sequence, {});
    await releaseInput();
    await sleep(200);
    result.snapshots[name] = { clickLabel: label, fired: click.fired };
  }

  const gripHold = () => h.ev(`window.__teleop.grip('right', true)`);
  const gripRelease = () => h.ev(`window.__teleop.grip('right', false)`);

  // grip source (Alternative keeps the UI gate active; Standard is exempt).
  await h.setScheme('Alternative');
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 0, primary: false, secondary: false, grip: false, stickX: 0, stickY: 0 })})`);
  await suppressCase('grip', async () => { await gripHold(); }, gripHold, gripRelease, clickTargets[0]);

  // trigger source (Custom clutch).
  await h.setScheme('Custom');
  let s = await h.readState();
  if (!s.panel.mappingOpen) { await h.clickRow('Edit Mapping'); await sleep(500); }
  await h.tapMappingRow('Grip:', 3);
  // Standard-seeded stored draft (not Alternative-effective): Grip
  // engage->open->close->none (3 taps), Trigger analog->none->engage
  // (2 taps). Exactly-one-engage transfer keeps the draft valid.
  await h.tapMappingRow('Trigger:', 2);
  await h.clickRow('Done');
  await h.settle();
  s = await h.readState();
  if (s.hands.right.effective?.bindings?.trigger !== 'engage') {
    throw new Error('trigger-clutch map not effective: ' + JSON.stringify(s.hands.right.effective));
  }
  const trigHold = () => h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 1.0 })})`);
  const trigRelease = () => h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 0.0 })})`);
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 0.0 })})`);
  await suppressCase('trigger', trigHold, trigHold, trigRelease, clickTargets[1]);

  // A/X source: transfer engage to face_primary with one tap.
  await h.clickRow('Edit Mapping');
  await sleep(500);
  await h.tapMappingRow('A / X:', 1);
  await h.clickRow('Done');
  await h.settle();
  s = await h.readState();
  if (s.hands.right.effective?.bindings?.face_primary !== 'engage') {
    throw new Error('A-engage map not effective: ' + JSON.stringify(s.hands.right.effective));
  }
  const aHold = () => h.ev(`window.__teleop.press('right', 'primary', true)`);
  const aRelease = () => h.ev(`window.__teleop.press('right', 'primary', false)`);
  await suppressCase('face_primary', aHold, aHold, aRelease, clickTargets[2]);

  // stick source: transfer engage to thumbstick_right. The production
  // stick-reserve rule requires thumbstick_x (and the other directions) to
  // be none while a stick direction holds engage, so Thumbstick X goes to
  // none first (analog->none); every intermediate draft stays valid.
  await h.clickRow('Edit Mapping');
  await sleep(500);
  await h.tapMappingRow('Thumbstick X:', 1);
  await h.tapMappingRow('Thumbstick Right:', 1);
  await h.clickRow('Done');
  await h.settle();
  s = await h.readState();
  if (s.hands.right.effective?.bindings?.thumbstick_right !== 'engage') {
    throw new Error('stick-engage map not effective: ' + JSON.stringify(s.hands.right.effective));
  }
  const stickHold = () => h.ev(`window.__teleop.stick('right', 1.0, 0)`);
  const stickRelease = () => h.ev(`window.__teleop.stick('right', 0, 0)`);
  await suppressCase('stick', stickHold, stickHold, stickRelease, clickTargets[3]);
}

function smokeStep(result, n, name, ok, detail) {
  result.steps.push({ n, name, pass: !!ok, detail: detail || null });
  if (!ok) fail(result, `smoke step ${n} (${name}) failed`, detail);
}

// Canonical full-stack smoke: one named scenario through the REAL
// production page + REAL websocket + REAL backend pipeline + fake robot
// sink, with an assertion at every page-side step. Orchestrator/server-side
// steps (1, 2, 7, 9, 11, 16, 20) are asserted by browser_suite.py over the
// server JSONL; the phase windows recorded here are the suite's evidence.
async function scen_full_stack_smoke(h, result, opts) {
  result.steps = [];

  // Step 3: production page open (readiness itself is gated by main; pin
  // evidence that the real assets, scene, components, manager, bindings
  // are live and only the XR hardware is synthetic).
  const ready = await h.ev('window.__teleopReadyCheck()');
  smokeStep(result, 3, 'open production page (real assets, synthetic XR only)',
    !!(ready && ready.aframeVersion === '1.5.0' && ready.sceneLoaded
      && ready.rightAxes && ready.leftAxes && ready.manager && ready.bindings),
    ready);

  // Step 4: connect + handshake through the real UI.
  let s = await h.ensureConnected();
  await h.settle({ minFrames: 5 });
  s = await h.readState();
  smokeStep(result, 4, 'connect websocket + handshake',
    !!(s.connected && (s.sequence || 0) > 0),
    { sequence: s.sequence, status: s.status });

  // Step 5: synthetic Grip Engage (Standard).
  await h.setScheme('Standard');
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 0, primary: false, secondary: false, grip: false, stickX: 0, stickY: 0, stickClick: false })})`);
  await h.ev(`window.__teleop.setPose('right', ${JSON.stringify(P0)}, ${JSON.stringify(Q_IDENTITY)})`);
  await h.settle({ minFrames: 5 });
  await h.ev(`window.__teleop.grip('right', true)`);
  await h.settle({ minFrames: 3 });
  s = await h.readState();
  const seqEngaged = s.sequence;
  smokeStep(result, 5, 'synthetic Grip Engage (Standard)',
    s.hands.right.engaged === true, s.hands.right);

  // Step 6: synthetic controller translation.
  for (let i = 1; i <= 6; i++) {
    const p = [P0[0] + 0.008 * i, P0[1], P0[2]];
    await h.ev(`window.__teleop.setPose('right', ${JSON.stringify(p)}, ${JSON.stringify(Q_IDENTITY)})`);
    await sleep(120);
  }
  s = await h.readState();
  const seqMoved = s.sequence;
  phaseSeq(result, 'smoke_engaged_move', seqEngaged, seqMoved,
    { enabled: true, trigger: 0, joystickX: 0, moved: true });
  smokeStep(result, 6, 'synthetic controller translation',
    seqMoved > seqEngaged, { seqEngaged, seqMoved });

  // Step 8: release Grip.
  await h.ev(`window.__teleop.grip('right', false)`);
  await sleep(350);
  s = await h.readState();
  const seqReleased = s.sequence;
  phaseSeq(result, 'smoke_released_hold', seqMoved, seqReleased,
    { enabled: false, trigger: 0, joystickX: 0, hold: true });
  smokeStep(result, 8, 'release Grip', s.hands.right.engaged === false,
    s.hands.right);

  // Step 10: switch to Alternative through the real UI.
  const w0 = s.sequence;
  const ack0 = await h.ev('window.__teleop.ackCount()');
  await h.clickRow('Control Scheme:', { prefix: true });
  await h.waitAcks(ack0 + 1);
  s = await h.settle();
  const w1 = s.sequence;
  phaseSeq(result, 'smoke_switch_hold', w0, w1, { enabled: false, hold: true });
  smokeStep(result, 10, 'switch to Alternative through real UI',
    s.panel.scheme === 'Alternative' && s.hands.right.engaged === false,
    s.panel);

  // Step 12: A/X Close through the synthetic gamepad (Alternative digital
  // gripper under "Press Trigger to Open": B opens -> 1.0, A closes -> 0.0).
  // B runs FIRST: the Quest-like trigger rest (0) drives the velocity
  // gripper fully closed before any button is pressed, so A-first would
  // start saturated with no measurable close excursion. Opening from 0
  // then closing from ~100 gives the close direction full travel.
  await h.ev(`window.__teleop.grip('right', true)`);
  await h.settle({ minFrames: 3 });
  s = await h.readState();
  if (!s.hands.right.engaged) {
    smokeStep(result, 12, 'A/X Close -> close-direction gripper excursion',
      false, { reason: 're-engage under Alternative failed', hands: s.hands.right });
  } else {
    await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ secondary: true })})`);
    await h.ev(`window.__teleop.press('right', 'secondary', true)`);
    await sleep(450);
    s = await h.readState();
    const trigOpen = s.hands.right.resolved.trigger;
    await h.ev(`window.__teleop.press('right', 'secondary', false)`);
    await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ secondary: false })})`);
    await sleep(200);
    const c0 = (await h.readState()).sequence;
    await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ primary: true })})`);
    await h.ev(`window.__teleop.press('right', 'primary', true)`);
    await sleep(450);
    s = await h.readState();
    const c1 = s.sequence;
    const trigClose = s.hands.right.resolved.trigger;
    phaseSeq(result, 'smoke_alt_close', c0, c1,
      { enabled: true, trigger: 0.0, joystickX: 0 });
    smokeStep(result, 12, 'A/X Close -> close-direction gripper excursion',
      Math.abs(trigOpen - 1.0) < 1e-9 && Math.abs(trigClose - 0.0) < 1e-9,
      s.hands.right);
    // Step 13: release -> neutral/hold.
    await h.ev(`window.__teleop.press('right', 'primary', false)`);
    await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ primary: false })})`);
    await sleep(350);
    s = await h.readState();
    const c2 = s.sequence;
    phaseSeq(result, 'smoke_alt_neutral', c1, c2,
      { enabled: true, trigger: 0.5, joystickX: 0 });
    smokeStep(result, 13, 'release -> neutral/hold',
      Math.abs(s.hands.right.resolved.trigger - 0.5) < 1e-9, s.hands.right);
  }
  await h.ev(`window.__teleop.grip('right', false)`);
  await sleep(250);

  // Step 14: Trigger-as-Clutch Custom map through the real Edit Mapping modal.
  let clutchOk = false;
  let clutchDetail = null;
  try {
    await ensureCustomClutch(h, result);
    clutchOk = true;
  } catch (e) {
    clutchDetail = e && e.message;
  }
  s = await h.readState();
  smokeStep(result, 14, 'Trigger-as-Clutch Custom map via Edit Mapping modal',
    clutchOk, clutchDetail || s.hands.right.effective);
  if (!clutchOk) return;

  // Step 15: UI interaction while the clutch is held: a real panel-button
  // click plus a real panel drag (grab-start/grab-end path).
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 0.0 })})`);
  await h.ev(`window.__teleop.setPose('right', ${JSON.stringify(P0)}, ${JSON.stringify(Q_IDENTITY)})`);
  await h.settle({ minFrames: 3 });
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 1.0 })})`);
  await h.waitFor(async () => (await h.readState()).hands.right.engaged === true,
    { desc: 'smoke clutch engage' });
  await h.settle({ minFrames: 2 });
  const u0 = (await h.readState()).sequence;
  const click = await h.ev(
    `window.__teleop.pointAndClick('Smooth: Balanced', {prefix: true, holdMs: 300})`, true);
  const clickOk = !!(click && click.ok && click.fired
    && click.holdState?.hands?.right?.engaged === false);
  // Re-engage fresh (the click suppression latched requireFreshEngage),
  // then drag the panel while actively engaged: the grab must suppress.
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 0.0 })})`);
  await sleep(200);
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 1.0 })})`);
  await h.waitFor(async () => (await h.readState()).hands.right.engaged === true,
    { desc: 'smoke clutch re-engage before drag' });
  await sleep(250);
  const drag = await h.ev(
    `window.__teleop.panelDrag('#websocket-panel', 400)`, true);
  const dragOk = !!(drag && drag.ok && drag.heldEngaged === false
    && drag.uiActive === true);
  s = await h.readState();
  const u1 = s.sequence;
  phaseSeq(result, 'smoke_ui_suppressed', u0, u1, { hold: true, gripHold: true });
  smokeStep(result, 15, 'UI button click + panel drag while clutch held',
    clickOk && dragOk, { click: click && { fired: click.fired }, drag });
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 0.0 })})`);
  await sleep(300);

  // Steps 17-19: socket disconnect/reconnect through the real UI with the
  // clutch HELD across the outage. This is the path that genuinely requires
  // fresh engagement: the connection-status listener force-releases and
  // re-arms the resolver latch, while the held physical input (never
  // neutralized mid-outage) keeps the latch armed, so the reconnected
  // session transmits enabled=false until a real release+repress. (An XR
  // controller loss cannot prove this: the production poll resets lost
  // inputs to neutral, which clears the fresh-engage latch by design.)
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 0.0 })})`);
  await sleep(200);
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 1.0 })})`);
  await h.waitFor(async () => (await h.readState()).hands.right.engaged === true,
    { desc: 'smoke clutch engage before outage' });
  await h.settle({ minFrames: 2 });
  const d0 = (await h.readState()).sequence;
  // Step 17: Disconnect through the real UI (General tab toggle row).
  await h.clickRow('General');
  await sleep(400);
  const disc = await h.ev(
    `window.__teleop.pointAndClick('Disconnect', {holdMs: 300})`, true);
  if (!disc || !disc.ok || !disc.fired) {
    smokeStep(result, 17, 'disconnect through real UI (synthetic ray)',
      false, { reason: 'Disconnect click did not fire', disc });
  } else {
    await h.waitFor(async () => (await h.readState()).connected === false,
      { timeout: 20000, desc: 'socket disconnected' });
    await sleep(400);
    s = await h.readState();
    smokeStep(result, 17, 'disconnect through real UI (synthetic ray)',
      s.connected === false && s.hands.right.engaged === false, s.hands.right);
  }

  // Step 18: reconnect through the real UI while the clutch stays held.
  const conn = await h.ev(
    `window.__teleop.pointAndClick('Connect', {holdMs: 300})`, true);
  if (!conn || !conn.ok || !conn.fired) {
    smokeStep(result, 18, 'reconnect while mapped input held',
      false, { reason: 'Connect click did not fire', conn });
  } else {
    await h.waitFor(async () => (await h.readState()).connected === true,
      { timeout: 20000, desc: 'socket reconnected' });
    await h.settle({ minFrames: 3 });
    s = await h.readState();
    smokeStep(result, 18, 'reconnect while mapped input held',
      s.connected === true && s.hands.right.engaged === false, s.hands.right);
  }

  // Step 19: fresh engagement required (no motion until release+repress).
  const stillHeld = (await h.readState()).hands.right.engaged === false;
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 0.0 })})`);
  await sleep(250);
  const r1 = (await h.readState()).sequence;
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 1.0 })})`);
  await h.waitFor(async () => (await h.readState()).hands.right.engaged === true,
    { desc: 'smoke fresh re-engage after reconnect' });
  await h.settle({ minFrames: 2 });
  s = await h.readState();
  phaseSeq(result, 'smoke_outage_hold', d0, r1, { hold: true, gripHold: true });
  // Production resets controllerSequence to 0 on (re)connect
  // (websocket-manager connect()), so post-outage sequence numbers restart
  // at zero: this window spans the reset and the re-engaged window below
  // lives entirely in the second sequence epoch. The markers tell
  // browser_suite.py how to scope the server-side windows.
  result.phases[result.phases.length - 1].spanReset = true;
  smokeStep(result, 19, 'fresh engagement required (no motion until release+repress)',
    stillHeld && s.hands.right.engaged === true, s.hands.right);
  // Prove the re-engaged path moves again: small pose translation.
  const g0 = s.sequence;
  for (let i = 1; i <= 3; i++) {
    const p = [P0[0] + 0.008 * i, P0[1], P0[2]];
    await h.ev(`window.__teleop.setPose('right', ${JSON.stringify(p)}, ${JSON.stringify(Q_IDENTITY)})`);
    await sleep(120);
  }
  s = await h.readState();
  phaseSeq(result, 'smoke_reengaged_move', g0, s.sequence,
    { enabled: true, trigger: 0.5, joystickX: 0, moved: true, gripHold: true });
  result.phases[result.phases.length - 1].epoch = 2;
  await h.ev(`window.__teleop.setGamepad('right', ${JSON.stringify({ trigger: 0.0 })})`);
  await sleep(250);
}

const SCENARIOS = {
  browser_load: scen_browser_load,
  browser_standard: scen_browser_standard,
  browser_alternative: scen_browser_alternative,
  browser_custom_clutch: scen_browser_custom_clutch,
  browser_scheme_switch: scen_browser_scheme_switch,
  browser_invalid_fallback: scen_browser_invalid_fallback,
  browser_ui_precedence: scen_browser_ui_precedence,
  full_stack_smoke: scen_full_stack_smoke,
};

// ---------------------------------------------------------------------------
// Main.
// ---------------------------------------------------------------------------
async function main() {
  const opts = parseArgs(process.argv);
  const started = Date.now();
  const result = newResult(opts.scenario, opts.seed);
  let chrome = null;
  let profile = null;
  let cdp = null;
  const scenarioFn = SCENARIOS[opts.scenario];
  if (!scenarioFn) {
    result.ok = false;
    result.errors.push({ message: 'unknown scenario: ' + opts.scenario });
    fs.writeFileSync(opts.out, JSON.stringify(result, null, 2));
    process.exitCode = 1;
    return;
  }

  const finish = (code) => {
    result.durationMs = Date.now() - started;
    try {
      if (cdp) {
        result.consoleErrors = cdp.consoleErrors.concat(cdp.pageExceptions);
        result.netFailures = cdp.netFailures;
        // Fatal classification: uncaught exceptions are always fatal;
        // console/network records are fatal unless allow-listed as
        // harness-environment noise (see CdpSession helpers).
        result.consoleFatal = result.consoleErrors.filter(
          (e) => (e && e.type !== 'console.error')
            || !CdpSession.isBenignConsoleText(e && e.text));
        result.netFatal = result.netFailures.filter(
          (e) => !CdpSession.isBenignNetUrl(e && e.url));
      }
    } catch {}
    // Uncaught exceptions / non-benign console.error entries fail the
    // scenario; the page-side window-error capture is merged in by the
    // scenario wrapper.
    try {
      fs.writeFileSync(opts.out, JSON.stringify(result, null, 2));
    } catch (e) {
      console.error('failed to write --out: ' + e.message);
      process.exitCode = 1;
      return;
    }
    process.exitCode = code;
  };

  try {
    if (!fs.existsSync(opts.chrome)) {
      throw new Error('chrome not found: ' + opts.chrome);
    }
    profile = fs.mkdtempSync(path.join(os.tmpdir(), 'teleop-chrome-'));
    chrome = launchChrome(opts.chrome, opts.debugPort, profile, opts.swiftshader);
    const pageTarget = await waitForTargets(opts.debugPort, 30000);
    cdp = new CdpSession(pageTarget.webSocketDebuggerUrl);
    await cdp.connect();
    await cdp.send('Page.enable');
    await cdp.send('Runtime.enable');
    await cdp.send('Log.enable');
    await cdp.send('Network.enable');
    await cdp.send('Page.addScriptToEvaluateOnNewDocument', { source: PRELOAD_SRC });
    await cdp.send('Page.navigate', { url: opts.url });
    // Wait for the production page to become fully ready (CDN assets +
    // A-Frame scene + both controller components + manager + bindings).
    const deadline = Date.now() + opts.readyTimeoutMs;
    let ready = null;
    let lastReadyErr = 'none';
    while (Date.now() < deadline) {
      await sleep(1000);
      try {
        ready = await cdp.evaluate('window.__teleopReadyCheck ? window.__teleopReadyCheck() : null');
      } catch (e) { lastReadyErr = e.message; continue; }
      if (ready && ready.sceneLoaded && ready.rightAxes && ready.leftAxes
        && ready.manager && ready.bindings) break;
      ready = null;
    }
    if (!ready) {
      result.ok = false;
      result.errors.push({ message: 'page never became ready', context: { lastReadyErr } });
      result.category = 'load';
      finish(1);
      return;
    }
    await cdp.evaluate(`(${TELEOP_API_SRC})()`);
    result.counters = { start: await cdp.evaluate('window.__teleop.listenerCounts()') };
    const h = makeHelpers(cdp, opts, result);
    try {
      await scenarioFn(h, result, opts);
    } catch (e) {
      fail(result, 'scenario threw: ' + (e && e.message), { stack: e && e.stack });
    }
    try {
      result.counters.end = await cdp.evaluate('window.__teleop.listenerCounts()');
      result.timers = await cdp.evaluate('window.__teleop.timerCounts()');
      const st = await h.readState();
      result.snapshots.final = {
        sequence: st.sequence, connected: st.connected,
        scheme: st.panel && st.panel.scheme,
      };
      result.acks = (st.acks || []).slice(-12);
      result.states = (st.states || []).slice(-12);
      const pageErrs = await cdp.evaluate('window.__teleop.collectConsoleErrors()');
      result.pageErrors = pageErrs || [];
      for (const e of result.pageErrors || []) {
        fail(result, 'page window.onerror: ' + e.message, e);
      }
      result.consoleErrors = cdp.consoleErrors.concat(cdp.pageExceptions);
      result.netFailures = cdp.netFailures;
      result.consoleFatal = result.consoleErrors.filter(
        (e) => (e && e.type !== 'console.error')
          || !CdpSession.isBenignConsoleText(e && e.text));
      result.netFatal = result.netFailures.filter(
        (e) => !CdpSession.isBenignNetUrl(e && e.url));
      for (const e of result.consoleFatal || []) {
        fail(result, 'fatal console error: ' + (e.text || e.type), e);
      }
      for (const e of result.netFatal || []) {
        fail(result, 'fatal network failure: ' + (e.url || JSON.stringify(e)), e);
      }
    } catch (e) {
      fail(result, 'final snapshot failed: ' + e.message, null);
    }
    // Counters: listener add/remove balance must not drift (leak bound).
    try {
      const adds = (o) => Object.values(o?.add || {}).reduce((a, b) => a + b, 0);
      const rems = (o) => Object.values(o?.remove || {}).reduce((a, b) => a + b, 0);
      const drift = (adds(result.counters.end) - rems(result.counters.end))
        - (adds(result.counters.start) - rems(result.counters.start));
      result.counters.listenerDrift = drift;
      if (drift > 20) fail(result, `listener drift too large: ${drift}`, result.counters);
    } catch (e) {
      fail(result, 'counter check failed: ' + e.message, null);
    }
    finish(result.ok ? 0 : 1);
  } catch (e) {
    fail(result, 'driver failed: ' + (e && e.message), { stack: e && e.stack });
    if (!result.category) result.category = 'driver';
    try { finish(1); } catch { process.exitCode = 1; }
  } finally {
    try { if (cdp) cdp.close(); } catch {}
    try { if (chrome) chrome.kill(); } catch {}
    if (profile) {
      await sleep(500);
      try { fs.rmSync(profile, { recursive: true, force: true }); } catch {}
    }
  }
}

await main();
